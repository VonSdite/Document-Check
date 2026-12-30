"""提交初审与终审，管理审核事务、进度缓存和审核页面数据。"""

import json
from contextlib import contextmanager
from itertools import batched

from app.contracts.task_types import DOCUMENT_TASK_TYPE
from app.persistence.check_item_pool import task_check_code_aliases
from app.persistence.connection import get_db, now_text, savepoint
from app.reporting.constants import (
    REPORT_ITEM_FIELDS,
    REPORT_ITEM_TYPES,
    REPORT_STATS_PREPARATION_VERSION,
)
from app.reporting.items import (
    _count_report_items,
    _media_report_item_text,
    _normalize_report_acceptance,
    _normalize_report_acceptance_status,
    _normalize_report_rejection_reason,
    _raw_task_results,
    _report_item_totals,
    _result_report_items,
)
from app.reporting.review_state import (
    ACTIVE_STATUSES,
    FINAL_DECISIONS,
    REVIEW_TASK_COLUMNS,
    _json,
    _review_histories,
    item_fingerprint,
    present_progress,
    review_context,
    review_events,
    saved_review_state,
)
from app.reporting.service import (
    _cache_prepared_task_report_stats,
    _prepare_task_results,
)
from app.reporting.suppression import (
    record_confirmed_suppression,
    refresh_suppression_reviews,
)


class ReviewConflict(ValueError):
    """审核请求所依据的状态需要更新。"""


def update_report_item_review(task, data, *, actor=None):
    try:
        with review_transaction(task["id"]) as current:
            token = data.get("review_token")
            if token:
                _, _, state = find_review_item(
                    current,
                    str(data.get("result_code") or ""),
                    str(data.get("item_id") or ""),
                )
                if token != state["token"]:
                    raise ReviewConflict("报告或审核记录已更新，请刷新后重新确认。")
            response = _save_report_item_review(current, data, actor=actor)
    except ReviewConflict as exc:
        return {"ok": False, "error": str(exc)}, 409
    return response


def _save_report_item_review(task, data, *, actor=None):
    if task["status"] in {"queued", "running", "canceling"}:
        return {"ok": False, "error": "任务尚未完成，暂不能复核报告条目。"}, 409
    result_code = str(data.get("result_code") or "").strip()
    item_id = str(data.get("item_id") or "").strip()
    if not result_code or not item_id:
        return {"ok": False, "error": "报告条目复核数据无效。"}, 400
    acceptance_status = _normalize_report_acceptance_status(
        data.get("acceptance_status")
    )
    rejection_reason = _normalize_report_rejection_reason(data.get("rejection_reason"))
    rejection_note = str(data.get("rejection_note") or "").strip()
    if acceptance_status is None:
        return {"ok": False, "error": "认可状态数据无效。"}, 400
    if acceptance_status == "rejected":
        if not rejection_reason:
            return {"ok": False, "error": "选择不认可时必须选择原因。"}, 400
        if rejection_reason == "other" and not rejection_note:
            return {"ok": False, "error": "选择其他原因时必须填写具体原因。"}, 400

    results = _raw_task_results(task)
    target = None
    report_item = None
    for result in results:
        if str(result.get("code") or "") != result_code:
            continue
        target = result
        report_item = next(
            (item for item in _result_report_items(result) if item["id"] == item_id),
            None,
        )
        break
    if target is None or report_item is None:
        return {"ok": False, "error": "报告条目不存在。"}, 404

    _apply_report_item_review(
        task=task,
        result=target,
        item=report_item,
        acceptance_status=acceptance_status,
        rejection_reason=rejection_reason,
        rejection_note=rejection_note,
        actor=actor,
    )
    prepared = _save_reviewed_results(task, results)
    updated_result = next(
        (item for item in prepared if str(item.get("code") or "") == result_code), None
    )
    saved_acceptances = target.get("item_acceptances")
    if not isinstance(saved_acceptances, dict):
        saved_acceptances = {}
    updated_acceptance = _normalize_report_acceptance(saved_acceptances.get(item_id))

    history = review_events(task["id"]).get((result_code, item_id), [])
    review_state = saved_review_state(target, report_item, history)
    return {
        "ok": True,
        "item_id": item_id,
        "item_type": report_item["type"],
        "item_type_label": REPORT_ITEM_TYPES[report_item["type"]],
        **updated_acceptance,
        "result_counts": (updated_result or {}).get("report_counts", {}),
        "totals": _report_item_totals(prepared),
        "suppression_candidate_created": False,
        "review_version": str(history[-1]["id"] if history else 0),
        "review_token": review_state["token"],
        "review_initial_label": (
            f"{review_state['initial']['actor_name']} · {review_state['initial']['created_at']}"
            if review_state["initial"]
            else "待记录初审"
        ),
        "final_review_label": review_state["status_label"],
    }


