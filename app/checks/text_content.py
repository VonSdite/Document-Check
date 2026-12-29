import html
import re
from bisect import bisect_right
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from itertools import chain

_METADATA_RE = re.compile(
    r"(?m)^file:[^\r\n]*|^#\s*工作表：[^\r\n]*"
    r"|\[第\d+页\]"
    r"|\[PDF结构化表格\s+[^\]\r\n]+\]"
    r"|\[(?:空单元格|非文本图形或图标|未能可靠还原的单元格)\]"
    r"|\[合并覆盖[^\]\r\n]*\]"
)
_LINK_ANNOTATIONS_RE = re.compile(r"(?ms)^\[超链接\].*?(?=^\[第\d+页\]|\Z)")
_LINK_TARGET_RE = re.compile(r"（超链接：[^）\r\n]*）")
_URL_CHARACTER = r"[^\s<>\"'\[\]（），。；！？、]"
_URL_RE = re.compile(
    r"(?<![A-Za-z0-9_@])(?:"
    r"(?:[A-Za-z][A-Za-z0-9+.-]{1,20}[ \t]*[:：][ \t]*[/／][ \t]*[/／][ \t]*|www\.)"
    rf"{_URL_CHARACTER}+|"
    r"(?:[A-Za-z0-9][A-Za-z0-9-]{0,62}\.)+[A-Za-z]{2,63}(?![A-Za-z0-9_-])"
    rf"(?::\d{{1,5}})?(?:[/／?#]{_URL_CHARACTER}*)?)",
    re.IGNORECASE,
)
_URL_GAP_RE = re.compile(r"[ \t]*(?:\r?\n[ \t]*)?")
_URL_FRAGMENT_RE = re.compile(r"[A-Za-z0-9_~!$&()*+,;=:@%/?#.\-]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PATH_RE = re.compile(
    r"(?<![\w])(?:[A-Za-z]:[\\/]|\.{1,2}[\\/]|~/|/)"
    r"[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*"
    r"|\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){2,}\b"
    r"|\b[A-Za-z0-9_.-]+[\\/][A-Za-z0-9_-]+\.[A-Za-z0-9_.-]+\b"
)
_MARKDOWN_TARGET_RE = re.compile(r"(?<=\])\([^\r\n()]*\)")
_MARKDOWN_REFERENCE_RE = re.compile(r"(?m)^ {0,3}\[[^\]\r\n]+\]:[^\r\n]*")
_FENCE_START_RE = re.compile(r"(?m)^ {0,3}(?P<fence>`{3,}|~{3,})[^\r\n]*(?:\r?\n|$)")
_INLINE_CODE_RE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?:(?!\r?\n[ \t]*\r?\n).)*?"
    r"(?<!`)(?P=ticks)(?!`)",
    re.DOTALL,
)
_BLOCK_TAGS = {
    "br",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "li",
    "ol",
    "p",
    "table",
    "td",
    "th",
    "tr",
    "ul",
}
_IGNORED_TAGS = {"script", "style", "noscript", "pre", "code"}


@dataclass(frozen=True)
class _ContentSegment:
    start: int
    end: int
    source_start: int
    source_end: int


@dataclass(frozen=True)
class DocumentBodyView:
    """正文及其到原始提取文本的区间映射。"""

    source: str
    text: str
    _segments: tuple[_ContentSegment, ...]
    _starts: tuple[int, ...]

    def source_span(self, start: int, end: int) -> tuple[int, int]:
        return self._source_boundary(start), self._source_boundary(end, ending=True)

    def _source_boundary(self, position: int, *, ending: bool = False) -> int:
        index = bisect_right(self._starts, position - int(ending)) - 1
        segment = self._segments[index]
        if segment.end - segment.start == segment.source_end - segment.source_start:
            return segment.source_start + position - segment.start
        return segment.source_end if ending else segment.source_start


def mask_pdf_link_annotations(text: str) -> str:
    """用空格覆盖 PDF 页尾的多行超链接注释，保留原始字符位置和换行。"""
    return _LINK_ANNOTATIONS_RE.sub(lambda match: _blank_text(match[0]), text)


def document_body_view(text: str) -> DocumentBodyView:
    source = str(text or "")
    edits = []
    for pattern in (
        _METADATA_RE,
        _LINK_ANNOTATIONS_RE,
        _LINK_TARGET_RE,
        _EMAIL_RE,
        _PATH_RE,
        _MARKDOWN_TARGET_RE,
        _MARKDOWN_REFERENCE_RE,
    ):
        edits.extend(
            (match.start(), match.end(), _blank_text(match.group(0)))
            for match in pattern.finditer(source)
        )
    for start, end in chain(_url_spans(source), _code_spans(source)):
        edits.append((start, end, _blank_text(source[start:end])))
    if "<" in source or "&" in source:
        parser = _BodyMarkupParser(source)
        parser.feed(source)
        parser.close()
        edits.extend(parser.edits)
    body = _project_body(source, edits)
    value = _blank_spans(body.text, _url_spans(body.text))
    for pattern in (_EMAIL_RE, _PATH_RE):
        value = pattern.sub(lambda match: _blank_text(match.group(0)), value)
    return replace(body, text=value)


