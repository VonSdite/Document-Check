"""单文档报告的原文核实与文档、图片任务的 PDF 原页访问。"""

from flask import Response, abort, jsonify, request, url_for

from app.contracts.task_types import DOCUMENT_TASK_TYPE, IMAGE_TASK_TYPE
from app.documents.extraction.common import DocumentReadError
from app.documents.preview import render_pdf_preview
from app.reporting.service import _raw_task_results, _result_report_items
from app.reporting.source_review import locate_source_excerpt
from app.tasks.files import _task_upload_path


def source_review_response(task, page_endpoint: str, download_endpoint: str):
    _require_document(task)
    code = request.args.get("result_code", "")
    item_id = request.args.get("item_id", "")
    item = next(
        (
            item
            for result in _raw_task_results(task)
            if result.get("code") == code
            for item in _result_report_items(result)
            if item["id"] == item_id
        ),
        None,
    )
    if item is None:
        return _private_json({"error": "报告条目已变化，请刷新报告后重试。"}, 404)
    payload = locate_source_excerpt(
        task.get("document_text") or "", item.get("excerpt") or "", task["file_type"]
    )
    available = (
        not task.get("source_files_cleaned_at") and _task_upload_path(task).is_file()
    )
    if task.get("source_files_cleaned_at"):
        payload = {
            "status": "unavailable",
            "message": "原文件和抽取文本已按保留策略清理，无法核实原文。",
            "matches": [],
        }
    payload.update(
        filename=task["original_filename"],
        excerpt=item.get("excerpt") or "",
        location=item.get("location") or "",
        file_type=task["file_type"],
        download_url=url_for(download_endpoint, task_id=task["id"])
        if available
        else "",
        original_available=bool(available),
    )
    for match in payload["matches"]:
        match["page_previews"] = (
            [
                {
                    "page": number,
                    "url": url_for(
                        page_endpoint, task_id=task["id"], page_number=number
                    ),
                }
                for number in match["pages"]
            ]
            if available
            else []
        )
    return _private_json(payload)


def source_pdf_page_response(task, page_number: int):
    if (task["task_type"] or DOCUMENT_TASK_TYPE) not in {
        DOCUMENT_TASK_TYPE,
        IMAGE_TASK_TYPE,
    }:
        abort(404)
    if task["file_type"] != "pdf":
        abort(404)
    path = _task_upload_path(task)
    if task.get("source_files_cleaned_at") or not path.is_file():
        return _private_json({"error": "原文件已清理或缺失，无法查看 PDF 原页。"}, 410)
    try:
        content = render_pdf_preview(path, page_number)
    except DocumentReadError as exc:
        return _private_json({"error": str(exc)}, 422)
    response = Response(content, mimetype="image/png")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _require_document(task):
    if (task["task_type"] or DOCUMENT_TASK_TYPE) != DOCUMENT_TASK_TYPE:
        abort(404)


def _private_json(payload: dict, status: int = 200):
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "private, no-store"
    return response
