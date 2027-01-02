import io
import logging

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from app.contracts.check_profiles import task_check_profile
from app.contracts.records import row_value
from app.contracts.task_types import (
    DOCUMENT_TASK_TYPE,
    VIDEO_TASK_TYPE,
    task_document_groups,
    task_type_label,
)
from app.reporting.constants import (
    REPORT_ACCEPTANCE_LABEL,
    REPORT_ACCEPTANCE_STATUSES,
    REPORT_EXPORT_ITEM_ID_HEADER,
    REPORT_EXPORT_RESULT_CODE_HEADER,
    REPORT_EXPORT_SHEET_NAME,
    REPORT_IMPORT_MAX_ROWS,
    REPORT_ITEM_FIELDS,
    REPORT_ITEM_TYPE_LABEL,
    REPORT_REJECTION_REASON_LABEL,
    REPORT_REJECTION_REASONS,
    REPORT_TOTAL_EXPORT_ROWS,
    ReportExcelImportError,
)
from app.reporting.items import (
    _raw_task_results,
    _report_item_totals,
    _result_report_items,
)
from app.reporting.review_state import review_context, review_events, saved_review_state
from app.reporting.reviews import (
    ReviewConflict,
    _apply_report_item_review,
    _save_reviewed_results,
    audit_export_rows,
    review_transaction,
)
from app.reporting.service import (
    _prepare_task_results,
    _report_item_fields_for_task,
    _task_results,
)

logger = logging.getLogger(__name__)

REPORT_EXPORT_HEADER_FILL = PatternFill("solid", fgColor="EAF0F8")
REPORT_EXPORT_HEADER_FONT = Font(bold=True)
REPORT_EXPORT_EDITABLE_FILL = PatternFill("solid", fgColor="FFF4CC")


def build_report_workbook(task):
    history = review_events(task["id"])
    review = review_context(task, history=history)
    results = _task_results(task, review=review)
    report_totals = _report_item_totals(results)
    document_groups = task_document_groups(task)
    workbook = Workbook()
    report_sheet = workbook.active
    report_sheet.title = REPORT_EXPORT_SHEET_NAME

    _fill_report_items_sheet(report_sheet, task, results, document_groups)
    _fill_report_totals_sheet(workbook.create_sheet("统计"), report_totals)
    profile = task_check_profile(task)
    if profile:
        config_sheet = workbook.create_sheet("检查方案")
        _append_excel_row(config_sheet, ["方案标识", "方案名称", "提交版本"])
        _append_excel_row(
            config_sheet,
            [profile["id"], profile["name"], profile["revision"] or "原任务规则"],
        )
    audit = workbook.create_sheet("审核记录")
    _append_excel_row(
        audit,
        [
            "记录ID",
            "检查项编码",
            "条目标识",
            "阶段",
            "结论",
            "审核人",
            "人员主体",
            "身份来源",
            "时间",
            "提交来源",
            "对应初审记录",
            "初审不认可原因",
            "初审说明",
            "终审说明",
            "条目版本",
            *[label for _, label in REPORT_ITEM_FIELDS],
        ],
    )
    for row in audit_export_rows(history):
        _append_excel_row(audit, [_excel_cell_text(value) for value in row])
    _style_excel_sheet(audit)
    final_sheet = workbook.create_sheet("初审与终审")
    _append_excel_row(
        final_sheet,
        [
            "检查项",
            "条目标识",
            "问题描述",
            "初审结论",
            "初审人",
            "初审时间",
            "终审状态",
            "终审人",
            "终审时间",
            "终审说明",
        ],
    )
    for result in review["results"]:
        for item in result["report_items"]:
            state = item["review"]
            initial, final = state["initial"] or {}, state["final"] or {}
            _append_excel_row(
                final_sheet,
                [
                    _excel_cell_text(v)
                    for v in [
                        result.get("name"),
                        item["id"],
                        item.get("description"),
                        item["acceptance_label"],
                        initial.get("actor_name"),
                        initial.get("created_at"),
                        state["status_label"],
                        final.get("actor_name"),
                        final.get("created_at"),
                        final.get("note"),
                    ]
                ],
            )
    _style_excel_sheet(final_sheet)
    if any(result.get("round_summary") for result in results):
        sheet = workbook.create_sheet("检查轮次")
        _append_excel_row(sheet, ["检查项", "轮次", "状态", "摘要", "错误", "原始回复"])
        for result in results:
            for entry in result.get("round_results", []):
                _append_excel_row(
                    sheet,
                    [
                        _excel_cell_text(result.get("name")),
                        entry["round"],
                        "完成" if entry.get("status") == "completed" else "失败",
                        _excel_cell_text(entry.get("report", {}).get("summary")),
                        _excel_cell_text(entry.get("error")),
                        _excel_cell_text(entry.get("result")),
                    ],
                )
        _style_excel_sheet(sheet)

    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    output.seek(0)
    return output


