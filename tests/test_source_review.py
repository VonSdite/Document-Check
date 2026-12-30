import json
import unittest
from pathlib import Path

import fitz
from bs4 import BeautifulSoup

from app.documents.extraction import extract_text, format_document_text
from app.persistence.connection import get_db
from app.persistence.permissions import register_subject, replace_subject_permissions
from app.reporting.items import _raw_task_results, _result_report_items
from app.reporting.review_state import review_context
from app.reporting.source_review import MAX_MATCHES, locate_source_excerpt
from tests import test_routes as route_fixtures


def create_source_review_task(fixture):
    task_id = fixture._insert_task(original_filename="原文核实示例.pdf")
    filename = f"source-review-{task_id}.pdf"
    path = Path(fixture.app.config["UPLOAD_FOLDER"]) / filename
    with fitz.open() as document:
        for lines in (
            ["The default port is 443.", "Always back up the configuration."],
            ["The timeout is 30 seconds.", "Always back up the configuration."],
        ):
            page = document.new_page(width=480, height=360)
            for index, line in enumerate(lines):
                page.insert_text((32, 48 + index * 28), line, fontsize=14)
        document.save(path)
    excerpts = [
        "The default port is 443.",
        "Always back up the configuration.",
        "The default port is 8443.",
        "正文：“The timeout is 30 seconds.”；补充：“Missing evidence completely.”",
    ]
    report = {
        "code": "consistency",
        "name": "全文一致性检查",
        "structured_report": {
            "summary": "核实示例中的配置说明。",
            "items": [
                {
                    "status": "issue",
                    "location": "配置说明",
                    "excerpt": excerpt,
                    "category": "参数校验",
                    "description": f"核实配置说明 {index + 1}。",
                    "impact": "影响配置操作。",
                    "suggestion": "请结合适用版本核实配置。",
                }
                for index, excerpt in enumerate(excerpts)
            ],
        },
    }
    text = format_document_text("原文核实示例.pdf", extract_text(path, "pdf"))
    with fixture.app.app_context():
        get_db().execute(
            "UPDATE tasks SET file_type='pdf', stored_filename=?, document_text=?, "
            "result_json=? WHERE id=?",
            (filename, text, json.dumps([report], ensure_ascii=False), task_id),
        )
        get_db().commit()
    return task_id


