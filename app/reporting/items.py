"""解析报告条目、归一化判定与审核字段并汇总计数。"""

import hashlib
import json
import re

from app.checks.report_filters import is_no_action_finding
from app.contracts.limits import MAX_DOCUMENT_CHECK_ROUNDS
from app.contracts.records import json_records
from app.reporting.constants import (
    MEDIA_REPORT_ITEM_DETAIL_FIELDS,
    REPORT_ACCEPTANCE_STATUSES,
    REPORT_CONFIDENCE_LABELS,
    REPORT_COUNT_KEYS,
    REPORT_DICTIONARY_STATUS_CATEGORIES,
    REPORT_FIELD_ALIASES,
    REPORT_ITEM_FIELDS,
    REPORT_ITEM_PREFIX_RE,
    REPORT_ITEM_START_RE,
    REPORT_ITEM_TYPE_ORDER,
    REPORT_ITEM_TYPES,
    REPORT_JSON_ITEM_KEYS,
    REPORT_JSON_SUMMARY_KEYS,
    REPORT_LEGACY_LABEL_FIELDS,
    REPORT_REJECTION_REASONS,
    REPORT_SEVERITY_LABELS,
    REPORT_STATUS_KEYS,
    REPORT_SUPPRESSION_FIELDS,
)
from app.reporting.identities import ensure_unique_report_item_ids
from app.reporting.structured_json import _parse_structured_report_json


def _media_report_item_text(item: dict) -> str:
    description = str(item.get("description") or "").strip()
    parts = [description] if description else []
    for field, label in MEDIA_REPORT_ITEM_DETAIL_FIELDS:
        value = str(item.get(field) or "").strip()
        if value:
            parts.append(f"{label}：{value}")
    return "\n".join(parts).strip()


def _raw_task_results(task) -> list[dict]:
    return json_records(task["result_json"])


def _result_report_items(result: dict) -> list[dict]:
    items, _ = _split_result_items(result, _result_structured_report(result))
    return items


def _split_result_items(result, structured_report) -> tuple[list[dict], list[dict]]:
    code = str(result.get("code") or "")
    if structured_report is None:
        return _legacy_report_items(result, code), []
    rows = _structured_report_items(code, structured_report)
    executor = result.get("executor_code") or code
    if executor not in REPORT_DICTIONARY_STATUS_CATEGORIES:
        return rows, []
    items, status = [], []
    for item in rows:
        if _is_dictionary_status_item(executor, item):
            status.append(item)
        else:
            items.append(item)
    return items, status


def _legacy_report_items(result: dict, code: str) -> list[dict]:
    text = str(result.get("result") or "").strip()
    if not text:
        return []
    chunks = _extract_report_item_chunks(text) or [text]
    items = []
    for index, chunk in enumerate(chunks, start=1):
        item_text = chunk.strip()
        if not item_text:
            continue
        fields = _legacy_report_item_fields(item_text)
        items.append(
            {
                "id": _report_item_id(code, index, item_text),
                "index": index,
                "text": item_text,
                **fields,
                "type": _infer_report_item_type(item_text),
            }
        )
    return items


def _result_structured_report(result: dict) -> dict | None:
    for key in ("structured_report", "report_json"):
        structured = _normalize_structured_report_payload(result.get(key))
        if structured is not None:
            return structured

    structured_items = result.get("structured_items")
    if isinstance(structured_items, list):
        summary = _first_report_field(result, REPORT_JSON_SUMMARY_KEYS)
        return {"summary": summary, "items": structured_items}

    return _normalize_structured_report_payload(result.get("result"))


def _is_dictionary_status_item(result_code: str, item: dict) -> bool:
    return item.get("category") in REPORT_DICTIONARY_STATUS_CATEGORIES.get(
        result_code, set()
    ) and not item.get("excerpt")


def _result_report_summary(
    result: dict,
    structured_report: dict | None,
    dictionary_status_items: list[dict] | None = None,
) -> str:
    if structured_report is None:
        return ""
    summary = str(structured_report.get("summary") or "").strip()
    if result.get("code") == "hyperlink-validity":
        for notice in (
            "HTTPS 链接按忽略证书校验模式检查连接与 HTTP 响应。",
            "当前系统未启用 HTTPS 证书校验，本次仅检查连接与 HTTP 响应。",
        ):
            summary = summary.replace(notice, "").strip()
    if dictionary_status_items:
        if len(dictionary_status_items) == len(structured_report.get("items") or []):
            summary = summary.replace("检查结论：", "检查未执行：", 1)
        status_details = [
            str(item.get(field) or "").strip()
            for item in dictionary_status_items
            for field in ("description", "suggestion")
        ]
        summary = "\n".join(part for part in [summary, *status_details] if part)
    return summary


