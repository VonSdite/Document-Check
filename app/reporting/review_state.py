"""读取审核记录并计算条目版本、初审与终审进度。"""

import hashlib
import json

from app.checks.report_filters import report_filter_reason, review_filter_scope
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
)
from app.persistence.connection import get_db
from app.reporting.constants import REPORT_ITEM_TYPES
from app.reporting.items import (
    _normalize_report_acceptance,
    _raw_task_results,
    _result_report_items,
)

FINAL_DECISIONS = {
    "confirmed": "确认初审",
    "returned": "提单修改",
    "deferred": "暂无法判断",
}


FINAL_STATUSES = {
    "unavailable": "检查中",
    "empty": "无审核条目",
    "not_required": "无需终审",
    "awaiting_initial": "待初审",
    "pending": "待终审",
    "in_progress": "终审中",
    "returned": "待提单修改",
    "deferred": "待补充依据",
    "completed": "终审完成",
}


ACTIVE_STATUSES = {"queued", "running", "canceling"}


REVIEW_TASK_COLUMNS = (
    "id, task_type, status, result_json, original_filename, model_name, "
    "check_profile_id, check_profile_snapshot_json"
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def item_fingerprint(item):
    fields = {
        key: item.get(key)
        for key in (
            "type",
            "text",
            "category",
            "location",
            "excerpt",
            "description",
            "impact",
            "suggestion",
            "severity",
            "confidence",
            "evidence_refs",
            "source_items",
            "source_rounds",
        )
    }
    return hashlib.sha256(_json(fields).encode("utf-8")).hexdigest()


def review_events(task_id):
    return _review_histories([task_id]).get(task_id, {})


def _review_histories(task_ids, *, progress_only=False):
    columns = (
        "id, task_id, result_code, item_id, stage, decision, initial_review_id, item_hash, acceptance_json"
        if progress_only
        else "*"
    )
    placeholders = ",".join("?" for _ in task_ids)
    rows = get_db().execute(
        f"SELECT {columns} FROM report_review_events WHERE task_id IN ({placeholders}) ORDER BY id",
        task_ids,
    )
    grouped = {}
    for row in rows:
        event = dict(row)
        event["acceptance"] = json.loads(event["acceptance_json"])
        if not progress_only:
            event["item"] = json.loads(event["item_json"])
            event["decision_label"] = (
                FINAL_DECISIONS.get(event["decision"], event["decision"])
                if event["stage"] == "final"
                else event["acceptance"]["acceptance_label"]
            )
        key = (event["result_code"], event["item_id"])
        grouped.setdefault(event["task_id"], {}).setdefault(key, []).append(event)
    return grouped


def item_review_state(item, acceptance, history):
    fingerprint = item_fingerprint(item)
    requires_final = acceptance["acceptance_status"] == "rejected"
    initial = next((e for e in reversed(history) if e["stage"] == "initial"), None)
    final = next((e for e in reversed(history) if e["stage"] == "final"), None)
    initial_current = bool(
        initial
        and initial["item_hash"] == fingerprint
        and initial["acceptance"] == acceptance
        and acceptance["acceptance_status"] != "pending"
    )
    final_current = bool(
        requires_final
        and initial_current
        and final
        and final["initial_review_id"] == initial["id"]
        and final["item_hash"] == fingerprint
    )
    status = final["decision"] if final_current else "pending"
    if not requires_final:
        status = "not_required"
    elif not initial_current:
        status = "awaiting_initial"
    token = hashlib.sha256(
        _json(
            [
                fingerprint,
                acceptance,
                history[-1]["id"] if history else 0,
            ]
        ).encode("utf-8")
    ).hexdigest()
    return {
        "token": token,
        "requires_final": requires_final,
        "status": status,
        "status_label": FINAL_DECISIONS.get(status, FINAL_STATUSES.get(status)),
        "initial": initial if initial_current else None,
        "final": final if final_current else None,
        "history": list(reversed(history)),
    }


def review_context(task, *, history=None):
    if history is None:
        history = review_events(task["id"])
    task_type = dict(task).get("task_type") or DOCUMENT_TASK_TYPE
    current_keys = set()
    results = []
    counts = dict.fromkeys(
        (
            "total",
            "initial_count",
            "required_count",
            "confirmed",
            "returned",
            "deferred",
            "pending",
        ),
        0,
    )
    required_initial_count = 0
    for result in _raw_task_results(task):
        code = str(result.get("code") or "")
        review_scope = (
            review_filter_scope(result) if task_type == DOCUMENT_TASK_TYPE else ""
        )
        acceptances = result.get("item_acceptances") or {}
        if not isinstance(acceptances, dict):
            acceptances = {}
        items = []
        for item in _result_report_items(result):
            if item.get("type") not in {"issue", "suggestion"} or report_filter_reason(
                item,
                review_scope=review_scope,
                filter_script_notation=task_type
                in {
                    DOCUMENT_TASK_TYPE,
                    CONSISTENCY_TASK_TYPE,
                    LANGUAGE_CONSISTENCY_TASK_TYPE,
                },
                executor_code=result.get("executor_code")
                or result.get("template_code")
                or code,
            ):
                continue
            current_keys.add((code, item["id"]))
            acceptance = _normalize_report_acceptance(acceptances.get(item["id"]))
            item.update(acceptance)
            item["type_label"] = REPORT_ITEM_TYPES[item["type"]]
            item["review"] = item_review_state(
                item, acceptance, history.get((code, item["id"]), [])
            )
            counts["total"] += 1
            counts["initial_count"] += int(item["review"]["initial"] is not None)
            if item["review"]["requires_final"]:
                counts["required_count"] += 1
                required_initial_count += int(item["review"]["initial"] is not None)
                state = item["review"]["status"]
                counts[state if state in FINAL_DECISIONS else "pending"] += 1
            items.append(item)
        results.append({**result, "report_items": items})
    counts["status"] = _progress_status(task["status"], counts, required_initial_count)
    archived = [
        event
        for key, entries in history.items()
        if key not in current_keys
        for event in entries
    ]
    return {
        "results": results,
        "progress": present_progress(counts),
        "review_version": str(
            max((entries[-1]["id"] for entries in history.values()), default=0)
        ),
        "archived_history": sorted(
            archived, key=lambda event: event["id"], reverse=True
        ),
    }


def _progress_status(task_status, counts, required_initial_count):
    if task_status in ACTIVE_STATUSES:
        return "unavailable"
    if not counts["total"]:
        return "empty"
    if not counts["required_count"]:
        return "not_required"
    if counts["returned"]:
        return "returned"
    if counts["deferred"]:
        return "deferred"
    if counts["confirmed"] == counts["required_count"]:
        return "completed"
    if counts["confirmed"]:
        return "in_progress"
    return "pending" if required_initial_count else "awaiting_initial"


def present_progress(counts):
    return {
        **counts,
        "status_label": FINAL_STATUSES[counts["status"]],
        "key": ":".join(
            str(counts[k])
            for k in (
                "status",
                "total",
                "initial_count",
                "required_count",
                "confirmed",
                "returned",
                "deferred",
                "pending",
            )
        ),
    }


def saved_review_state(result, item, history):
    acceptances = result.get("item_acceptances")
    acceptance = _normalize_report_acceptance(
        acceptances.get(item["id"]) if isinstance(acceptances, dict) else None
    )
    return item_review_state(item, acceptance, history)


def attach_review_metadata(task, results, *, context=None):
    if context is None:
        context = review_context(task)
    states = {
        (str(r.get("code") or ""), i["id"]): i["review"]
        for r in context["results"]
        for i in r["report_items"]
    }
    for result in results:
        for item in result["report_items"] + result["suppressed_report_items"]:
            item["review"] = states.get((str(result.get("code") or ""), item["id"]), {})
    return context["progress"]
