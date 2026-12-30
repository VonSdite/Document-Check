import json
import unittest
from html import escape
from unittest.mock import patch

from openpyxl import load_workbook

from app.checks.document_release import (
    DOCUMENT_RELEASE_CHECK_CODE,
    DOCUMENT_RELEASE_NO_HISTORY_SUMMARY,
    DOCUMENT_RELEASE_UNVERIFIED_SUMMARY,
    build_document_release_report,
)
from app.checks.revision_history import (
    exclude_revision_history,
    revision_history_sections,
)
from app.persistence.check_item_pool import profile_check_ids, save_profile_check_items
from app.persistence.connection import get_db
from app.persistence.defaults import seed_defaults
from app.reporting.constants import REPORT_STATS_PREPARATION_VERSION
from app.reporting.excel import build_report_workbook
from app.reporting.items import _result_report_items
from app.reporting.reviews import (
    final_review_progress,
    record_initial_review,
    review_report,
)
from app.reporting.service import _prepare_task_results
from app.reporting.statistics import _task_report_stat_rows_for_where
from app.tasks.runner import TaskRunner
from tests import test_document_rounds as rounds


def document(history=None, *, version="05", release_date="2026-01-30"):
    if history is None:
        history = (
            "文档版本 05（2026-01-30）\n更新5.1 安装线缆。\n"
            "文档版本 01（2024-09-20）\n软件版本：SMU V100R023\n"
            "删除8.3.9 旧设置。\n前言\niv\n"
            "[超链接] 除8.3.9 旧设置（超链接：#old-settings）\n"
        )
    return (
        f"file: guide.pdf\n[第1页]\n产品安装指南\n文档版本\n{version}\n"
        f"发布日期\n{release_date}\n[第2页]\n修订记录\n{history}\n"
        "[第3页]\n1 安装\n软件版本：SMU V500R003\n保留当前正文。\n"
    )


def saved_missing_history_report():
    return {
        "summary": "版本号待确认；发布日期待确认。",
        "items": [
            {
                "status": "suggestion",
                "category": "文档发布信息待确认",
                "description": "未识别到具有日期记录的修订记录章节；"
                "封面或最新修订条目的版本号缺失、格式不明确或无法唯一确定；"
                "封面或最新修订条目的发布日期缺失、格式不明确或无法唯一确定。",
                "impact": "当前文本证据不足以完成全部发布信息核对。",
                "suggestion": "核对原文封面和修订记录的版本、日期及行列对应关系。",
            }
        ],
    }


def saved_unverified_report():
    report = saved_missing_history_report()
    report["items"][0]["description"] = (
        "修订记录表格的行列对应关系需要确认；未可靠提取修订记录中的版本和日期。"
    )
    return report


def history_table(rows, *, confidence="high"):
    return (
        f'<table data-confidence="{confidence}">\n'
        "<tr><th>文档版本</th><th>发布日期</th><th>修改说明</th></tr>\n"
        + "\n".join(
            "<tr>" + "".join(f"<td>{escape(value)}</td>" for value in row) + "</tr>"
            for row in rows
        )
        + "\n</table>"
    )


