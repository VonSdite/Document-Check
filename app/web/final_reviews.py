"""报告终审与终审待办页面。"""

from flask import abort, flash, redirect, render_template, request, url_for

from app.contracts.task_types import TASK_TYPE_LABELS, VIDEO_TASK_TYPE
from app.persistence.connection import get_db
from app.reporting.reviews import (
    ACTIVE_STATUSES,
    FINAL_DECISIONS,
    FINAL_STATUSES,
    ReviewConflict,
    final_review_progress,
    review_report,
    save_final_review,
)
from app.reporting.service import (
    _report_item_fields_for_task,
    _uses_compact_media_report,
)
from app.web.auth import (
    _check_write_origin,
    has_permission,
    permission_required,
)
from app.web.common import _task_endpoint
from app.web.reports import report_review_fragments, review_actor
from app.web.task_actions import _get_task_or_404, _get_user_task
from app.web.task_lists import _bounded_page, _page_arg, _pagination, _per_page_arg
from app.web.task_media import _attach_report_media_urls, _task_video_stream_url


def register_final_review_routes(app):
    def queue():
        status = str(request.args.get("final_status") or "")
        if status not in FINAL_STATUSES:
            status = ""
        task_type = str(request.args.get("task_type") or "").strip()
        if task_type not in TASK_TYPE_LABELS:
            task_type = ""
        keyword = str(request.args.get("keyword") or "").strip()[:200]
        db = get_db()
        clauses = ["t.status NOT IN ('queued', 'running', 'canceling')"]
        params = []
        if task_type:
            clauses.append("t.task_type = ?")
            params.append(task_type)
        if keyword:
            clauses.append("t.original_filename LIKE ? ESCAPE '\\'")
            value = (
                keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            params.append(f"%{value}%")
        # 按当前筛选范围有界准备缓存，后台扫描持续覆盖历史任务。
        recent = [
            row[0]
            for row in db.execute(
                "SELECT t.id FROM tasks t WHERE "
                + " AND ".join(clauses)
                + " ORDER BY t.created_at DESC, t.id DESC LIMIT 100",
                params,
            )
        ]
        final_review_progress(recent)
        if status:
            clauses.append("s.status = ?")
            params.append(status)
        source = (
            "FROM tasks t LEFT JOIN task_final_review_stats s ON s.task_id = t.id WHERE "
            + " AND ".join(clauses)
        )
        total = db.execute("SELECT COUNT(*) " + source, params).fetchone()[0]
        per_page = _per_page_arg()
        page = _bounded_page(_page_arg(), total, per_page)
        rows = db.execute(
            "SELECT t.id, t.original_filename, t.task_type, t.status "
            + source
            + " ORDER BY t.created_at DESC, t.id DESC LIMIT ? OFFSET ?",
            (*params, per_page, (page - 1) * per_page),
        ).fetchall()
        progress = final_review_progress([row["id"] for row in rows])
        return render_template(
            "final_review_queue.html",
            tasks=rows,
            progress=progress,
            pagination=_pagination(page, total, per_page),
            final_status=status,
            final_statuses=FINAL_STATUSES,
            task_type=task_type,
            task_types=TASK_TYPE_LABELS,
            keyword=keyword,
            active_nav="final_reviews",
        )

    def detail(task_id):
        from app.web.auth import is_superadmin

        task = _get_task_or_404(task_id) if is_superadmin() else _get_user_task(task_id)
        if request.method == "POST":
            actor = review_actor()
            _check_write_origin()
            data = request.get_json(silent=True) if request.is_json else request.form
            if not isinstance(data, dict) and not request.form:
                abort(400)
            try:
                if data.get("stage") == "initial":
                    raise ReviewConflict("请在检查报告页面修改初审意见。")
                if not has_permission("reports.final_review"):
                    abort(403)
                save_final_review(task_id, data, actor)
            except ReviewConflict as exc:
                if request.is_json:
                    return {"ok": False, "error": str(exc)}, 409
                flash(str(exc), "error")
            else:
                if request.is_json:
                    payload = {"ok": True}
                    if data.get("inline_review"):
                        payload.update(report_review_fragments(task_id, data))
                    return payload
                flash("审核意见已保存。", "success")
            return redirect(
                url_for(
                    request.endpoint,
                    task_id=task_id,
                    _anchor=f"review-{data.get('result_code', '')}-{data.get('item_id', '')}",
                )
            )
        context = review_report(task)
        _attach_report_media_urls(
            context["results"], task, _task_endpoint("task_media")
        )
        return render_template(
            "final_review.html",
            task=task,
            results=context["results"],
            review_progress=context["progress"],
            archived_history=context["archived_history"],
            actor=review_actor(),
            active_nav="final_reviews",
            task_editable=False,
            task_finished=task["status"] not in ACTIVE_STATUSES,
            final_decisions=FINAL_DECISIONS,
            report_item_fields=_report_item_fields_for_task(task["task_type"]),
            media_report=_uses_compact_media_report(task["task_type"]),
            video_report=task["task_type"] == VIDEO_TASK_TYPE,
            video_stream_url=_task_video_stream_url(task, _task_endpoint("task_video")),
        )

    for prefix, endpoint_prefix in (("", "user_"), (app.config["ADMIN_URL"], "admin_")):
        app.add_url_rule(
            prefix + "/final-reviews",
            endpoint_prefix + "final_reviews",
            permission_required("reports.final_review")(queue),
        )
        app.add_url_rule(
            prefix + "/tasks/<int:task_id>/reviews",
            endpoint_prefix + "report_reviews",
            detail,
            methods=["GET", "POST"],
        )