def _normalize_structured_report_payload(value) -> dict | None:
    payload = value
    if isinstance(value, str):
        payload = _parse_structured_report_json(value)
    if isinstance(payload, list):
        return {"summary": "", "items": payload}
    if not isinstance(payload, dict):
        return None

    items = None
    for key in REPORT_JSON_ITEM_KEYS:
        candidate = payload.get(key)
        if isinstance(candidate, list):
            items = candidate
            break
        if isinstance(candidate, str):
            parsed_items = _parse_structured_report_json(candidate)
            if isinstance(parsed_items, list):
                items = parsed_items
                break
    summary = _first_report_field(payload, REPORT_JSON_SUMMARY_KEYS)
    if items is None:
        if any(
            _first_report_field(payload, aliases)
            for aliases in REPORT_FIELD_ALIASES.values()
        ):
            items = [payload]
        elif summary:
            items = []
        else:
            return None
    return {"summary": summary, "items": items}


def _structured_report_items(result_code: str, structured_report: dict) -> list[dict]:
    raw_items = structured_report.get("items")
    if not isinstance(raw_items, list):
        return []

    items = []
    for raw_item in raw_items:
        fields = _normalize_structured_report_item(raw_item)
        if not fields:
            continue
        index = len(items) + 1
        item_text = _structured_report_item_text(fields)
        item_type = fields.pop("type", "") or _infer_report_item_type(item_text)
        explicit_id = _structured_report_item_id(raw_item)
        items.append(
            {
                "id": explicit_id or _report_item_id(result_code, index, item_text),
                "index": index,
                "text": item_text,
                **fields,
                "type": item_type,
            }
        )
    ensure_unique_report_item_ids(items)
    return items


def _normalize_structured_report_item(raw_item) -> dict:
    if isinstance(raw_item, str):
        text = raw_item.strip()
        parsed = _parse_structured_report_json(text)
        if isinstance(parsed, dict):
            return _normalize_structured_report_item(parsed)
        return (
            {
                "severity": "",
                "severity_label": "",
                "confidence": "",
                "confidence_label": "",
                "category": "",
                "location": "",
                "excerpt": "",
                "description": text,
                "impact": "",
                "suggestion": "",
                "evidence_refs": [],
                "type": _infer_report_item_type(text),
            }
            if text
            else {}
        )
    if not isinstance(raw_item, dict):
        return {}

    status = _normalize_report_item_status(
        _first_report_field(raw_item, REPORT_STATUS_KEYS)
    )
    fields = {
        field: _first_report_field(raw_item, aliases)
        for field, aliases in REPORT_FIELD_ALIASES.items()
    }
    fields["severity"] = _normalize_report_severity(fields.get("severity"))
    fields["severity_label"] = REPORT_SEVERITY_LABELS.get(fields["severity"], "")
    fields["confidence"] = _normalize_report_confidence(fields.get("confidence"))
    fields["confidence_label"] = REPORT_CONFIDENCE_LABELS.get(fields["confidence"], "")
    fields["evidence_refs"] = _normalize_report_evidence_refs(
        raw_item.get("evidence_refs")
    )
    if isinstance(raw_item.get("source_rounds"), list):
        fields["source_rounds"] = sorted(
            {
                number
                for number in raw_item["source_rounds"]
                if type(number) is int and 1 <= number <= MAX_DOCUMENT_CHECK_ROUNDS
            }
        )
        fields["round_conflict"] = bool(raw_item.get("round_conflict"))
    source_items = raw_item.get("source_items")
    if isinstance(source_items, list) and all(
        isinstance(source, dict)
        and type(source.get("round")) is int
        and 1 <= source["round"] <= MAX_DOCUMENT_CHECK_ROUNDS
        and type(source.get("item")) is int
        and source["item"] >= 1
        for source in source_items
    ):
        fields["source_items"] = [
            {"round": source["round"], "item": source["item"]}
            for source in source_items
        ]
    if _looks_like_status_only(fields["category"]):
        status = status or _normalize_report_item_status(fields["category"])
        fields["category"] = ""
    if not any(fields.get(field) for field in REPORT_SUPPRESSION_FIELDS):
        fields["description"] = _report_field_text(raw_item)
    item_text = _structured_report_item_text(fields)
    fields["type"] = (
        "non_issue"
        if _is_no_action_report_item(fields)
        else (
            status
            if status in {"issue", "suggestion"}
            else _infer_report_item_type(item_text)
        )
    )
    return fields