class ReleaseRuleTest(unittest.TestCase):
    def test_absent_history_skips_check_without_findings(self):
        cover = "[第1页]\nVersion 05\nDate 2026-01-30\n"
        for text in (
            "",
            cover,
            cover + "[第2页]\n1 Overview\nBody",
            cover + "[第2页]\n修订记录\n",
            cover
            + "[第2页]\nRevision History\nVersion | Description\n05 | Initial release",
            cover + "[第2页]\nContents\nChange History .... 3\n1 Overview\nBody",
            cover + "[第2页]\nSee Change History for updates.\nVersion 05 (2026-01-30)",
        ):
            with self.subTest(text=text):
                report = build_document_release_report(text)
                self.assertEqual(report["items"], [])
                self.assertEqual(report["comparisons"], {})
                self.assertFalse(report["applicable"])
                self.assertEqual(report["skip_reason"], "missing_history")
                self.assertEqual(report["summary"], DOCUMENT_RELEASE_NO_HISTORY_SUMMARY)

    def test_absent_cover_release_fields_skip_check_without_findings(self):
        history = "修订记录\n文档版本 05（2026-01-30）\n更新说明。"
        for text in (
            history,
            "[第1页]\n" + history,
            "[第1页]\n产品安装指南\n[第2页]\n" + history,
        ):
            with self.subTest(text=text):
                report = build_document_release_report(text)
                self.assertEqual(report["items"], [])
                self.assertFalse(report["applicable"])
                self.assertEqual(report["skip_reason"], "missing_cover")
                self.assertNotIn("待确认", report["summary"])

    def test_ambiguous_cover_fields_are_unverified_without_findings(self):
        text = document().replace(
            "文档版本\n05\n发布日期\n2026-01-30",
            "文档版本 04\n文档版本 05\n发布日期 2026-01-30\n发布日期 2026-02-01",
        )
        report = build_document_release_report(text)
        self.assertTrue(report["applicable"])
        self.assertEqual(report["items"], [])
        self.assertTrue(report["diagnostics"])
        self.assertIn("未完成核对", report["summary"])
        self.assertEqual(report["comparisons"]["version"]["status"], "unverified")

    def test_cover_matches_latest_history_and_retains_evidence(self):
        report = build_document_release_report(document())
        self.assertEqual(report["items"], [])
        self.assertEqual(report["comparisons"]["version"]["status"], "match")
        self.assertEqual(report["comparisons"]["date"]["status"], "match")
        self.assertIn("2026-01-30", report["summary"])

    def test_version_and_date_mismatches_are_independent(self):
        for version, day, fields in (
            ("04", "2026-01-30", {"version"}),
            ("05", "2026-01-29", {"date"}),
            ("04", "2026-01-29", {"version", "date"}),
        ):
            with self.subTest(version=version, date=day):
                report = build_document_release_report(
                    document(version=version, release_date=day)
                )
                self.assertEqual(
                    {
                        key
                        for key, value in report["comparisons"].items()
                        if value["status"] == "mismatch"
                    },
                    fields,
                )
                self.assertEqual(len(report["items"]), len(fields))
                for item in report["items"]:
                    self.assertEqual(item["status"], "issue")
                    self.assertIn("第1页", item["location"])
                    self.assertIn("第2页", item["location"])
                    self.assertIn("文档版本 05", item["excerpt"])

    def test_equivalent_versions_and_dates(self):
        for value in (
            "2026/1/30",
            "2026.01.30",
            "2026年1月30日",
            "January 30, 2026",
            "30 Jan 2026",
        ):
            with self.subTest(date=value):
                report = build_document_release_report(
                    document(version="V5", release_date=value)
                )
                self.assertEqual(report["items"], [])

    def test_latest_is_numeric_version_in_either_row_order(self):
        entries = [
            "文档版本 09（2026-01-30）",
            "文档版本 10（2026-02-01）",
            "文档版本 02（2024-01-01）",
        ]
        for rows in (entries, entries[::-1]):
            report = build_document_release_report(
                document("\n".join(rows), version="10", release_date="2026-02-01")
            )
            self.assertEqual(report["items"], [])

    def test_english_history_and_cover(self):
        text = (
            "[第1页]\nInstallation Guide\nIssue\n03\nRelease Date\n2026-01-30\n"
            "[第2页]\nChange History\nIssue 01 (2024-09-20)\nInitial release.\n"
            "Issue 03 (30 January 2026)\nUpdate wiring.\n[第3页]\n1 Installation\nBody."
        )
        self.assertEqual(build_document_release_report(text)["items"], [])

    def test_table_columns_determine_date_and_version(self):
        rows = (
            '<table data-confidence="high"><tr><td>Date</td><td>Version</td><td>Description</td></tr>'
            "<tr><td>2026-01-30</td><td>05</td><td>Replaces 07 (2027-01-01).</td></tr>"
            "<tr><td>2024-09-20</td><td>01</td><td>Initial release</td></tr></table>"
        )
        self.assertEqual(build_document_release_report(document(rows))["items"], [])
        for separator in (" | ", "\t"):
            text = (
                separator.join(("Date", "Version", "Description"))
                + "\n"
                + separator.join(("2026-01-30", "05", "Update 2027-01-01"))
            )
            self.assertEqual(build_document_release_report(document(text))["items"], [])

    def test_ambiguous_dates_and_duplicate_latest_are_unverified_without_findings(self):
        for history in (
            "文档版本 05（01/02/2026）",
            "文档版本 05（2026-02-30）",
            "文档版本 05（2026-01-30）\n文档版本 05（2026-02-01）",
        ):
            with self.subTest(history=history):
                report = build_document_release_report(document(history))
                self.assertEqual(report["comparisons"]["version"]["status"], "match")
                self.assertEqual(report["comparisons"]["date"]["status"], "unverified")
                self.assertEqual(report["items"], [])
                self.assertTrue(report["diagnostics"])

    def test_missing_and_unreliable_evidence_does_not_pass_or_assert_mismatch(self):
        for text in (
            document().replace("发布日期\n2026-01-30", "版权所有 2026"),
            document().replace("文档版本\n05", "产品型号 05"),
            document(
                '<table data-confidence="low"><tr><td>Version</td><td>Date</td></tr><tr><td>05</td><td>2026-01-30</td></tr></table>'
            ),
        ):
            with self.subTest(text=text[:80]):
                report = build_document_release_report(text)
                self.assertTrue(
                    any(
                        value["status"] == "unverified"
                        for value in report["comparisons"].values()
                    )
                )
                self.assertEqual(report["items"], [])
                self.assertTrue(report["diagnostics"])

    def test_saved_absent_history_advice_is_scoped_to_local_executor(self):
        for metadata, expected_count in (
            ({"code": DOCUMENT_RELEASE_CHECK_CODE}, 0),
            ({"code": "pool-release", "executor_code": DOCUMENT_RELEASE_CHECK_CODE}, 0),
            ({"code": "pool-release", "template_code": DOCUMENT_RELEASE_CHECK_CODE}, 0),
            ({"code": "completeness"}, 1),
        ):
            with self.subTest(metadata=metadata):
                result = {
                    **metadata,
                    "structured_report": saved_missing_history_report(),
                }
                original = json.dumps(result, ensure_ascii=False)
                prepared = _prepare_task_results([result], suppression_rules={})[0]
                self.assertEqual(len(prepared["report_items"]), expected_count)
                self.assertEqual(json.dumps(result, ensure_ascii=False), original)
                if not expected_count:
                    self.assertEqual(
                        prepared["result_summary"], DOCUMENT_RELEASE_NO_HISTORY_SUMMARY
                    )

    def test_saved_release_mismatches_remain_visible_and_diagnostics_are_filtered(self):
        report = build_document_release_report(document(version="04"))
        ambiguous = saved_unverified_report()
        report["items"].extend(ambiguous["items"])
        report["items"].extend(saved_missing_history_report()["items"])
        result = {"code": DOCUMENT_RELEASE_CHECK_CODE, "structured_report": report}
        original_ids = [item["id"] for item in _result_report_items(result)]
        prepared = _prepare_task_results([result], suppression_rules={})[0]
        self.assertEqual(
            {item["id"] for item in prepared["report_items"]}, {original_ids[0]}
        )
        self.assertEqual(len(prepared["filtered_report_items"]), 2)

    def test_saved_unverified_advice_is_scoped_to_local_executor(self):
        for metadata, expected_count in (
            ({"code": DOCUMENT_RELEASE_CHECK_CODE}, 0),
            ({"code": "pool-release", "executor_code": DOCUMENT_RELEASE_CHECK_CODE}, 0),
            ({"code": "pool-release", "template_code": DOCUMENT_RELEASE_CHECK_CODE}, 0),
            ({"code": "completeness"}, 1),
        ):
            with self.subTest(metadata=metadata):
                result = {**metadata, "structured_report": saved_unverified_report()}
                original = json.dumps(result, ensure_ascii=False)
                prepared = _prepare_task_results([result], suppression_rules={})[0]
                self.assertEqual(len(prepared["report_items"]), expected_count)
                self.assertEqual(json.dumps(result, ensure_ascii=False), original)
                if not expected_count:
                    self.assertEqual(
                        prepared["result_summary"], DOCUMENT_RELEASE_UNVERIFIED_SUMMARY
                    )

    def test_unreadable_latest_entry_does_not_fall_back_to_older_release(self):
        for newest in (
            "文档版本A（2026-02-01）",
            "Issue V6-beta (2026-02-01)",
            "06 2026-02-30",
            "06 01/02/2026",
            "06（01/02/2026）",
        ):
            report = build_document_release_report(
                document(newest + "\n文档版本 05（2026-01-30）")
            )
            if newest.startswith("06"):
                self.assertEqual(
                    [item["category"] for item in report["items"]], ["文档版本号不一致"]
                )
            else:
                self.assertEqual(report["items"], [])
            self.assertTrue(report["diagnostics"])
            self.assertNotEqual(report["comparisons"]["date"]["status"], "match")

    def test_missing_version_in_a_dated_table_row_requires_confirmation(self):
        for history in (
            "Version | Date\n05 | 2026-01-30\n | 2026-02-01 | Changed wiring",
            "Date | Version\n2026-01-30 | 05\n2026-02-01 | ",
        ):
            report = build_document_release_report(document(history))
            self.assertEqual(report["comparisons"]["version"]["status"], "unverified")

    def test_latest_table_row_uses_its_own_page(self):
        history = (
            "文档版本 01（2024-09-20）\n[第8页]\n"
            '<table data-confidence="high"><tr><td>Version</td><td>Date</td></tr>'
            "<tr><td>06</td><td>2026-02-01</td></tr></table>"
        )
        report = build_document_release_report(document(history))
        self.assertEqual(len(report["items"]), 2)
        for item in report["items"]:
            self.assertIn("第8页", item["location"])

    def test_multiple_independent_histories_are_unverified_without_findings(self):
        text = document() + "\n[第4页]\n修订记录\n文档版本 06（2026-02-01）"
        report = build_document_release_report(text)
        self.assertEqual(report["items"], [])
        self.assertTrue(report["diagnostics"])
        self.assertEqual(report["comparisons"]["version"]["status"], "unverified")

    def test_numbered_changes_and_page_numbers_are_not_release_versions(self):
        history = "Issue 01 (2024-09-20)\n1. Added wiring instructions.\nIssue 05 (2026-01-30)\n2. Updated settings.\n99\n"
        self.assertEqual(build_document_release_report(document(history))["items"], [])

    def test_multiline_pdf_links_after_revision_table_are_not_versions(self):
        history = (
            history_table([("05", "2026-01-30", "新增传感器（12345678）。")])
            + "\n[超链接] 2.1 传感器\n2345678（超链接：#sensor）\n"
            "[超链接] 4.2 安装传感器\n2345678（超链接：#install）"
        )
        report = build_document_release_report(document(history))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(report["comparisons"]["version"]["history"], "05")
        self.assertEqual(report["comparisons"]["date"]["status"], "match")

    def test_link_labels_preserve_next_page_release_and_source_line(self):
        history = (
            "文档版本 01（2024-09-20）\n"
            "[超链接] 参考文档\n文档版本 99（2030-01-01）\n"
            "1 安装（超链接：#install）\n"
            "[第8页]\n06（2026-02-01）"
        )
        source = document(history)
        line = source.splitlines().index("06（2026-02-01）") + 1
        report = build_document_release_report(source)
        self.assertEqual(report["comparisons"]["version"]["history"], "06")
        self.assertEqual(report["comparisons"]["date"]["history"], "2026-02-01")
        self.assertEqual(len(report["items"]), 2)
        for item in report["items"]:
            self.assertIn(f"第8页，行：{line}，", item["location"])

    def test_bare_version_requires_a_date_even_with_parentheses(self):
        for entry in ("05（2026-01-30）", "05 (30 January 2026)", "05\n2026-01-30"):
            with self.subTest(entry=entry):
                history = f"{entry}\n12345678（传感器）\n99(see appendix)"
                report = build_document_release_report(document(history))
                self.assertEqual(report["items"], [])
                self.assertEqual(report["diagnostics"], [])
                self.assertEqual(report["comparisons"]["version"]["status"], "match")
                self.assertEqual(report["comparisons"]["date"]["status"], "match")

    def test_cross_page_table_with_date_column_first(self):
        history = (
            "文档版本 01（2024-09-20）\n[第8页]\n"
            '<table data-confidence="high"><tr><td>Date</td><td>Version</td></tr>'
            "<tr><td>2026-01-30</td><td>05</td></tr></table>"
        )
        self.assertEqual(build_document_release_report(document(history))["items"], [])

    def test_multiline_changes_stay_in_cells_and_old_tables_do_not_block_latest(self):
        latest = history_table(
            [
                ("17", "2026-11-30", "新增5.2.9 配置启动充电（无运营平台场\n景）。"),
                (
                    "16",
                    "2026-10-08",
                    "1. 更新图5-1和图7-10。\n2. 更新5.2.8 配置功率分配策略。\n3. 更新显示屏图片。",
                ),
            ]
        )
        for confidence in ("high", "medium", "low"):
            older = history_table(
                [
                    (
                        "15",
                        "2026-08-10",
                        "更新4.2 邀请其他人员和\n7.7 如何给成员授予充电站的管理权限。",
                    ),
                ],
                confidence=confidence,
            )
            for tables in ((latest, older), (older, latest)):
                with self.subTest(
                    confidence=confidence, latest_first=tables[0] == latest
                ):
                    source = document(
                        "\n[第8页]\n".join(tables),
                        version="17",
                        release_date="2026-11-30",
                    )
                    report = build_document_release_report(source)
                    self.assertEqual(report["items"], [])
                    self.assertEqual(report["diagnostics"], [])
                    self.assertEqual(
                        report["comparisons"]["version"]["status"], "match"
                    )
                    self.assertEqual(report["comparisons"]["date"]["status"], "match")

    def test_medium_confidence_table_with_clear_fields_reports_real_mismatches(self):
        history = history_table(
            [("06", "2026-02-01", "更新安装说明。")], confidence="medium"
        )
        report = build_document_release_report(document(history))
        self.assertEqual(len(report["items"]), 2)
        self.assertEqual({item["status"] for item in report["items"]}, {"issue"})
        self.assertEqual(report["diagnostics"], [])

    def test_unreliable_latest_does_not_fall_back_to_matching_older_table(self):
        older = history_table([("05", "2026-01-30", "更新说明。")])
        latest = history_table([("06", "2026-02-01", "更新说明。")], confidence="low")
        report = build_document_release_report(document(older + "\n[第8页]\n" + latest))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["comparisons"]["version"]["status"], "unverified")
        self.assertEqual(report["comparisons"]["date"]["status"], "unverified")
        self.assertIn("未完成核对", report["summary"])

    def test_uncertain_release_cells_are_unverified_even_when_table_confidence_is_high(
        self,
    ):
        for attribute in (
            'data-unresolved="true"',
            'data-inherited-from="B1"',
            'data-original-rowspan="2"',
            'colspan="2"',
        ):
            with self.subTest(attribute=attribute):
                history = history_table([("05", "2026-01-30", "更新说明。")]).replace(
                    "<td>2026-01-30", f"<td {attribute}>2026-01-30"
                )
                report = build_document_release_report(document(history))
                self.assertEqual(report["items"], [])
                self.assertEqual(report["comparisons"]["date"]["status"], "unverified")
                self.assertTrue(report["diagnostics"])

    def test_description_pipes_do_not_change_release_columns(self):
        history = (
            '<table data-confidence="medium">'
            "<tr><th>Description</th><th>Date</th><th>Version</th></tr>"
            "<tr><td>更新 A | B\n2. Updated</td><td>2026-01-30</td><td>05</td></tr></table>"
        )
        report = build_document_release_report(document(history))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["comparisons"]["date"]["status"], "match")

    def test_table_headers_do_not_apply_to_dates_outside_the_table(self):
        history = (
            history_table([("05", "2026-01-30", "更新说明。")])
            + "\n2025-01-01 归档说明。"
        )
        report = build_document_release_report(document(history))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["comparisons"]["version"]["status"], "match")

    def test_numbered_plain_table_notes_are_not_incomplete_date_rows(self):
        history = (
            "Version | Date | Description\n05 | 2026-01-30 | 1. 更新接线。\n"
            "2. 更新配置。\n3. 更新显示屏。"
        )
        report = build_document_release_report(document(history))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(report["comparisons"]["date"]["status"], "match")

    def test_uncertain_header_prevents_definitive_field_comparison(self):
        history = history_table([("06", "2026-02-01", "更新说明。")]).replace(
            "<th>发布日期", '<th data-inherited-from="A1">发布日期'
        )
        report = build_document_release_report(document(history))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["comparisons"]["date"]["status"], "unverified")
        self.assertTrue(report["diagnostics"])

    def test_uncertain_description_does_not_block_clear_release_fields(self):
        history = history_table([("05", "2026-01-30", "更新说明。")]).replace(
            "<td>更新说明。", '<td data-unresolved="true">更新说明。'
        )
        report = build_document_release_report(document(history))
        self.assertEqual(report["items"], [])
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(report["comparisons"]["date"]["status"], "match")


