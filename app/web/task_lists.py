import sqlite3
import uuid

from flask import render_template, request, url_for

from app.checks.catalog import get_enabled_check_items
from app.contracts.records import record_id, row_value
from app.contracts.task_types import (
    DOCUMENT_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    TASK_TYPE_LABELS,
)
from app.identity.service import UserIdentity
from app.models.service import get_enabled_models
from app.persistence.check_profiles import available_check_profiles
from app.persistence.connection import get_db
from app.reporting.constants import (
    REPORT_ITEM_TYPE_ORDER,
    REPORT_REVIEW_FILTERS,
    REPORT_REVIEW_STATUSES,
    REPORT_STATS_INLINE_REBUILD_LIMIT,
    REPORT_STATS_PREPARATION_VERSION,
)
from app.reporting.review_state import ACTIVE_STATUSES, FINAL_PROGRESS_FIELDS
from app.reporting.reviews import final_review_progress
from app.reporting.statistics import _task_report_stat_rows_for_where
from app.reporting.suppression import (
    _empty_report_suppression_version,
    _report_suppression_versions,
)
from app.tasks.activity import activity_label, task_activities
from app.web.auth import _auth_mode, has_permission
from app.web.common import _task_endpoint
from app.web.constants import (
    DEFAULT_TASKS_PER_PAGE,
    STATUS_LABELS,
    TASKS_PER_PAGE_OPTIONS,
)
from app.web.overview import _admin_totals
from app.web.submission import TASK_PAGES

_FINAL_REVIEW_KEY_SQL = " || ':' || ".join(
    f"f.{name}" for name in FINAL_PROGRESS_FIELDS
)
# 大字段只读存储长度，短值继续区分空数组和已有报告。
_HAS_REPORT_SQL = (
    """CASE WHEN octet_length(t.result_json)>2 THEN 1
            ELSE t.result_json IS NOT NULL AND t.result_json NOT IN ('','[]') END"""
    if sqlite3.sqlite_version_info >= (3, 43, 0)
    else "t.result_json IS NOT NULL AND t.result_json NOT IN ('','[]')"
)


def _task_filter_values():
    status = str(request.args.get("status") or "").strip()
    if status not in STATUS_LABELS:
        status = ""
    review_status = str(request.args.get("review_status") or "").strip()
    if review_status not in REPORT_REVIEW_FILTERS:
        review_status = ""
    keyword = request.args.get("keyword")
    if keyword is None:
        keyword = request.args.get("owner", request.args.get("ip", ""))
    keyword = keyword.strip()
    return {"status": status, "review_status": review_status, "keyword": keyword}


