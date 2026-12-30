"""面向管理页面组合误报规则的范围、筛选、分析与审核依据。"""

import unicodedata

from flask import (
    abort,
    flash,
    redirect,
    request,
    url_for,
)

from app.contracts.records import json_object, record_id
from app.contracts.task_types import (
    DOCUMENT_TASK_TYPE,
    TASK_TYPE_LABELS,
    task_type_label,
)
from app.persistence.connection import get_db, now_text
from app.reporting.suppression import (
    VERIFIED_RULE_SQL,
    enable_suppression_rule,
    refresh_suppression_reviews,
    suppression_evidence,
)
from app.web.auth import (
    _current_user_identity,
    has_permission,
    is_superadmin,
)
from app.web.task_lists import _bounded_page, _page_arg, _pagination, _per_page_arg


def suppression_context(profile_id):
    allowed = _report_suppression_task_types()
    keyword, status, task_type = _report_suppression_filter_values(request.args)
    rows, pagination = _report_suppression_rule_rows(
        keyword, status, task_type, profile_id=profile_id, allowed_task_types=allowed
    )
    return {
        "can_analyze_rules": is_superadmin(),
        "report_suppression_rules": rows,
        "report_suppression_pagination": pagination,
        "report_suppression_keyword": keyword,
        "report_suppression_status": status,
        "report_suppression_task_type": task_type,
        "report_suppression_task_types": allowed,
    }


def change_suppression_rule(profile_id):
    rule_id = record_id(request.form.get("rule_id"))
    if rule_id is None:
        flash("误报忽略规则不存在。", "error")
        return _report_suppression_rules_redirect()
    db = get_db()
    rule = db.execute(
        "SELECT task_type,profile_id FROM report_suppression_rules WHERE id=?",
        (rule_id,),
    ).fetchone()
    if (
        rule is None
        or rule["task_type"] not in _report_suppression_task_types()
        or rule["profile_id"]
        != (profile_id if rule["task_type"] == DOCUMENT_TASK_TYPE else "default")
    ):
        abort(400, description="误报规则不属于当前页面或方案。")
    operation = request.form.get("operation")
    if operation == "enable":
        if enable_suppression_rule(rule_id):
            flash("误报忽略规则已启用。", "success")
        else:
            flash("仅有有效终审确认的误报条目可启用。", "error")
    elif operation in {"disable", "delete"}:
        with db:
            if operation == "disable":
                changed = db.execute(
                    "UPDATE report_suppression_rules SET enabled=0,updated_at=? WHERE id=?",
                    (now_text(), rule_id),
                )
            else:
                changed = db.execute(
                    "DELETE FROM report_suppression_rules WHERE id=?", (rule_id,)
                )
        if changed.rowcount:
            flash(
                "误报忽略规则已停用。"
                if operation == "disable"
                else "误报忽略规则已删除。",
                "success",
            )
        else:
            flash("误报忽略规则已变化，请刷新后确认。", "error")
    else:
        flash("未知误报忽略规则操作。", "error")
    return _report_suppression_rules_redirect()


def _report_suppression_task_types() -> dict[str, str]:
    if not is_superadmin():
        return {DOCUMENT_TASK_TYPE: TASK_TYPE_LABELS[DOCUMENT_TASK_TYPE]}
    if request.endpoint == "admin_settings":
        return {
            task_type: label
            for task_type, label in TASK_TYPE_LABELS.items()
            if task_type != DOCUMENT_TASK_TYPE
        }
    return TASK_TYPE_LABELS


def _report_suppression_filter_values(values) -> tuple[str, str, str]:
    keyword = str(values.get("rule_keyword") or "").strip()[:200]
    status = str(values.get("rule_status") or "").strip()
    if status not in {"candidate", "enabled", "awaiting_final"}:
        status = ""
    task_type = str(values.get("rule_task_type") or "").strip()
    if task_type not in _report_suppression_task_types():
        task_type = ""
    return keyword, status, task_type


def _report_suppression_rules_redirect():
    keyword, status, task_type = _report_suppression_filter_values(request.form)
    url_values = {
        "_anchor": "report-suppression-rules",
    }
    if request.endpoint in {"admin_rules", "user_rules"}:
        url_values["profile_id"] = request.form.get("profile_id", "default")
    if keyword:
        url_values["rule_keyword"] = keyword
    if status:
        url_values["rule_status"] = status
    if task_type:
        url_values["rule_task_type"] = task_type
    for field in ("page", "per_page"):
        value = request.form.get(field, type=int)
        if value and value > 0:
            url_values[field] = value
    return redirect(url_for(request.endpoint, **url_values))


