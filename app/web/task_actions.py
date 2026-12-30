from flask import current_app, flash, redirect, request, url_for

from app.persistence.connection import get_db, now_text
from app.persistence.settings import delete_task_record
from app.tasks.activity import activity_key
from app.tasks.files import TaskFilesBusy, task_file_guard
from app.tasks.retries import TaskRetryError, request_task_retry
from app.tasks.runtime.artifacts import (
    TaskArtifactCleanupError,
    _invalidate_task_file_cache_snapshot,
    _remove_task_artifacts,
)
from app.web.common import _safe_next_path
from app.web.constants import (
    BULK_DELETABLE_TASK_STATUSES,
    DELETABLE_TASK_STATUSES,
    MAX_BULK_DELETE_TASKS,
)
from app.web.submission import _task_list_endpoint
from app.web.task_queries import selected_tasks


def _cancel_queued_task(db, task_id):
    now = now_text()
    canceled = db.execute(
        """
        UPDATE tasks SET cancel_requested = 1, status = 'canceled', progress = 0,
            api_key = NULL, claim_token = NULL, lease_expires_at = NULL,
            updated_at = ?, finished_at = ?
        WHERE id = ? AND status = 'queued'
        """,
        (now, now, task_id),
    )
    if not canceled.rowcount:
        return False
    db.execute("DELETE FROM task_live_results WHERE task_id = ?", (task_id,))
    db.execute("DELETE FROM settings WHERE key = ?", (activity_key(task_id),))
    return True


def _cancel_task(task):
    if task["status"] in DELETABLE_TASK_STATUSES:
        return False
    with get_db() as db:
        if task["status"] == "queued" and _cancel_queued_task(db, task["id"]):
            return True
        # 排队任务可能已被认领，沿用当前执行令牌走协作取消。
        return bool(
            db.execute(
                """
            UPDATE tasks SET cancel_requested = 1, status = 'canceling',
                summary = ?, updated_at = ?
            WHERE id = ? AND status IN ('running', 'canceling')
              AND (? = 'queued' OR claim_token IS ?)
            """,
                (
                    "正在取消任务，请等待当前请求退出。",
                    now_text(),
                    task["id"],
                    task["status"],
                    dict(task).get("claim_token"),
                ),
            ).rowcount
        )


def _retry_task(task) -> bool:
    try:
        retry_count = request_task_retry(task["id"])
    except TaskRetryError as exc:
        flash(str(exc), "error")
        return False
    flash(f"已重新加入队列，将重跑 {retry_count} 个未完成检查项。", "success")
    return True


def _delete_task(task, *, queued=False):
    task_id = task["id"]
    if not queued and task["status"] not in DELETABLE_TASK_STATUSES:
        flash("排队中或运行中的任务不能直接删除，请先取消后再删除。", "error")
        return False
    try:
        with task_file_guard(task_id):
            db = get_db()
            if queued:
                with db:
                    if not _cancel_queued_task(db, task_id):
                        return None
            current = db.execute(
                "SELECT id, status, stored_filename, document_meta_json FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            expected_status = "canceled" if queued else task["status"]
            if current is None or current["status"] != expected_status:
                flash("任务状态已变化，请刷新列表后再操作。", "error")
                return False
            _remove_task_artifacts(current_app, current)
            with db:
                delete_task_record(db, task_id)
    except (TaskFilesBusy, TaskArtifactCleanupError) as exc:
        flash(str(exc), "error")
        return False
    _invalidate_task_file_cache_snapshot(current_app)
    return True


def _delete_queued_task(task):
    return _delete_task(task, queued=True)


def _bulk_delete_tasks():
    raw_task_ids = request.form.getlist("task_ids")
    if len(raw_task_ids) > MAX_BULK_DELETE_TASKS:
        flash(f"每次最多批量删除 {MAX_BULK_DELETE_TASKS} 个任务。", "error")
        return redirect(_task_action_redirect(_task_list_endpoint()))

    task_ids = []
    for raw_task_id in raw_task_ids:
        try:
            task_id = int(raw_task_id)
        except (TypeError, ValueError):
            continue
        if task_id > 0 and task_id not in task_ids:
            task_ids.append(task_id)

    if not task_ids:
        flash("请先选择需要删除的任务。", "error")
        return redirect(_task_action_redirect(_task_list_endpoint()))

    tasks = selected_tasks(task_ids, manage=True)
    fallback_endpoint = _task_list_endpoint(tasks[0]["task_type"])
    redirect_url = _task_action_redirect(fallback_endpoint)
    deleted_count = 0
    queued_deleted_count = 0
    skipped_count = 0
    for task in tasks:
        if task["status"] not in BULK_DELETABLE_TASK_STATUSES:
            skipped_count += 1
            continue
        if task["status"] == "queued":
            deleted = _delete_queued_task(task)
            if deleted is None:
                skipped_count += 1
                continue
            if deleted:
                deleted_count += 1
                queued_deleted_count += 1
            continue
        if _delete_task(task):
            deleted_count += 1

    if deleted_count:
        queued_message = (
            f"，其中 {queued_deleted_count} 个排队任务已取消"
            if queued_deleted_count
            else ""
        )
        flash(f"已批量删除 {deleted_count} 个任务{queued_message}。", "success")
    if skipped_count:
        flash(
            f"已跳过 {skipped_count} 个状态已变化或正在运行的任务，请先取消后再删除。",
            "error",
        )
    return redirect(redirect_url)


def _task_action_redirect(default_endpoint: str):
    return _safe_next_path(request.form.get("next"), url_for(default_endpoint))