def _task_filter_sql(filters, *, search_owner, join_ip_usernames):
    status, review_status, keyword = (
        filters[key] for key in ("status", "review_status", "keyword")
    )
    clauses, params = [], []
    if status:
        clauses.append("t.status = ?")
        params.append(status)
    report_total_expr = "(COALESCE(trs.issue_count, 0) + COALESCE(trs.suggestion_count, 0) + COALESCE(trs.non_issue_count, 0))"
    if review_status:
        clauses.append("t.status NOT IN ('queued', 'running', 'canceling')")
    if review_status == "pending":
        clauses.append(
            f"{report_total_expr} > 0 AND COALESCE(trs.reviewed_item_count, 0) = 0"
        )
    elif review_status == "in_progress":
        clauses.append(
            f"{report_total_expr} > 0 AND COALESCE(trs.reviewed_item_count, 0) > 0 "
            "AND COALESCE(trs.pending_review_item_count, 0) > 0"
        )
    elif review_status == "completed":
        clauses.append(
            f"{report_total_expr} > 0 AND COALESCE(trs.pending_review_item_count, 0) = 0"
        )
    elif review_status == "empty":
        clauses.append(f"{report_total_expr} = 0")
    if keyword:
        keyword_clauses = ["COALESCE(t.original_filename, '') LIKE ? ESCAPE '\\'"]
        if search_owner:
            keyword_clauses.extend(
                [
                    "COALESCE(t.owner_subject, 'ip:' || t.ip) LIKE ? ESCAPE '\\'",
                    "t.ip LIKE ? ESCAPE '\\'",
                    "COALESCE(NULLIF(json_extract(profile.value, '$.label'), ''), NULLIF(t.owner_name_snapshot, ''), t.username_snapshot, '') LIKE ? ESCAPE '\\'",
                ]
            )
            if join_ip_usernames:
                keyword_clauses.append("COALESCE(iu.username, '') LIKE ? ESCAPE '\\'")
        keyword_clauses.append(
            """
            CASE WHEN t.task_type IN ('consistency_check', 'language_consistency_check')
                THEN EXISTS (
                    SELECT 1
                    FROM json_each(
                        CASE WHEN json_valid(t.document_meta_json)
                             THEN t.document_meta_json ELSE '{}' END, '$.groups'
                    ) AS doc_group
                    JOIN json_each(
                        CASE WHEN doc_group.type = 'object'
                             THEN doc_group.value ELSE '{}' END, '$.files'
                    ) AS doc_file
                    WHERE CASE WHEN doc_file.type = 'object'
                               THEN json_extract(doc_file.value, '$.original_filename')
                          END LIKE ? ESCAPE '\\'
                ) ELSE 0 END
            """
        )
        clauses.append(f"({' OR '.join(keyword_clauses)})")
        keyword = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        keyword_like = f"%{keyword}%"
        params.extend([keyword_like] * len(keyword_clauses))
    return clauses, params


def _task_form_context(identity, task_type):
    name, _ = TASK_PAGES[task_type]
    context = {
        "form_template": f"components/tasks/{name}_form.html",
        "models": get_enabled_models(identity.subject),
    }
    if task_type == DOCUMENT_TASK_TYPE:
        profiles = available_check_profiles(task_type)
        requested = request.args.get("profile_id", "default")
        selected = next(
            (p for p in profiles if p["id"] == requested),
            profiles[0] if profiles else None,
        )
        context.update(
            task_check_profiles=profiles,
            selected_check_profile_id=selected["id"] if selected else "",
            check_items=selected["checks"] if selected else [],
        )
    else:
        context["check_items"] = get_enabled_check_items(task_type)
    if task_type == LANGUAGE_CONSISTENCY_TASK_TYPE:
        context["submission_token"] = uuid.uuid4().hex
    return context


def render_task_list(identity: UserIdentity, task_type: str):
    management = has_permission("tasks.view_all")
    partial = request.args.get("_partial") == "1"
    filters = _task_filter_values()
    if management:
        page, per_page, total, rows, summary = _admin_task_list_data(task_type, filters)
    else:
        page, per_page, total, rows, summary = _user_task_list_data(
            identity, task_type, filters
        )
    list_url = url_for(request.endpoint, **filters, page=page, per_page=per_page)
    context = (
        _task_form_context(identity, task_type)
        if not partial
        else {"current_relative_url": lambda: list_url}
    )
    return render_template(
        "task_list.html",
        management=management,
        list_partial=partial,
        list_url=list_url,
        tasks=rows,
        stats=summary,
        pagination=_pagination(page, total, per_page),
        **filters,
        review_status_filters=REPORT_REVIEW_FILTERS,
        refresh_url=url_for(_task_endpoint("task_statuses"), task_type=task_type),
        active_nav=task_type,
        guide_topic=task_type,
        keyword_placeholder=_admin_keyword_placeholder(_auth_mode())
        if management
        else "按文档名称搜索",
        **context,
    )