def _structured_report_item_id(raw_item) -> str:
    if not isinstance(raw_item, dict):
        return ""
    value = str(
        raw_item.get("id")
        or raw_item.get("item_id")
        or raw_item.get("report_item_id")
        or ""
    ).strip()
    if not value or len(value) > 128:
        return ""
    return value if re.fullmatch(r"[A-Za-z0-9._:-]+", value) else ""


def _normalize_report_evidence_refs(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    refs = []
    seen = set()
    for raw_ref in value:
        if not isinstance(raw_ref, dict):
            continue
        media_id = str(
            raw_ref.get("id")
            or raw_ref.get("frame_id")
            or raw_ref.get("filename")
            or ""
        ).strip()
        filename = str(raw_ref.get("filename") or "").strip()
        position = str(
            raw_ref.get("position") or raw_ref.get("timestamp") or ""
        ).strip()
        if not media_id and not filename and not position:
            continue
        key = media_id or filename or position
        if key in seen:
            continue
        seen.add(key)
        timestamp_seconds = raw_ref.get("timestamp_seconds")
        try:
            timestamp_seconds = (
                None
                if timestamp_seconds is None
                else max(0.0, float(timestamp_seconds))
            )
        except (TypeError, ValueError):
            timestamp_seconds = None
        refs.append(
            {
                "id": media_id,
                "filename": filename,
                "position": position,
                "timestamp_seconds": timestamp_seconds,
                "relative_path": str(raw_ref.get("relative_path") or "").strip(),
                "mime_type": str(raw_ref.get("mime_type") or "").strip(),
                "kind": str(raw_ref.get("kind") or "").strip(),
            }
        )
    refs.sort(
        key=lambda ref: (
            ref.get("timestamp_seconds") is None,
            float(ref.get("timestamp_seconds") or 0),
            str(ref.get("filename") or ""),
        )
    )
    return refs


def _normalize_report_severity(value) -> str:
    compact = _compact_report_text(value)
    aliases = {
        "critical": "critical",
        "fatal": "critical",
        "blocker": "critical",
        "致命": "critical",
        "灾难性": "critical",
        "极高": "critical",
        "high": "high",
        "严重": "high",
        "重大": "high",
        "高": "high",
        "medium": "medium",
        "middle": "medium",
        "moderate": "medium",
        "一般": "medium",
        "中": "medium",
        "low": "low",
        "minor": "low",
        "轻微": "low",
        "低": "low",
    }
    return aliases.get(compact, "")


def _normalize_report_confidence(value) -> str:
    compact = _compact_report_text(value)
    aliases = {
        "high": "high",
        "certain": "high",
        "明确": "high",
        "高": "high",
        "medium": "medium",
        "middle": "medium",
        "moderate": "medium",
        "较高": "medium",
        "中": "medium",
        "low": "low",
        "uncertain": "low",
        "较低": "low",
        "低": "low",
    }
    return aliases.get(compact, "")


def _first_report_field(source: dict, aliases: tuple[str, ...]) -> str:
    if not isinstance(source, dict):
        return ""
    for key in aliases:
        if key in source:
            text = _report_field_text(source.get(key))
            if text:
                return text
    return ""


def _report_field_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        parts = []
        for item in value:
            text = _report_field_text(item)
            if text:
                parts.append(text)
        return "；".join(parts)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).strip()


def _structured_report_item_text(fields: dict) -> str:
    lines = []
    for key, label in REPORT_ITEM_FIELDS:
        value = str(fields.get(key) or "").strip()
        if value:
            lines.append(f"{label}：{value}")
    return "\n".join(lines).strip()


def _is_no_action_report_item(fields: dict) -> bool:
    return is_no_action_finding(fields)