class RevisionScopeTest(unittest.TestCase):
    def test_table_cell_headings_and_numbered_references_stay_in_history(self):
        history = history_table(
            [
                (
                    "05",
                    "2026-01-30",
                    "更新\n7.7 如何给成员授予权限\n## Installation\n历史变更说明。",
                ),
            ]
        )
        source = document(history)
        sections = revision_history_sections(source)
        self.assertEqual(len(sections), 1)
        self.assertIn("</table>", source[sections[0].start : sections[0].end])
        view, _ = exclude_revision_history(source)
        self.assertNotIn("历史变更说明", view)
        self.assertNotIn("7.7 如何给成员授予权限", view)
        self.assertIn("保留当前正文", view)

    def test_excludes_history_and_link_annotations_but_preserves_body_and_pages(self):
        source = document()
        view, sections = exclude_revision_history(source)
        self.assertEqual(len(sections), 1)
        self.assertNotIn("V100R023", view)
        self.assertNotIn("old-settings", view)
        self.assertIn("V500R003", view)
        self.assertIn("[第3页]", view)
        self.assertIn("保留当前正文", view)
        self.assertIn("V100R023", source)

    def test_same_page_heading_and_next_page_unknown_heading_preserve_body(self):
        for suffix in (
            "\n## Installation\nCurrent instructions.",
            "\n2 Installation\nCurrent instructions.",
            "\n[第3页]\nUnnumbered topic\nCurrent instructions.",
        ):
            source = (
                "[第2页]\nRevision History\nVersion 01 (2026-01-30)\nHistorical change."
                + suffix
            )
            view, sections = exclude_revision_history(source)
            self.assertEqual(len(sections), 1)
            self.assertNotIn("Historical change", view)
            self.assertIn("Current instructions", view)

    def test_multpage_history_preserves_markers_and_following_section(self):
        source = "[第2页]\nChange History\nIssue 03 (2026-01-30)\nChanged wiring.\n[第3页]\nIssue 02 (2025-01-01)\nRemoved settings.\n[第4页]\n1 Installation\nCurrent body."
        view, sections = exclude_revision_history(source)
        self.assertEqual(len(sections), 1)
        self.assertNotIn("Removed settings", view)
        self.assertIn("[第3页]", view)
        self.assertIn("Current body", view)

    def test_toc_mentions_and_code_samples_are_not_chapters(self):
        for source in (
            "Contents\nChange History .... 2\nInstallation .... 3\n[第3页]\n2026-01-30 Body",
            "See Change History for updates.\nVersion 02 (2026-01-30)",
            "```text\nChange History\nVersion 02 (2026-01-30)\n```\nCurrent body",
        ):
            self.assertEqual(exclude_revision_history(source), (source, []))

    def test_numbered_chinese_heading(self):
        source = "1.1 修订记录\n文档版本 01（2026-01-30）\n历史描述\n1.2 概述\n当前正文"
        self.assertEqual(len(revision_history_sections(source)), 1)
        self.assertIn("当前正文", exclude_revision_history(source)[0])

    def test_unrelated_table_on_following_page_is_preserved(self):
        source = (
            "[第2页]\n修订记录\n文档版本 01（2026-01-30）\n更新内容\n"
            "[第3页]\n<table><tr><td>Voltage</td><td>5V</td></tr></table>"
        )
        self.assertIn("<td>5V</td>", exclude_revision_history(source)[0])


