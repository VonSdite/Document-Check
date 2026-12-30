"""识别模型回复中的结构化 JSON，恢复格式异常时仍完整的条目。"""

import json
import re

from app.reporting.constants import REPORT_ITEM_TYPES, REPORT_JSON_ITEM_KEYS


def _parse_structured_report_json(text: str, depth: int = 0):
    text = str(text or "").strip()
    if not text or depth > 3:
        return None
    if not text.startswith('"') and "{" not in text and "[" not in text:
        return None
    for candidate in _structured_json_candidates(text):
        parsed = _load_structured_json_candidate(candidate, depth)
        if isinstance(parsed, (dict, list)):
            return parsed
    return None


def _load_structured_json_candidate(candidate: str, depth: int):
    variants = []
    for variant in _json_candidate_variants(candidate):
        try:
            parsed = json.loads(variant)
        except (TypeError, ValueError, RecursionError):
            variants.append(variant)
            continue
        if isinstance(parsed, str):
            nested = _parse_structured_report_json(parsed, depth + 1)
            if nested is not None:
                return nested
            continue
        return parsed
    for variant in variants:
        parsed = _parse_truncated_structured_report_candidate(variant)
        if parsed is not None:
            return parsed
    return None


def _parse_truncated_structured_report_candidate(candidate: str) -> dict | None:
    text = str(candidate or "").strip()
    object_start = text.find("{")
    if object_start < 0:
        return None
    text = text[object_start:]

    item_array_matches = []
    for key in REPORT_JSON_ITEM_KEYS:
        match = re.search(rf'"{re.escape(key)}"\s*:\s*\[', text)
        if match:
            item_array_matches.append((match.start(), match.end() - 1, key))
    if not item_array_matches:
        return None

    _, array_start, item_key = min(item_array_matches)
    try:
        payload = json.loads(f"{text[: array_start + 1]}]}}")
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None

    decoder = json.JSONDecoder()
    items = []
    position = array_start + 1
    while position < len(text):
        while position < len(text) and (
            text[position].isspace() or text[position] == ","
        ):
            position += 1
        if position >= len(text) or text[position] == "]":
            break
        try:
            item, end = decoder.raw_decode(text, position)
        except (ValueError, RecursionError):
            break
        if isinstance(item, (dict, str)):
            items.append(item)
        position = end

    if not items:
        return None
    payload[item_key] = items
    return payload


def _json_candidate_variants(raw: str):
    # 正常报告在首次解析后返回，修复步骤按需执行。
    yield raw
    variants = [raw]
    if any(char in raw for char in "\r\n\t"):
        repaired = _escape_json_string_control_chars(raw)
        if repaired != raw:
            yield repaired
            variants.append(repaired)
    for variant in tuple(variants):
        repaired = _repair_common_json_model_errors(variant)
        if repaired not in variants:
            yield repaired
            variants.append(repaired)


def _repair_common_json_model_errors(text: str) -> str:
    status_values = "|".join(re.escape(value) for value in REPORT_ITEM_TYPES)
    status_keys = r"status|classification|item_type|type"
    return re.sub(
        rf'("(?:(?:{status_keys}))"\s*:\s*")({status_values})"\s*:\s*"({status_values})(")',
        r"\1\3\4",
        str(text or ""),
    )


def _escape_json_string_control_chars(text: str) -> str:
    result = []
    in_string = False
    escaped = False
    for char in str(text or ""):
        if escaped:
            result.append(char)
            escaped = False
            continue
        if char == "\\":
            result.append(char)
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            result.append(char)
            continue
        if in_string and char in {"\n", "\r", "\t"}:
            result.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[char])
            continue
        result.append(char)
    return "".join(result)


def _structured_json_candidates(text: str):
    yield text
    candidates = []
    for match in re.finditer(
        r"```(?:json)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL
    ):
        candidates.append(match.group(1).strip())
    object_start = text.find("{")
    object_end = text.rfind("}")
    if object_start >= 0 and object_end > object_start:
        candidates.append(text[object_start : object_end + 1])
    array_start = text.find("[")
    array_end = text.rfind("]")
    if array_start >= 0 and array_end > array_start:
        candidates.append(text[array_start : array_end + 1])

    seen = {text}
    for candidate in candidates:
        candidate = str(candidate or "").strip()
        if candidate and candidate not in seen:
            seen.add(candidate)
            yield candidate