def _user_task_list_data(identity: UserIdentity, task_type: str, filters=None):
    page = _page_arg()
    per_page = _per_page_arg()
    params = (identity.subject, task_type)
    stats = _task_stats_for_where("owner_subject = ? AND task_type = ?", params)
    filters = filters or _task_filter_values()
    joins = ""
    if filters["review_status"]:
        # 请求线程只准备本用户最近的一批统计，历史记录由后台持续维护。
        _task_report_stat_rows_for_where(
            "t.id IN (SELECT id FROM tasks WHERE owner_subject = ? AND task_type = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?)",
            (*params, REPORT_STATS_INLINE_REBUILD_LIMIT),
        )
        joins += " LEFT JOIN task_report_stats trs ON trs.task_id = t.id"
    clauses, filter_params = _task_filter_sql(
        filters, search_owner=False, join_ip_usernames=False
    )
    where = "t.owner_subject = ? AND t.task_type = ?"
    if clauses:
        where += " AND " + " AND ".join(clauses)
    params = (*params, *filter_params)
    total = stats["total"]
    if clauses:
        total = (
            get_db()
            .execute(
                f"SELECT COUNT(*) AS total FROM tasks t {joins} WHERE {where}", params
            )
            .fetchone()["total"]
        )
    page = _bounded_page(page, total, per_page)
    rows = (
        get_db()
        .execute(
            f"""
        SELECT t.id, t.task_type, t.check_profile_id, t.check_profile_snapshot_json, t.ip,
               t.original_filename, t.stored_filename, t.file_type, t.file_size,
               t.provider_name, t.model_name, t.status, t.progress,
               ({_HAS_REPORT_SQL}) AS has_report,
               t.created_at,
               CASE WHEN t.task_type IN ('consistency_check', 'language_consistency_check')
                    THEN t.document_meta_json END AS document_meta_json,
               t.source_files_cleaned_at
        FROM tasks t
        {joins}
        WHERE {where}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
            (*params, per_page, (page - 1) * per_page),
        )
        .fetchall()
    )
    rows = _task_rows_with_review_progress(rows)
    return page, per_page, total, rows, stats


def _validated_task_status_type() -> str | None:
    task_type = str(request.args.get("task_type") or DOCUMENT_TASK_TYPE)
    return task_type if task_type in TASK_TYPE_LABELS else None


def _task_status_payload(
    task_type: str, *, owner_clause: str, owner_params: tuple, include_counts=True
):
    task_ids = {}
    for value in request.args.get("ids", "").split(","):
        identifier = record_id(value.strip())
        if identifier is not None:
            task_ids[identifier] = None
        if len(task_ids) == 100:
            break
    rows = []
    if task_ids:
        placeholders = ",".join("?" for _ in task_ids)
        rows = (
            get_db()
            .execute(
                f"""
            SELECT
                t.id, t.status, t.progress, t.updated_at,
                COALESCE(json_extract(profile.value, '$.label'), '') AS owner_profile_label,
                s.source_updated_at, s.suppression_version,
                s.issue_count AS issue,
                s.suggestion_count AS suggestion,
                s.non_issue_count AS non_issue,
                s.reviewed_item_count AS reviewed,
                s.pending_review_item_count AS pending_review,
                COALESCE({_FINAL_REVIEW_KEY_SQL},'stale') AS final_review_key
            FROM tasks t
            LEFT JOIN task_report_stats s ON s.task_id = t.id
            LEFT JOIN task_final_review_stats f ON f.task_id=t.id AND f.preparation_version=?
              AND t.status NOT IN ('queued','running','canceling')
            LEFT JOIN settings profile ON profile.key = 'identity_profile:' || t.owner_subject
            WHERE t.task_type = ? AND {owner_clause} AND t.id IN ({placeholders})
            """,
                (REPORT_STATS_PREPARATION_VERSION, task_type, *owner_params, *task_ids),
            )
            .fetchall()
        )
    suppression_version = (
        _report_suppression_versions({task_type})[task_type]
        if any(row["status"] not in ACTIVE_STATUSES for row in rows)
        else _empty_report_suppression_version()
    )
    # 有效统计直接用于轮询，仅为过期且已结束的任务检查原始报告是否存在。
    rows = [dict(row) for row in rows]
    stale_ids = [
        row["id"]
        for row in rows
        if row["status"] not in ACTIVE_STATUSES
        and (
            row["source_updated_at"] != row["updated_at"]
            or row["suppression_version"] != suppression_version
        )
    ]
    has_results = {}
    if stale_ids:
        placeholders = ",".join("?" for _ in stale_ids)
        has_results = {
            row["id"]: bool(row["has_result"])
            for row in get_db().execute(
                f"SELECT id, (result_json IS NOT NULL AND result_json != '') AS has_result "
                f"FROM tasks WHERE id IN ({placeholders})",
                tuple(stale_ids),
            )
        }
    activities = task_activities(
        row["id"] for row in rows if row["status"] == "running"
    )
    for row in rows:
        row["status_label"] = (
            activity_label(activities.get(row["id"]))
            if row["status"] == "running"
            else STATUS_LABELS.get(row["status"], row["status"])
        )
        row["has_result"] = has_results.get(row["id"], True)
    if include_counts:
        counts = (
            get_db()
            .execute(
                f"""
            SELECT
                COUNT(*) AS tasks,
                COALESCE(SUM(CASE WHEN t.status = 'queued' THEN 1 ELSE 0 END), 0) AS queued,
                COALESCE(SUM(CASE WHEN t.status IN ('running', 'canceling') THEN 1 ELSE 0 END), 0) AS running,
                COALESCE(SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END), 0) AS completed,
                COALESCE(SUM(CASE WHEN t.status = 'partial' THEN 1 ELSE 0 END), 0) AS partial
            FROM tasks t
            WHERE t.task_type = ? AND {owner_clause}
            """,
                (task_type, *owner_params),
            )
            .fetchone()
        )
        active = bool(counts["queued"] or counts["running"])
    else:
        counts = {}
        active = _has_active_tasks(task_type)
    payload_rows = [_task_status_payload_row(row, suppression_version) for row in rows]
    return {
        "active": active,
        "counts": {key: int(counts[key] or 0) for key in counts.keys()},
        "tasks": payload_rows,
    }


def _task_status_payload_row(row, suppression_version: str) -> dict:
    status = str(row["status"] or "")
    payload = {
        "id": row["id"],
        "status": status,
        "status_label": row_value(
            row, "status_label", STATUS_LABELS.get(status, status)
        ),
        "progress": int(row["progress"] or 0),
        "owner_profile_label": row_value(row, "owner_profile_label", ""),
        "final_review_key": row["final_review_key"],
    }
    if status in ACTIVE_STATUSES or not row["has_result"]:
        review = _task_review_progress(status, 0, 0, 0)
    elif (
        row["source_updated_at"] != row["updated_at"]
        or row["suppression_version"] != suppression_version
    ):
        review = {"review_key": "stale"}
    else:
        review = _task_review_progress(
            status,
            sum(int(row_value(row, key, 0) or 0) for key in REPORT_ITEM_TYPE_ORDER),
            int(row_value(row, "reviewed", 0) or 0),
            int(row_value(row, "pending_review", 0) or 0),
        )
    payload.update(review)
    return payload


def _task_rows_with_review_progress(rows: list) -> list[dict]:
    if not rows:
        return []
    task_ids = [int(row["id"]) for row in rows if row["status"] not in ACTIVE_STATUSES]
    stat_rows = []
    if task_ids:
        placeholders = ",".join("?" for _ in task_ids)
        stat_rows = _task_report_stat_rows_for_where(
            f"t.id IN ({placeholders})", tuple(task_ids)
        )
    stats_by_task = {int(row["id"]): row for row in stat_rows}
    final_progress = final_review_progress(task_ids)
    activities = task_activities(
        row["id"] for row in rows if row["status"] == "running"
    )
    prepared_rows = []
    for row in rows:
        task = dict(row)
        task["status_label"] = (
            activity_label(activities.get(task["id"]))
            if task["status"] == "running"
            else STATUS_LABELS.get(task["status"], task["status"])
        )
        stats = stats_by_task.get(int(row["id"]))
        total = sum(
            int(row_value(stats, key, 0) or 0) for key in REPORT_ITEM_TYPE_ORDER
        )
        reviewed = int(row_value(stats, "reviewed", 0) or 0)
        pending_review = int(row_value(stats, "pending_review", 0) or 0)
        task.update(
            _task_review_progress(
                str(task.get("status") or ""), total, reviewed, pending_review
            )
        )
        task["final_review"] = final_progress.get(task["id"])
        prepared_rows.append(task)
    return prepared_rows


def _task_review_progress(
    task_status: str, total: int, reviewed: int, pending_review: int
) -> dict:
    total = max(0, int(total or 0))
    reviewed = min(total, max(0, int(reviewed or 0)))
    pending_review = min(total, max(0, int(pending_review or 0)))
    if task_status in ACTIVE_STATUSES:
        review_status = "unavailable"
    elif total <= 0:
        review_status = "empty"
    elif pending_review <= 0 or reviewed >= total:
        review_status = "completed"
    elif reviewed <= 0:
        review_status = "pending"
    else:
        review_status = "in_progress"
    return {
        "report_item_count": total,
        "reviewed_item_count": reviewed,
        "pending_review_item_count": pending_review,
        "review_status": review_status,
        "review_status_label": REPORT_REVIEW_STATUSES[review_status],
        "review_key": f"{review_status}:{reviewed}:{total}",
    }


def _has_active_tasks(task_type):
    return (
        get_db()
        .execute(
            "SELECT 1 FROM tasks WHERE task_type = ? AND status IN ('queued','running','canceling') LIMIT 1",
            (task_type,),
        )
        .fetchone()
        is not None
    )


def _admin_task_list_data(task_type, filters):
    review_status, keyword = filters["review_status"], filters["keyword"]
    page, per_page = _page_arg(), _per_page_arg()
    include_stats = has_permission("stats.view_all")
    totals = _admin_totals(task_type, include_stats=include_stats)
    if not include_stats:
        totals["running"] = _has_active_tasks(task_type)
        if review_status:
            _task_report_stat_rows_for_where(
                "t.id IN (SELECT id FROM tasks WHERE task_type = ? ORDER BY created_at DESC, id DESC LIMIT ?)",
                (task_type, REPORT_STATS_INLINE_REBUILD_LIMIT),
            )
    auth_mode = _auth_mode()
    join_ip_usernames = auth_mode == "ip"
    ip_username_join = (
        "LEFT JOIN ip_usernames iu ON iu.ip = t.ip" if join_ip_usernames else ""
    )
    report_stats_join = (
        "LEFT JOIN task_report_stats trs ON trs.task_id = t.id" if review_status else ""
    )
    owner_name_expr = (
        "COALESCE(NULLIF(iu.username, ''), NULLIF(t.owner_name_snapshot, ''), NULLIF(t.username_snapshot, ''), '')"
        if join_ip_usernames
        else "COALESCE(NULLIF(t.owner_name_snapshot, ''), NULLIF(t.username_snapshot, ''), '')"
    )
    owner_name_expr = f"COALESCE(NULLIF(json_extract(profile.value, '$.label'), ''), {owner_name_expr})"
    current_ip_username_expr = (
        "COALESCE(iu.username, '')" if join_ip_usernames else "''"
    )
    clauses, params = _task_filter_sql(
        filters, search_owner=True, join_ip_usernames=join_ip_usernames
    )
    filtered = bool(clauses)
    clauses.append("t.task_type = ?")
    params.append(task_type)
    where = f"WHERE {' AND '.join(clauses)}"
    total = totals["tasks"]
    if filtered:
        total = (
            get_db()
            .execute(
                f"""
            SELECT COUNT(*) AS total
            FROM tasks t
            {ip_username_join if keyword else ""}
            {"LEFT JOIN settings profile ON profile.key = 'identity_profile:' || t.owner_subject" if keyword else ""}
            {report_stats_join}
            {where}
            """,
                tuple(params),
            )
            .fetchone()["total"]
        )
    page = _bounded_page(page, total, per_page)
    rows = (
        get_db()
        .execute(
            f"""
        SELECT
               t.id, t.task_type, t.check_profile_id, t.check_profile_snapshot_json, t.ip, t.username_snapshot,
               t.owner_subject, t.owner_name_snapshot, t.owner_source,
               t.original_filename, t.stored_filename, t.file_type, t.file_size,
               t.provider_name, t.model_name, t.status, t.progress,
               ({_HAS_REPORT_SQL}) AS has_report,
               t.created_at,
               CASE WHEN t.task_type IN ('consistency_check', 'language_consistency_check')
                    THEN t.document_meta_json END AS document_meta_json,
               t.source_files_cleaned_at,
               {current_ip_username_expr} AS current_ip_username,
               {1 if join_ip_usernames else 0} AS ip_username_lookup_complete,
               {owner_name_expr} AS current_owner_name,
               {owner_name_expr} AS current_username,
               COALESCE(json_extract(profile.value, '$.label'), '') AS owner_profile_label,
               COALESCE(t.owner_subject, 'ip:' || t.ip) AS effective_owner_subject
        FROM tasks t
        {ip_username_join}
        LEFT JOIN settings profile ON profile.key = 'identity_profile:' || t.owner_subject
        {report_stats_join}
        {where}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
            tuple(params + [per_page, (page - 1) * per_page]),
        )
        .fetchall()
    )
    rows = _task_rows_with_review_progress(rows)
    return page, per_page, total, rows, totals