def _save_reviewed_results(task, results):
    updated = now_text()
    get_db().execute(
        "UPDATE tasks SET result_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(results, ensure_ascii=False), updated, task["id"]),
    )
    prepared = _prepare_task_results(
        results,
        task_type=task["task_type"] or DOCUMENT_TASK_TYPE,
        task_id=task["id"],
        profile_id=task["check_profile_id"],
        check_code_aliases=task_check_code_aliases(task),
    )
    _cache_prepared_task_report_stats(task, prepared, updated)
    return prepared


def _apply_report_item_review(
    *,
    task,
    result: dict,
    item: dict,
    acceptance_status: str,
    rejection_reason: str,
    rejection_note: str,
    actor=None,
    channel="web",
) -> None:
    item_id = item["id"]
    acceptances = result.get("item_acceptances")
    if not isinstance(acceptances, dict):
        acceptances = {}
    if acceptance_status == "pending":
        acceptances.pop(item_id, None)
    else:
        record = {"status": acceptance_status}
        if acceptance_status == "rejected":
            record["rejection_reason"] = rejection_reason
            record["rejection_note"] = rejection_note
        acceptances[item_id] = record
    result["item_acceptances"] = acceptances

    if actor is not None:
        record_initial_review(task, result, item_id, actor, channel=channel, item=item)


def review_report(task):
    """将完整审核条目合入报告，保留展示标记和历史。"""
    context = review_context(task)
    prepared = _prepare_task_results(
        _raw_task_results(task),
        task_type=task["task_type"] or DOCUMENT_TASK_TYPE,
        task_id=task["id"],
        record_suppression_hits=True,
    )
    originals = {str(result.get("code") or ""): result for result in context["results"]}
    for result in prepared:
        original = originals[str(result.get("code") or "")]
        review_items = {item["id"]: item for item in original["report_items"]}
        visible = result["report_items"]
        suppressed = result["suppressed_report_items"]
        present_ids = {item["id"] for item in visible + suppressed}
        additional = [
            item for item in original["report_items"] if item["id"] not in present_ids
        ]
        for item in suppressed:
            item["review_display_label"] = "已忽略误报"
        for item in additional:
            item["review_display_label"] = "补充审核条目"
            item["media_summary"] = _media_report_item_text(item)
        items = visible + suppressed + additional
        for index, item in enumerate(items, start=1):
            item["index"] = index
            item["review"] = review_items[item["id"]]["review"]
        result["report_items"] = items
        result["suppressed_report_items"] = []
        result["report_counts"] = _count_report_items(
            items, suppressed_count=len(suppressed)
        )
    context["results"] = prepared
    return context


def final_review_progress(task_ids, *, refresh=True):
    """读取当前任务的缓存，仅重建已失效的记录。"""
    if not task_ids:
        return {}
    db = get_db()
    placeholders = ",".join("?" for _ in task_ids)
    cached = {
        row["task_id"]: dict(row)
        for row in db.execute(
            "SELECT task_id, total, initial_count, required_count, confirmed, returned, "
            "deferred, pending, status FROM task_final_review_stats "
            f"WHERE task_id IN ({placeholders}) "
            "AND preparation_version = ?",
            (*task_ids, REPORT_STATS_PREPARATION_VERSION),
        )
    }
    missing = (
        [task_id for task_id in task_ids if task_id not in cached] if refresh else []
    )
    for batch in batched(missing, 16):
        cached.update(_refresh_final_review_batch(batch))
    return {task_id: present_progress(counts) for task_id, counts in cached.items()}


def _refresh_final_review_batch(task_ids):
    """在写锁外批量计算，发布时同时核对任务结果和最近的审核事件。"""
    db = get_db()
    progress = {}
    for _ in range(2):
        placeholders = ",".join("?" for _ in task_ids)
        tasks = db.execute(
            f"SELECT id, task_type, status, result_json FROM tasks WHERE id IN ({placeholders})",
            task_ids,
        ).fetchall()
        histories = _review_histories(task_ids, progress_only=True)
        prepared = []
        for task in tasks:
            task_id = task["id"]
            context = review_context(task, history=histories.get(task_id, {}))
            progress[task_id] = context["progress"]
            prepared.append((task, context["progress"], int(context["review_version"])))
        changed = []
        with savepoint(db):
            for task, counts, version in prepared:
                if not _store_final_progress(task, counts, version):
                    changed.append(task["id"])
        if not changed:
            break
        task_ids = changed
    return progress