class ReleaseExecutionTest(unittest.TestCase):
    setUp = rounds.DocumentRoundExecutionTest.setUp
    tearDown = rounds.DocumentRoundExecutionTest.tearDown
    create_task = rounds.DocumentRoundExecutionTest.create_task
    task = rounds.DocumentRoundExecutionTest.task

    def test_inapplicable_local_check_completes_without_model_or_findings(self):
        task_id = self.create_task((DOCUMENT_RELEASE_CHECK_CODE,), rounds=3)
        get_db().execute(
            "UPDATE tasks SET document_text=? WHERE id=?",
            (
                "[第1页]\n文档版本 01\n发布日期 2026-01-30\n[第2页]\n1 安装\n正文。",
                task_id,
            ),
        )
        get_db().commit()
        with patch("app.tasks.runner.run_check") as model:
            TaskRunner(self.app).run(task_id)
        model.assert_not_called()
        task = self.task(task_id)
        self.assertEqual(task["status"], "completed", task["error"])
        result = json.loads(task["result_json"])[0]
        self.assertFalse(result["structured_report"]["applicable"])
        self.assertEqual(result["structured_report"]["items"], [])
        prepared = _prepare_task_results([result], suppression_rules={})[0]
        self.assertEqual(prepared["report_counts"]["total"], 0)
        self.assertEqual(
            prepared["result_summary"], DOCUMENT_RELEASE_NO_HISTORY_SUMMARY
        )

    def test_saved_missing_history_advice_exits_review_statistics_and_export(self):
        self._assert_saved_advice_exits_review_statistics_and_export(
            saved_missing_history_report()
        )

    def test_saved_unverified_advice_exits_review_statistics_and_export(self):
        self._assert_saved_advice_exits_review_statistics_and_export(
            saved_unverified_report()
        )

    def _assert_saved_advice_exits_review_statistics_and_export(self, report):
        task_id = self.create_task((DOCUMENT_RELEASE_CHECK_CODE,), rounds=1)
        result = {
            "code": DOCUMENT_RELEASE_CHECK_CODE,
            "name": "文档版本与发布日期检查",
            "structured_report": report,
        }
        item_id = _result_report_items(result)[0]["id"]
        result["item_acceptances"] = {
            item_id: {"status": "rejected", "rejection_reason": "not_applicable"}
        }
        source_json = json.dumps([result], ensure_ascii=False)
        db = get_db()
        db.execute(
            "UPDATE tasks SET status='completed', result_json=? WHERE id=?",
            (source_json, task_id),
        )
        record_initial_review(
            self.task(task_id),
            result,
            item_id,
            {"subject": "ip:127.0.0.1", "name": "审核员", "source": "ip"},
        )
        db.execute(
            "INSERT INTO task_report_stats "
            "(task_id, source_updated_at, suppression_version, suggestion_count, updated_at) "
            "VALUES (?, ?, '11-script-notation-scope|0:0:', 1, 'now')",
            (task_id, self.task(task_id)["updated_at"]),
        )
        db.execute(
            "INSERT INTO task_final_review_stats "
            "(task_id, total, initial_count, confirmed, returned, deferred, pending, status, preparation_version) "
            "VALUES (?, 1, 0, 0, 0, 0, 0, 'not_required', '11-script-notation-scope')",
            (task_id,),
        )
        db.commit()
        task = self.task(task_id)
        review = review_report(task)
        self.assertEqual(review["results"][0]["report_items"], [])
        self.assertEqual(len(review["archived_history"]), 1)
        self.assertEqual(review["archived_history"][0]["item_id"], item_id)
        self.assertEqual(final_review_progress([task_id])[task_id]["total"], 0)
        stats = _task_report_stat_rows_for_where("t.id = ?", (task_id,))[0]
        self.assertEqual(stats["suggestion"], 0)
        self.assertEqual(stats["pending_review"], 0)
        self.assertTrue(
            stats["suppression_version"].startswith(
                REPORT_STATS_PREPARATION_VERSION + "|"
            )
        )
        workbook = load_workbook(build_report_workbook(task))
        self.addCleanup(workbook.close)
        exported = str(list(workbook["报告条目"].values))
        self.assertNotIn("文档发布信息待确认", exported)
        self.assertNotIn("未识别到具有日期记录", exported)
        self.assertEqual(workbook["审核记录"].max_row, 2)
        self.assertEqual(self.task(task_id)["result_json"], source_json)

    def test_local_rule_runs_once_without_model_and_ignores_ai_input_limit(self):
        task_id = self.create_task((DOCUMENT_RELEASE_CHECK_CODE,), rounds=3)
        get_db().execute(
            "UPDATE tasks SET document_text=?, max_input_chars=1 WHERE id=?",
            (document(), task_id),
        )
        get_db().commit()
        with (
            patch("app.tasks.runner.run_check") as model,
            patch(
                "app.tasks.runtime.document_checks.build_document_release_report",
                wraps=build_document_release_report,
            ) as rule,
        ):
            TaskRunner(self.app).run(task_id)
        model.assert_not_called()
        rule.assert_called_once()
        task = self.task(task_id)
        self.assertEqual(task["status"], "completed", task["error"])
        result = json.loads(task["result_json"])[0]
        self.assertEqual(result["structured_report"]["items"], [])
        self.assertNotIn("round_results", result)

    def test_ai_rounds_receive_scoped_text_and_local_rule_receives_original(self):
        for count in (1, 3):
            task_id = self.create_task(
                ("compliance", DOCUMENT_RELEASE_CHECK_CODE), rounds=count
            )
            get_db().execute(
                "UPDATE tasks SET document_text=? WHERE id=?", (document(), task_id)
            )
            get_db().commit()
            with patch(
                "app.tasks.runner.run_check", return_value=rounds.report()
            ) as model:
                TaskRunner(self.app).run(task_id)
            self.assertEqual(model.call_count, count)
            for call in model.call_args_list:
                self.assertNotIn("V100R023", call.kwargs["document_text"])
                self.assertIn("V500R003", call.kwargs["document_text"])
                self.assertIn("历史变更说明", call.kwargs["prompt"])
            task = self.task(task_id)
            self.assertIn("V100R023", task["document_text"])
            self.assertEqual(task["status"], "completed", task["error"])
            local = next(
                entry
                for entry in json.loads(task["result_json"])
                if entry["code"] == DOCUMENT_RELEASE_CHECK_CODE
            )
            self.assertEqual(
                local["structured_report"]["comparisons"]["date"]["status"], "match"
            )
            prepared = _prepare_task_results(
                json.loads(task["result_json"]), suppression_rules={}
            )
            ai = next(entry for entry in prepared if entry["code"] == "compliance")
            self.assertIn("已排除第一章之前的模板内容", ai["scope_note"])
            self.assertNotIn("检查范围：", ai["result_summary"])
            self.assertNotIn("scope_note", local)

    def test_aliased_local_executor_is_preserved_by_snapshot(self):
        task_id = self.create_task(("pool-release",), rounds=3)
        snapshot = json.loads(self.task(task_id)["checks_snapshot_json"])
        snapshot[0]["executor_code"] = DOCUMENT_RELEASE_CHECK_CODE
        get_db().execute(
            "UPDATE tasks SET document_text=?, checks_snapshot_json=?, max_input_chars=1 WHERE id=?",
            (document(), json.dumps(snapshot), task_id),
        )
        get_db().commit()
        with patch("app.tasks.runner.run_check") as model:
            TaskRunner(self.app).run(task_id)
        model.assert_not_called()
        task = self.task(task_id)
        self.assertEqual(task["status"], "completed", task["error"])
        self.assertEqual(
            json.loads(task["result_json"])[0]["executor_code"],
            DOCUMENT_RELEASE_CHECK_CODE,
        )

    def test_existing_pool_receives_new_shared_rule(self):
        seed_defaults()
        get_db().execute(
            "DELETE FROM check_items WHERE template_code=?",
            (DOCUMENT_RELEASE_CHECK_CODE,),
        )
        get_db().execute(
            "DELETE FROM settings WHERE key='document_release_check_seeded_v1'"
        )
        get_db().commit()
        seed_defaults()
        row = (
            get_db()
            .execute(
                "SELECT id, template_code FROM check_items WHERE profile_id='default' AND code=?",
                (DOCUMENT_RELEASE_CHECK_CODE,),
            )
            .fetchone()
        )
        for profile in ("default", "software"):
            self.assertIn(row["id"], profile_check_ids(profile))
        self.assertEqual(row["template_code"], DOCUMENT_RELEASE_CHECK_CODE)

    def test_builtin_schemes_share_rule_and_preserve_deselection_on_restart(self):
        seed_defaults()
        row = (
            get_db()
            .execute(
                "SELECT * FROM check_items WHERE profile_id='default' AND code=?",
                (DOCUMENT_RELEASE_CHECK_CODE,),
            )
            .fetchone()
        )
        self.assertEqual(row["template_code"], DOCUMENT_RELEASE_CHECK_CODE)
        for profile in ("default", "software"):
            self.assertIn(row["id"], profile_check_ids(profile))
            save_profile_check_items(profile, profile_check_ids(profile) - {row["id"]})
        get_db().commit()
        seed_defaults()
        for profile in ("default", "software"):
            self.assertNotIn(row["id"], profile_check_ids(profile))


if __name__ == "__main__":
    unittest.main()
