"""任务页面、轮询、报告和文件操作的路由注册。"""

from functools import partial

from flask import flash, redirect, render_template, request, url_for

from app.contracts.task_types import DOCUMENT_TASK_TYPE, VIDEO_TASK_TYPE
from app.reporting.reviews import FINAL_DECISIONS
from app.reporting.service import (
    _report_item_fields_for_task,
    _report_item_totals,
    _uses_compact_media_report,
)
from app.tasks.files import _task_document_groups
from app.web.auth import (
    _current_user_identity,
    admin_required,
    has_permission,
    task_permission_signature,
)
from app.web.common import _safe_next_path, _task_endpoint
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
from app.web.submission import TASK_PAGES, _task_list_endpoint, submit_task
from app.web.task_actions import (
    _bulk_delete_tasks,
    _cancel_task,
    _delete_task,
    _retry_task,
    _task_action_redirect,
)
from app.web.task_activity import (
    cancel_check_request,
    detail_progress,
    model_output_response,
    present_check_activity,
    retry_check_request,
)
from app.web.task_lists import (
    _task_status_payload,
    _validated_task_status_type,
    render_task_list,
)
from app.web.task_media import (
    _attach_report_media_urls,
    _download_task_document,
    _send_task_media,
    _stream_task_video,
    _task_video_stream_url,
)
from app.web.task_queries import TaskView, load_task