def _store_final_progress(task, counts, version=None):
    params = (
        task["id"],
        *(
            counts[k]
            for k in (
                "total",
                "initial_count",
                "required_count",
                "confirmed",
                "returned",
                "deferred",
                "pending",
                "status",
            )
        ),
        REPORT_STATS_PREPARATION_VERSION,
    )
    guard = ""
    if version is not None:
        guard = (
            " FROM tasks t WHERE t.id=? AND t.task_type IS ? AND t.status=? AND t.result_json IS ? "
            "AND (SELECT COALESCE(MAX(id),0) FROM report_review_events WHERE task_id=t.id) = ?"
        )
        params += (
            task["id"],
            task["task_type"],
            task["status"],
            task["result_json"],
            version,
        )
    return (
        get_db()
        .execute(
            "INSERT OR REPLACE INTO task_final_review_stats "
            "(task_id, total, initial_count, required_count, confirmed, returned, deferred, pending, status, preparation_version) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?" + guard,
            params,
        )
        .rowcount
    )


@contextmanager
def review_transaction(task_id):
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute(
            f"SELECT {REVIEW_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if task is None:
            raise ReviewConflict("任务已删除，请返回任务列表。")
        if task["status"] in ACTIVE_STATUSES:
            raise ReviewConflict("任务尚未完成，暂不能审核报告条目。")
        yield task
        updated_task = db.execute(
            "SELECT id, task_type, status, result_json FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        _store_final_progress(updated_task, review_context(updated_task)["progress"])


def find_review_item(task, result_code, item_id):
    for result in _raw_task_results(task):
        if str(result.get("code") or "") == result_code:
            for item in _result_report_items(result):
                if item["id"] == item_id:
                    history = review_events(task["id"]).get((result_code, item_id), [])
                    return result, item, saved_review_state(result, item, history)
    raise ReviewConflict("报告条目已变化，请刷新后审核。")


def _insert_event(
    task_id,
    result_code,
    item,
    acceptance,
    actor,
    *,
    stage,
    decision,
    note="",
    channel="web",
    initial_review_id=None,
):
    get_db().execute(
        "INSERT INTO report_review_events (task_id, result_code, item_id, stage, decision, "
        "note, actor_subject, actor_name, actor_source, channel, item_hash, item_json, "
        "acceptance_json, initial_review_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            task_id,
            result_code,
            item["id"],
            stage,
            decision,
            note,
            actor["subject"],
            actor["name"],
            actor["source"],
            channel,
            item_fingerprint(item),
            _json(item),
            _json(acceptance),
            initial_review_id,
            now_text(),
        ),
    )


def record_initial_review(task, result, item_id, actor, *, channel="web", item=None):
    if item is None:
        item = next(
            item for item in _result_report_items(result) if item["id"] == item_id
        )
    acceptance = _normalize_report_acceptance(result["item_acceptances"].get(item_id))
    _insert_event(
        task["id"],
        str(result.get("code") or ""),
        item,
        acceptance,
        actor,
        stage="initial",
        decision=acceptance["acceptance_status"],
        channel=channel,
    )


def save_final_review(task_id, data, actor):
    decision = str(data.get("decision") or "")
    note = str(data.get("note") or "").strip()
    if decision not in FINAL_DECISIONS:
        raise ReviewConflict("请选择终审意见。")
    if decision in {"returned", "deferred"} and not note:
        raise ReviewConflict("提单修改或暂无法判断时，请填写具体说明。")
    if len(note) > 4000:
        raise ReviewConflict("终审说明最多填写 4000 字。")
    with review_transaction(task_id) as task:
        code, item_id = (
            str(data.get("result_code") or ""),
            str(data.get("item_id") or ""),
        )
        result, item, state = find_review_item(task, code, item_id)
        if item.get("type") not in {"issue", "suggestion"}:
            raise ReviewConflict("该条目无需终审。")
        if data.get("review_token") != state["token"]:
            raise ReviewConflict("报告或审核记录已更新，请刷新后重新确认。")
        if not state["requires_final"]:
            raise ReviewConflict("仅初审结果为“不认可”的条目需要终审。")
        initial = state["initial"]
        if initial is None:
            raise ReviewConflict("请先完成初审并记录审核人，再进行终审。")
        acceptance = _normalize_report_acceptance(
            (result.get("item_acceptances") or {}).get(item_id)
        )
        _insert_event(
            task_id,
            code,
            item,
            acceptance,
            actor,
            stage="final",
            decision=decision,
            note=note,
            initial_review_id=initial["id"],
        )
        _, _, saved_state = find_review_item(task, code, item_id)
        record_confirmed_suppression(task, result, item, saved_state)
        refresh_suppression_reviews()


def audit_export_rows(events):
    for history in events.values():
        for event in history:
            yield [
                event["id"],
                event["result_code"],
                event["item_id"],
                "初审" if event["stage"] == "initial" else "终审",
                event["decision_label"],
                event["actor_name"],
                event["actor_subject"],
                event["actor_source"],
                event["created_at"],
                event["channel"],
                event["initial_review_id"],
                event["acceptance"]["rejection_reason_label"],
                event["acceptance"]["rejection_note"],
                event["note"],
                event["item_hash"],
                *(event["item"].get(key, "") for key, _ in REPORT_ITEM_FIELDS),
            ]