def _suppression_query(
    keyword: str,
    status: str,
    task_type: str,
    *,
    profile_id: str,
    allowed_task_types: dict[str, str],
) -> tuple[str, str, list]:
    refresh_suppression_reviews()
    db = get_db()
    task_types = [task_type] if task_type else list(allowed_task_types)
    clauses = [
        f"r.task_type IN ({','.join('?' for _ in task_types)})",
        "r.profile_id = CASE WHEN r.task_type = ? THEN ? ELSE 'default' END",
    ]
    params = [*task_types, DOCUMENT_TASK_TYPE, profile_id]
    if status == "awaiting_final":
        clauses.append(f"NOT {VERIFIED_RULE_SQL}")
    elif status:
        clauses.append(f"r.enabled = ? AND {VERIFIED_RULE_SQL}")
        params.append(int(status == "enabled"))
    if keyword:
        terms = unicodedata.normalize("NFKC", keyword).lower().split()

        def matches(check_name, task_type, item_json, reason):
            item = json_object(item_json)
            text = " ".join(
                str(value or "-")
                for value in (
                    check_name,
                    task_type_label(task_type),
                    item.get("category"),
                    item.get("location"),
                    item.get("description") or item.get("text"),
                    reason,
                )
            )
            text = " ".join(unicodedata.normalize("NFKC", text).lower().split())
            return all(term in text for term in terms)

        db.create_function("report_rule_matches", 4, matches, deterministic=True)
        clauses.append(
            "report_rule_matches(COALESCE(NULLIF(c.name, ''), r.check_code), "
            "r.task_type, r.item_json, r.reason)"
        )
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    source = """FROM report_suppression_rules r LEFT JOIN check_items c ON c.code = r.check_code
        AND c.task_type = r.task_type AND ((r.task_type = 'document_check' AND c.pool_item_id = c.id)
        OR (r.task_type != 'document_check' AND c.profile_id = r.profile_id))"""
    return source, where, params


def _analysis_scope(data):
    allowed = dict(TASK_TYPE_LABELS)
    if data.get("settings"):
        allowed.pop(DOCUMENT_TASK_TYPE)
    filters = _report_suppression_filter_values(data)
    if filters[2] and filters[2] not in allowed:
        raise ValueError("检查功能不属于当前页面。")
    source, where, params = _suppression_query(
        *filters,
        profile_id=str(data.get("profile_id") or "default"),
        allowed_task_types=allowed,
    )
    ids = data.get("ids")
    if ids is not None:
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 200
            or not all(type(i) is int and 0 < i < 2**63 for i in ids)
        ):
            raise ValueError("请选择有效的误报条目。")
        where += f" AND r.id IN ({','.join('?' for _ in ids)})"
        params.extend(ids)
    return (
        get_db()
        .execute(
            f"""SELECT r.id, r.task_type, r.profile_id, r.check_code, c.id AS check_id,
                   {VERIFIED_RULE_SQL} AS verified
            {source} {where} ORDER BY r.id DESC""",
            params,
        )
        .fetchall()
    )


def _report_suppression_rule_rows(
    keyword, status, task_type, *, profile_id, allowed_task_types
):
    source, where, params = _suppression_query(
        keyword,
        status,
        task_type,
        profile_id=profile_id,
        allowed_task_types=allowed_task_types,
    )
    db = get_db()
    total = db.execute(f"SELECT COUNT(*) {source} {where}", params).fetchone()[0]
    per_page = _per_page_arg()
    page = _bounded_page(_page_arg(), total, per_page)
    rows = db.execute(
        f"""
        SELECT r.*, c.name AS check_name, {VERIFIED_RULE_SQL} AS review_confirmed
        {source} {where}
        ORDER BY r.enabled ASC, r.updated_at DESC, r.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, per_page, (page - 1) * per_page],
    ).fetchall()
    evidence = suppression_evidence([row["id"] for row in rows])
    sources = _report_suppression_sources(rows, evidence)
    result = []
    for row in rows:
        snapshot = json_object(row["item_json"])
        rule_sources = sources.get(row["id"], [])
        viewable_task_ids = {
            source["task_id"] for source in rule_sources if source["can_view"]
        }
        result.append(
            {
                "id": row["id"],
                "enabled": bool(row["enabled"] and row["review_confirmed"]),
                "review_confirmed": bool(row["review_confirmed"]),
                "evidence": [
                    {**item, "can_view": item["task_id"] in viewable_task_ids}
                    for item in evidence.get(row["id"], [])
                ],
                "sources": rule_sources,
                "task_type": row["task_type"],
                "task_type_label": task_type_label(row["task_type"]),
                "check_code": row["check_code"],
                "check_name": row["check_name"] or row["check_code"],
                "reason": row["reason"] or "",
                "hit_count": row["hit_count"],
                "last_hit_at": row["last_hit_at"] or "",
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "item": snapshot,
            }
        )
    return result, _pagination(page, total, per_page)


def _report_suppression_sources(rows, evidence) -> dict[int, list[dict]]:
    """批量解析规则来源，优先展示有权限查看的报告并保留来源快照。"""
    snapshots = {}
    for row in rows:
        filenames = {}
        for item in evidence.get(row["id"], []):
            if item["source_task_id"] is not None:
                filenames.setdefault(item["source_task_id"], item.get("filename") or "")
        if row["source_task_id"] is not None:
            filenames.setdefault(row["source_task_id"], "")
        snapshots[row["id"]] = filenames
    task_ids = {task_id for filenames in snapshots.values() for task_id in filenames}
    if not task_ids:
        return {}
    tasks = {
        task["id"]: task
        for task in get_db().execute(
            "SELECT id, original_filename, owner_subject FROM tasks "
            f"WHERE id IN ({','.join('?' for _ in task_ids)})",
            tuple(task_ids),
        )
    }
    view_all = has_permission("tasks.view_all")
    subject = None if view_all else _current_user_identity().subject
    result = {}
    for rule_id, filenames in snapshots.items():
        sources = []
        for task_id, filename in filenames.items():
            task = tasks.get(task_id)
            can_view = task is not None and (
                view_all or task["owner_subject"] == subject
            )
            sources.append(
                {
                    "task_id": task_id,
                    "filename": (task["original_filename"] if can_view else filename)
                    or filename,
                    "exists": task is not None,
                    "can_view": can_view,
                }
            )
        result[rule_id] = sorted(
            sources, key=lambda source: (not source["can_view"], not source["exists"])
        )
    return result