def _url_spans(text: str):
    """标识网址和由路径分隔符连接的抽取换行片段。"""
    previous_end = 0
    line_end = line_content_end = -1
    for match in _URL_RE.finditer(text):
        if match.start() < previous_end:
            continue
        end = match.end()
        while gap := _URL_GAP_RE.match(text, end):
            if gap.end() == end:
                break
            fragment = _URL_FRAGMENT_RE.match(text, gap.end())
            if not fragment:
                break
            value = fragment.group()
            if value.strip("#") == "":
                break
            connects = text[end - 1] in "/／-_?&=#%" or value[0] in "/?#&"
            if not connects:
                break
            path_fragment = any(char in value for char in "/?&=#%")
            fragment_end = fragment.end()
            if not path_fragment:
                # 候选按原文顺序出现，同一行按需复用正文结束位置。
                if fragment_end > line_end:
                    line_end = text.find("\n", fragment_end)
                    if line_end < 0:
                        line_end = len(text)
                    line_content_end = line_end
                    while (
                        line_content_end > fragment_end
                        and text[line_content_end - 1].isspace()
                    ):
                        line_content_end -= 1
                if fragment_end < line_content_end:
                    break
            end = fragment_end
        previous_end = end
        yield match.start(), end


def _code_spans(text: str):
    blocks = list(_fenced_code_spans(text))
    yield from blocks
    # 行内代码在围栏之外识别，避免不同代码块之间的正文被反引号连接。
    for match in _INLINE_CODE_RE.finditer(_blank_spans(text, blocks)):
        yield match.start(), match.end()


def _fenced_code_spans(text: str):
    position = 0
    while opening := _FENCE_START_RE.search(text, position):
        fence = opening.group("fence")
        closing = re.compile(
            rf"(?m)^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*(?=\r?$)"
        ).search(text, opening.end())
        end = closing.end() if closing else len(text)
        yield opening.start(), end
        position = end


def _blank_spans(text: str, spans) -> str:
    parts = []
    position = 0
    for start, end in spans:
        parts.extend((text[position:start], _blank_text(text[start:end])))
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _blank_text(value: str) -> str:
    return re.sub(r"[^\r\n]", " ", value)


def _project_body(source: str, edits: list[tuple[int, int, str]]) -> DocumentBodyView:
    parts = []
    segments = []
    output_position = 0
    source_position = 0

    def append(value: str, start: int, end: int) -> None:
        nonlocal output_position
        if value:
            parts.append(value)
            segments.append(
                _ContentSegment(
                    output_position, output_position + len(value), start, end
                )
            )
            output_position += len(value)

    for start, end, replacement in sorted(edits, key=lambda edit: (edit[0], -edit[1])):
        if start < source_position:
            continue
        append(source[source_position:start], source_position, start)
        append(replacement, start, end)
        source_position = end
    append(source[source_position:], source_position, len(source))
    return DocumentBodyView(
        source,
        "".join(parts),
        tuple(segments),
        tuple(segment.start for segment in segments),
    )


class _BodyMarkupParser(HTMLParser):
    def __init__(self, source: str):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.line_starts = [0] + [match.end() for match in re.finditer(r"\n", source)]
        self.edits = []
        self.ignored_tag = ""
        self.ignored_start = 0
        self.ignored_depth = 0

    def _position(self) -> int:
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list) -> None:
        start = self._position()
        end = start + len(self.get_starttag_text())
        self.edits.append((start, end, "\n" if tag in _BLOCK_TAGS else ""))
        if self.ignored_tag:
            if tag == self.ignored_tag:
                self.ignored_depth += 1
            return
        attributes = dict(attrs)
        if tag in _IGNORED_TAGS or (
            tag in {"td", "th"}
            and any(
                attribute in attributes
                for attribute in (
                    "data-inherited-from",
                    "data-empty",
                    "data-non-text",
                    "data-unresolved",
                )
            )
        ):
            self.ignored_tag = tag
            self.ignored_start = start
            self.ignored_depth = 1

    def handle_endtag(self, tag: str) -> None:
        start = self._position()
        end = self.source.find(">", start) + 1
        self.edits.append((start, end, "\n" if tag in _BLOCK_TAGS else ""))
        if tag == self.ignored_tag:
            self.ignored_depth -= 1
            if not self.ignored_depth:
                self.edits.append(
                    (
                        self.ignored_start,
                        end,
                        _blank_text(self.source[self.ignored_start : end]),
                    )
                )
                self.ignored_tag = ""

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        start = self._position()
        self.edits.append(
            (
                start,
                start + len(self.get_starttag_text()),
                "\n" if tag in _BLOCK_TAGS else "",
            )
        )

    def handle_comment(self, data: str) -> None:
        start = self._position()
        delimiter = "-->" if self.source.startswith("<!--", start) else ">"
        closing = self.source.find(delimiter, start)
        end = len(self.source) if closing < 0 else closing + len(delimiter)
        self.edits.append((start, end, ""))

    def handle_decl(self, decl: str) -> None:
        start = self._position()
        self.edits.append((start, self.source.find(">", start) + 1, ""))

    def handle_pi(self, data: str) -> None:
        start = self._position()
        self.edits.append((start, self.source.find(">", start) + 1, ""))

    def handle_entityref(self, name: str) -> None:
        self._decode_reference("&" + name)

    def handle_charref(self, name: str) -> None:
        self._decode_reference("&#" + name)

    def _decode_reference(self, value: str) -> None:
        start = self._position()
        if self.source.startswith(value + ";", start):
            value += ";"
        self.edits.append((start, start + len(value), html.unescape(value)))

    def close(self) -> None:
        super().close()
        if self.ignored_tag:
            self.edits.append(
                (
                    self.ignored_start,
                    len(self.source),
                    _blank_text(self.source[self.ignored_start :]),
                )
            )
