import heapq
import re
import xml.etree.ElementTree as ET
import zipfile
from itertools import chain
from pathlib import Path

import xlrd
from openpyxl import load_workbook
from openpyxl.utils.cell import get_column_letter, range_boundaries
from openpyxl.worksheet._reader import FORMULA_TAG, WorkSheetParser

from app.documents.extraction.common import (
    _clean_hyperlink_target,
    _format_hyperlink_text,
    _record_hyperlink,
    check_extraction_canceled,
)

_SPREADSHEETML_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

_OFFICE_RELATIONSHIP_NAMESPACE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
)


def _extract_openpyxl_workbook(
    path: Path,
    extracted_hyperlinks: list[dict] | None = None,
    *,
    cancel_event=None,
) -> str:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        check_extraction_canceled(cancel_event)
        try:
            hyperlinks = _extract_xlsx_hyperlinks(
                path, workbook, cancel_event=cancel_event
            )
        except (ET.ParseError, KeyError, OSError, zipfile.BadZipFile):
            hyperlinks = {}
        parts = []
        workbook_titles = {name.casefold() for name in workbook.sheetnames}
        for sheet in workbook.worksheets:
            check_extraction_canceled(cancel_event)
            ranges, range_links = hyperlinks.get(sheet.title, ([], []))
            rows = _openpyxl_sheet_rows_text(
                sheet,
                ranges,
                extracted_hyperlinks,
                workbook_titles,
                cancel_event=cancel_event,
            )
            for reference, target, label in range_links:
                rows.append(
                    _format_hyperlink_text(
                        f"链接区域 {reference} {label}".strip(), target
                    )
                )
                _record_hyperlink(
                    extracted_hyperlinks,
                    label,
                    target,
                    f"工作表“{sheet.title}”!{reference}",
                    internal_target_exists=_spreadsheet_internal_target_exists(
                        target, workbook_titles
                    )
                    if target.startswith("#")
                    else None,
                )
            if rows:
                parts.append(f"# 工作表：{sheet.title}\n" + "\n".join(rows))
        return "\n\n".join(parts)
    finally:
        workbook.close()


def _extract_xls(
    path: Path, hyperlinks: list[dict] | None = None, *, cancel_event=None
) -> str:
    workbook = xlrd.open_workbook(str(path), on_demand=True)
    try:
        parts = []
        workbook_titles = {name.casefold() for name in workbook.sheet_names()}
        for sheet_index in range(workbook.nsheets):
            sheet = workbook.sheet_by_index(sheet_index)
            rows = []
            for row_index in range(sheet.nrows):
                check_extraction_canceled(cancel_event)
                values = []
                for column_index in range(sheet.ncols):
                    value = sheet.cell_value(row_index, column_index)
                    hyperlink = sheet.hyperlink_map.get((row_index, column_index))
                    if hyperlink is not None:
                        target = _clean_hyperlink_target(hyperlink.url_or_path)
                        textmark = _clean_hyperlink_target(hyperlink.textmark)
                        if textmark:
                            target = (
                                f"{target}#{textmark}" if target else f"#{textmark}"
                            )
                        label = _spreadsheet_cell_text(value) or hyperlink.desc
                        value = _format_hyperlink_text(label, target)
                        _record_hyperlink(
                            hyperlinks,
                            label,
                            target,
                            (
                                f"工作表“{sheet.name}”!"
                                f"{get_column_letter(column_index + 1)}{row_index + 1}"
                            ),
                            internal_target_exists=(
                                _spreadsheet_internal_target_exists(
                                    target,
                                    workbook_titles,
                                )
                                if target.startswith("#")
                                else None
                            ),
                        )
                    values.append(value)
                row_text = _spreadsheet_row_text(values)
                if row_text:
                    rows.append(row_text)
            workbook.unload_sheet(sheet_index)
            if rows:
                parts.append(f"# 工作表：{sheet.name}\n" + "\n".join(rows))
        return "\n\n".join(parts)
    finally:
        workbook.release_resources()


class _WorksheetValuesAndFormulas(WorkSheetParser):
    """在同一单元格解析中保留缓存值与公式，使用 openpyxl 的类型和共享公式规则。"""

    def parse_cell(self, element):
        cell = super().parse_cell(element)
        if element.find(FORMULA_TAG) is not None:
            cell["formula"] = self.parse_formula(element)
        return cell