def _load_report_excel_reviews(task, payload: bytes, *, actor=None) -> int:
    reviews = _read_excel_reviews(task["id"], payload)
    try:
        with review_transaction(task["id"]) as current:
            if current["status"] not in {"completed", "partial"}:
                raise ReportExcelImportError("任务状态已变化，请刷新后重新导出报告。")
            _apply_excel_reviews(current, reviews, actor)
    except ReviewConflict as exc:
        raise ReportExcelImportError(str(exc)) from exc
    return len(reviews)


def _read_excel_reviews(task_id, payload):
    try:
        workbook = load_workbook(
            io.BytesIO(payload), read_only=True, data_only=False, keep_links=False
        )
    except Exception as exc:
        logger.warning("打开报告回填文件失败 task_id=%s error=%s", task_id, exc)
        raise ReportExcelImportError(
            "无法读取回填文件，请上传系统导出的有效 xlsx 报告。"
        ) from exc

    try:
        if REPORT_EXPORT_SHEET_NAME not in workbook.sheetnames:
            raise ReportExcelImportError(
                f"回填文件缺少“{REPORT_EXPORT_SHEET_NAME}”工作表。"
            )
        return _parse_report_excel_reviews(task_id, workbook[REPORT_EXPORT_SHEET_NAME])
    except ReportExcelImportError:
        raise
    except Exception as exc:
        logger.warning("解析报告回填文件失败 task_id=%s error=%s", task_id, exc)
        raise ReportExcelImportError(
            "无法读取回填文件，请上传系统导出的有效 xlsx 报告。"
        ) from exc
    finally:
        workbook.close()


def _apply_excel_reviews(task, reviews, actor):
    results = _raw_task_results(task)
    targets = _report_excel_item_targets(results)
    history = review_events(task["id"])
    legacy = (
        _legacy_report_excel_item_targets(task, results)
        if any(r["legacy"] for r in reviews)
        else {}
    )
    updates = []
    seen = set()
    for review in reviews:
        number, key = review["row"], review["key"]
        if review["legacy"]:
            matches = legacy.get(key, [])
            if len(matches) != 1:
                raise ReportExcelImportError(
                    f"第 {number} 行无法唯一匹配当前报告条目，请重新导出报告后标注。"
                )
            key = matches[0]
        if key not in targets:
            raise ReportExcelImportError(
                f"第 {number} 行报告条目不存在或已发生变化，请重新导出报告。"
            )
        if key in seen:
            raise ReportExcelImportError(
                f"第 {number} 行与前面的行重复指向同一报告条目。"
            )
        seen.add(key)
        result, item = targets[key]
        state = saved_review_state(result, item, history.get(key, []))
        if review["token"] is not None and review["token"] != state["token"]:
            raise ReportExcelImportError(
                f"第 {number} 行报告或审核记录已更新，请重新导出后回填。"
            )
        if state["initial"] and state["status"] != "returned":
            saved = state["initial"]["acceptance"]
            if all(
                saved[k] == review[k]
                for k in ("acceptance_status", "rejection_reason", "rejection_note")
            ):
                continue
        updates.append((result, item, review))

    for result, item, review in updates:
        _apply_report_item_review(
            task=task,
            result=result,
            item=item,
            acceptance_status=review["acceptance_status"],
            rejection_reason=review["rejection_reason"],
            rejection_note=review["rejection_note"],
            actor=actor,
            channel="excel",
        )
    if updates:
        _save_reviewed_results(task, results)


