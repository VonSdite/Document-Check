"""按访问范围及页面用途读取任务，批量操作先验证整组权限。"""

from enum import Enum, auto

from flask import abort

from app.persistence.connection import get_db
from app.web.auth import (
    _auth_mode,
    _current_user_identity,
    can_manage_task,
    has_permission,
)


class TaskView(Enum):
    STATE = auto()
    PROGRESS = auto()
    FILES = auto()
    SOURCE = auto()
    REPORT = auto()
    DETAIL = auto()


def _task_query(view: TaskView):
    columns = [
        "t.id, t.status, t.task_type, t.claim_token",
        "COALESCE(t.owner_subject, 'ip:' || t.ip) AS effective_owner_subject",
    ]
    joins = []
    if view in {TaskView.PROGRESS, TaskView.DETAIL, TaskView.SOURCE, TaskView.REPORT}:
        joins.append("LEFT JOIN task_live_results live ON live.task_id = t.id")
    if view in {TaskView.PROGRESS, TaskView.DETAIL}:
        joins.append(
            "LEFT JOIN settings profile ON profile.key = 'identity_profile:' || t.owner_subject"
        )
        names = ["NULLIF(json_extract(profile.value, '$.label'), '')"]
        if _auth_mode() == "ip":
            joins.append("LEFT JOIN ip_usernames iu ON iu.ip = t.ip")
            names.append(
                "CASE WHEN t.owner_subject LIKE 'ip:%' THEN NULLIF(iu.username, '') END"
            )
            columns.append("1 AS ip_username_lookup_complete")
        names.extend(
            [
                "NULLIF(t.owner_name_snapshot, '')",
                "NULLIF(t.username_snapshot, '')",
                "''",
            ]
        )
        columns.extend(
            [
                f"COALESCE({', '.join(names)}) AS current_owner_name",
                "t.progress, t.finished_at, live.updated_at AS live_updated_at",
                "CASE WHEN t.status NOT IN ('running','canceling','queued') THEN t.updated_at END AS report_updated_at",
            ]
        )
    if view != TaskView.STATE:
        columns.append("t.source_files_cleaned_at")
    if view in {TaskView.FILES, TaskView.SOURCE, TaskView.REPORT, TaskView.DETAIL}:
        columns.append("t.original_filename, t.stored_filename, t.file_type")
    if view in {TaskView.FILES, TaskView.REPORT, TaskView.DETAIL}:
        columns.append("t.document_meta_json")
    if view in {TaskView.REPORT, TaskView.DETAIL, TaskView.SOURCE}:
        columns.append(
            "CASE WHEN t.status IN ('running', 'canceling') THEN COALESCE(live.result_json, t.result_json) "
            "ELSE t.result_json END AS result_json"
        )
    if view in {TaskView.REPORT, TaskView.DETAIL}:
        columns.append("t.check_profile_id, t.check_profile_snapshot_json")
    if view == TaskView.SOURCE:
        columns.append("t.document_text")
    if view == TaskView.DETAIL:
        columns.extend(
            [
                "t.ip, t.provider_name, t.model_name, t.error, t.file_size, t.created_at, t.started_at",
                "t.retry_check_codes_json",
                "CASE WHEN t.status IN ('queued','running','canceling','failed','canceled') "
                "THEN t.checks_snapshot_json END AS checks_snapshot_json",
            ]
        )
    return f"SELECT {', '.join(columns)} FROM tasks t {' '.join(joins)}"


def selected_tasks(task_ids, *, manage=False, view=TaskView.STATE):
    ids = tuple(dict.fromkeys(task_ids))
    if not ids:
        return []
    if any(not 0 < task_id < 2**63 for task_id in ids):
        abort(404)
    sql = _task_query(view) + f" WHERE t.id IN ({','.join('?' for _ in ids)})"
    params = ids
    if not has_permission("tasks.view_all"):
        sql += " AND t.owner_subject = ?"
        params = (*ids, _current_user_identity().subject)
    rows = {row["id"]: dict(row) for row in get_db().execute(sql, params)}
    if len(rows) != len(ids):
        abort(404)
    if manage and not all(can_manage_task(task) for task in rows.values()):
        abort(403, description="当前用户只能管理自己的任务。")
    return [rows[task_id] for task_id in ids]


def load_task(task_id, view=TaskView.DETAIL, *, manage=False):
    return selected_tasks([task_id], manage=manage, view=view)[0]
