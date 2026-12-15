"""将报告摘录定位到保存的抽取文本，返回可核实的上下文。"""

import re
from array import array
from bisect import bisect_right

from bs4 import BeautifulSoup

MAX_MATCHES = 12
CONTEXT_CHARS = 240
MAX_HIGHLIGHT_CHARS = 1600
_PAGE_RE = re.compile(r"(?m)^\[第(\d+)页\][ \t]*$")
# 数字内部的切分点，包括小数点、版本分隔点和千位逗号的两侧。
_NUMBER_INTERIOR = re.compile(
    r"(?<=\d)(?=\d|[.．]\d|,\d{3}(?!\d))"
    r"|(?<=\d[.．])(?=\d)"
    r"|(?<=\d,)(?=\d{3}(?!\d))"
)
_TABLE_RE = re.compile(
    r"\[PDF结构化表格[^\]\n]*开始[^\]\n]*\]\s*"
    r"(?P<table><table\b.*?</table>)\s*"
    r"\[PDF结构化表格[^\]\n]*结束[^\]\n]*\]",
    re.DOTALL,
)


def locate_source_excerpt(document_text: str, excerpt: str, file_type: str) -> dict:
    """定位原文摘录，区分数字存疑、部分摘录和重复位置。"""
    text = _display_text(document_text, file_type)
    if not text.strip():
        return {
            "status": "unavailable",
            "message": "抽取文本尚未生成或已清理，暂时无法核实原文。",
            "matches": [],
        }
    excerpt = str(excerpt or "").strip()
    if not excerpt:
        return {
            "status": "not_found",
            "message": "这条报告没有可用于定位的原文摘录。",
            "matches": [],
        }
    normalized, positions = _normalized_text(text, file_type == "pdf")
    needle = excerpt.strip(" \t\r\n`\"'“”")
    spans, more, suspected = _find_matches(text, normalized, positions, [needle])
    partial = False
    if not spans:
        fragments = re.findall(r"[“\"]([^”\"\n]{4,})[”\"]|`([^`\n]{4,})`", excerpt)
        probes = [left or right for left, right in fragments]
        if "\n" in excerpt:
            probes.extend(line.strip() for line in excerpt.splitlines())
        probes = list(
            dict.fromkeys(p for p in probes if len(re.sub(r"\s+", "", p)) >= 6)
        )[:12]
        spans, more, suspected = _find_matches(text, normalized, positions, probes)
        partial = bool(spans)
    page_markers = list(_PAGE_RE.finditer(text)) if file_type == "pdf" else []
    page_starts = [match.end() for match in page_markers]
    matches = []
    for start, end in spans:
        first_page = bisect_right(page_starts, start) - 1
        last_page = bisect_right(page_starts, end - 1) - 1
        pages = [
            int(page_markers[index].group(1))
            for index in range(max(0, first_page), last_page + 1)
        ]
        shown_end = min(end, start + MAX_HIGHLIGHT_CHARS)
        matches.append(
            {
                "line": text.count("\n", 0, start) + 1,
                "pages": pages,
                "before": text[max(0, start - CONTEXT_CHARS) : start],
                "highlight": text[start:shown_end],
                "after": text[end : end + CONTEXT_CHARS],
                "highlight_truncated": shown_end < end,
            }
        )
    if not matches:
        message = "未在保存的抽取文本中找到匹配摘录，请下载原文件核实。"
        status = "not_found"
    elif suspected:
        message = "疑似匹配。摘录中的数字或版本号可能被截断或合并，请对照原文人工核实。"
        status = "suspected"
    elif partial:
        message = "仅匹配到摘录中的部分片段，请逐一核实上下文。"
        status = "partial"
    elif len(matches) > 1:
        message = "摘录在多处出现，请结合报告位置选择对应内容。"
        status = "multiple"
    else:
        message = "已找到摘录对应的抽取文本，匹配允许空格和换行差异。"
        status = "matched"
    return {
        "status": status,
        "message": message,
        "matches": matches,
        "more_matches": more,
    }


def _normalized_text(text: str, pdf: bool = False) -> tuple[str, array]:
    excluded = list(_PAGE_RE.finditer(text)) if pdf else []
    parts = []
    positions = array("I")
    start = 0
    for marker in [*excluded, None]:
        end = marker.start() if marker else len(text)
        for match in re.finditer(r"\S+", text[start:end]):
            parts.append(match.group())
            positions.extend(range(start + match.start(), start + match.end()))
        start = marker.end() if marker else len(text)
    return "".join(parts), positions


def _digit_groups(text: str) -> list[str]:
    """保留数字之间的分隔，排除跨页摘录中的页码。"""
    return re.findall(r"\d+", _PAGE_RE.sub("", text))


def _expand_numbers(text: str, start: int, end: int) -> tuple[int, int]:
    while _NUMBER_INTERIOR.match(text, start):
        start -= 1
    while _NUMBER_INTERIOR.match(text, end):
        end += 1
    return start, end


def _find_matches(text: str, normalized: str, positions: array, probes: list[str]):
    spans = set()
    suspected = set()
    for probe in probes:
        needle = re.sub(r"\s+", "", probe)
        if len(needle) < 2:
            continue
        digits = _digit_groups(probe)
        offset = 0
        covered_end = 0
        while (found := normalized.find(needle, offset)) >= 0:
            offset = found + len(needle)
            start, end = positions[found], positions[offset - 1] + 1
            # 在原文上判断边界，保留相邻数字之间的空白和分页。
            if digits and (
                _NUMBER_INTERIOR.match(text, start)
                or _NUMBER_INTERIOR.match(text, end)
                or _digit_groups(text[start:end]) != digits
            ):
                # 存疑位置可能与后面的完整匹配重叠，继续搜索完整匹配。
                offset = found + 1
                if not spans and len(suspected) <= MAX_MATCHES and end > covered_end:
                    # 同一个长数字或版本号内的多个命中只需展开一次。
                    left, covered_end = _expand_numbers(text, start, end)
                    suspected.add((left, covered_end))
                continue
            spans.add((start, end))
            if len(spans) > MAX_MATCHES:
                return sorted(spans)[:MAX_MATCHES], True, False
    ordered = sorted(spans or suspected)
    return (
        ordered[:MAX_MATCHES],
        len(ordered) > MAX_MATCHES,
        not spans and bool(suspected),
    )


def _display_text(text: str, file_type: str) -> str:
    text = str(text or "")
    if text.startswith("file:"):
        text = text.partition("\n")[2].lstrip("\r\n")
    if file_type != "pdf":
        return text

    def table_text(match):
        table = BeautifulSoup(match["table"], "html.parser")
        rows = []
        for row in table.select("tr"):
            values = []
            for cell in row.find_all(["th", "td"], recursive=False):
                value = cell.get_text(" ", strip=True)
                if cell.get("data-inherited-from"):
                    value = f"[合并内容，见 {cell['data-inherited-from']}]"
                values.append(value)
            rows.append(" | ".join(values))
        return "\n".join(rows)

    return _TABLE_RE.sub(table_text, text)
