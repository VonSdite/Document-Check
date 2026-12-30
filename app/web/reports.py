import re
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from flask import (
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
)
from app.reporting.constants import (
    REPORT_EXPORT_MIMETYPE,
    REPORT_IMPORT_MAX_BYTES,
    ReportExcelImportError,
)
from app.reporting.excel import _load_report_excel_reviews, build_report_workbook
from app.reporting.items import _report_item_totals
from app.reporting.review_state import ACTIVE_STATUSES, FINAL_DECISIONS
from app.reporting.reviews import review_report, update_report_item_review
from app.reporting.rounds import group_cross_check_report_items
from app.reporting.service import (
    _report_item_fields_for_task,
    _task_document_groups,
    _task_results,
    _uses_compact_media_report,
)
from app.tasks.submission import _consistency_task_title
from app.web.auth import _current_user_identity, can_manage_task, is_superadmin
from app.web.constants import MAX_BULK_EXPORT_TASKS
from app.web.image_review import image_coverage
from app.web.task_activity import present_check_activity
from app.web.task_queries import TaskView, load_task, selected_tasks


def review_actor():
    identity = _current_user_identity()
    if is_superadmin() and identity.source == "ip":
        return {
            "subject": "local_admin:primary",
            "name": "本地管理员",
            "source": "local_admin",
        }
    return {
        "subject": identity.subject,
        "name": identity.label,
        "source": identity.source,
    }


def _report_download_name(task, extension: str) -> str:
    task_type = task["task_type"] or DOCUMENT_TASK_TYPE
    if task_type == CONSISTENCY_TASK_TYPE:
        name = _consistency_task_title(task)
    else:
        name = str(task["original_filename"] or "")
        if task_type != LANGUAGE_CONSISTENCY_TASK_TYPE:
            name = Path(name.replace("\\", "/")).stem
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', "_", name).strip(" ._")
    name = name.encode("utf-8")[:180].decode("utf-8", errors="ignore").rstrip(" ._")
    return f"{name or '文档'}_报告_{task['id']}.{extension}"


def _cross_check_group_context(results, total):
    groups = group_cross_check_report_items(results)
    item_count = sum(group["item_count"] for group in groups)
    duplicate_count = sum(group["item_count"] - 1 for group in groups)
    return {
        "cross_check_groups": groups,
        "cross_check_group_item_count": item_count,
        "cross_check_group_duplicate_count": duplicate_count,
        "cross_check_grouped_total": max(0, total - duplicate_count),
    }


def task_report_context(task, *, progress=None):
    """为在线报告和离线报告准备一致的条目与统计。"""
    results = _task_results(task)
    if progress is not None:
        results = present_check_activity(task, results, progress)
    totals = _report_item_totals(results)
    return {
        "results": results,
        "report_totals": totals,
        "image_coverage": image_coverage(task, results),
        "report_item_fields": _report_item_fields_for_task(task["task_type"]),
        "media_report": _uses_compact_media_report(task["task_type"]),
        "video_report": task["task_type"] == VIDEO_TASK_TYPE,
        "document_groups": _task_document_groups(task),
        **_cross_check_group_context(results, totals["total"]),
    }


def _import_task_report_excel(task, detail_endpoint: str):
    redirect_response = redirect(url_for(detail_endpoint, task_id=task["id"]))
    if task["status"] not in {"completed", "partial"}:
        flash("任务尚未完成，暂不能回填报告标注。", "error")
        return redirect_response

    upload = request.files.get("report_excel")
    filename = str(upload.filename or "").strip() if upload is not None else ""
    if upload is None or not filename:
        flash("请选择需要回填的 Excel 报告。", "error")
        return redirect_response
    if Path(filename).suffix.lower() != ".xlsx":
        flash("回填文件仅支持系统导出的 xlsx 格式报告。", "error")
        return redirect_response

    payload = upload.stream.read(REPORT_IMPORT_MAX_BYTES + 1)
    if len(payload) > REPORT_IMPORT_MAX_BYTES:
        flash("回填文件不能超过 10MB。", "error")
        return redirect_response

    try:
        imported_count = _load_report_excel_reviews(task, payload, actor=review_actor())
    except ReportExcelImportError as exc:
        flash(str(exc), "error")
        return redirect_response

    flash(f"已从 Excel 回填 {imported_count} 条报告标注。", "success")
    return redirect_response


