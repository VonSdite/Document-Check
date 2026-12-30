"""准备报告展示数据，统一执行过滤、排序、限量和统计缓存更新。"""

from app.checks.document_release import (
    DOCUMENT_RELEASE_NO_HISTORY_SUMMARY,
    DOCUMENT_RELEASE_UNVERIFIED_SUMMARY,
)
from app.checks.guardrails import (
    guarded_report_summary,
    is_unsupported_visual_missing_item,
)
from app.checks.report_filters import report_filter_reason, review_filter_scope
from app.contracts.limits import MAX_DOCUMENT_CHECK_ROUNDS
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    document_groups_from_meta,
)
from app.persistence.check_item_pool import task_check_code_aliases
from app.persistence.connection import get_db, now_text, savepoint
from app.reporting.constants import (
    MEDIA_REPORT_ITEM_FIELDS,
    REPORT_COUNT_KEYS,
    REPORT_DICTIONARY_STATUS_CATEGORIES,
    REPORT_ITEM_FIELDS,
    REPORT_ITEM_TYPES,
)
from app.reporting.items import (
    _count_report_items,
    _finalize_report_counts,
    _is_dictionary_status_item,
    _media_report_item_text,
    _normalize_report_acceptance,
    _raw_task_results,
    _report_item_totals,
    _result_report_items,
    _result_report_summary,
    _result_structured_report,
    _structured_report_items,
)
from app.reporting.matching import (
    _deduplicate_report_items,
    _limit_ranked_report_items,
    _report_item_priority_key,
)
from app.reporting.review_state import attach_review_metadata
from app.reporting.rounds import prepare_round_error, prepare_round_report_items
from app.reporting.suppression import (
    _apply_report_suppression,
    _empty_report_suppression_version,
    _enabled_report_suppression_rules,
    _record_report_suppression_hits,
    _report_suppression_versions,
)


def _row_value(row, key: str, default=None):
    if row is None:
        return default
    if hasattr(row, "keys") and key in row.keys():
        return row[key]
    if isinstance(row, dict):
        return row.get(key, default)
    return default


def _task_document_groups(task) -> list[dict]:
    return document_groups_from_meta(task["document_meta_json"])


def _write_task_report_stat_rows(cache_rows: list[tuple], *, sources=None) -> None:
    if not cache_rows:
        return
    # 后台统计在事务外计算。仅为仍对应原报告的任务发布结果，精确区分同秒更新。
    guard = ""
    if sources is not None:
        guard = "FROM tasks t WHERE t.id=? AND t.updated_at=? AND t.result_json IS ?"
        cache_rows = [(*row, row[0], row[1], sources[row[0]]) for row in cache_rows]
    with savepoint(get_db()) as db:
        db.executemany(
            f"""
            INSERT INTO task_report_stats(
                task_id, source_updated_at, suppression_version,
                issue_count, suggestion_count, non_issue_count,
                accepted_count, rejected_count, suppressed_count,
                reviewed_item_count, pending_review_item_count, updated_at
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? {guard}
            ON CONFLICT(task_id) DO UPDATE SET
                source_updated_at = excluded.source_updated_at,
                suppression_version = excluded.suppression_version,
                issue_count = excluded.issue_count,
                suggestion_count = excluded.suggestion_count,
                non_issue_count = excluded.non_issue_count,
                accepted_count = excluded.accepted_count,
                rejected_count = excluded.rejected_count,
                suppressed_count = excluded.suppressed_count,
                reviewed_item_count = excluded.reviewed_item_count,
                pending_review_item_count = excluded.pending_review_item_count,
                updated_at = excluded.updated_at
        """,
            cache_rows,
        )


def _cache_prepared_task_report_stats(
    task, prepared_results: list[dict], source_updated_at: str
) -> None:
    task_type = str(task["task_type"] or DOCUMENT_TASK_TYPE)
    suppression_version = _report_suppression_versions({task_type}).get(
        task_type, _empty_report_suppression_version()
    )
    item_totals = _report_item_totals(prepared_results)
    _write_task_report_stat_rows(
        [
            (
                task["id"],
                source_updated_at,
                suppression_version,
                *[int(item_totals.get(key) or 0) for key in REPORT_COUNT_KEYS],
                now_text(),
            )
        ],
    )


def _uses_compact_media_report(task_type: str | None) -> bool:
    return (task_type or DOCUMENT_TASK_TYPE) == IMAGE_TASK_TYPE


def _report_item_fields_for_task(task_type: str | None) -> tuple[tuple[str, str], ...]:
    if _uses_compact_media_report(task_type):
        return MEDIA_REPORT_ITEM_FIELDS
    return REPORT_ITEM_FIELDS


def _task_results(task, *, review=None):
    results = _prepare_task_results(
        _raw_task_results(task),
        task_type=task["task_type"] or DOCUMENT_TASK_TYPE,
        task_id=task["id"],
        record_suppression_hits=True,
        profile_id=dict(task).get("check_profile_id") or "default",
        check_code_aliases=task_check_code_aliases(task),
    )
    attach_review_metadata(task, results, context=review)
    return results