def _compact_report_text(value) -> str:
    return re.sub(
        r"[\s，。；、,.!！?？:：;；/\\|()（）【】\\[\\]\"'“”‘’_-]+",
        "",
        str(value or ""),
    ).lower()


def _legacy_report_item_fields(text: str) -> dict:
    fields = {key: "" for key, _ in REPORT_ITEM_FIELDS}
    body_lines = []
    for raw_line in str(text or "").splitlines():
        line = _clean_report_item_line(raw_line)
        if not line:
            continue
        match = re.match(r"^([^:：]{1,28})[:：]\s*(.*)$", line)
        if match:
            label = match.group(1).strip()
            value = match.group(2).strip()
            field = REPORT_LEGACY_LABEL_FIELDS.get(label)
            if field and value:
                fields[field] = _append_report_field(fields[field], value)
                continue
        body_lines.append(line)
    if not fields["description"]:
        fields["description"] = (
            "\n".join(body_lines).strip()
            or fields["suggestion"]
            or str(text or "").strip()
        )
    return fields


def _clean_report_item_line(line: str) -> str:
    stripped = REPORT_ITEM_PREFIX_RE.sub("", str(line or "").strip()).strip()
    stripped = re.sub(r"^(?:\d{1,3}[.、)]|\(\d{1,3}\)|（\d{1,3}）)\s*", "", stripped)
    return stripped.strip("*_`~ ")


def _append_report_field(current: str, value: str) -> str:
    current = str(current or "").strip()
    value = str(value or "").strip()
    if not current:
        return value
    if not value or value in current.split("；"):
        return current
    return f"{current}；{value}"


def _looks_like_status_only(value: str) -> bool:
    compact = re.sub(r"\s+", "", str(value or "")).strip()
    return compact.lower() in {
        "issue",
        "problem",
        "suggestion",
        "advice",
        "non_issue",
        "nonissue",
        "not_issue",
    } or compact in {
        "问题",
        "明确问题",
        "建议",
        "需人工确认",
        "非问题",
        "不是问题",
    }


def _extract_report_item_chunks(text: str) -> list[str]:
    chunks = []
    current = []
    for line in str(text or "").splitlines():
        if _is_report_item_start(line):
            if current:
                chunks.append("\n".join(current).strip())
            current = [line]
            continue
        if current and _is_report_auxiliary_section_start(line):
            chunks.append("\n".join(current).strip())
            current = []
            continue
        if current:
            current.append(line)
    if current:
        chunks.append("\n".join(current).strip())
    return [chunk for chunk in chunks if chunk]


def _is_report_item_start(line: str) -> bool:
    stripped = str(line or "").strip()
    if not stripped:
        return False
    if stripped.startswith(("|", "```", ">")):
        return False
    match_text = REPORT_ITEM_PREFIX_RE.sub("", stripped).strip()
    return bool(REPORT_ITEM_START_RE.match(match_text))


def _is_report_auxiliary_section_start(line: str) -> bool:
    stripped = REPORT_ITEM_PREFIX_RE.sub("", str(line or "").strip()).strip("*_`~ ")
    if not stripped:
        return False
    if stripped in {"总体判断", "明确问题", "需人工确认"}:
        return True
    return stripped.startswith(
        (
            "页面级检查结果",
            "图文联合检查结果",
            "图片检查结果",
            "视频帧检查结果",
            "检查汇总",
            "覆盖图片",
            "覆盖视频帧",
            "已跳过的图片",
            "系统需人工确认",
        )
    )


def _report_item_id(result_code: str, index: int, text: str) -> str:
    source = f"{result_code}\n{index}\n{text}"
    return hashlib.sha1(source.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]


def _infer_report_item_type(text: str) -> str:
    compact = re.sub(r"\s+", "", str(text or ""))
    if is_no_action_finding(_legacy_report_item_fields(text)):
        return "non_issue"
    if any(
        marker in compact
        for marker in (
            "需人工确认",
            "人工确认",
            "疑似",
            "不确定",
            "证据不足",
            "建议核实",
            "建议复核",
            "看不清",
            "无法确认",
        )
    ):
        return "suggestion"
    issue_markers = (
        "问题",
        "错误",
        "不一致",
        "矛盾",
        "冲突",
        "缺失",
        "风险",
        "不规范",
        "不匹配",
        "异常",
    )
    if "建议" in compact and not any(marker in compact for marker in issue_markers):
        return "suggestion"
    if any(marker in compact for marker in issue_markers):
        return "issue"
    return "suggestion"


