from functools import wraps

from flask import flash, redirect, render_template, request, url_for

from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
)
from app.reporting.reviews import FINAL_DECISIONS
from app.reporting.service import (
    _report_item_fields_for_task,
    _report_item_totals,
    _uses_compact_media_report,
)
from app.tasks.files import _task_document_groups
from app.web.auth import (
    _check_write_origin,
    _current_user_identity,
    has_permission,
    task_permission_signature,
)
from app.web.common import _safe_next_path
from app.web.image_review import image_coverage
from app.web.reports import (
    _bulk_export_task_reports,
    _cross_check_group_context,
    _export_task_report,
    _export_task_report_excel,
    _import_task_report_excel,
    _update_report_item_type,
    task_report_context,
)
from app.web.source_review import source_pdf_page_response, source_review_response
from app.web.submission import (
    _task_list_endpoint,
    create_consistency_task_for_identity,
    create_image_task_for_identity,
    create_language_consistency_task_for_identity,
    create_task_for_identity,
    create_video_task_for_identity,
)
from app.web.task_actions import (
    _bulk_delete_tasks,
    _cancel_task,
    _delete_task,
    _get_manageable_task,
    _get_user_task,
    _retry_task,
    _task_action_redirect,
)
from app.web.task_activity import (
    cancel_check,
    detail_progress,
    model_output_response,
    present_check_activity,
    retry_check,
)
from app.web.task_lists import (
    _render_user_task_list,
    _task_status_payload,
    _validated_task_status_type,
)
from app.web.task_media import (
    _attach_report_media_urls,
    _download_task_document,
    _send_task_media,
    _stream_task_video,
    _task_video_stream_url,
)