def _export_task_report(task):
    static_folder = current_app.static_folder
    if not static_folder:
        raise RuntimeError("静态资源目录未配置，无法导出报告。")
    assets = Path(static_folder) / "frontend"
    app_css = (assets / "report-export.css").read_text(encoding="utf-8")
    table_resize_js = (assets / "report-export.js").read_text(encoding="utf-8")
    html = render_template(
        "task_report_export.html",
        task=task,
        **task_report_context(task),
        video_stream_url="",
        offline=True,
        app_css=app_css,
        table_resize_js=table_resize_js,
    )
    return send_file(
        BytesIO(html.encode("utf-8")),
        as_attachment=True,
        download_name=_report_download_name(task, "html"),
        mimetype="text/html",
    )


def _bulk_export_task_reports():
    raw_ids = request.form.getlist("task_ids")
    if not raw_ids or len(raw_ids) > MAX_BULK_EXPORT_TASKS:
        return {"error": f"请选择 1～{MAX_BULK_EXPORT_TASKS} 个任务。"}, 400
    if any(
        not re.fullmatch(r"[0-9]{1,18}", value) or int(value) < 1 for value in raw_ids
    ):
        return {"error": "任务编号无效，请刷新列表后重试。"}, 400
    # 先校验全部任务的查看权限，再生成下载内容。
    tasks = selected_tasks(map(int, raw_ids))
    count = 0
    archive_file = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with ZipFile(archive_file, "w", compression=ZIP_DEFLATED) as archive:
            for row in tasks:
                if row["status"] not in {"completed", "partial"}:
                    continue
                task = load_task(row["id"], TaskView.REPORT)
                if (
                    task["status"] not in {"completed", "partial"}
                    or not task["result_json"]
                    or task["result_json"] == "[]"
                ):
                    continue
                count += 1
                with build_report_workbook(task) as workbook:
                    archive.writestr(
                        _report_download_name(task, "xlsx"), workbook.read()
                    )
        if not count:
            archive_file.close()
            return {
                "error": "所选任务暂无可下载报告，请选择已完成或部分完成的任务。"
            }, 409
        archive_file.seek(0)
        response = send_file(
            archive_file,
            as_attachment=True,
            download_name="检查报告.zip",
            mimetype="application/zip",
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Report-Count"] = str(count)
        response.headers["X-Skipped-Count"] = str(len(tasks) - count)
        response.call_on_close(archive_file.close)
        return response
    except BaseException:
        archive_file.close()
        raise


def _update_report_item_type(task):
    data = request.get_json(silent=True) if request.is_json else None
    if not isinstance(data, dict):
        data = request.form
    response = update_report_item_review(task, data, actor=review_actor())
    if isinstance(response, dict) and response.get("ok") and data.get("inline_review"):
        response.update(report_review_fragments(task["id"], data))
    return response


def report_review_fragments(task_id, data):
    task = load_task(task_id, TaskView.REPORT)
    context = review_report(task)
    result = next(
        result for result in context["results"] if result["code"] == data["result_code"]
    )
    item = next(
        item for item in result["report_items"] if item["id"] == data["item_id"]
    )
    fields = _report_item_fields_for_task(task["task_type"])
    values = {
        "task": task,
        "result": result,
        "item": item,
        "state": item["review"],
        "task_editable": can_manage_task(task) and not data.get("final_review_page"),
        "controls_disabled": task["status"] in ACTIVE_STATUSES,
        "final_decisions": FINAL_DECISIONS,
        "report_item_fields": fields,
        "review_progress": context["progress"],
    }
    return {
        "review_version": context["review_version"],
        "review_fragments": {
            key: render_template(template, **values)
            for key, template in {
                "initial": "_report_initial_review.html",
                "final": "_report_final_review.html",
                "history": "_report_item_history.html",
                "progress": "_report_review_progress.html",
            }.items()
        },
        "review_totals": _report_item_totals(context["results"]),
    }


def _export_task_report_excel(task):
    return send_file(
        build_report_workbook(task),
        as_attachment=True,
        download_name=_report_download_name(task, "xlsx"),
        mimetype=REPORT_EXPORT_MIMETYPE,
    )