def _prepare_task_results(
    results: list[dict],
    *,
    task_type: str | None = None,
    task_id: int | None = None,
    record_suppression_hits: bool = False,
    suppression_rules: dict[str, list[dict]] | None = None,
    profile_id: str | None = None,
    check_code_aliases: dict[str, str] | None = None,
) -> list[dict]:
    prepared = []
    if profile_id is None and task_id is not None:
        profile = (
            get_db()
            .execute(
                "SELECT task_type, check_profile_id, check_profile_snapshot_json FROM tasks WHERE id = ?",
                (task_id,),
            )
            .fetchone()
        )
        profile_id = profile["check_profile_id"] if profile else "default"
        if check_code_aliases is None and profile:
            check_code_aliases = task_check_code_aliases(profile)
    profile_id = profile_id or "default"
    check_code_aliases = check_code_aliases or {}
    if suppression_rules is None:
        suppression_rules = (
            _enabled_report_suppression_rules(task_type, profile_id)
            if task_type
            else {}
        )
    for result in results:
        item = dict(result)
        result_code = str(item.get("code") or "")
        executor_code = item.get("executor_code") or result_code
        structured_report = _result_structured_report(item)
        dictionary_status_items = (
            [
                report_item
                for report_item in _structured_report_items(
                    result_code, structured_report
                )
                if _is_dictionary_status_item(executor_code, report_item)
            ]
            if structured_report is not None
            and executor_code in REPORT_DICTIONARY_STATUS_CATEGORIES
            else []
        )
        report_items = _result_report_items(item, structured_report)
        dictionary_status_ids = {entry["id"] for entry in dictionary_status_items}
        filtered_report_items = []
        review_scope = (
            review_filter_scope(item) if task_type in {None, DOCUMENT_TASK_TYPE} else ""
        )
        filter_visual_missing = task_type in {
            DOCUMENT_TASK_TYPE,
            CONSISTENCY_TASK_TYPE,
            LANGUAGE_CONSISTENCY_TASK_TYPE,
        }
        retained_report_items = []
        for report_item in report_items:
            reason = report_filter_reason(
                report_item,
                review_scope=review_scope,
                filter_script_notation=filter_visual_missing or task_type is None,
                executor_code=item.get("executor_code")
                or item.get("template_code")
                or result_code,
            )
            if filter_visual_missing and is_unsupported_visual_missing_item(
                report_item,
                preserve_numbered_references=bool(item.get("cross_reference_guard")),
            ):
                reason = reason or "unsupported_visual_missing"
            if reason:
                filtered_report_items.append({**report_item, "filter_reason": reason})
            else:
                retained_report_items.append(report_item)
        report_items = retained_report_items
        original_report_item_count = len(report_items)
        multiround = (
            1
            < result.get("round_summary", {}).get("planned", 1)
            <= MAX_DOCUMENT_CHECK_ROUNDS
        )
        if not multiround:
            report_items = _deduplicate_report_items(report_items)
        report_items.sort(key=_report_item_priority_key)
        duplicate_count = original_report_item_count - len(report_items)
        report_items, suppressed_items = _apply_report_suppression(
            report_items,
            suppression_rules.get(check_code_aliases.get(result_code, result_code), [])
            if task_type
            else [],
        )
        report_limit = None
        if not multiround:
            report_items, report_limit = _limit_ranked_report_items(
                report_items,
                issue_output_limit=item.get("issue_output_limit"),
                original_count=original_report_item_count,
                duplicate_count=duplicate_count,
            )
        acceptances = item.get("item_acceptances")
        if not isinstance(acceptances, dict):
            acceptances = {}
        for report_item in report_items + suppressed_items:
            report_item["type_label"] = REPORT_ITEM_TYPES[report_item["type"]]
            acceptance = _normalize_report_acceptance(
                acceptances.get(report_item["id"])
            )
            report_item.update(acceptance)
            report_item["media_summary"] = _media_report_item_text(report_item)
        if multiround:
            prepare_round_error(item)
            prepare_round_report_items(item, report_items + suppressed_items)
        for display_index, report_item in enumerate(report_items, start=1):
            report_item["index"] = display_index
        item["result_summary"] = (
            guarded_report_summary(report_items)
            if filtered_report_items
            else _result_report_summary(
                item, structured_report, dictionary_status_items
            )
        )
        if (
            filtered_report_items
            and not report_items
            and not suppressed_items
            and all(
                entry["filter_reason"]
                in {"release_history_absent", "release_unverified"}
                for entry in filtered_report_items
            )
        ):
            item["result_summary"] = (
                DOCUMENT_RELEASE_UNVERIFIED_SUMMARY
                if any(
                    entry["filter_reason"] == "release_unverified"
                    for entry in filtered_report_items
                )
                else DOCUMENT_RELEASE_NO_HISTORY_SUMMARY
            )
        item["report_items"] = report_items
        item["filtered_report_items"] = filtered_report_items
        item["report_limit"] = report_limit
        item["suppressed_report_items"] = suppressed_items
        item["report_counts"] = _count_report_items(
            report_items, suppressed_count=len(suppressed_items)
        )
        # 结论反馈按已保存的条目标识统计，报告过滤和折叠保留已提交的反馈。
        feedback_counts = {"accepted": 0, "rejected": 0}
        for item_id, saved_acceptance in acceptances.items():
            if item_id in dictionary_status_ids:
                continue
            status = _normalize_report_acceptance(saved_acceptance)["acceptance_status"]
            if status in feedback_counts:
                feedback_counts[status] += 1
        item["report_counts"].update(feedback_counts)
        _finalize_report_counts(item["report_counts"])
        prepared.append(item)
    if record_suppression_hits and task_id is not None:
        _record_report_suppression_hits(task_id, prepared)
    return prepared