def _parse_report_excel_reviews(task_id, sheet) -> list[dict]:
    limit_message = f"回填文件最多允许 {REPORT_IMPORT_MAX_ROWS} 行报告条目。"
    if sheet.max_row is not None and sheet.max_row > REPORT_IMPORT_MAX_ROWS + 1:
        raise ReportExcelImportError(limit_message)
    sheet.reset_dimensions()
    rows = sheet.iter_rows(values_only=True)
    header_row = next(rows, ())
    columns = {}
    for index, value in enumerate(header_row):
        header = _excel_import_text(value)
        if not header:
            continue
        if header in columns:
            raise ReportExcelImportError(
                f"“{REPORT_EXPORT_SHEET_NAME}”工作表存在重复列“{header}”。"
            )
        columns[header] = index

    for required_header in ("任务ID",):
        if required_header not in columns:
            raise ReportExcelImportError(f"回填文件缺少“{required_header}”列。")
    acceptance_header = next(
        (label for label in (REPORT_ACCEPTANCE_LABEL, "是否接纳") if label in columns),
        None,
    )
    if acceptance_header is None:
        raise ReportExcelImportError(f"回填文件缺少“{REPORT_ACCEPTANCE_LABEL}”列。")
    rejection_header = next(
        (
            label
            for label in (REPORT_REJECTION_REASON_LABEL, "不接纳原因")
            if label in columns
        ),
        REPORT_REJECTION_REASON_LABEL,
    )

    metadata_headers = (REPORT_EXPORT_RESULT_CODE_HEADER, REPORT_EXPORT_ITEM_ID_HEADER)
    has_metadata = all(header in columns for header in metadata_headers)
    if any(header in columns for header in metadata_headers) and not has_metadata:
        raise ReportExcelImportError("回填文件的隐藏条目标识列不完整，请重新导出报告。")
    if not has_metadata and not all(header in columns for header in ("检查项", "条目")):
        raise ReportExcelImportError("回填文件缺少条目标识列，无法匹配报告条目。")

    acceptance_values = {
        **{code: code for code in REPORT_ACCEPTANCE_STATUSES},
        **{label: code for code, label in REPORT_ACCEPTANCE_STATUSES.items()},
        "接纳": "accepted",
        "不接纳": "rejected",
    }
    rejection_values = {
        **{code: code for code in REPORT_REJECTION_REASONS},
        **{label: code for code, label in REPORT_REJECTION_REASONS.items()},
    }

    reviews = []
    for row_number, row in enumerate(rows, start=2):
        if row_number > REPORT_IMPORT_MAX_ROWS + 1:
            raise ReportExcelImportError(limit_message)
        item_marker = _excel_import_text(_excel_row_value(row, columns, "条目"))
        metadata_item_id = _excel_import_text(
            _excel_row_value(row, columns, REPORT_EXPORT_ITEM_ID_HEADER)
        )
        if not item_marker and not metadata_item_id:
            continue

        acceptance_text = _excel_import_text(
            _excel_row_value(row, columns, acceptance_header)
        )
        if not acceptance_text:
            continue
        acceptance_status = acceptance_values.get(acceptance_text)
        if acceptance_status is None:
            raise ReportExcelImportError(
                f"第 {row_number} 行“{REPORT_ACCEPTANCE_LABEL}”无效，请选择未确认、认可或不认可。"
            )

        row_task_id = _excel_import_task_id(_excel_row_value(row, columns, "任务ID"))
        if row_task_id != str(task_id):
            raise ReportExcelImportError(f"第 {row_number} 行任务ID与当前报告不一致。")

        if has_metadata:
            result_code = _excel_import_text(
                _excel_row_value(row, columns, REPORT_EXPORT_RESULT_CODE_HEADER)
            )
            item_id = metadata_item_id
            if not result_code or not item_id:
                raise ReportExcelImportError(
                    f"第 {row_number} 行条目标识缺失，请重新导出报告。"
                )
            target_key = (result_code, item_id)
        else:
            result_name = _excel_import_text(_excel_row_value(row, columns, "检查项"))
            target_key = (result_name, item_marker)

        token = None
        if "审核版本（请勿修改）" in columns:
            token = _excel_import_text(
                _excel_row_value(row, columns, "审核版本（请勿修改）")
            )
        rejection_reason = ""
        rejection_note = ""
        if acceptance_status == "rejected":
            reason_text = _excel_import_text(
                _excel_row_value(row, columns, rejection_header)
            )
            if not reason_text:
                raise ReportExcelImportError(
                    f"第 {row_number} 行选择不认可时必须填写“{REPORT_REJECTION_REASON_LABEL}”。"
                )
            rejection_reason = rejection_values.get(reason_text, "")
            if not rejection_reason:
                raise ReportExcelImportError(
                    f"第 {row_number} 行“{REPORT_REJECTION_REASON_LABEL}”无效。"
                )
            rejection_note = _excel_import_text(
                _excel_row_value(row, columns, "人工原因")
            )
            if rejection_reason == "other" and not rejection_note:
                raise ReportExcelImportError(
                    f"第 {row_number} 行选择其他原因时必须填写人工原因。"
                )

        reviews.append(
            {
                "row": row_number,
                "key": target_key,
                "legacy": not has_metadata,
                "token": token,
                "acceptance_status": acceptance_status,
                "rejection_reason": rejection_reason,
                "rejection_note": rejection_note,
            }
        )

    if not reviews:
        raise ReportExcelImportError("回填文件中没有可识别的报告标注。")
    return reviews