def _admin_keyword_placeholder(auth_mode: str) -> str:
    if auth_mode == "ip":
        return "按文档名称、IP 或用户搜索"
    return "按文档名称、用户名称或 IP 搜索"


def _page_arg() -> int:
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        return 1
    return max(1, page)


def _per_page_arg() -> int:
    try:
        per_page = int(request.args.get("per_page", str(DEFAULT_TASKS_PER_PAGE)))
    except ValueError:
        return DEFAULT_TASKS_PER_PAGE
    return per_page if per_page in TASKS_PER_PAGE_OPTIONS else DEFAULT_TASKS_PER_PAGE


def _bounded_page(page: int, total: int, per_page: int) -> int:
    pages = max(1, (total + per_page - 1) // per_page)
    return min(max(1, page), pages)


def _pagination(page: int, total: int, per_page: int) -> dict:
    pages = max(1, (total + per_page - 1) // per_page)
    return {
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "per_page_options": TASKS_PER_PAGE_OPTIONS,
        "total": total,
        "has_prev": page > 1,
        "has_next": page < pages,
        "prev_page": max(1, page - 1),
        "next_page": min(pages, page + 1),
        "start": 0 if total == 0 else (page - 1) * per_page + 1,
        "end": min(total, page * per_page),
    }


def _task_stats_for_where(where: str, params: tuple) -> dict:
    stats = {
        "total": 0,
        "queued": 0,
        "running": 0,
        "completed": 0,
        "partial": 0,
        "failed": 0,
        "canceled": 0,
    }
    rows = (
        get_db()
        .execute(
            f"SELECT status, COUNT(*) AS total FROM tasks WHERE {where} GROUP BY status",
            params,
        )
        .fetchall()
    )
    for row in rows:
        count = row["total"]
        stats["total"] += count
        if row["status"] == "canceling":
            stats["running"] += count
        elif row["status"] in stats:
            stats[row["status"]] += count
    return stats