def _normalize_report_item_status(value) -> str | None:
    exact = _normalize_report_item_type(value)
    if exact:
        return exact
    compact = re.sub(r"\s+", "", str(value or "")).strip().lower()
    if not compact:
        return None
    if any(
        marker in compact
        for marker in (
            "non_issue",
            "nonissue",
            "not_issue",
            "非问题",
            "不是问题",
            "无需修改",
            "无问题",
        )
    ):
        return "non_issue"
    if any(
        marker in compact
        for marker in (
            "suggestion",
            "advise",
            "manual",
            "uncertain",
            "建议",
            "需人工确认",
            "人工确认",
            "疑似",
            "不确定",
            "证据不足",
        )
    ):
        return "suggestion"
    if any(
        marker in compact
        for marker in (
            "issue",
            "problem",
            "明确问题",
            "问题",
            "错误",
            "不一致",
            "缺失",
            "冲突",
        )
    ):
        return "issue"
    return None


def _normalize_report_item_type(value) -> str | None:
    value = str(value or "").strip()
    return value if value in REPORT_ITEM_TYPES else None


def _normalize_report_acceptance_status(value) -> str | None:
    value = str(value or "").strip()
    return value if value in REPORT_ACCEPTANCE_STATUSES else None


def _normalize_report_rejection_reason(value) -> str:
    value = str(value or "").strip()
    return value if value in REPORT_REJECTION_REASONS else ""


def _normalize_report_acceptance(value) -> dict:
    if not isinstance(value, dict):
        status = _normalize_report_acceptance_status(value) or "pending"
        return {
            "acceptance_status": status,
            "acceptance_label": REPORT_ACCEPTANCE_STATUSES[status],
            "rejection_reason": "",
            "rejection_reason_label": "",
            "rejection_note": "",
        }

    status = _normalize_report_acceptance_status(value.get("status")) or "pending"
    reason = (
        _normalize_report_rejection_reason(value.get("rejection_reason"))
        if status == "rejected"
        else ""
    )
    note = (
        str(value.get("rejection_note") or "").strip() if status == "rejected" else ""
    )
    return {
        "acceptance_status": status,
        "acceptance_label": REPORT_ACCEPTANCE_STATUSES[status],
        "rejection_reason": reason,
        "rejection_reason_label": REPORT_REJECTION_REASONS.get(reason, ""),
        "rejection_note": note,
    }


def _report_rate_label(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "-"
    return f"{numerator / denominator * 100:.1f}%"


def _finalize_report_counts(counts: dict) -> dict:
    counts["total"] = sum(int(counts.get(key) or 0) for key in REPORT_ITEM_TYPE_ORDER)
    confirmed = int(counts.get("accepted") or 0) + int(counts.get("rejected") or 0)
    counts["issue_item_ratio"] = _report_rate_label(
        int(counts.get("issue") or 0), counts["total"]
    )
    counts["conclusion_acceptance_rate"] = _report_rate_label(
        int(counts.get("accepted") or 0), confirmed
    )
    counts["review_coverage_rate"] = _report_rate_label(
        int(counts.get("reviewed") or 0), counts["total"]
    )
    return counts


def _count_report_items(items: list[dict], *, suppressed_count: int = 0) -> dict:
    counts = {key: 0 for key in REPORT_COUNT_KEYS}
    counts["suppressed"] = max(0, int(suppressed_count or 0))
    for item in items:
        item_type = _normalize_report_item_type(item.get("type")) or "issue"
        counts[item_type] += 1
        acceptance_status = (
            _normalize_report_acceptance_status(item.get("acceptance_status"))
            or "pending"
        )
        if acceptance_status == "pending":
            counts["pending_review"] += 1
        else:
            counts["reviewed"] += 1
            counts[acceptance_status] += 1
    return _finalize_report_counts(counts)


def _report_item_totals(results: list[dict]) -> dict:
    totals = {key: 0 for key in REPORT_COUNT_KEYS}
    for result in results:
        counts = result.get("report_counts") or {}
        for key in REPORT_COUNT_KEYS:
            totals[key] += int(counts.get(key) or 0)
    return _finalize_report_counts(totals)