def _report_excel_item_targets(
    results: list[dict],
) -> dict[tuple[str, str], tuple[dict, dict]]:
    targets = {}
    for result in results:
        result_code = str(result.get("code") or "")
        for item in _result_report_items(result):
            targets[(result_code, item["id"])] = (result, item)
    return targets


def _legacy_report_excel_item_targets(
    task, results: list[dict]
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    prepared = _prepare_task_results(
        results,
        task_type=task["task_type"] or DOCUMENT_TASK_TYPE,
        task_id=task["id"],
    )
    targets = {}
    for result in prepared:
        result_name = str(result.get("name") or "").strip()
        result_code = str(result.get("code") or "")
        for item in result.get("report_items") or []:
            key = (result_name, f"条目 {item.get('index')}")
            targets.setdefault(key, []).append((result_code, str(item.get("id") or "")))
    return targets


def _excel_row_value(row: tuple, columns: dict[str, int], header: str):
    index = columns.get(header)
    if index is None or index >= len(row):
        return None
    return row[index]


def _excel_import_text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _excel_import_task_id(value) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return _excel_import_text(value)


def _fill_report_items_sheet(
    sheet, task, results: list[dict], document_groups: list[dict]
) -> None:
    report_item_fields = _report_item_fields_for_task(task["task_type"])
    round_headers = (
        ["检查轮次", "发现轮次"]
        if any(result.get("round_summary") for result in results)
        else []
    )
    headers = [
        "任务ID",
        "任务类型",
        "文件名称",
        "检查项",
        "条目",
        *[label for _, label in report_item_fields],
        *round_headers,
        REPORT_ITEM_TYPE_LABEL,
        REPORT_ACCEPTANCE_LABEL,
        REPORT_REJECTION_REASON_LABEL,
        "人工原因",
        REPORT_EXPORT_RESULT_CODE_HEADER,
        REPORT_EXPORT_ITEM_ID_HEADER,
        "审核版本（请勿修改）",
    ]
    _append_excel_row(sheet, headers)
    context = _excel_task_context(task, document_groups)
    for result in results:
        rounds = result.get("round_summary", {})
        round_label = (
            f"完成 {rounds['completed']}/{rounds['planned']} 轮，失败 {rounds['failed']} 轮"
            if rounds
            else ""
        )
        report_items = result.get("report_items") or []
        if not report_items:
            _append_excel_row(
                sheet,
                [
                    *context,
                    _excel_cell_text(result.get("name")),
                    "",
                    *["" for _ in report_item_fields],
                    *([round_label, ""] if round_headers else []),
                    "未拆分",
                    "",
                    "",
                    "",
                    _excel_cell_text(result.get("code")),
                    "",
                ],
            )
            continue
        for item in report_items:
            _append_excel_row(
                sheet,
                [
                    *context,
                    _excel_cell_text(result.get("name")),
                    f"条目 {item.get('index')}",
                    *[
                        _excel_report_item_field(item, field, task["task_type"])
                        for field, _ in report_item_fields
                    ],
                    *(
                        [
                            round_label,
                            "、".join(
                                str(number) for number in item.get("source_rounds", [])
                            ),
                        ]
                        if round_headers
                        else []
                    ),
                    _excel_cell_text(item.get("type_label")),
                    _excel_cell_text(item.get("acceptance_label")),
                    _excel_cell_text(item.get("rejection_reason_label"))
                    if item.get("acceptance_status") == "rejected"
                    else "",
                    _excel_cell_text(item.get("rejection_note"))
                    if item.get("acceptance_status") == "rejected"
                    else "",
                    _excel_cell_text(result.get("code")),
                    _excel_cell_text(item.get("id")),
                    _excel_cell_text(item.get("review", {}).get("token")),
                ],
            )
    _style_excel_sheet(sheet)
    _configure_report_review_sheet(sheet, headers)


def _excel_report_item_field(item: dict, field: str, task_type: str | None):
    value = _excel_cell_text(item.get("summary_fields", {}).get(field, item.get(field)))
    if (task_type or DOCUMENT_TASK_TYPE) != VIDEO_TASK_TYPE or field != "excerpt":
        return value
    evidence_lines = []
    for ref in item.get("evidence_refs") or []:
        position = str(ref.get("position") or "").strip()
        filename = str(ref.get("filename") or "").strip()
        label = position
        if filename:
            label = f"{label}（{filename}）" if label else filename
        if label and label not in evidence_lines:
            evidence_lines.append(label)
    if not evidence_lines:
        return value
    evidence_text = "关键帧：" + "、".join(evidence_lines)
    return f"{value}\n{evidence_text}" if value else evidence_text


def _configure_report_review_sheet(sheet, headers: list[str]) -> None:
    columns = {header: index + 1 for index, header in enumerate(headers)}
    last_row = max(sheet.max_row, 2)
    validation_choices = (
        (REPORT_ACCEPTANCE_LABEL, tuple(REPORT_ACCEPTANCE_STATUSES.values())),
        (REPORT_REJECTION_REASON_LABEL, tuple(REPORT_REJECTION_REASONS.values())),
    )
    for header, choices in validation_choices:
        column = columns[header]
        column_letter = get_column_letter(column)
        validation = DataValidation(
            type="list",
            formula1=f'"{",".join(choices)}"',
            allow_blank=header == REPORT_REJECTION_REASON_LABEL,
        )
        validation.error = f"请从下拉列表中选择有效的{header}。"
        validation.errorTitle = "标注值无效"
        validation.prompt = f"请选择{header}。"
        validation.promptTitle = "报告标注"
        validation.showErrorMessage = True
        validation.showInputMessage = True
        sheet.add_data_validation(validation)
        validation.add(f"{column_letter}2:{column_letter}{last_row}")
        for row in range(2, sheet.max_row + 1):
            sheet.cell(row=row, column=column).fill = REPORT_EXPORT_EDITABLE_FILL

    for header in (
        REPORT_EXPORT_RESULT_CODE_HEADER,
        REPORT_EXPORT_ITEM_ID_HEADER,
        "审核版本（请勿修改）",
    ):
        sheet.column_dimensions[get_column_letter(columns[header])].hidden = True
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{sheet.max_row}"


def _fill_report_totals_sheet(sheet, report_totals: dict) -> None:
    _append_excel_row(sheet, ["指标", "值"])
    for label, key in REPORT_TOTAL_EXPORT_ROWS:
        _append_excel_row(sheet, [label, report_totals.get(key, 0)])
    _style_excel_sheet(sheet)


def _excel_task_context(task, document_groups: list[dict]) -> list:
    return [
        row_value(task, "id", ""),
        task_type_label(row_value(task, "task_type", DOCUMENT_TASK_TYPE)),
        _excel_document_names(task, document_groups),
    ]


def _excel_document_names(task, document_groups: list[dict]) -> str:
    names = []
    for group in document_groups:
        for file in group.get("files", []):
            name = str(file.get("original_filename") or "").strip()
            if name:
                names.append(name)
    if names:
        return "\n".join(names)
    return _excel_cell_text(row_value(task, "original_filename", ""))


def _append_excel_row(sheet, values) -> None:
    """以文本保存模型回复、文件名和用户输入，保留数值类型。"""
    row = []
    for value in values:
        if isinstance(value, str):
            cell = Cell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value))
            cell.data_type = "s"
            row.append(cell)
        else:
            row.append(value)
    sheet.append(row)


def _excel_cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return value
    return str(value).strip()


def _style_excel_sheet(sheet) -> None:
    sheet.freeze_panes = "A2"
    alignment = Alignment(vertical="top", wrap_text=True)
    for cell in sheet[1]:
        cell.font = REPORT_EXPORT_HEADER_FONT
        cell.fill = REPORT_EXPORT_HEADER_FILL
        cell.alignment = alignment
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = alignment
    for column_cells in sheet.columns:
        width = max(len(str(cell.value or "")) for cell in column_cells[:200]) + 2
        sheet.column_dimensions[get_column_letter(column_cells[0].column)].width = min(
            max(width, 10), 60
        )