class _WorksheetHyperlinks:
    """按升序行定位活动链接范围，保留 XML 中的声明顺序。"""

    def __init__(self, hyperlinks):
        self.starts = sorted(
            (item[1], index, item) for index, item in enumerate(hyperlinks)
        )
        self.position = 0
        self.active = {}
        self.ends = []

    def for_row(self, row_index):
        while (
            self.position < len(self.starts)
            and self.starts[self.position][0] <= row_index
        ):
            _, index, item = self.starts[self.position]
            self.position += 1
            if item[3] >= row_index:
                self.active[index] = item
                heapq.heappush(self.ends, (item[3], index))
        while self.ends and self.ends[0][0] < row_index:
            _, index = heapq.heappop(self.ends)
            self.active.pop(index, None)
        return _RowHyperlinks(self.active.items())

    def rows_through(self, first_row, last_row):
        """遍历含链接的缺省行与当前数据行，跳过连续空白区域。"""
        row_index = first_row
        while row_index <= last_row:
            row_links = self.for_row(row_index)
            if row_links.last_column or row_index == last_row:
                yield row_index, row_links
            if row_index == last_row:
                break
            if self.active:
                row_index += 1
            elif self.position < len(self.starts):
                row_index = min(last_row, self.starts[self.position][0])
            else:
                row_index = last_row


class _RowHyperlinks:
    """按升序列访问链接，重叠范围使用最先声明的目标。"""

    def __init__(self, hyperlinks):
        self.starts = sorted(
            (item[0], index, item[2], item[4], item[5]) for index, item in hyperlinks
        )
        self.last_column = max((item[2] for item in self.starts), default=0)
        self.position = 0
        self.active = []

    def columns(self, values):
        """按列只处理有内容或链接的位置，重叠链接只展开一次。"""
        if not self.starts:
            return sorted(values)
        columns = set(values)
        through = 0
        for start, _, end, _, _ in self.starts:
            columns.update(range(max(through + 1, start), end + 1))
            through = max(end, through)
        return sorted(columns)

    def at(self, column_index):
        while (
            self.position < len(self.starts)
            and self.starts[self.position][0] <= column_index
        ):
            _, index, end, target, display = self.starts[self.position]
            heapq.heappush(self.active, (index, end, target, display))
            self.position += 1
        while self.active and self.active[0][1] < column_index:
            heapq.heappop(self.active)
        return self.active[0][2:] if self.active else None


def _openpyxl_sheet_rows_text(
    sheet,
    hyperlinks,
    extracted_hyperlinks: list[dict] | None = None,
    workbook_titles: set[str] | None = None,
    *,
    cancel_event=None,
) -> list[str]:
    rows = []
    links = _WorksheetHyperlinks(hyperlinks)
    with sheet._get_source() as source:
        parser = _WorksheetValuesAndFormulas(
            source,
            sheet._shared_strings,
            data_only=True,
            epoch=sheet.parent.epoch,
            date_formats=sheet.parent._date_formats,
            timedelta_formats=sheet.parent._timedelta_formats,
        )
        previous_row = 0
        last_link_row = max((item[3] for item in hyperlinks), default=0)
        for row_index, cells in chain(parser.parse(), [(last_link_row, [])]):
            if row_index <= previous_row:
                continue
            # 缺省行只处理其链接，单元格按实际内容与链接范围展开。
            for index, row_links in links.rows_through(previous_row + 1, row_index):
                check_extraction_canceled(cancel_event)
                values = {}
                formulas = {}
                if index == row_index:
                    for cell in cells:
                        column = cell["column"]
                        value = cell["value"]
                        formula = cell.get("formula")
                        if (
                            value is None
                            and isinstance(formula, str)
                            and formula.startswith("=")
                        ):
                            value = formula
                        if value is not None:
                            values[column] = value
                        else:
                            values.pop(column, None)
                        if formula is not None:
                            formulas[column] = formula
                        else:
                            formulas.pop(column, None)
                output = []
                previous_column = 1
                for column in row_links.columns(values):
                    value = values.get(column)
                    hyperlink = (
                        row_links.at(column)
                        if column <= row_links.last_column
                        else None
                    )
                    target = _xlsx_formula_hyperlink_target(
                        formulas.get(column, value)
                    ) or (hyperlink[0] if hyperlink else "")
                    if target:
                        label = _spreadsheet_cell_text(value) or (
                            hyperlink[1] if hyperlink else ""
                        )
                        value = _format_hyperlink_text(label, target)
                        _record_hyperlink(
                            extracted_hyperlinks,
                            label,
                            target,
                            f"工作表“{sheet.title}”!{get_column_letter(column)}{index}",
                            internal_target_exists=(
                                _spreadsheet_internal_target_exists(
                                    target, workbook_titles or set()
                                )
                                if target.startswith("#")
                                else None
                            ),
                        )
                    cell_text = _spreadsheet_cell_text(value)
                    if cell_text:
                        output.append(" | " * (column - previous_column))
                        output.append(cell_text)
                        previous_column = column
                if output:
                    rows.append("".join(output))
            previous_row = row_index
    return rows


