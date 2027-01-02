"""常用词和敏感词共享词表查找、工作表读取和单元格归一化。"""

import csv
import re
from pathlib import Path


def term_file_candidates(
    filenames,
    *,
    root_dir: Path,
    instance_dir: Path,
    configured_path: str | Path | None = None,
) -> list[Path]:
    candidates = [root_dir / configured_path] if configured_path else []
    candidates.extend(
        folder / name
        for folder in (instance_dir, root_dir / "data")
        for name in filenames
    )
    return list(dict.fromkeys(candidates))


def read_term_rules(path: Path, rules_from_rows, dedupe, label: str):
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            return dedupe(
                rule
                for sheet in workbook.worksheets
                for rule in rules_from_rows(
                    sheet.iter_rows(values_only=True), sheet.title
                )
            )
        finally:
            workbook.close()
    if suffix == ".xls":
        import xlrd

        workbook = xlrd.open_workbook(str(path), on_demand=True)
        try:
            return dedupe(
                rule
                for sheet in workbook.sheets()
                for rule in rules_from_rows(
                    (sheet.row_values(i) for i in range(sheet.nrows)), sheet.name
                )
            )
        finally:
            workbook.release_resources()
    if suffix == ".csv":
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                with path.open("r", encoding=encoding, newline="") as stream:
                    return dedupe(rules_from_rows(csv.reader(stream), "CSV"))
            except UnicodeDecodeError:
                continue
        raise ValueError("无法识别 CSV 编码，请使用 UTF-8 或 GB18030。")
    raise ValueError(f"{label}仅支持 xlsx、xlsm、xls、csv 格式。")


def compact_header(value) -> str:
    return re.sub(r"[\s:：*＊（）()【】\[\]<>《》]+", "", cell_text(value))


def row_cell(row: list, index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return cell_text(row[index])


def cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()