def register_task_routes(app):
    """两种入口共用处理函数，管理入口额外校验管理员会话。"""

    def bind(rule, name, view, methods, *, user_rule=None):
        app.add_url_rule(user_rule or rule, "user_" + name, view, methods=methods)
        app.add_url_rule(
            app.config["ADMIN_URL"] + rule,
            "admin_" + name,
            admin_required(view),
            methods=methods,
        )

    def route(rule, *, methods=("GET",)):
        def register(view):
            bind(rule, view.__name__, view, methods)
            return view

        return register

    def task_page(task_type):
        identity = _current_user_identity()
        if request.method == "POST":
            return submit_task(identity, task_type)
        return render_task_list(identity, task_type)

    for task_type, (name, _) in TASK_PAGES.items():
        bind(
            "/" + name.replace("_", "-"),
            name,
            partial(task_page, task_type),
            ("GET", "POST"),
            user_rule="/" if task_type == DOCUMENT_TASK_TYPE else None,
        )

    @route("/tasks/new", methods=["GET", "POST"])
    def new_task():
        if request.method == "POST":
            return task_page(DOCUMENT_TASK_TYPE)
        return redirect(url_for(_task_list_endpoint()))

    @route("/task-statuses")
    def task_statuses():
        task_type = _validated_task_status_type()
        if task_type is None:
            return {"error": "任务类型无效。"}, 400
        all_tasks = has_permission("tasks.view_all")
        payload = _task_status_payload(
            task_type,
            owner_clause="1=1" if all_tasks else "t.owner_subject = ?",
            owner_params=() if all_tasks else (_current_user_identity().subject,),
            include_counts=not all_tasks or has_permission("stats.view_all"),
        )
        payload["permission_signature"] = task_permission_signature()
        return payload

    @route("/tasks/<int:task_id>")
    def task_detail(task_id):
        polling = request.args.get("_poll") == "1"
        task = load_task(task_id, TaskView.PROGRESS if polling else TaskView.DETAIL)
        progress = detail_progress(task)
        if polling and request.args.get("revision") == progress["revision"]:
            return progress
        if polling:
            task = load_task(task_id)
            progress = detail_progress(task)
        review = task_report_context(task)
        results = present_check_activity(task, review["results"], progress)
        cross_check_group_context = _cross_check_group_context(results)
        _attach_report_media_urls(results, task, _task_endpoint("task_media"))
        back_endpoint = _task_list_endpoint(task["task_type"])
        html = render_template(
            "_task_detail_content.html" if polling else "task_detail.html",
            task_progress=progress,
            task_detail_url=url_for(
                request.endpoint, task_id=task_id, next=request.args.get("next")
            ),
            cancel_check_url=url_for(_task_endpoint("cancel_check"), task_id=task_id),
            retry_check_url=url_for(_task_endpoint("retry_check"), task_id=task_id),
            model_output_url=url_for(_task_endpoint("model_output"), task_id=task_id),
            source_review_url=(
                url_for(_task_endpoint("source_review"), task_id=task_id)
                if (task["task_type"] or DOCUMENT_TASK_TYPE) == DOCUMENT_TASK_TYPE
                else ""
            ),
            task=task,
            results=results,
            image_coverage=image_coverage(task, results),
            **cross_check_group_context,
            report_totals=_report_item_totals(results),
            review_progress=review["progress"],
            report_table_layout=review["table_layout"],
            archived_history=review["archived_history"],
            final_decisions=FINAL_DECISIONS,
            report_item_fields=_report_item_fields_for_task(task["task_type"]),
            media_report=_uses_compact_media_report(task["task_type"]),
            video_report=(task["task_type"] or DOCUMENT_TASK_TYPE) == VIDEO_TASK_TYPE,
            video_stream_url=_task_video_stream_url(task, _task_endpoint("task_video")),
            report_classification_url=url_for(
                _task_endpoint("update_report_item_type"), task_id=task_id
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
    def model_output(task_id):
        task = load_task(task_id, TaskView.STATE)
        return model_output_response(task)

    @route("/tasks/<int:task_id>/retry-check", methods=["POST"])
    def retry_check(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        return retry_check_request(task)

    @route("/tasks/<int:task_id>/cancel-check", methods=["POST"])
    def cancel_check(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        return cancel_check_request(task)

    @route("/tasks/<int:task_id>/report-items", methods=["POST"])
    def update_report_item_type(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        return _update_report_item_type(task)

    @route("/tasks/<int:task_id>/export")
    def export_task(task_id):
        task = load_task(task_id)
        return _export_task_report(task)

    @route("/tasks/<int:task_id>/export.xlsx")
    def export_task_excel(task_id):
        task = load_task(task_id, TaskView.REPORT)
        return _export_task_report_excel(task)

    @route("/tasks/<int:task_id>/import.xlsx", methods=["POST"])
    def import_task_excel(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        return _import_task_report_excel(task, _task_endpoint("task_detail"))

    @route("/tasks/<int:task_id>/document")
    def download_task_document(task_id):
        task = load_task(task_id, TaskView.FILES)
        return _download_task_document(task, _task_endpoint("task_detail"))

    @route("/tasks/<int:task_id>/source-review")
    def source_review(task_id):
        return source_review_response(
            load_task(task_id, TaskView.SOURCE),
            _task_endpoint("source_pdf_page"),
            _task_endpoint("download_task_document"),
        )

    @route("/tasks/<int:task_id>/source-pages/<int:page_number>")
    def source_pdf_page(task_id, page_number):
        return source_pdf_page_response(load_task(task_id, TaskView.FILES), page_number)

    @route("/tasks/<int:task_id>/media/<media_id>")
    def task_media(task_id, media_id):
        task = load_task(task_id, TaskView.FILES)
        return _send_task_media(task, media_id)

    @route("/tasks/<int:task_id>/video")
    def task_video(task_id):
        task = load_task(task_id, TaskView.FILES)
        return _stream_task_video(task)

    @route("/tasks/<int:task_id>/cancel", methods=["POST"])
    def cancel_task(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        if _cancel_task(task):
            flash("已提交取消请求。", "success")
        else:
            flash("任务状态已变化，请刷新列表。", "error")
        return redirect(_task_action_redirect(_task_list_endpoint(task["task_type"])))

    @route("/tasks/<int:task_id>/retry", methods=["POST"])
    def retry_task(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        _retry_task(task)
        return redirect(_task_action_redirect(_task_list_endpoint(task["task_type"])))

    @route("/tasks/<int:task_id>/delete", methods=["POST"])
    def delete_task(task_id):
        task = load_task(task_id, TaskView.STATE, manage=True)
        if _delete_task(task):
            flash("任务已删除。", "success")
        return redirect(_task_action_redirect(_task_list_endpoint(task["task_type"])))

    @route("/tasks/bulk-delete", methods=["POST"])
    def bulk_delete_tasks():
        return _bulk_delete_tasks()

    @route("/tasks/bulk-export", methods=["POST"])
    def bulk_export_tasks():
        return _bulk_export_task_reports()
