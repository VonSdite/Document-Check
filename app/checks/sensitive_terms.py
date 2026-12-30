import json
from dataclasses import dataclass
from pathlib import Path

from app.checks.term_cache import load_cached_terms
from app.checks.term_files import compact_header, read_term_rules, row_cell
from app.checks.term_locations import (
    TERM_LOCATIONS_PER_ISSUE,
    DocumentLocationIndex,
    excerpt_for,
)

SENSITIVE_TERMS_CHECK_CODE = "sensitive-terms"

SENSITIVE_TERMS_FILENAMES = (
    "sensitive_terms.xlsx",
    "sensitive_terms.xlsm",
    "sensitive_terms.xls",
    "sensitive_terms.csv",
    "sensitive_words.xlsx",
    "sensitive_words.xlsm",
    "sensitive_words.xls",
    "sensitive_words.csv",
)

_INVALID_HEADER_NAMES = {
    "不规范用语",
    "不规范词",
    "不规范表达",
    "敏感词",
    "敏感用语",
    "禁用词",
    "原词",
    "原用语",
}

_STANDARD_HEADER_NAMES = {
    "规范用语",
    "规范词",
    "规范表达",
    "标准用语",
    "推荐用语",
    "建议用语",
    "替换为",
}


@dataclass(frozen=True)
class SensitiveTermRule:
    invalid: str
    standard: str
    sheet: str = ""
    row_number: int = 0


def load_sensitive_terms(path: Path) -> list[SensitiveTermRule]:
    return load_cached_terms("sensitive", path, _load_sensitive_terms_uncached)


def _load_sensitive_terms_uncached(path: Path) -> list[SensitiveTermRule]:
    return read_term_rules(path, _rules_from_rows, _dedupe_rules, "敏感词表")


def build_sensitive_terms_report(
    document_text: str,
    rules: list[SensitiveTermRule],
    *,
    source_path: Path,
    issue_limit: int,
) -> dict:
    matches = _find_sensitive_term_matches(document_text, rules, max(1, issue_limit))
    if not matches:
        return {
            "summary": (
                f"敏感词检查结论：未发现词表中的不规范用语。\n词表文件：{source_path}"
            ),
            "items": [],
        }

    visible_matches = matches[: max(1, issue_limit)]
    hidden_count = max(0, len(matches) - len(visible_matches))
    occurrence_total = sum(match["count"] for match in matches)
    summary = (
        f"敏感词检查结论：发现 {len(matches)} 类不规范用语，合计 {occurrence_total} 处命中。\n"
        f"词表文件：{source_path}"
    )
    if hidden_count:
        summary += f"\n受报告条目上限限制，仅展示前 {len(visible_matches)} 类，另有 {hidden_count} 类未展开。"

    items = []
    for match in visible_matches:
        location_text = "；".join(match["locations"])
        items.append(
            {
                "category": "敏感词/不规范用语",
                "location": location_text,
                "excerpt": "；".join(match["excerpts"]),
                "description": (
                    f"文档中出现词表中的不规范用语“{match['invalid']}”，"
                    f"共 {match['count']} 处。"
                ),
                "impact": "可能不符合公司统一表述、品牌口径或对外发布用语要求。",
                "suggestion": f"建议统一替换为：{match['standard'] or '请按公司词表补充规范用语'}。",
                "type": "issue",
            }
        )
    return {"summary": summary, "items": items}


def build_sensitive_terms_missing_report(
    *,
    candidates: list[Path],
) -> dict:
    candidate_text = "\n".join(f"- {path}" for path in candidates[:6])
    return {
        "summary": (
            "敏感词检查未执行：未配置敏感词表。\n"
            "请配置包含“不规范用语”和“规范用语”两列的本地 Excel/CSV 词表，"
            "推荐使用 instance/sensitive_terms.xlsx。\n"
            f"词表候选路径：\n{candidate_text}"
        ),
        "items": [],
    }


def build_sensitive_terms_invalid_report(*, source_path: Path, error: str) -> dict:
    return {
        "summary": (
            "敏感词检查未执行：敏感词表读取失败。\n"
            f"词表文件：{source_path}\n"
            f"原因：{error or '敏感词表无法读取。'}\n"
            "请确认词表格式为 xlsx、xlsm、xls 或 csv，"
            "并包含“不规范用语”和“规范用语”两列。"
        ),
        "items": [],
    }


def format_sensitive_terms_report(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)


def _rules_from_rows(rows, sheet_name: str):
    header = None
    for row_number, row in enumerate(rows, start=1):
        values = list(row or [])
        if header is None:
            header = _header_mapping(values)
            continue
        invalid = row_cell(values, header["invalid"])
        standard = row_cell(values, header["standard"])
        if invalid:
            yield SensitiveTermRule(
                invalid=invalid,
                standard=standard,
                sheet=sheet_name,
                row_number=row_number,
            )


def _header_mapping(row: list) -> dict | None:
    invalid_index = None
    standard_index = None
    for index, value in enumerate(row):
        kind = _header_kind(value)
        if kind == "invalid" and invalid_index is None:
            invalid_index = index
        if kind == "standard" and standard_index is None:
            standard_index = index
    if invalid_index is None or standard_index is None:
        return None
    return {"invalid": invalid_index, "standard": standard_index}


def _header_kind(value) -> str:
    text = compact_header(value)
    if not text:
        return ""
    if text in _INVALID_HEADER_NAMES or text.startswith("不规范"):
        return "invalid"
    if text in _STANDARD_HEADER_NAMES:
        return "standard"
    if "规范用语" in text and "不规范" not in text:
        return "standard"
    if "标准用语" in text or "推荐用语" in text or "建议用语" in text:
        return "standard"
    return ""


def _dedupe_rules(rules) -> list[SensitiveTermRule]:
    result = []
    seen = set()
    for rule in rules:
        key = (rule.invalid, rule.standard)
        if not rule.invalid or key in seen:
            continue
        seen.add(key)
        result.append(rule)
    return result


def _find_sensitive_term_matches(
    document_text: str, rules: list[SensitiveTermRule], limit: int
) -> list[dict]:
    text = str(document_text or "")
    matches = []
    for rule in rules:
        term = rule.invalid
        first = text.find(term) if term else -1
        if first < 0:
            continue
        matches.append(
            {
                "invalid": term,
                "standard": rule.standard,
                "count": text.count(term, first),
                "first_position": first,
            }
        )
    if not matches:
        return []
    matches.sort(key=lambda item: (item["first_position"], item["invalid"]))
    document_index = DocumentLocationIndex(text)
    for item in matches[:limit]:
        term = item["invalid"]
        samples = [item["first_position"]]
        for _ in range(1, min(TERM_LOCATIONS_PER_ISSUE, item["count"])):
            samples.append(text.find(term, samples[-1] + len(term)))
        item["locations"] = [
            document_index.location_for(position, term) for position in samples
        ]
        item["excerpts"] = [
            excerpt_for(text, position, len(term)) for position in samples
        ]
    return matches