def _extract_xlsx_hyperlinks(
    path: Path, workbook, *, cancel_event=None
) -> dict[str, tuple[list, list]]:
    result = {}
    with zipfile.ZipFile(path) as archive:
        archive_names = set(archive.namelist())
        for sheet in workbook.worksheets:
            sheet_path = str(getattr(sheet, "_worksheet_path", "")).replace("\\", "/")
            if not sheet_path or sheet_path not in archive_names:
                continue
            relationships = _xlsx_sheet_relationships(
                archive,
                archive_names,
                sheet_path,
            )
            links = _SpreadsheetLinks(relationships, cancel_event)
            parser = ET.XMLParser(target=links)
            with archive.open(sheet_path) as source:
                while chunk := source.read(128 * 1024):
                    check_extraction_canceled(cancel_event)
                    parser.feed(chunk)
                parser.close()
            if links.cells or links.ranges:
                result[sheet.title] = links.cells, links.ranges
    return result


class _SpreadsheetLinks:
    """只收集链接声明，整行、整列及超大覆盖区域按一个范围保留。"""

    def __init__(self, relationships, cancel_event):
        self.relationships = relationships
        self.cancel_event = cancel_event
        self.cells = []
        self.ranges = []
        self.expanded_cells = 0

    def start(self, tag, attributes):
        if tag != f"{{{_SPREADSHEETML_NAMESPACE}}}hyperlink":
            return
        check_extraction_canceled(self.cancel_event)
        reference = str(attributes.get("ref") or "").strip()
        relationship = attributes.get(f"{{{_OFFICE_RELATIONSHIP_NAMESPACE}}}id")
        target = _clean_hyperlink_target(self.relationships.get(relationship, ""))
        location = _clean_hyperlink_target(attributes.get("location"))
        if location and "#" not in target:
            target = f"{target}#{location.lstrip('#')}"
        if not reference or not target:
            return
        try:
            bounds = range_boundaries(reference)
        except ValueError:
            return
        left, top, right, bottom = bounds
        label = attributes.get("display") or ""
        if None in bounds:
            if any(value is not None for value in bounds):
                self.ranges.append((reference, target, label))
            return
        if not (1 <= left <= right <= 16384 and 1 <= top <= bottom <= 1048576):
            return
        cells = (right - left + 1) * (bottom - top + 1)
        # 控制空白位置的展开成本，原始单元格独立读取。
        if cells > 1 and (
            self.expanded_cells + cells > 65_536
            or right * (bottom - top + 1) > 1_048_576
        ):
            self.ranges.append((reference, target, label))
            return
        self.expanded_cells += cells
        self.cells.append((*bounds, target, label))


def _xlsx_sheet_relationships(
    archive: zipfile.ZipFile,
    archive_names: set[str],
    sheet_path: str,
) -> dict[str, str]:
    sheet_name = sheet_path.rsplit("/", 1)[-1]
    sheet_dir = sheet_path.rsplit("/", 1)[0]
    relationship_path = f"{sheet_dir}/_rels/{sheet_name}.rels"
    if relationship_path not in archive_names:
        return {}
    relationships = {}
    with archive.open(relationship_path) as source:
        for _event, element in ET.iterparse(source, events=("end",)):
            if element.tag.rsplit("}", 1)[-1] == "Relationship":
                relationship_id = element.get("Id")
                target = _clean_hyperlink_target(element.get("Target"))
                if relationship_id and target:
                    relationships[relationship_id] = target
            element.clear()
    return relationships


def _xlsx_formula_hyperlink_target(formula) -> str:
    if not isinstance(formula, str) or not formula.startswith("="):
        return ""
    match = re.match(
        r'^=HYPERLINK\(\s*"((?:[^"]|"")*)"',
        formula,
        re.IGNORECASE,
    )
    if not match:
        return ""
    return _clean_hyperlink_target(match.group(1).replace('""', '"'))


def _spreadsheet_internal_target_exists(target: str, workbook_titles: set[str]) -> bool:
    location = str(target or "").lstrip("#").strip()
    if not location:
        return False
    sheet_name = location.rsplit("!", 1)[0].strip().strip("'").replace("''", "'")
    if "!" not in location:
        return True
    return sheet_name.casefold() in workbook_titles


def _spreadsheet_row_text(values) -> str:
    cells = [_spreadsheet_cell_text(value) for value in values]
    while cells and not cells[-1]:
        cells.pop()
    return " | ".join(cells)


def _spreadsheet_cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()