class SourceLocationTest(unittest.TestCase):
    def test_whitespace_matching_preserves_original_text_and_page(self):
        result = locate_source_excerpt(
            "file: test.pdf\n\n[第1页]\n首页\n\n[第3页]\n端口为 443，\n超时为30秒。",
            "端口为443，超时为30秒。",
            "pdf",
        )
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matches"][0]["pages"], [3])
        self.assertEqual(
            result["matches"][0]["highlight"], "端口为 443，\n超时为30秒。"
        )

    def test_repeated_quotes_are_all_candidates_even_with_same_page(self):
        result = locate_source_excerpt("[第1页]\n端口443\n端口443", "端口443", "pdf")
        self.assertEqual(result["status"], "multiple")
        self.assertEqual(len(result["matches"]), 2)

    def test_multiple_quotes_are_explicitly_partial(self):
        result = locate_source_excerpt(
            "参数定义为443端口。",
            "正文：“参数定义为443端口。”；其他：“模型编造的原文。”",
            "docx",
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["matches"]), 1)

    def test_numeric_and_case_differences_are_not_matches(self):
        for excerpt in ("超时为30秒", "接口为api/v1"):
            with self.subTest(excerpt=excerpt):
                result = locate_source_excerpt(
                    "超时为300秒，接口为API/v1", excerpt, "txt"
                )
                self.assertEqual(result["status"], "not_found")

    def test_truncated_numbers_require_review_and_show_the_full_value(self):
        cases = [
            ("默认端口为 4430。", "默认端口为 443", "默认端口为 4430"),
            ("接口为 API 1.2.3。", "接口为 API 1.2", "接口为 API 1.2.3"),
            ("连接超时 30 秒。", "超时 3", "超时 30"),
            ("输出 100 MB。", "输出 10", "输出 100"),
            ("端口 8443 已启用", "443 已启用", "8443 已启用"),
            ("版本 1.2.3 已发布", "2.3 已发布", "1.2.3 已发布"),
            ("阈值为 12.5。", "阈值为 12.", "阈值为 12.5"),
            ("容量为 1,024 MB", "容量为 1", "容量为 1,024"),
            ("范围 １２．５ 米", "范围 １２", "范围 １２．５"),
        ]
        for text, excerpt, expected in cases:
            with self.subTest(excerpt=excerpt):
                result = locate_source_excerpt(text, excerpt, "txt")
                self.assertEqual(result["status"], "suspected")
                self.assertIn("人工核实", result["message"])
                match = result["matches"][0]
                self.assertEqual(match["highlight"], expected)
                self.assertEqual(match["before"] + expected + match["after"], text)

    def test_exact_numbers_take_priority_over_any_number_of_truncated_hits(self):
        text = "端口4430\n" * (MAX_MATCHES + 1)
        result = locate_source_excerpt(text, "端口443", "txt")
        self.assertEqual(result["status"], "suspected")
        self.assertTrue(result["more_matches"])
        self.assertEqual(len(result["matches"]), MAX_MATCHES)
        result = locate_source_excerpt(text + "端口 443。", "端口443", "txt")
        self.assertEqual(result["status"], "matched")
        self.assertFalse(result["more_matches"])
        self.assertEqual([m["highlight"] for m in result["matches"]], ["端口 443"])

    def test_repeated_digits_in_one_version_give_one_candidate(self):
        result = locate_source_excerpt("版本 1.1.1.1", "1.1", "txt")
        self.assertEqual(result["status"], "suspected")
        self.assertEqual([m["highlight"] for m in result["matches"]], ["1.1.1.1"])

    def test_numeric_boundaries_respect_spacing_units_and_punctuation(self):
        for text, excerpt in [
            ("端口 443 8443", "端口443"),
            ("版本1.2. 下一节", "版本1.2"),
            ("输出100MB", "输出 100"),
            ("[第1页]\n端口443\n[第2页]\n123", "端口443"),
            ("[第1页]\n端口443\n[第2页]\n123", "123"),
        ]:
            with self.subTest(text=text, excerpt=excerpt):
                result = locate_source_excerpt(text, excerpt, "pdf")
                self.assertEqual(result["status"], "matched")

    def test_fragment_search_checks_numeric_boundaries_too(self):
        result = locate_source_excerpt(
            "默认端口为4430。", "正文：“默认端口为443”", "docx"
        )
        self.assertEqual(result["status"], "suspected")
        self.assertEqual(result["matches"][0]["highlight"], "默认端口为4430")

    def test_digit_groups_survive_whitespace_normalization_and_page_markers(self):
        text = "[第1页]\n端口 443\n[第2页]\n80 可用"
        result = locate_source_excerpt(text, "端口44380可用", "pdf")
        self.assertEqual(result["status"], "suspected")
        result = locate_source_excerpt(text, "端口443 80可用", "pdf")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matches"][0]["pages"], [1, 2])
        result = locate_source_excerpt("2 22", "22", "txt")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matches"][0]["before"], "2 ")

    def test_code_and_urls_are_visible_as_text(self):
        excerpt = '<img src="https://example.test/a" onerror="alert(1)">'
        result = locate_source_excerpt(f"代码示例：\n{excerpt}", excerpt, "md")
        self.assertEqual(result["matches"][0]["highlight"], excerpt)

    def test_pdf_tables_show_cell_text_without_html_or_duplicate_merged_values(self):
        text = (
            '[第2页]\n[PDF结构化表格 p2t1 开始；1行×2列]\n<table id="p2t1">'
            '<tr><td data-cell="A1">A&amp;B配置</td>'
            '<td data-cell="B1" data-inherited-from="A1">A&amp;B配置</td></tr>'
            "</table>\n[PDF结构化表格 p2t1 结束]"
        )
        result = locate_source_excerpt(text, "A&B配置", "pdf")
        self.assertEqual(result["status"], "matched")
        match = result["matches"][0]
        self.assertEqual(match["pages"], [2])
        self.assertNotIn("<td", match["before"] + match["after"])

    def test_cross_page_quote_and_candidate_limit(self):
        result = locate_source_excerpt(
            "[第1页]\n端口\n[第2页]\n配置443", "端口配置443", "pdf"
        )
        self.assertEqual(result["matches"][0]["pages"], [1, 2])
        result = locate_source_excerpt("配置443\n" * 50, "配置443", "txt")
        self.assertEqual(len(result["matches"]), MAX_MATCHES)
        self.assertTrue(result["more_matches"])

    def test_empty_document_and_missing_excerpt_have_distinct_states(self):
        self.assertEqual(
            locate_source_excerpt("", "摘录", "txt")["status"], "unavailable"
        )
        self.assertEqual(
            locate_source_excerpt("正文", "", "txt")["status"], "not_found"
        )


