from flask import abort, current_app, flash, redirect, request, url_for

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
from app.web.auth import (
    _auth_mode,
    _current_user_identity,
    can_manage_task,
    has_permission,
    is_superadmin,
)
from app.web.common import _safe_next_path
from app.web.constants import (
    BULK_DELETABLE_TASK_STATUSES,
    DELETABLE_TASK_STATUSES,
    MAX_BULK_DELETE_TASKS,
)
from app.web.submission import _task_list_endpoint


def _task_detail_selection(lightweight, include_revision=True):
    columns = (
        "t.id, t.status, t.task_type, t.progress, t.claim_token, t.finished_at"
        if lightweight
        else "t.*, live.result_json AS live_result_json, live.summary AS live_summary"
    )
    if not include_revision:
        return columns
    return (
        columns
        + ", live.updated_at AS live_updated_at, length(live.result_json) AS live_result_size, length(t.result_json) AS result_size"
    )


def _get_task_or_404(task_id: int, *, lightweight=False, include_revision=True):
    selection = _task_detail_selection(lightweight, include_revision)
    join_ip_usernames = _auth_mode() == "ip"
    ip_username_join = (
        "LEFT JOIN ip_usernames iu ON iu.ip = t.ip" if join_ip_usernames else ""
    )
    owner_name_expr = (
        "COALESCE(NULLIF(iu.username, ''), NULLIF(t.owner_name_snapshot, ''), NULLIF(t.username_snapshot, ''), '')"
        if join_ip_usernames
        else "COALESCE(NULLIF(t.owner_name_snapshot, ''), NULLIF(t.username_snapshot, ''), '')"
    )
    owner_name_expr = f"COALESCE(NULLIF(json_extract(profile.value, '$.label'), ''), {owner_name_expr})"
    task = (
        get_db()
        .execute(
            f"""
        SELECT {selection},
               {owner_name_expr} AS current_owner_name,
               {owner_name_expr} AS current_username,
               COALESCE(t.owner_subject, 'ip:' || t.ip) AS effective_owner_subject
        FROM tasks t
        LEFT JOIN task_live_results live ON live.task_id = t.id
        LEFT JOIN settings profile ON profile.key = 'identity_profile:' || t.owner_subject
        {ip_username_join}
        WHERE t.id = ?
        """,
            (task_id,),
        )
        .fetchone()
    )
    if task is None:
        abort(404)
    return _task_with_live_result(task)


def _get_user_task(task_id: int, *, lightweight=False, include_revision=True):
    if has_permission("tasks.view_all"):
        return _get_task_or_404(
            task_id, lightweight=lightweight, include_revision=include_revision
        )
    selection = _task_detail_selection(lightweight, include_revision)
    identity = _current_user_identity()
    task = (
        get_db()
        .execute(
            f"""
        SELECT {selection},
               COALESCE(NULLIF(json_extract(profile.value, '$.label'), ''), NULLIF(t.owner_name_snapshot, ''), NULLIF(t.username_snapshot, ''), '') AS current_owner_name,
               COALESCE(NULLIF(json_extract(profile.value, '$.label'), ''), NULLIF(t.owner_name_snapshot, ''), NULLIF(t.username_snapshot, ''), '') AS current_username,
               COALESCE(t.owner_subject, 'ip:' || t.ip) AS effective_owner_subject
        FROM tasks t
        LEFT JOIN task_live_results live ON live.task_id = t.id
        LEFT JOIN settings profile ON profile.key = 'identity_profile:' || t.owner_subject
        WHERE t.id = ? AND t.owner_subject = ?
        """,
            (task_id, identity.subject),
        )
        .fetchone()
    )
    if task is None:
        abort(404)
    return _task_with_live_result(task)


def _get_manageable_task(task_id: int, **kwargs):
    loader = _get_task_or_404 if is_superadmin() else _get_user_task
    task = loader(task_id, **kwargs)
    if not can_manage_task(task):
        abort(403, description="当前用户只能管理自己的任务。")
    return task


def _task_with_live_result(task) -> dict:
    value = dict(task)
    if value.get("status") in {"running", "canceling"}:
        if value.get("live_result_json") is not None:
            value["result_json"] = value["live_result_json"]
        if value.get("status") == "running" and value.get("live_summary") is not None:
            value["summary"] = value["live_summary"]
    value.pop("live_result_json", None)
    value.pop("live_summary", None)
    return value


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


def _bulk_delete_tasks(task_loader, *, admin_created: bool):
    raw_task_ids = request.form.getlist("task_ids")
    if len(raw_task_ids) > MAX_BULK_DELETE_TASKS:
        flash(f"每次最多批量删除 {MAX_BULK_DELETE_TASKS} 个任务。", "error")
        return redirect(_task_action_redirect(_task_list_endpoint(admin_created)))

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
        return redirect(_task_action_redirect(_task_list_endpoint(admin_created)))

    tasks = [task_loader(task_id) for task_id in task_ids]
    fallback_endpoint = _task_list_endpoint(admin_created, tasks[0]["task_type"])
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
