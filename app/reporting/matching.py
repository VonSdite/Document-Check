"""报告文本相似度、条目去重、合并与展示排序。"""

import re
from difflib import SequenceMatcher
from functools import cached_property

from app.contracts.limits import normalize_issue_output_limit
from app.reporting.constants import (
    REPORT_CONFIDENCE_ORDER,
    REPORT_SEVERITY_ORDER,
    REPORT_SUPPRESSION_DESCRIPTION_REPLACEMENTS,
)
from app.reporting.items import _normalize_report_evidence_refs


class ReportDescription:
    """单次匹配中共享规范文本、字符集合和候选规则的序列索引。"""

    def __init__(self, value):
        self.text = _normalize_report_description(value)

    @cached_property
    def characters(self):
        return set(self.text)

    @cached_property
    def bigrams(self):
        return _report_description_ngrams(self.text, 2)

    @cached_property
    def _matcher(self):
        return SequenceMatcher(None, "", self.text)

    def similarity(
        self,
        other: "ReportDescription",
        *,
        minimum: float = 0.0,
        ordered_only: bool = False,
    ) -> float:
        if not self.text or not other.text:
            return 0.0
        if self.text == other.text:
            return 1.0
        shorter, longer = sorted((self.text, other.text), key=len)
        if len(shorter) >= 6 and shorter in longer:
            return 0.95
        if len(shorter) < 4:
            return 0.0
        score = _report_description_dice(self.bigrams, other.bigrams)
        if not ordered_only:
            score = max(
                score, _report_description_dice(self.characters, other.characters) * 0.9
            )
        # 序列相似度的上界只用于排除无法改善当前最佳结果的候选。
        bound = max(score, minimum)
        if 2 * len(shorter) / (len(shorter) + len(longer)) <= bound:
            return score
        matcher = other._matcher
        matcher.set_seq1(self.text)
        if matcher.quick_ratio() <= bound:
            return score
        return max(score, matcher.ratio())


def _report_description_similarity(left, right) -> float:
    return ReportDescription(left).similarity(ReportDescription(right))


def _normalize_report_description(value) -> str:
    text = str(value or "").strip().lower()
    for source, replacement in REPORT_SUPPRESSION_DESCRIPTION_REPLACEMENTS:
        text = text.replace(source, replacement)
    return re.sub(r"[\W_]+", "", text)


def _report_description_ngrams(text: str, size: int) -> set[str]:
    if len(text) < size:
        return {text} if text else set()
    return {text[index : index + size] for index in range(len(text) - size + 1)}


def _report_description_dice(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return 2 * len(left & right) / (len(left) + len(right))


def _normalize_suppression_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _deduplicate_report_items(report_items: list[dict]) -> list[dict]:
    unique_items = []
    items_by_key = {}
    for report_item in report_items:
        key = (
            _normalize_suppression_text(report_item.get("type")),
            _normalize_suppression_text(report_item.get("category")),
            _normalize_suppression_text(report_item.get("excerpt")),
            _normalize_suppression_text(report_item.get("description")),
            _normalize_suppression_text(report_item.get("impact")),
            _normalize_suppression_text(report_item.get("suggestion")),
        )
        if not any(key[1:]):
            unique_items.append(report_item)
            continue
        existing = items_by_key.get(key)
        if existing is None:
            items_by_key[key] = report_item
            unique_items.append(report_item)
            continue
        existing["location"] = _merge_report_field_values(
            existing.get("location"), report_item.get("location")
        )
        existing["evidence_refs"] = _merge_report_evidence_refs(
            existing.get("evidence_refs"),
            report_item.get("evidence_refs"),
        )
        if _report_item_priority_key(report_item) < _report_item_priority_key(existing):
            existing["severity"] = report_item.get("severity", "")
            existing["severity_label"] = report_item.get("severity_label", "")
            existing["confidence"] = report_item.get("confidence", "")
            existing["confidence_label"] = report_item.get("confidence_label", "")
    return unique_items


def _merge_report_field_values(left, right) -> str:
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text:
        return right_text
    if (
        not right_text
        or left_text == right_text
        or f"；{right_text}；" in f"；{left_text}；"
    ):
        return left_text
    return f"{left_text}；{right_text}"


def _merge_report_evidence_refs(left, right) -> list[dict]:
    return _normalize_report_evidence_refs(list(left or []) + list(right or []))


def _report_item_priority_key(report_item: dict) -> tuple[int, int, int, int]:
    item_type_order = {"issue": 0, "suggestion": 1, "non_issue": 2}
    item_type = str(report_item.get("type") or "")
    return (
        item_type_order.get(item_type, len(item_type_order)),
        REPORT_CONFIDENCE_ORDER.get(
            str(report_item.get("confidence") or ""), len(REPORT_CONFIDENCE_ORDER)
        ),
        REPORT_SEVERITY_ORDER.get(
            str(report_item.get("severity") or ""), len(REPORT_SEVERITY_ORDER)
        ),
        int(report_item.get("index") or 0),
    )


def _limit_ranked_report_items(
    report_items: list[dict],
    *,
    issue_output_limit,
    original_count: int,
    duplicate_count: int,
) -> tuple[list[dict], dict | None]:
    limit = normalize_issue_output_limit(issue_output_limit)

    before_limit_count = len(report_items)
    omitted_count = 0
    limit_applied = False
    if before_limit_count > limit:
        omitted_count = before_limit_count - limit
        report_items = report_items[:limit]
        limit_applied = True

    if not duplicate_count and not omitted_count:
        return report_items, None
    return report_items, {
        "limit": limit,
        "original_count": original_count,
        "duplicate_count": duplicate_count,
        "deduplicated_count": original_count - duplicate_count,
        "displayed_count": len(report_items),
        "omitted_count": omitted_count,
        "limit_applied": limit_applied,
        "missing_ranking": False,
    }