class SourceReviewRouteTest(unittest.TestCase):
    setUpFixture = route_fixtures.AdminSettingsRouteTest.setUp
    tearDown = route_fixtures.AdminSettingsRouteTest.tearDown
    _insert_task = route_fixtures.AdminSettingsRouteTest._insert_task

    def setUp(self):
        self.setUpFixture()
        self.task_id = create_source_review_task(self)
        self.base = f"/tasks/{self.task_id}"
        with self.app.app_context():
            self.items = _result_report_items(_raw_task_results(self.task())[0])

    def task(self):
        return dict(
            get_db()
            .execute("SELECT * FROM tasks WHERE id=?", (self.task_id,))
            .fetchone()
        )

    def source(self, index=0, prefix="", **kwargs):
        return self.client.get(
            f"{prefix}{self.base}/source-review",
            query_string={
                "result_code": "consistency",
                "item_id": self.items[index]["id"],
            },
            **kwargs,
        )

    def test_text_pdf_and_report_buttons_work_for_user_and_admin(self):
        for prefix in ("", "/admin"):
            with self.subTest(prefix=prefix):
                page = self.client.get(f"{prefix}{self.base}")
                soup = BeautifulSoup(page.data, "html.parser")
                self.assertEqual(len(soup.select("[data-source-review]")), 4)
                self.assertEqual(
                    soup.select_one("[data-source-review-root]")[
                        "data-source-review-url"
                    ],
                    f"{prefix}{self.base}/source-review",
                )
                response = self.source(prefix=prefix)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["Cache-Control"])
                payload = response.json
                self.assertEqual(payload["status"], "matched")
                preview = payload["matches"][0]["page_previews"][0]
                self.assertEqual(preview["page"], 1)
                image = self.client.get(preview["url"])
                self.assertEqual(image.mimetype, "image/png")
                self.assertTrue(image.data.startswith(b"\x89PNG"))
                self.assertIn("no-store", image.headers["Cache-Control"])

    def test_repeated_missing_and_partial_excerpts(self):
        self.assertEqual(self.source(1).json["status"], "multiple")
        self.assertEqual(self.source(2).json["status"], "not_found")
        self.assertEqual(self.source(3).json["status"], "partial")

    def test_suspected_numeric_match_retains_pdf_preview(self):
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET document_text=? WHERE id=?",
                ("[第1页]\nThe default port is 443.5.", self.task_id),
            )
            get_db().commit()
        payload = self.source().json
        self.assertEqual(payload["status"], "suspected")
        self.assertEqual(payload["excerpt"], "The default port is 443.")
        match = payload["matches"][0]
        self.assertEqual(match["highlight"], "The default port is 443.5")
        self.assertEqual(match["page_previews"][0]["page"], 1)

    def test_permissions_apply_to_text_and_pdf_and_allow_authorized_readers(self):
        with self.client.session_transaction() as session:
            session.clear()
        foreign = {"REMOTE_ADDR": "192.0.2.33"}
        self.assertEqual(self.source(environ_overrides=foreign).status_code, 404)
        self.assertEqual(
            self.client.get(
                f"{self.base}/source-pages/1", environ_overrides=foreign
            ).status_code,
            404,
        )
        self.assertIn(self.source(prefix="/admin").status_code, (302, 401, 403))
        with self.app.app_context():
            register_subject("ip:192.0.2.33")
            replace_subject_permissions("ip:192.0.2.33", {"tasks.view_all"})
        self.assertEqual(self.source(environ_overrides=foreign).status_code, 200)
        self.assertEqual(
            self.client.get(
                f"{self.base}/source-pages/1", environ_overrides=foreign
            ).status_code,
            200,
        )

    def test_cleanup_missing_files_and_invalid_page(self):
        self.assertEqual(
            self.client.get(f"{self.base}/source-pages/999").status_code, 422
        )
        with self.app.app_context():
            task = self.task()
            (Path(self.app.config["UPLOAD_FOLDER"]) / task["stored_filename"]).unlink()
        payload = self.source().json
        self.assertEqual(payload["status"], "matched")
        self.assertEqual(payload["download_url"], "")
        self.assertEqual(payload["matches"][0]["page_previews"], [])
        self.assertEqual(
            self.client.get(f"{self.base}/source-pages/1").status_code, 410
        )
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET document_text=NULL, source_files_cleaned_at='2026-12-11' WHERE id=?",
                (self.task_id,),
            )
            get_db().commit()
        self.assertEqual(self.source().json["status"], "unavailable")

    def test_retrieval_preserves_report_and_review_versions(self):
        with self.app.app_context():
            before = self.task()["result_json"]
            state = review_context(self.task())
        self.source()
        self.client.get(f"{self.base}/source-pages/1")
        with self.app.app_context():
            self.assertEqual(self.task()["result_json"], before)
            self.assertEqual(review_context(self.task()), state)

    def test_invalid_item_task_type_and_exports(self):
        self.assertEqual(
            self.client.get(
                f"{self.base}/source-review?item_id=missing&result_code=consistency"
            ).status_code,
            404,
        )
        exported = self.client.get(f"{self.base}/export").get_data(as_text=True)
        self.assertNotIn("data-source-review", exported)
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET task_type='video_check' WHERE id=?", (self.task_id,)
            )
            get_db().commit()
        self.assertEqual(self.source().status_code, 404)
        self.assertEqual(
            self.client.get(f"{self.base}/source-pages/1").status_code, 404
        )
        soup = BeautifulSoup(self.client.get(self.base).data, "html.parser")
        self.assertFalse(soup.select("[data-source-review]"))

    def test_urls_support_deployment_prefix(self):
        payload = self.source(environ_overrides={"SCRIPT_NAME": "/infoCheck"}).json
        self.assertTrue(payload["download_url"].startswith("/infoCheck/"))
        self.assertTrue(
            payload["matches"][0]["page_previews"][0]["url"].startswith("/infoCheck/")
        )


if __name__ == "__main__":
    unittest.main()
