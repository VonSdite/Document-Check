"""图片资源分组、批次覆盖与报告证据关联。"""

import re

from app.tasks.runtime.multimodal_common import _split_checkable_image_items


def resource_inputs(images, pages):
    """整页检查独立执行。资源检查合并完全相同的图片，补入矢量图所在页。"""
    valid, skipped = _split_checkable_image_items(images)
    pages, skipped_pages = _split_checkable_image_items(pages)
    skipped.extend(skipped_pages)
    for page in pages:
        page["_image_index"] += len(images)
    supplemental = [p for p in pages if p.get("has_vector")]
    selected = {p["page_number"] for p in supplemental if p.get("page_number")}
    representatives = {}
    resources = []
    for item in valid:
        digest = item.get("sha256")
        page = item.get("page_number")
        if digest and digest in representatives:
            representatives[digest]["repeat_pages"].append(page)
            continue
        image = dict(item, repeat_pages=[])
        if digest:
            representatives[digest] = image
        resources.append(image)
    duplicates = len(valid) - len(resources)
    icons = []
    unique = []
    for item in resources:
        locations = {item.get("page_number"), *item["repeat_pages"]}
        if item.get("small_icon") and item["repeat_pages"] and locations <= selected:
            icons.append(item)
        else:
            unique.append(item)
    fallback = not unique and not supplemental and bool(pages)
    if fallback:
        supplemental = pages
    inputs = [*unique, *supplemental]
    return (
        inputs,
        skipped,
        fallback,
        {
            "duplicate_count": duplicates,
            "icon_count": len(icons),
            "supplement_ids": [p["id"] for p in supplemental],
        },
    )


def coverage(group, batches):
    completed = [batch for batch in batches if not batch.get("incomplete")]
    return {
        "target": group["target_kind"],
        "planned": len(group["batches"]),
        "completed": len(completed),
        "media_ids": [i["id"] for b in completed for i in b["images"]],
        **group["details"],
    }


def referenced_images(item, images):
    """仅解析本批图片标识。多张图片共用页码时保留所有候选。"""
    location = str(item.get("location") or "")
    if not location:
        return []
    pages = {
        int(a or b)
        for a, b in re.findall(
            r"第\s*(\d{1,7})\s*页|page\s*(\d{1,7})(?!\d)", location, re.I
        )
    }
    explicit = [
        i
        for i in images
        if any(
            label
            and label.lower() in location.lower()
            and re.search(re.escape(label) + r"(?!\d)", location, re.I)
            for label in (i.get("id"), i.get("position"), i.get("filename"))
        )
    ]
    if explicit:
        if pages and any(
            i.get("page_number") and i["page_number"] not in pages for i in explicit
        ):
            return []
        return explicit
    # 指定图片编号与本批不符时，保留候选状态。
    if re.search(r"(?:image[-_]?\d|page\d+-screenshot|page-\d)", location, re.I):
        return []
    return [i for i in images if i.get("page_number") in pages]


def image_report(batches, notes):
    items = []
    summaries = []
    for batch in batches:
        report = batch["report"]
        if report.get("summary"):
            summaries.append(report["summary"])
        for raw in report["items"]:
            if str(raw.get("status")).strip().lower() == "non_issue":
                continue
            item = dict(raw)
            if item.get("category") == "视频检查结果":
                item["category"] = "图片检查结果"
            if not item.get("location"):
                match = re.search(
                    r"第\s*\d{1,7}\s*页|page\d+(?:-image\d+|-screenshot)?",
                    str(item.get("description") or ""),
                    re.I,
                )
                if match:
                    item["location"] = match.group()
            matched = referenced_images(item, batch["images"])
            images = [] if batch.get("incomplete") else matched or batch["images"]
            item["evidence_refs"] = [
                {
                    "id": image["id"],
                    "position": image["position"],
                    "filename": image["filename"],
                    "kind": image.get("kind", "image")
                    if len(matched) == 1
                    else "candidate",
                }
                for image in images
            ]
            if len(images) == 1 and not item.get("location"):
                item["location"] = images[0]["position"]
            items.append(item)
    summary = " ".join(dict.fromkeys(summaries))[:1500]
    return {"summary": "\n".join([summary, *notes]).strip(), "items": items}
