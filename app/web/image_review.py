"""图片任务的检查范围和可核实证据。"""

import json
from collections import defaultdict

from flask import url_for

from app.contracts.task_types import IMAGE_TASK_TYPE
from app.documents.images import image_path_from_item
from app.tasks.files import _image_folder, _task_image_items, _task_upload_path
from app.tasks.runtime.image_evidence import referenced_images
from app.web.common import _task_endpoint


def _ranges(numbers, *, missing_from=0):
    parts = []

    def add(start, end):
        if start <= end:
            parts.append(str(start) if start == end else f"{start}–{end}")

    first = last = 0
    for number in sorted(set(numbers)):
        if number <= 0:
            continue
        if missing_from:
            add(last + 1, number - 1)
        elif number != last + 1 or not first:
            if first:
                add(first, last)
            first = number
        last = number
    if missing_from:
        add(last + 1, missing_from)
    elif first:
        add(first, last)
    return "、".join(parts)


def image_coverage(task, results):
    if task["task_type"] != IMAGE_TASK_TYPE:
        return None
    try:
        meta = json.loads(task["document_meta_json"] or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(meta, dict):
        return None
    selection = meta.get("page_selection") or {}
    total = int(selection.get("total_pages") or 0)
    media = {i["id"]: i for i in _task_image_items(task)}
    pages = {
        i["id"]: i["page_number"]
        for i in media.values()
        if i["kind"] == "page" and i["page_number"]
    }
    if not total and not media:
        return None
    checks = []
    skipped = set()
    resource = None
    for result in results:
        stats = result.get("image_coverage")
        if not stats:
            continue
        skipped.update(stats.get("skipped_ids", []))
        ids = set(stats["media_ids"])
        checked = {pages[key] for key in ids & pages.keys()}
        if stats["target"] == "resource":
            resource = stats
        checks.append(
            {
                "name": result.get("name") or result["code"],
                "completed": stats["completed"],
                "planned": stats["planned"],
                "pages": len(checked),
                "numbers": _ranges(checked),
                "images": len(ids - pages.keys()),
                "missing": _ranges(checked, missing_from=total)
                if total and stats["target"] == "page"
                else "",
            }
        )
    return {
        "total": total,
        "generated": len(set(pages.values())),
        "omitted": _ranges(pages.values(), missing_from=total) if total else "",
        "embedded": len(meta.get("images") or []),
        "resource": resource,
        "skipped": [media[key] for key in sorted(skipped) if key in media],
        "checks": checks,
        "error": meta.get("image_extraction_error"),
    }


def attach_image_evidence(results, task, endpoint):
    media = _task_image_items(task)
    by_id = {i["id"]: i for i in media}
    occurrences = defaultdict(set)
    for image in media:
        if image["sha256"] and image["page_number"]:
            occurrences[image["sha256"]].add(image["page_number"])
    cleaned = task.get("source_files_cleaned_at")
    pdf = (
        not cleaned and task["file_type"] == "pdf" and _task_upload_path(task).is_file()
    )
    available = {}

    def link(image):
        key = image["id"]
        if key not in available:
            path = image_path_from_item(_image_folder(), image)
            available[key] = bool(
                not cleaned
                and image["mime_type"].startswith("image/")
                and path
                and path.is_file()
            )
        page = image["page_number"]
        others = occurrences[image["sha256"]] - {page}
        label = image["position"] or image["filename"]
        return {
            "label": f"第 {page} 页 · {label}" if page else label,
            "url": url_for(endpoint, task_id=task["id"], media_id=key)
            if available[key]
            else "",
            "pdf": url_for(
                _task_endpoint("source_pdf_page"), task_id=task["id"], page_number=page
            )
            if pdf and page
            else "",
            "others": _ranges(others),
        }

    for result in results:
        for item in [
            *result.get("report_items", []),
            *result.get("suppressed_report_items", []),
        ]:
            refs = item.get("evidence_refs") or []
            images = [by_id[r["id"]] for r in refs if r["id"] in by_id]
            candidate = any(r.get("kind") == "candidate" for r in refs)
            if not refs and not result.get("image_coverage"):
                images = referenced_images(
                    {"location": item.get("location") or item.get("text")}, media
                )
                candidate = True
            evidence = [link(i) for i in images]
            item["image_evidence"] = [e for e in evidence if e["url"] or e["pdf"]]
            item["image_candidates"] = candidate
            if not item["image_evidence"]:
                item["image_unavailable"] = (
                    "图片和原页已清理或缺失"
                    if cleaned or images
                    else "未定位到对应图片"
                )