def register_user_tasks_routes(app):
    def route(rule, *, methods=("GET",)):
        def register(view):
            @wraps(view)
            def protected(*args, **kwargs):
                _check_write_origin()
                return view(*args, **kwargs)

            app.add_url_rule(
                rule, endpoint=view.__name__, view_func=protected, methods=methods
            )
            return protected

        return register

    @route("/", methods=["GET", "POST"])
    def user_tasks():
        identity = _current_user_identity()
        if request.method == "POST":
            return create_task_for_identity(identity, admin_created=False)
        return _render_user_task_list(identity, DOCUMENT_TASK_TYPE, "user_tasks.html")

    @route("/tasks/new", methods=["GET", "POST"])
    def user_new_task():
        identity = _current_user_identity()
        if request.method == "POST":
            return create_task_for_identity(identity, admin_created=False)
        return redirect(url_for("user_tasks"))

    @route("/consistency", methods=["GET", "POST"])
    def user_consistency():
        identity = _current_user_identity()
        if request.method == "POST":
            return create_consistency_task_for_identity(identity, admin_created=False)

        return _render_user_task_list(
            identity, CONSISTENCY_TASK_TYPE, "user_consistency.html"
        )

    @route("/language-consistency", methods=["GET", "POST"])
    def user_language_consistency():
        identity = _current_user_identity()
        if request.method == "POST":
            return create_language_consistency_task_for_identity(
                identity, admin_created=False
            )

        return _render_user_task_list(
            identity, LANGUAGE_CONSISTENCY_TASK_TYPE, "user_language_consistency.html"
        )

    @route("/images", methods=["GET", "POST"])
    def user_images():
        identity = _current_user_identity()
        if request.method == "POST":
            return create_image_task_for_identity(identity, admin_created=False)

        return _render_user_task_list(identity, IMAGE_TASK_TYPE, "user_images.html")

    @route("/videos", methods=["GET", "POST"])
    def user_videos():
        identity = _current_user_identity()
        if request.method == "POST":
            return create_video_task_for_identity(identity, admin_created=False)

        return _render_user_task_list(identity, VIDEO_TASK_TYPE, "user_videos.html")

    @route("/task-statuses")
    def user_task_statuses():
        identity = _current_user_identity()
        task_type = _validated_task_status_type()
        if task_type is None:
            return {"error": "任务类型无效。"}, 400
        all_tasks = has_permission("tasks.view_all")
        payload = _task_status_payload(
            task_type,
            owner_clause="1=1" if all_tasks else "t.owner_subject = ?",
            owner_params=() if all_tasks else (identity.subject,),
        )
        payload["permission_signature"] = task_permission_signature()
        if all_tasks and not has_permission("stats.view_all"):
            payload["counts"] = {}
        return payload

    @route("/tasks/<int:task_id>")
    def user_task_detail(task_id):
        polling = request.args.get("_poll") == "1"
        task = _get_user_task(task_id, lightweight=polling)
        progress = detail_progress(task)
        if polling and request.args.get("revision") == progress["revision"]:
            return progress
        if polling:
            task = _get_user_task(task_id)
        review = task_report_context(task)
        results = present_check_activity(task, review["results"], progress)
        _attach_report_media_urls(results, task, "user_task_media")
        back_endpoint = _task_list_endpoint(False, task["task_type"])
        html = render_template(
            "_task_detail_content.html" if polling else "task_detail.html",
            task_progress=progress,
            task_detail_url=url_for(
                request.endpoint, task_id=task_id, next=request.args.get("next")
            ),
            cancel_check_url=url_for("user_cancel_check", task_id=task_id),
            retry_check_url=url_for("user_retry_check", task_id=task_id),
            model_output_url=url_for("user_model_output", task_id=task_id),
            source_review_url=(
                url_for("user_source_review", task_id=task_id)
                if (task["task_type"] or DOCUMENT_TASK_TYPE) == DOCUMENT_TASK_TYPE
                else ""
            ),
            task=task,
            results=results,
            image_coverage=image_coverage(task, results),
            **_cross_check_group_context(results),
            report_totals=_report_item_totals(results),
            review_progress=review["progress"],
            report_table_layout=review["table_layout"],
            archived_history=review["archived_history"],
            final_decisions=FINAL_DECISIONS,
            report_item_fields=_report_item_fields_for_task(task["task_type"]),
            media_report=_uses_compact_media_report(task["task_type"]),
            video_report=(task["task_type"] or DOCUMENT_TASK_TYPE) == VIDEO_TASK_TYPE,
            video_stream_url=_task_video_stream_url(task, "user_task_video"),
            report_classification_url=url_for(
                "user_update_report_item_type",
                task_id=task_id,
            ),
            document_groups=_task_document_groups(task),
            active_nav=task["task_type"] or DOCUMENT_TASK_TYPE,
            back_url=_safe_next_path(request.args.get("next"), url_for(back_endpoint)),
        )
        if polling:
            progress["html"] = html
            return progress
        return html

    @route("/tasks/<int:task_id>/model-output")
    def user_model_output(task_id):
        task = _get_user_task(task_id, lightweight=True, include_revision=False)
        return model_output_response(task)

    @route("/tasks/<int:task_id>/retry-check", methods=["POST"])
    def user_retry_check(task_id):
        task = _get_manageable_task(task_id, lightweight=True)
        return retry_check(task)

    @route("/tasks/<int:task_id>/cancel-check", methods=["POST"])
    def user_cancel_check(task_id):
        task = _get_manageable_task(task_id, lightweight=True)
        return cancel_check(task)

    @route("/tasks/<int:task_id>/report-items", methods=["POST"])
    def user_update_report_item_type(task_id):
        task = _get_manageable_task(task_id)
        return _update_report_item_type(task)

    @route("/tasks/<int:task_id>/export")
    def user_export_task(task_id):
        task = _get_user_task(task_id)
        return _export_task_report(task)

    @route("/tasks/<int:task_id>/export.xlsx")
    def user_export_task_excel(task_id):
        task = _get_user_task(task_id)
        return _export_task_report_excel(task)

    @route("/tasks/<int:task_id>/import.xlsx", methods=["POST"])
    def user_import_task_excel(task_id):
        task = _get_manageable_task(task_id)
        return _import_task_report_excel(task, "user_task_detail")

    @route("/tasks/<int:task_id>/document")
    def user_download_task_document(task_id):
        task = _get_user_task(task_id)
        return _download_task_document(task, "user_task_detail")

    @route("/tasks/<int:task_id>/source-review")
    def user_source_review(task_id):
        return source_review_response(
            _get_user_task(task_id),
            "user_source_pdf_page",
            "user_download_task_document",
        )

    @route("/tasks/<int:task_id>/source-pages/<int:page_number>")
    def user_source_pdf_page(task_id, page_number):
        return source_pdf_page_response(_get_user_task(task_id), page_number)

    @route("/tasks/<int:task_id>/media/<media_id>")
    def user_task_media(task_id, media_id):
        task = _get_user_task(task_id)
        return _send_task_media(task, media_id)

    @route("/tasks/<int:task_id>/video")
    def user_task_video(task_id):
        task = _get_user_task(task_id)
        return _stream_task_video(task)

    @route("/tasks/<int:task_id>/cancel", methods=["POST"])
    def user_cancel_task(task_id):
        task = _get_manageable_task(task_id)
        if _cancel_task(task):
            flash("已提交取消请求。", "success")
        else:
            flash("任务状态已变化，请刷新列表。", "error")
        return redirect(_task_action_redirect("user_tasks"))

    @route("/tasks/<int:task_id>/retry", methods=["POST"])
    def user_retry_task(task_id):
        task = _get_manageable_task(task_id)
        _retry_task(task)
        return redirect(
            _task_action_redirect(_task_list_endpoint(False, task["task_type"]))
        )

    @route("/tasks/<int:task_id>/delete", methods=["POST"])
    def user_delete_task(task_id):
        task = _get_manageable_task(task_id)
        if _delete_task(task):
            flash("任务已删除。", "success")
        return redirect(url_for(_task_list_endpoint(False, task["task_type"])))

    @route("/tasks/bulk-delete", methods=["POST"])
    def user_bulk_delete_tasks():
        return _bulk_delete_tasks(_get_manageable_task, admin_created=False)

    @route("/tasks/bulk-export", methods=["POST"])
    def user_bulk_export_tasks():
        return _bulk_export_task_reports(_get_user_task)
