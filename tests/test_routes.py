import io
import json
import shutil
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import yaml
from bs4 import BeautifulSoup
from bs4.element import Tag
from flask import Flask
from openpyxl import Workbook, load_workbook
from werkzeug.datastructures import FileStorage
from werkzeug.http import parse_options_header

from app.contracts.records import json_records
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
    consistency_task_title,
)
from app.documents.extraction.common import DocumentReadError
from app.infrastructure.config import CONFIG_FILENAME
from app.models.service import _find_enabled_model, get_enabled_models
from app.persistence.connection import get_db
from app.persistence.defaults import seed_defaults
from app.persistence.schema import init_db
from app.persistence.settings import get_ip_username, get_setting, set_setting
from app.reporting.constants import (
    REPORT_EXPORT_ITEM_ID_HEADER,
    REPORT_EXPORT_RESULT_CODE_HEADER,
    REPORT_EXPORT_SHEET_NAME,
    REPORT_STATS_PREPARATION_VERSION,
)
from app.reporting.items import _structured_report_items
from app.reporting.service import _prepare_task_results
from app.reporting.suppression import refresh_suppression_reviews
from app.tasks.files import UPLOAD_PATH_SAFE_CHARS, _upload_destination
from app.web import register_routes
from app.web.formatting import render_markdown
from app.web.presentation import FRONTEND_INJECTION_FILENAME
from app.web.task_actions import _delete_queued_task

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _required_tag(value: object) -> Tag:
    if not isinstance(value, Tag):
        raise AssertionError("expected HTML tag")
    return value


def _insert_suppression_review_fixture(db, rule_id):
    """为规则分页、筛选和匹配测试提供已确认的审核快照。"""
    event = {
        "actor_name": "审核用户",
        "created_at": "2026-11-01 10:00:00",
        "acceptance": {
            "rejection_reason_label": "模型误报",
            "rejection_note": "已核实原文",
        },
        "note": "已核实初审意见",
    }
    db.execute(
        "INSERT INTO report_suppression_reviews "
        "(final_review_id, rule_id, source_task_id, source_result_code, source_item_id, evidence_json) "
        "VALUES (?, ?, ?, 'consistency', 'fixture', ?)",
        (
            -rule_id,
            rule_id,
            -rule_id,
            json.dumps(
                {
                    "filename": "已终审样本.pdf",
                    "initial": event,
                    "final": event,
                },
                ensure_ascii=False,
            ),
        ),
    )


def _xlsx_bytes(rows, *, title: str = "Sheet1") -> io.BytesIO:
    output = io.BytesIO()
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = title
    for row in rows:
        sheet.append(row)
    workbook.save(output)
    workbook.close()
    output.seek(0)
    return output


def _pdf_with_image_bytes() -> io.BytesIO:
    import fitz

    document = fitz.open()
    page = document.new_page(width=240, height=180)
    page.insert_text((24, 32), "图 1 是电源接线图。")
    page.insert_image(fitz.Rect(24, 52, 84, 112), stream=_TINY_PNG)
    output = io.BytesIO(document.tobytes())
    document.close()
    output.seek(0)
    return output


class AdminSettingsRouteTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root_dir = Path(self.temp_dir.name)
        project_root = Path(__file__).resolve().parents[1]
        self.app = Flask(
            __name__,
            template_folder=str(project_root / "app" / "web" / "templates"),
            static_folder=str(project_root / "app" / "web" / "static"),
        )
        self.app.add_template_filter(render_markdown, "markdown")
        self.app.config.update(
            SECRET_KEY="test-secret",
            ADMIN_URL="/admin",
            ROOT_DIR=root_dir,
            DATABASE=str(root_dir / "test.sqlite3"),
            UPLOAD_FOLDER=str(root_dir / "uploads"),
            MAX_UPLOAD_MB=1024,
            MAX_CONTENT_LENGTH=1024 * 1024 * 1024,
            NETWORK={"proxy_mode": "direct", "proxy": "", "ssl_verify": False},
        )
        Path(self.app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
        with self.app.app_context():
            init_db()
            seed_defaults()
            refresh_suppression_reviews()
        register_routes(self.app)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["admin_logged_in"] = True

    def tearDown(self):
        self.temp_dir.cleanup()

    def _configure_document_scheme(self, *check_ids):
        from app.persistence.check_item_pool import save_profile_check_items

        with self.app.app_context():
            save_profile_check_items("default", check_ids)
            get_db().commit()
        return [str(value) for value in check_ids]

    def test_document_round_picker_uses_admin_default_and_maximum(self):
        self._configure_provider()
        for route in ("/", "/admin/tasks"):
            response = self.client.get(route)
            soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
            picker = _required_tag(soup.select_one('select[name="check_rounds"]'))
            self.assertEqual(
                [option["value"] for option in picker.select("option")],
                ["1", "2", "3", "4", "5"],
            )
            self.assertEqual(picker.select_one("option[selected]")["value"], "5")
        with self.app.app_context():
            set_setting("document_check_rounds", 2)
            set_setting("document_check_max_rounds", 3)
        soup = BeautifulSoup(self.client.get("/").get_data(as_text=True), "html.parser")
        picker = _required_tag(soup.select_one('select[name="check_rounds"]'))
        self.assertEqual(len(picker.select("option")), 3)
        self.assertEqual(picker.select_one("option[selected]")["value"], "2")

    def test_document_round_submission_snapshots_count_and_rejects_invalid_values(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            check_id = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code='compliance'")
                .fetchone()[0]
            )
            set_setting("document_check_max_rounds", 3)
        for value in ("0", "4", "2.5", "invalid", "-1", "9" * 5000):
            response = self.client.post(
                "/",
                data={
                    "model_id": model_id,
                    "checks": self._configure_document_scheme(check_id),
                    "check_rounds": value,
                    "document": (io.BytesIO(b"document"), "doc.txt"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0
            )
        for route, value, expected in (
            ("/", "2", 2),
            ("/admin/tasks", "3", 3),
            ("/", "", 3),
        ):
            self.client.post(
                route,
                data={
                    "model_id": model_id,
                    "checks": self._configure_document_scheme(check_id),
                    "check_rounds": value,
                    "document": (io.BytesIO(b"document"), "doc.txt"),
                },
                content_type="multipart/form-data",
            )
            with self.app.app_context():
                task = (
                    get_db()
                    .execute(
                        "SELECT document_meta_json FROM tasks ORDER BY id DESC LIMIT 1"
                    )
                    .fetchone()
                )
                self.assertEqual(json.loads(task[0])["check_rounds"], expected)

    def test_document_round_admin_settings_validate_default_and_maximum_together(self):
        for default, maximum in ((0, 5), (4, 3), (5, 6)):
            self.client.post(
                "/admin/settings",
                data={
                    "action": "concurrency",
                    "document_check_rounds": str(default),
                    "document_check_max_rounds": str(maximum),
                },
            )
            with self.app.app_context():
                self.assertEqual(get_setting("document_check_rounds"), 5)
                self.assertEqual(get_setting("document_check_max_rounds"), 5)
        self.client.post(
            "/admin/settings",
            data={
                "action": "concurrency",
                "document_check_rounds": "2",
                "document_check_max_rounds": "3",
            },
        )
        with self.app.app_context():
            self.assertEqual(get_setting("document_check_rounds"), 2)
            self.assertEqual(get_setting("document_check_max_rounds"), 3)

    def test_multiround_report_and_html_export_show_sources_and_raw_rounds(self):
        from app.reporting.rounds import build_round_result

        item = {
            "status": "issue",
            "description": "参数单位不一致",
            "excerpt": "电压 5mV",
            "category": "单位",
            "location": "第 2 节",
            "severity": "medium",
            "confidence": "high",
        }
        report = {"summary": "本轮检查完成", "items": [item]}
        result = {
            "code": "compliance",
            "name": "规范性",
            **build_round_result(
                "compliance",
                2,
                [
                    {
                        "round": number,
                        "status": "completed",
                        "report": report,
                        "result": json.dumps(report, ensure_ascii=False),
                    }
                    for number in (1, 2)
                ],
            ),
        }
        task_id = self._insert_task()
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (json.dumps([result]), task_id),
            )
            get_db().commit()
        for route in (f"/tasks/{task_id}", f"/tasks/{task_id}/export"):
            response = self.client.get(route)
            self.assertEqual(response.status_code, 200)
            text = response.get_data(as_text=True)
            self.assertIn("查看各轮结果", text)
            self.assertIn("发现 2/2 轮", text)
            self.assertIn("参数单位不一致", text)

    def test_multiround_error_is_visible_in_pages_polling_and_html_exports(self):
        from app.reporting.rounds import build_round_result
        from tests.test_document_rounds import completed, finding

        cause = "模型返回401：API KEY已过期<script>alert('error')</script>"
        for saved_generic_error in (False, True):
            failure = {"round": 2, "status": "failed", "error": cause}
            if not saved_generic_error:
                failure["authentication_failed"] = True
            result = {
                "code": "compliance",
                "name": "规范性",
                **build_round_result(
                    "compliance", 3, [completed(1, finding()), failure]
                ),
            }
            if saved_generic_error:
                result["error"] = (
                    "1/3 轮检查失败，已保留 1 轮成功结果，可重试未完成轮次。"
                )
            task_id = self._insert_task(status="partial")
            stored_result = json.dumps([result], ensure_ascii=False)
            with self.app.app_context():
                get_db().execute(
                    "UPDATE tasks SET result_json=? WHERE id=?",
                    (stored_result, task_id),
                )
                get_db().commit()
            for prefix in ("", "/admin"):
                for suffix in ("", "?_poll=1", "/export"):
                    with self.subTest(
                        saved_generic_error=saved_generic_error,
                        prefix=prefix,
                        suffix=suffix,
                    ):
                        response = self.client.get(f"{prefix}/tasks/{task_id}{suffix}")
                        self.assertEqual(response.status_code, 200)
                        html = (
                            response.get_json()["html"]
                            if suffix == "?_poll=1"
                            else response.get_data(as_text=True)
                        )
                        soup = BeautifulSoup(html, "html.parser")
                        error_box = _required_tag(
                            soup.select_one(".result-panel > .report-error")
                        )
                        message = error_box.get_text()
                        self.assertIn(f"第 2 轮：{cause}", message)
                        self.assertIn("已保留 1 轮成功结果", message)
                        self.assertIsNone(error_box.find_parent("details"))
                        self.assertIsNone(error_box.select_one("script"))
                        if not saved_generic_error:
                            self.assertIn("更新凭据或检查访问权限", message)
                        self.assertIn("电压单位不一致", soup.get_text())
            with self.app.app_context():
                self.assertEqual(
                    get_db()
                    .execute("SELECT result_json FROM tasks WHERE id=?", (task_id,))
                    .fetchone()[0],
                    stored_result,
                )

    def test_multiround_concise_fields_and_expandable_versions_in_pages_and_exports(
        self,
    ):
        from app.reporting.rounds import build_round_result
        from tests.test_document_rounds import completed, finding

        long = finding(
            "电压单位不一致；<script>原始补充说明</script>",
            impact="单位写法不同会影响操作准确性，读者可能误解参数含义。",
            suggestion="请按参数定义核对单位，并将单位写法统一。",
        )
        short = finding()
        results = [
            {
                "code": code,
                "name": name,
                **build_round_result(
                    code, 2, [completed(1, long), completed(2, short)]
                ),
            }
            for code, name in (("compliance", "规范性"), ("consistency", "一致性"))
        ]
        self.assertTrue(
            all(len(result["structured_report"]["items"]) == 1 for result in results)
        )
        task_id = self._insert_task()
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (json.dumps(results), task_id),
            )
            get_db().commit()

        for prefix in ("", "/admin"):
            for suffix in ("", "/export"):
                with self.subTest(prefix=prefix, suffix=suffix):
                    response = self.client.get(f"{prefix}/tasks/{task_id}{suffix}")
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    rows = soup.select(".report-item")
                    self.assertEqual(len(rows), 2)
                    for row in rows:
                        for field in ("description", "impact", "suggestion"):
                            cell = _required_tag(
                                row.select_one(f".report-field-{field}")
                            )
                            summary = _required_tag(
                                cell.select_one(":scope > .report-cell-text")
                            )
                            self.assertEqual(summary.get_text(strip=True), short[field])
                            versions = _required_tag(
                                cell.select_one("details.report-field-variants")
                            )
                            self.assertFalse(versions.has_attr("open"))
                            self.assertIn(
                                long[field], versions.get_text(" ", strip=True)
                            )
                            self.assertIn(
                                "第 1 轮第 1 条", versions.get_text(" ", strip=True)
                            )
                            self.assertIsNone(versions.select_one("script"))
                    self.assertEqual(
                        _required_tag(
                            soup.select_one(".cross-check-group-summary")
                        ).get_text(strip=True),
                        short["description"],
                    )
                    self.assertEqual(
                        [
                            node.get_text(strip=True)
                            for node in soup.select(".cross-check-member-description")
                        ],
                        [short["description"]] * 2,
                    )

            response = self.client.get(f"{prefix}/tasks/{task_id}/export.xlsx")
            self.assertEqual(response.status_code, 200)
            workbook = load_workbook(io.BytesIO(response.data))
            try:
                sheet = workbook[REPORT_EXPORT_SHEET_NAME]
                headers = [cell.value for cell in sheet[1]]
                for row in range(2, 4):
                    self.assertEqual(
                        sheet.cell(row, headers.index("问题描述") + 1).value,
                        short["description"],
                    )
                    self.assertEqual(
                        sheet.cell(row, headers.index("修改建议") + 1).value,
                        short["suggestion"],
                    )
                    self.assertEqual(
                        sheet.cell(
                            row, headers.index(REPORT_EXPORT_ITEM_ID_HEADER) + 1
                        ).value,
                        results[row - 2]["structured_report"]["items"][0]["id"],
                    )
                raw_replies = [
                    row[-1]
                    for row in workbook["检查轮次"].iter_rows(
                        min_row=2, values_only=True
                    )
                ]
                self.assertEqual(len(raw_replies), 4)
                self.assertIn(long["description"], raw_replies[0])
                self.assertIn(short["description"], raw_replies[1])
            finally:
                workbook.close()

    def test_navigation_version_follows_project_metadata(self):
        import tomllib

        with (Path(__file__).resolve().parents[1] / "pyproject.toml").open(
            "rb"
        ) as source:
            version = tomllib.load(source)["project"]["version"]
        for url in ("/", "/admin/tasks"):
            with self.subTest(url=url):
                html = BeautifulSoup(self.client.get(url).data, "html.parser")
                self.assertEqual(
                    html.select_one("#app-navigation .brand small").get_text(
                        strip=True
                    ),
                    f"v{version}",
                )

    def test_full_pages_include_local_frontend_injection(self):
        injection_path = (
            self.app.config["ROOT_DIR"] / "instance" / FRONTEND_INJECTION_FILENAME
        )
        injection_path.parent.mkdir(parents=True, exist_ok=True)
        injection_path.write_text(
            "<script data-local-frontend-injection>window.__uem_probe = true;</script>\n",
            encoding="utf-8",
            newline="\n",
        )

        response = self.client.get("/admin")
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        injected = soup.select_one("head script[data-local-frontend-injection]")

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(injected)
        self.assertIn("window.__uem_probe = true;", injected.string)

    def test_unreadable_local_injection_keeps_page_available(self):
        injection_path = (
            self.app.config["ROOT_DIR"] / "instance" / FRONTEND_INJECTION_FILENAME
        )
        injection_path.parent.mkdir(parents=True, exist_ok=True)
        injection_path.write_bytes(b"\xff\xfe")
        with self.assertLogs(self.app.logger.name, level="WARNING") as logs:
            response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn("读取本地前端注入片段失败", "\n".join(logs.output))

    def test_list_partials_skip_local_frontend_injection(self):
        injection_path = (
            self.app.config["ROOT_DIR"] / "instance" / FRONTEND_INJECTION_FILENAME
        )
        injection_path.parent.mkdir(parents=True, exist_ok=True)
        injection_path.write_text(
            "<script data-local-frontend-injection>window.__uem_probe = true;</script>\n",
            encoding="utf-8",
            newline="\n",
        )

        with patch("app.web.presentation._local_frontend_injection_path") as local_path:
            response = self.client.get("/", query_string={"_partial": "1"})
        local_path.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            "data-local-frontend-injection", response.get_data(as_text=True)
        )

    def test_user_filters_match_console_and_preserve_owner_scope(self):
        routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )
        for task_type, route, console in routes:
            matching = self._insert_task(
                task_type=task_type, original_filename="筛选目标.pdf"
            )
            self._insert_task(
                task_type=task_type, original_filename="筛选目标.pdf", status="queued"
            )
            other = self._insert_task(
                task_type=task_type, original_filename="筛选目标.pdf", ip="10.0.0.8"
            )
            for partial in (False, True):
                with self.subTest(task_type=task_type, partial=partial):
                    response = self.client.get(
                        route,
                        query_string={
                            "status": "completed",
                            "keyword": "筛选目标",
                            "_partial": "1" if partial else "0",
                        },
                    )
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    self.assertEqual(
                        {
                            int(row["data-task-id"])
                            for row in soup.select("[data-task-id]")
                        },
                        {matching},
                    )
                    self.assertIsNone(soup.select_one(f'[data-task-id="{other}"]'))
                    if not partial:
                        self.assertEqual(
                            {
                                control["name"]
                                for control in soup.select("[data-task-filters] [name]")
                            },
                            {"status", "keyword", "review_status", "per_page"},
                        )
                        self.assertIsNotNone(
                            soup.select_one(
                                "[data-auto-refresh-toggle] + [data-manual-task-refresh]"
                            )
                        )
                    else:
                        self.assertIsNone(
                            soup.select_one("html, .create-panel, .topbar, script")
                        )
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
            console_page = self.client.get(
                console, query_string={"status": "completed", "keyword": "筛选目标"}
            )
            console_soup = BeautifulSoup(
                console_page.get_data(as_text=True), "html.parser"
            )
            self.assertEqual(
                {
                    int(row["data-task-id"])
                    for row in console_soup.select("[data-task-id]")
                },
                {matching, other},
            )
            injection = self.client.get(
                route, query_string={"keyword": "' OR 1=1 --", "_partial": "1"}
            )
            self.assertNotIn("data-task-id=", injection.get_data(as_text=True))

    def test_list_fragments_skip_submission_data_and_keep_clean_action_urls(self):
        self._insert_task(status="failed")
        for route in (
            "/",
            "/consistency",
            "/language-consistency",
            "/images",
            "/videos",
            "/admin/tasks",
            "/admin/consistency",
            "/admin/language-consistency",
            "/admin/images",
            "/admin/videos",
        ):
            with (
                self.subTest(route=route),
                patch(
                    "app.web.task_lists.get_enabled_models",
                    side_effect=AssertionError("加载模型"),
                ),
                patch(
                    "app.web.task_lists.get_enabled_check_items",
                    side_effect=AssertionError("加载检查项"),
                ),
            ):
                response = self.client.get(
                    route,
                    query_string={
                        "_partial": "1",
                        "status": "failed",
                        "keyword": "测试",
                    },
                )
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                self.assertIsNotNone(soup.select_one('[data-refresh-region="stats"]'))
                region = soup.select_one('[data-refresh-region="task-list"]')
                self.assertNotIn("_partial", region["data-list-url"])
                for target in soup.select('input[name="next"]'):
                    self.assertNotIn("_partial", target["value"])
                    self.assertIn("status=failed", target["value"])

    def test_user_pagination_keeps_filters_and_bounds_page_to_filtered_count(self):
        ids = [self._insert_task(original_filename="目标文档.txt") for _ in range(25)]
        self._insert_task(original_filename="其他文档.txt")
        self._insert_task(original_filename="目标文档.txt", status="queued")
        response = self.client.get(
            "/",
            query_string={
                "status": "completed",
                "review_status": "empty",
                "keyword": "目标",
                "per_page": "20",
                "page": "99",
                "_partial": "1",
            },
        )
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(
            {int(row["data-task-id"]) for row in soup.select("[data-task-id]")},
            set(ids[:5]),
        )
        self.assertIn("共 25 条", soup.get_text())
        self.assertEqual(
            soup.select_one('.page-jump-form input[name="page"]')["value"], "2"
        )
        for form in soup.select(".pagination form"):
            self.assertEqual(form.select_one('[name="keyword"]')["value"], "目标")
            self.assertEqual(form.select_one('[name="status"]')["value"], "completed")
            self.assertEqual(
                form.select_one('[name="review_status"]')["value"], "empty"
            )

    def test_model_output_requires_task_access_and_reads_only_new_records(self):
        from app.tasks.model_output import ModelOutputRecorder

        task_id = self._insert_task(status="running")
        other_id = self._insert_task(ip="10.0.0.8")
        record = ModelOutputRecorder(self.app, task_id).for_checks(["check"])
        record({"kind": "thinking", "text": "分析", "stream": "one", "attempt": 1})
        record({"kind": "end", "stream": "one", "attempt": 1})
        with patch(
            "app.web.task_routes.task_report_context",
            side_effect=AssertionError("loaded report"),
        ):
            response = self.client.get(f"/admin/tasks/{task_id}/model-output")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        payload = response.get_json()
        self.assertEqual(payload["events"][0]["text"], "分析")
        self.assertTrue(payload["active"])
        self.assertEqual(
            self.client.get(
                f"/tasks/{task_id}/model-output?cursor={payload['cursor']}"
            ).get_json()["events"],
            [],
        )
        self.assertEqual(
            self.client.get(f"/tasks/{other_id}/model-output").status_code, 404
        )
        self.assertEqual(
            self.client.get("/admin/tasks/99999/model-output").status_code, 404
        )
        for cursor in ["-1", "9999999999999999999999999", "invalid"]:
            self.assertEqual(
                self.client.get(
                    f"/admin/tasks/{task_id}/model-output?cursor={cursor}"
                ).status_code,
                400,
            )
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(
            self.client.get(f"/admin/tasks/{task_id}/model-output").status_code, 302
        )

    def test_model_output_state_only_reads_check_status_without_output_or_report(self):
        from app.tasks.activity import initialize_activity, update_check_activity

        task_id = self._insert_task(status="running")
        with self.app.app_context():
            initialize_activity(
                task_id, None, checks=[{"code": "demo", "name": "检查", "execution": 2}]
            )
            update_check_activity(task_id, None, ["demo"], "retrying", 3)
        for prefix in ("/tasks", "/admin/tasks"):
            with (
                self.subTest(prefix=prefix),
                patch(
                    "app.web.task_activity.read_model_output",
                    side_effect=AssertionError("read output"),
                ),
                patch(
                    "app.web.task_routes.task_report_context",
                    side_effect=AssertionError("read report"),
                ),
            ):
                response = self.client.get(
                    f"{prefix}/{task_id}/model-output?state_only=1&cursor=123"
                )
                self.assertEqual(response.status_code, 200)
                data = response.get_json()
                self.assertEqual(data["events"], [])
                self.assertEqual(data["cursor"], 123)
                self.assertEqual(data["checks"]["demo"]["phase"], "retrying")
                self.assertEqual(data["checks"]["demo"]["attempt"], 3)
                self.assertEqual(data["checks"]["demo"]["execution"], 2)

    def test_retry_pending_hides_error_before_old_execution_exits(self):
        from app.tasks.activity import finish_check_activity, initialize_activity

        task_id, _, snapshot, previous = self._insert_retryable_task()
        with self.app.app_context():
            get_db().execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
            get_db().commit()
            initialize_activity(task_id, None, checks=snapshot)
            finish_check_activity(task_id, None, "check-b", failed=True)
        response = self.client.post(
            f"/tasks/{task_id}/retry-check", json={"code": "check-b", "execution": 0}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["output_execution"], 1)
        self.assertEqual(response.get_json()["execution"], 0)
        for prefix in ("/tasks", "/admin/tasks"):
            response = self.client.get(f"{prefix}/{task_id}?_poll=1")
            soup = BeautifulSoup(response.get_json()["html"], "html.parser")
            retried = soup.select_one('[data-detail-result="check-b"]')
            self.assertEqual(retried["data-output-execution"], "1")
            self.assertIsNone(retried.select_one(".report-error"))
            self.assertNotIn(previous[1]["result"], retried.get_text())
            self.assertIn(
                previous[0]["result"],
                soup.select_one('[data-detail-result="check-a"]').get_text(),
            )

    def test_model_output_is_collapsed_above_report_and_escapes_text(self):
        task_id = self._insert_task()
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (
                    json.dumps(
                        [
                            {
                                "code": "demo",
                                "name": "检查",
                                "result": '<script>alert("output")</script>',
                            }
                        ]
                    ),
                    task_id,
                ),
            )
            get_db().commit()
        response = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        article = soup.select_one("[data-detail-result]")
        output = article.select_one("[data-model-output]")
        self.assertFalse(output.has_attr("open"))
        self.assertIn("模型输出内容", output.select_one("summary").get_text())
        self.assertIsNone(output.select_one("script"))
        self.assertIn(
            '<script>alert("output")</script>', output.select_one("pre").get_text()
        )
        self.assertNotIn("查看原始结果", article.get_text())
        self.assertLess(
            str(article).index("data-model-output"),
            str(article).index(
                str(
                    article.select_one(
                        ".report-table-wrap, .report-review-list, .result-text, .result-summary"
                    )
                )
            ),
        )

    def test_detail_polls_activity_without_rerendering_unchanged_results(self):
        from app.tasks.activity import (
            finish_check_activity,
            initialize_activity,
            update_check_activity,
        )

        task_id = self._insert_task(status="running")
        with self.app.app_context():
            initialize_activity(
                task_id,
                None,
                phase="checking",
                checks=[{"code": "demo", "name": "演示检查"}],
            )
            update_check_activity(task_id, None, ["demo"], "thinking", 1)
        page = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(page.get_data(as_text=True), "html.parser")
        self.assertIsNone(soup.select_one('meta[http-equiv="refresh"]'))
        self.assertEqual(
            soup.select_one("[data-check-activity]").get_text(strip=True), "状态：思考"
        )
        self.assertFalse(soup.select_one("[data-cancel-check]").has_attr("hidden"))
        revision = soup.select_one("[data-task-detail]")["data-detail-revision"]
        with patch(
            "app.web.task_routes.task_report_context",
            side_effect=AssertionError("report rerendered"),
        ):
            response = self.client.get(
                f"/admin/tasks/{task_id}",
                query_string={"_poll": "1", "revision": revision},
            )
        payload = response.get_json()
        self.assertEqual(payload["status_label"], "检查")
        self.assertNotIn("html", payload)
        with self.app.app_context():
            finish_check_activity(task_id, None, "demo")
        finished_item_page = self.client.get(f"/admin/tasks/{task_id}")
        finished_soup = BeautifulSoup(
            finished_item_page.get_data(as_text=True), "html.parser"
        )
        self.assertTrue(
            finished_soup.select_one("[data-check-activity]").has_attr("hidden")
        )

    def test_cancel_check_before_execution_on_user_and_admin_pages(self):
        checks = [{"code": "demo", "name": "演示检查", "prompt": "检查"}]
        for prefix in ("/tasks", "/admin/tasks"):
            for status in ("queued", "running"):
                for task_type in (
                    DOCUMENT_TASK_TYPE,
                    CONSISTENCY_TASK_TYPE,
                    LANGUAGE_CONSISTENCY_TASK_TYPE,
                ):
                    with self.subTest(
                        prefix=prefix, status=status, task_type=task_type
                    ):
                        task_id = self._insert_task(status=status, task_type=task_type)
                        with self.app.app_context():
                            get_db().execute(
                                "UPDATE tasks SET checks_snapshot_json=? WHERE id=?",
                                (json.dumps(checks), task_id),
                            )
                            get_db().commit()
                        url = f"{prefix}/{task_id}"
                        page = self.client.get(url)
                        self.assertEqual(page.status_code, 200)
                        soup = BeautifulSoup(page.get_data(as_text=True), "html.parser")
                        button = soup.select_one(".check-heading [data-cancel-check]")
                        self.assertEqual(button.get_text(strip=True), "取消执行")
                        self.assertFalse(button.has_attr("hidden"))
                        self.assertEqual(
                            soup.select_one("[data-check-activity]").get_text(
                                strip=True
                            ),
                            "状态：待执行",
                        )
                        self.assertEqual(
                            soup.select_one("[data-model-output] summary").get_text(
                                strip=True
                            ),
                            "模型输出内容",
                        )
                        self.assertEqual(
                            self.client.post(
                                f"{url}/cancel-check", json={"code": "missing"}
                            ).status_code,
                            409,
                        )
                        response = self.client.post(
                            f"{url}/cancel-check", json={"code": "demo"}
                        )
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.get_json()["status"], "canceled")
                        payload = self.client.get(
                            url,
                            query_string={
                                "_poll": "1",
                                "revision": soup.select_one("[data-task-detail]")[
                                    "data-detail-revision"
                                ],
                            },
                        ).get_json()
                        self.assertEqual(payload["checks"]["demo"]["phase"], "canceled")
                        self.assertEqual(payload["status"], status)
                        canceled = BeautifulSoup(payload["html"], "html.parser")
                        self.assertTrue(
                            canceled.select_one("[data-check-activity]").has_attr(
                                "hidden"
                            )
                        )
                        self.assertIn(
                            "本检查项已取消", canceled.select_one(".report-error").text
                        )
                        self.assertFalse(
                            canceled.select_one("[data-retry-check]").has_attr("hidden")
                        )
                        self.assertTrue(
                            canceled.select_one("[data-cancel-check]").has_attr(
                                "hidden"
                            )
                        )
                        self.assertIsNone(canceled.select_one(".result-text"))

    def test_cancel_check_is_scoped_to_active_supported_items(self):
        from app.tasks.activity import (
            finish_check_activity,
            initialize_activity,
            task_activities,
            update_check_activity,
        )

        for task_type in (
            DOCUMENT_TASK_TYPE,
            CONSISTENCY_TASK_TYPE,
            LANGUAGE_CONSISTENCY_TASK_TYPE,
        ):
            with self.subTest(task_type=task_type):
                task_id = self._insert_task(status="running", task_type=task_type)
                with self.app.app_context():
                    initialize_activity(
                        task_id,
                        None,
                        phase="checking",
                        checks=[{"code": "demo", "name": "演示检查"}],
                    )
                    update_check_activity(task_id, None, ["demo"], "output", 1)
                self.assertEqual(
                    self.client.post(
                        f"/admin/tasks/{task_id}/cancel-check", json={"code": "missing"}
                    ).status_code,
                    409,
                )
                response = self.client.post(
                    f"/admin/tasks/{task_id}/cancel-check", json={"code": "demo"}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["status"], "canceling")
                with self.app.app_context():
                    self.assertTrue(
                        task_activities([task_id])[task_id]["checks"]["demo"][
                            "cancel_requested"
                        ]
                    )
                    self.assertEqual(
                        get_db()
                        .execute(
                            "SELECT cancel_requested FROM tasks WHERE id = ?",
                            (task_id,),
                        )
                        .fetchone()[0],
                        0,
                    )
                    finish_check_activity(task_id, None, "demo")
                self.assertEqual(
                    self.client.post(
                        f"/admin/tasks/{task_id}/cancel-check", json={"code": "demo"}
                    ).status_code,
                    409,
                )
        media_id = self._insert_task(status="running", task_type=IMAGE_TASK_TYPE)
        self.assertEqual(
            self.client.post(
                f"/admin/tasks/{media_id}/cancel-check", json={"code": "demo"}
            ).status_code,
            400,
        )

    def test_queued_retry_only_allows_canceling_items_in_retry_scope(self):
        from app.tasks.activity import activity_key, task_activities

        task_id, _, _, _ = self._insert_retryable_task()
        with self.app.app_context():
            set_setting(
                activity_key(task_id),
                json.dumps(
                    {
                        "claim_token": None,
                        "checks": {"check-a": {"name": "检查 A", "phase": "pending"}},
                    }
                ),
            )
        self.assertEqual(
            self.client.post(f"/admin/tasks/{task_id}/retry").status_code, 302
        )
        with self.app.app_context():
            checks = task_activities([task_id])[task_id]["checks"]
            self.assertEqual(list(checks), ["check-b"])
            self.assertEqual(checks["check-b"]["execution"], 1)
            self.assertEqual(checks["check-b"]["phase"], "pending")
        page = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(page.get_data(as_text=True), "html.parser")
        self.assertTrue(
            soup.select_one('[data-cancel-check="check-a"]').has_attr("hidden")
        )
        self.assertFalse(
            soup.select_one('[data-cancel-check="check-b"]').has_attr("hidden")
        )
        self.assertEqual(
            self.client.post(
                f"/admin/tasks/{task_id}/cancel-check", json={"code": "check-a"}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                f"/admin/tasks/{task_id}/cancel-check",
                json={"code": "check-b", "execution": 0},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                f"/admin/tasks/{task_id}/cancel-check",
                json={"code": "check-b", "execution": 1},
            ).status_code,
            200,
        )

    def test_single_retry_uses_snapshot_when_current_model_is_removed(self):
        from app.models.client import LLMError
        from app.tasks.runner import TaskRunner
        from app.tasks.supervisor import TaskSupervisor

        for prefix in ("/tasks", "/admin/tasks"):
            with self.subTest(prefix=prefix):
                task_id, provider_id, _, previous = self._insert_retryable_task()
                with self.app.app_context():
                    db = get_db()
                    db.execute(
                        "DELETE FROM user_model_configs WHERE provider_id=?",
                        (provider_id,),
                    )
                    db.execute(
                        "UPDATE user_model_providers SET api_base='https://changed.invalid', request_timeout=1 WHERE id=?",
                        (provider_id,),
                    )
                    db.execute(
                        "UPDATE tasks SET document_text='快照正文' WHERE id=?",
                        (task_id,),
                    )
                    db.commit()
                url = f"{prefix}/{task_id}"
                page = BeautifulSoup(
                    self.client.get(url).get_data(as_text=True), "html.parser"
                )
                self.assertTrue(
                    page.select_one('[data-retry-check="check-a"]').has_attr("hidden")
                )
                self.assertFalse(
                    page.select_one('[data-retry-check="check-b"]').has_attr("hidden")
                )
                response = self.client.post(
                    f"{url}/retry-check", json={"code": "check-b", "execution": 0}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.client.post(
                        f"{url}/retry-check", json={"code": "check-b", "execution": 0}
                    ).status_code,
                    409,
                )
                with self.app.app_context():
                    [(claimed_id, token)] = TaskSupervisor(
                        self.app
                    )._claim_available_tasks()
                    self.assertEqual(claimed_id, task_id)
                with patch(
                    "app.tasks.runner.run_check", side_effect=LLMError("模型不存在")
                ) as model:
                    TaskRunner(self.app).run(task_id, token)
                model.assert_called_once()
                args = model.call_args.kwargs
                self.assertEqual(args["check_name"], "检查 B")
                self.assertEqual(args["prompt"], "执行检查 B")
                self.assertEqual(args["model_name"], "snapshot-model")
                self.assertEqual(
                    args["api_base"], "https://snapshot.test/v1/chat/completions"
                )
                self.assertEqual(args["request_timeout"], 77)
                self.assertTrue(args["force_disable_thinking"])
                self.assertEqual(args["reasoning_effort"], "high")
                self.assertEqual(args["api_key"], "retry-secret")
                with self.app.app_context():
                    task = (
                        get_db()
                        .execute("SELECT * FROM tasks WHERE id=?", (task_id,))
                        .fetchone()
                    )
                    self.assertEqual(task["status"], "partial")
                    self.assertIsNone(task["api_key"])
                    results = json.loads(task["result_json"])
                    self.assertEqual(results[0], previous[0])
                    self.assertEqual(results[1]["error"], "模型不存在")
                    self.assertEqual(results[1]["execution"], 1)
                page = BeautifulSoup(
                    self.client.get(url).get_data(as_text=True), "html.parser"
                )
                self.assertFalse(
                    page.select_one('[data-retry-check="check-b"]').has_attr("hidden")
                )

    def test_single_retry_accepts_canceled_result_and_keeps_successful_result(self):
        task_id, _, _, results = self._insert_retryable_task()
        results[1]["canceled"] = True
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET status='canceled', result_json=? WHERE id=?",
                (json.dumps(results), task_id),
            )
            get_db().commit()
        url = f"/admin/tasks/{task_id}"
        self.assertEqual(
            self.client.post(
                f"{url}/retry-check", json={"code": "check-b", "execution": 0}
            ).status_code,
            200,
        )
        page = BeautifulSoup(self.client.get(url).get_data(as_text=True), "html.parser")
        pending = page.select_one('[data-detail-result="check-b"]')
        self.assertEqual(
            pending.select_one("[data-check-activity]").get_text(strip=True),
            "状态：待执行",
        )
        self.assertFalse(pending.select_one("[data-cancel-check]").has_attr("hidden"))
        self.assertTrue(pending.select_one("[data-retry-check]").has_attr("hidden"))
        self.assertIsNone(pending.select_one(".report-error"))
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT * FROM tasks WHERE id=?", (task_id,))
                .fetchone()
            )
            self.assertEqual(json.loads(task["retry_check_codes_json"]), ["check-b"])
            self.assertEqual(json.loads(task["result_json"])[0], results[0])

    def test_single_retry_validates_request_and_owner_and_keeps_media_grouped(self):
        task_id, _, _, _ = self._insert_retryable_task()
        for data in (
            [],
            {},
            {"code": "check-b", "execution": True},
            {"code": "check-b", "execution": -1},
        ):
            self.assertEqual(
                self.client.post(
                    f"/tasks/{task_id}/retry-check", json=data
                ).status_code,
                400,
            )
        for code in ("missing", "check-a"):
            self.assertEqual(
                self.client.post(
                    f"/tasks/{task_id}/retry-check", json={"code": code, "execution": 0}
                ).status_code,
                409,
            )
        foreign_id, _, _, _ = self._insert_retryable_task(owner_subject="ip:10.0.0.9")
        self._logout_test_client()
        self.assertEqual(
            self.client.post(
                f"/tasks/{foreign_id}/retry-check",
                json={"code": "check-b", "execution": 0},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/admin/tasks/{foreign_id}/retry-check",
                json={"code": "check-b", "execution": 0},
            ).status_code,
            403,
        )
        for task_type in (IMAGE_TASK_TYPE, VIDEO_TASK_TYPE):
            media_id, _, _, _ = self._insert_retryable_task(task_type=task_type)
            with self.app.app_context():
                get_db().execute(
                    "UPDATE tasks SET status='running' WHERE id=?", (media_id,)
                )
                get_db().commit()
            self.assertEqual(
                self.client.post(
                    f"/tasks/{media_id}/retry-check",
                    json={"code": "check-b", "execution": 0},
                ).status_code,
                409,
            )
            with self.app.app_context():
                get_db().execute(
                    "UPDATE tasks SET status='partial' WHERE id=?", (media_id,)
                )
                get_db().commit()
            self.assertEqual(
                self.client.post(
                    f"/tasks/{media_id}/retry-check",
                    json={"code": "check-b", "execution": 0},
                ).status_code,
                200,
            )

    def test_user_cannot_poll_or_cancel_another_owners_check(self):
        from app.tasks.activity import (
            initialize_activity,
            task_activities,
            update_check_activity,
        )

        task_id = self._insert_task(status="running", owner_subject="ip:10.0.0.2")
        with self.app.app_context():
            initialize_activity(
                task_id,
                None,
                phase="checking",
                checks=[{"code": "demo", "name": "演示"}],
            )
            update_check_activity(task_id, None, ["demo"], "thinking", 1)
        self._logout_test_client()
        self.assertEqual(self.client.get(f"/tasks/{task_id}?_poll=1").status_code, 404)
        self.assertEqual(
            self.client.post(
                f"/tasks/{task_id}/cancel-check", json={"code": "demo"}
            ).status_code,
            404,
        )
        with self.app.app_context():
            self.assertFalse(
                task_activities([task_id])[task_id]["checks"]["demo"].get(
                    "cancel_requested", False
                )
            )

    def _logout_test_client(self):
        with self.client.session_transaction() as session:
            session.clear()

    def _configure_provider(
        self,
        owner_subject: str = "ip:127.0.0.1",
        api_key: str = "provider-secret",
        reasoning_effort: str | None = None,
    ) -> str:
        with self.app.app_context():
            now = "2026-05-01 09:00:00"
            cursor = get_db().execute(
                """
                INSERT INTO user_model_providers(
                    owner_subject, name, api_base, api_key,
                    request_timeout, max_input_chars, is_active, created_at, updated_at
                )
                VALUES (?, '测试提供商', 'https://example.test/v1/chat/completions', ?,
                        30, 80000, 1, ?, ?)
                """,
                (owner_subject, api_key, now, now),
            )
            provider_id = cursor.lastrowid
            get_db().execute(
                """
                INSERT INTO user_model_configs(
                    provider_id, model_name, force_disable_thinking, reasoning_effort,
                    sort_order, created_at, updated_at
                )
                VALUES (?, 'model-a', 0, ?, 10, ?, ?)
                """,
                (provider_id, reasoning_effort, now, now),
            )
            get_db().commit()
        return f"{provider_id}:0:model-a"

    def _assert_task_uses_provider_reference(
        self,
        task,
        model_id: str,
        expected_reasoning_effort: str | None = None,
    ):
        self.assertEqual(task["provider_id"], int(model_id.split(":", 1)[0]))
        self.assertEqual(task["provider_name"], "测试提供商")
        self.assertEqual(task["model_name"], "model-a")
        self.assertEqual(task["api_base"], "https://example.test/v1/chat/completions")
        self.assertIsNone(task["api_key"])
        self.assertEqual(task["provider_type"], "openai")
        self.assertEqual(task["request_timeout"], 30)
        self.assertEqual(task["max_input_chars"], 80000)
        self.assertEqual(task["reasoning_effort"], expected_reasoning_effort)

    def _reject_task_inserts(self):
        with self.app.app_context():
            db = get_db()
            db.execute(
                """
                CREATE TRIGGER reject_task_insert
                BEFORE INSERT ON tasks
                BEGIN
                    SELECT RAISE(ABORT, 'forced task insert failure');
                END
                """
            )
            db.commit()

    def _insert_task(
        self,
        *,
        task_type: str = DOCUMENT_TASK_TYPE,
        ip: str = "127.0.0.1",
        original_filename: str = "测试文档.txt",
        status: str = "completed",
        created_at: str = "2026-05-01 10:00:00",
        username_snapshot: str | None = None,
        owner_subject: str | None = None,
        owner_name_snapshot: str | None = None,
        owner_source: str | None = None,
    ):
        if owner_subject is None:
            owner_subject = f"ip:{ip}"
        if owner_source is None:
            owner_source = "ip"
        with self.app.app_context():
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, username_snapshot, owner_subject, owner_name_snapshot, owner_source,
                    original_filename, stored_filename, file_type,
                    file_size, checks_json, model_name, api_base, status, progress, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'stored.txt', 'txt', 12, '[]', 'model-a', 'https://example.test/v1/chat/completions', ?, 100, ?, ?)
                """,
                (
                    task_type,
                    ip,
                    username_snapshot,
                    owner_subject,
                    owner_name_snapshot,
                    owner_source,
                    original_filename,
                    status,
                    created_at,
                    created_at,
                ),
            )
            get_db().commit()
            return cursor.lastrowid

    def _insert_retryable_task(
        self,
        *,
        status: str = "partial",
        task_type: str = DOCUMENT_TASK_TYPE,
        owner_subject: str = "ip:127.0.0.1",
        provider_api_key: str = "retry-secret",
    ) -> tuple[int, int, list[dict], list[dict]]:
        model_id = self._configure_provider(
            owner_subject=owner_subject,
            api_key=provider_api_key,
        )
        provider_id = int(model_id.split(":", 1)[0])
        task_id = self._insert_task(
            task_type=task_type,
            status=status,
            owner_subject=owner_subject,
        )
        check_snapshot = [
            {"code": "check-a", "name": "检查 A", "prompt": "执行检查 A"},
            {"code": "check-b", "name": "检查 B", "prompt": "执行检查 B"},
        ]
        results = (
            [
                {
                    "code": "check-a",
                    "name": "检查 A",
                    "result": "原成功结果",
                    "item_classifications": {"item-1": "issue"},
                },
                {
                    "code": "check-b",
                    "name": "检查 B",
                    "result": "失败时的部分输出",
                    "error": "首次检查失败",
                },
            ]
            if status == "partial"
            else []
        )
        with self.app.app_context():
            get_db().execute(
                """
                UPDATE tasks
                SET checks_json = ?,
                    checks_snapshot_json = ?,
                    provider_id = ?,
                    provider_name = '原提供商快照',
                    model_name = 'snapshot-model',
                    api_base = 'https://snapshot.test/v1/chat/completions',
                    api_key = NULL,
                    request_timeout = 77,
                    max_input_chars = 12345,
                    force_disable_thinking = 1,
                    reasoning_effort = 'high',
                    result_json = ?,
                    summary = '原任务摘要',
                    error = '原任务错误'
                WHERE id = ?
                """,
                (
                    json.dumps(["current-check"]),
                    json.dumps(check_snapshot, ensure_ascii=False),
                    provider_id,
                    json.dumps(results, ensure_ascii=False) if results else None,
                    task_id,
                ),
            )
            get_db().commit()
        return int(task_id), provider_id, check_snapshot, results

    def _insert_cache_task(
        self,
        *,
        original_filename: str,
        stored_filename: str,
        status: str = "completed",
        finished_at: str = "2026-05-01 10:00:00",
        task_type: str = DOCUMENT_TASK_TYPE,
        document_meta_json: str = "{}",
        document_text: str = "缓存正文",
        result_json: str = '[{"result":"历史报告"}]',
    ) -> int:
        with self.app.app_context():
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, owner_subject, original_filename, stored_filename,
                    file_type, file_size, document_text, document_meta_json, result_json,
                    checks_json, model_name, api_base, status, progress,
                    created_at, updated_at, finished_at
                )
                VALUES (?, '127.0.0.1', 'ip:127.0.0.1', ?, ?, 'pdf', 1, ?, ?, ?,
                        '[]', 'model-a', 'https://example.test/v1/chat/completions', ?, 100,
                        ?, ?, ?)
                """,
                (
                    task_type,
                    original_filename,
                    stored_filename,
                    document_text,
                    document_meta_json,
                    result_json,
                    status,
                    finished_at,
                    finished_at,
                    finished_at
                    if status in {"completed", "failed", "canceled"}
                    else None,
                ),
            )
            get_db().commit()
            return int(cursor.lastrowid)

    def _insert_report_task(self, *, status: str = "completed"):
        structured_report = {
            "summary": "发现 1 个明确问题，1 个建议。",
            "items": [
                {
                    "status": "issue",
                    "category": "参数不一致",
                    "location": "第1章",
                    "description": "参数 A 前后不一致",
                    "suggestion": "统一参数 A。",
                },
                {
                    "status": "suggestion",
                    "category": "补充说明",
                    "location": "第2章",
                    "description": "未说明温度范围",
                    "suggestion": "补充适用温度范围。",
                },
            ],
        }
        result_json = [
            {
                "code": "consistency",
                "name": "全文一致性检查",
                "result": json.dumps(structured_report, ensure_ascii=False),
            }
        ]
        with self.app.app_context():
            now = "2026-05-23 13:00:00"
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        ?, 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    status,
                    now,
                    now,
                ),
            )
            get_db().commit()
            return cursor.lastrowid

    def test_admin_delete_task_reports_locked_file_without_removing_task(self):
        self._insert_task()
        upload_path = Path(self.app.config["UPLOAD_FOLDER"]) / "stored.txt"
        upload_path.write_text("content", encoding="utf-8")
        with self.app.app_context():
            task_id = (
                get_db()
                .execute("SELECT id FROM tasks WHERE stored_filename = 'stored.txt'")
                .fetchone()["id"]
            )

        with patch(
            "app.tasks.runtime.artifacts.remove_file",
            return_value=(False, "[WinError 32] 文件正被占用"),
        ):
            response = self.client.post(
                f"/admin/tasks/{task_id}/delete", follow_redirects=True
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("任务文件正被其他程序使用", response.get_data(as_text=True))
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
        self.assertIsNotNone(task)
        self.assertTrue(upload_path.exists())

    def test_admin_delete_task_removes_report_suppression_hits(self):
        task_id = self._insert_task()
        with self.app.app_context():
            db = get_db()
            now = "2026-05-01 10:05:00"
            rule_id = db.execute(
                """
                INSERT INTO report_suppression_rules(
                    task_type, check_code, fingerprint, item_json, created_at, updated_at
                )
                VALUES (?, 'typo', 'fingerprint', '{}', ?, ?)
                """,
                (DOCUMENT_TASK_TYPE, now, now),
            ).lastrowid
            db.execute(
                """
                INSERT INTO report_suppression_hits(
                    rule_id, task_id, result_code, item_id, item_json, created_at
                )
                VALUES (?, ?, 'typo', 'item-1', '{}', ?)
                """,
                (rule_id, task_id, now),
            )
            db.commit()

        response = self.client.post(f"/admin/tasks/{task_id}/delete")

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            hit = (
                get_db()
                .execute(
                    "SELECT id FROM report_suppression_hits WHERE task_id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertIsNone(hit)

    def test_task_list_and_download_follow_actual_source_file_state(self):
        task_id = self._insert_task()
        upload_path = Path(self.app.config["UPLOAD_FOLDER"]) / "stored.txt"

        missing_list = self.client.get("/admin/tasks")
        self.assertEqual(missing_list.status_code, 200)
        missing_soup = BeautifulSoup(missing_list.get_data(as_text=True), "html.parser")
        missing_row = _required_tag(
            missing_soup.select_one(f'tr[data-task-id="{task_id}"]')
        )
        self.assertIn("原文件已清理或缺失", missing_row.get_text(" ", strip=True))
        self.assertIsNotNone(missing_row.select_one(".source-file-status-missing"))
        self.assertIsNone(missing_row.select_one(".task-download-link"))
        self.assertIsNone(missing_row.select_one('.action-menu a[role="menuitem"]'))

        missing_detail = self.client.get(f"/admin/tasks/{task_id}")
        self.assertEqual(missing_detail.status_code, 200)
        missing_detail_soup = BeautifulSoup(
            missing_detail.get_data(as_text=True), "html.parser"
        )
        self.assertIsNotNone(
            missing_detail_soup.select_one(".source-file-status-missing")
        )
        self.assertIsNone(missing_detail_soup.select_one(".source-file-download-link"))

        missing_download = self.client.get(
            f"/admin/tasks/{task_id}/document",
            follow_redirects=True,
        )
        self.assertEqual(missing_download.status_code, 200)
        self.assertIn(
            "原文件已清理或缺失，无法下载", missing_download.get_data(as_text=True)
        )

        upload_path.write_text("restored", encoding="utf-8")

        restored_list = self.client.get("/admin/tasks")
        self.assertEqual(restored_list.status_code, 200)
        restored_soup = BeautifulSoup(
            restored_list.get_data(as_text=True), "html.parser"
        )
        restored_row = _required_tag(
            restored_soup.select_one(f'tr[data-task-id="{task_id}"]')
        )
        self.assertNotIn("原文件已清理或缺失", restored_row.get_text(" ", strip=True))
        download_link = _required_tag(restored_row.select_one(".task-download-link"))
        menu_link = _required_tag(
            restored_row.select_one('.action-menu a[role="menuitem"]')
        )
        self.assertEqual(download_link.get("href"), menu_link.get("href"))

        restored_detail = self.client.get(f"/admin/tasks/{task_id}")
        self.assertEqual(restored_detail.status_code, 200)
        restored_detail_soup = BeautifulSoup(
            restored_detail.get_data(as_text=True), "html.parser"
        )
        self.assertIsNotNone(
            restored_detail_soup.select_one(".source-file-status-available")
        )
        download_link = _required_tag(
            restored_detail_soup.select_one(".source-file-download-link")
        )
        self.assertEqual(download_link.get_text(" ", strip=True), "下载原文件")

        with self.client.get(f"/admin/tasks/{task_id}/document") as restored_download:
            self.assertEqual(restored_download.status_code, 200)
            self.assertEqual(restored_download.data, b"restored")

    def test_multi_document_download_requires_every_source_file(self):
        task_id = self._insert_task(task_type=CONSISTENCY_TASK_TYPE)
        upload_dir = Path(self.app.config["UPLOAD_FOLDER"])
        first_path = upload_dir / "first.txt"
        second_path = upload_dir / "second.txt"
        first_path.write_text("first", encoding="utf-8")
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET document_meta_json = ? WHERE id = ?",
                (
                    json.dumps(
                        {
                            "groups": [
                                {
                                    "role": "master",
                                    "label": "素材文档",
                                    "files": [
                                        {
                                            "original_filename": "first.txt",
                                            "stored_filename": "first.txt",
                                            "file_type": "txt",
                                            "file_size": 5,
                                        },
                                        {
                                            "original_filename": "second.txt",
                                            "stored_filename": "second.txt",
                                            "file_type": "txt",
                                            "file_size": 6,
                                        },
                                    ],
                                }
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    task_id,
                ),
            )
            get_db().commit()

        partial_download = self.client.get(
            f"/admin/tasks/{task_id}/document",
            follow_redirects=True,
        )
        self.assertEqual(partial_download.status_code, 200)
        self.assertIn(
            "部分或全部原文件已清理或缺失", partial_download.get_data(as_text=True)
        )

        second_path.write_text("second", encoding="utf-8")

        with self.client.get(f"/admin/tasks/{task_id}/document") as complete_download:
            self.assertEqual(complete_download.status_code, 200)
            self.assertEqual(complete_download.mimetype, "application/zip")
            with zipfile.ZipFile(io.BytesIO(complete_download.data)) as archive:
                self.assertEqual(len(archive.namelist()), 2)

    def test_user_bulk_delete_removes_queued_and_history_tasks(self):
        deletable_task_ids = [
            self._insert_task(task_type=IMAGE_TASK_TYPE, status="failed"),
            self._insert_task(
                task_type=IMAGE_TASK_TYPE,
                status="canceled",
                created_at="2026-05-01 10:01:00",
            ),
            self._insert_task(
                task_type=IMAGE_TASK_TYPE,
                status="completed",
                created_at="2026-05-01 10:02:00",
            ),
            self._insert_task(
                task_type=IMAGE_TASK_TYPE,
                status="partial",
                created_at="2026-05-01 10:03:00",
            ),
        ]
        queued_task_id = self._insert_task(
            task_type=IMAGE_TASK_TYPE,
            status="queued",
            created_at="2026-05-01 10:04:00",
        )
        running_task_id = self._insert_task(
            task_type=IMAGE_TASK_TYPE,
            status="running",
            created_at="2026-05-01 10:05:00",
        )
        canceling_task_id = self._insert_task(
            task_type=IMAGE_TASK_TYPE,
            status="canceling",
            created_at="2026-05-01 10:06:00",
        )

        response = self.client.post(
            "/tasks/bulk-delete",
            data={
                "task_ids": [
                    *deletable_task_ids,
                    queued_task_id,
                    running_task_id,
                    canceling_task_id,
                ],
                "next": "/images?page=2",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/images?page=2")
        with self.app.app_context():
            remaining_ids = {
                row["id"]
                for row in get_db()
                .execute(
                    "SELECT id FROM tasks WHERE id IN (?, ?, ?, ?, ?, ?, ?)",
                    (
                        *deletable_task_ids,
                        queued_task_id,
                        running_task_id,
                        canceling_task_id,
                    ),
                )
                .fetchall()
            }
        self.assertEqual(remaining_ids, {running_task_id, canceling_task_id})
        with self.client.session_transaction() as session:
            messages = [message for _, message in session.get("_flashes", [])]
        self.assertIn("已批量删除 5 个任务，其中 1 个排队任务已取消。", messages)
        self.assertIn(
            "已跳过 2 个状态已变化或正在运行的任务，请先取消后再删除。", messages
        )

    def test_user_bulk_delete_rejects_another_users_task(self):
        task_id = self._insert_task(
            status="completed",
            ip="10.0.0.8",
            owner_subject="ip:10.0.0.8",
            owner_source="ip",
        )

        response = self.client.post(
            "/tasks/bulk-delete",
            data={"task_ids": [task_id], "next": "/"},
        )

        self.assertEqual(response.status_code, 404)
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT id FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
        self.assertIsNotNone(task)

    def test_queued_bulk_delete_does_not_remove_task_claimed_by_worker(self):
        task_id = self._insert_task(status="queued")
        with self.app.app_context():
            db = get_db()
            queued_snapshot = db.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            db.execute(
                "UPDATE tasks SET status = 'running', claim_token = 'worker-claim' WHERE id = ?",
                (task_id,),
            )
            db.commit()

            deleted = _delete_queued_task(queued_snapshot)
            task = db.execute(
                "SELECT status, claim_token FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()

        self.assertIsNone(deleted)
        self.assertIsNotNone(task)
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["claim_token"], "worker-claim")

    def test_admin_bulk_delete_removes_selected_canceled_task(self):
        canceled_task_id = self._insert_task(
            task_type=VIDEO_TASK_TYPE,
            status="canceled",
            ip="10.0.0.8",
            owner_subject="ip:10.0.0.8",
            owner_source="ip",
        )

        response = self.client.post(
            "/admin/tasks/bulk-delete",
            data={
                "task_ids": [canceled_task_id],
                "next": "/admin/videos?status=canceled",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/admin/videos?status=canceled")
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT id FROM tasks WHERE id = ?", (canceled_task_id,))
                .fetchone()
            )
        self.assertIsNone(task)

    def test_all_task_lists_expose_bulk_selection_for_queued_and_history_tasks(self):
        task_routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )

        for task_type, user_list_url, admin_list_url in task_routes:
            deletable_task_ids = {
                self._insert_task(task_type=task_type, status="failed"),
                self._insert_task(
                    task_type=task_type,
                    status="completed",
                    created_at="2026-05-01 10:01:00",
                ),
                self._insert_task(
                    task_type=task_type,
                    status="canceled",
                    created_at="2026-05-01 10:02:00",
                ),
                self._insert_task(
                    task_type=task_type,
                    status="partial",
                    created_at="2026-05-01 10:03:00",
                ),
            }
            queued_task_id = self._insert_task(
                task_type=task_type,
                status="queued",
                created_at="2026-05-01 10:04:00",
            )
            deletable_task_ids.add(queued_task_id)
            self._insert_task(
                task_type=task_type, status="running", created_at="2026-05-01 10:05:00"
            )
            for list_url, action in (
                (user_list_url, "/tasks/bulk-delete"),
                (admin_list_url, "/admin/tasks/bulk-delete"),
            ):
                with self.subTest(task_type=task_type, list_url=list_url):
                    response = self.client.get(list_url)
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    headers = [
                        header.get_text(" ", strip=True)
                        for header in soup.select("table thead th")
                    ]
                    self.assertIn("检查状态", headers)
                    self.assertIn("标注进度", headers)
                    if list_url.startswith("/admin"):
                        self.assertIsNotNone(
                            soup.select_one(".filter-bar.task-filter-bar")
                        )
                    form = _required_tag(soup.select_one("[data-bulk-delete-form]"))
                    checkboxes = soup.select("[data-bulk-task]")
                    toggle = _required_tag(soup.select_one("[data-bulk-task-toggle]"))
                    button = _required_tag(soup.select_one("[data-bulk-delete-button]"))
                    self.assertEqual(form.get("action"), action)
                    self.assertEqual(
                        {int(checkbox.get("value")) for checkbox in checkboxes},
                        deletable_task_ids,
                    )
                    self.assertTrue(
                        all(
                            checkbox.get("form") == "bulk-delete-tasks"
                            for checkbox in checkboxes
                        )
                    )
                    self.assertIsNone(toggle.get("disabled"))
                    self.assertIsNotNone(button.get("disabled"))
                    self.assertEqual(button.get_text(" ", strip=True), "批量删除")
                    self.assertIn("排队中和已结束", str(button.get("title")))
                    queued_checkbox = _required_tag(
                        soup.select_one(f'[data-bulk-task][value="{queued_task_id}"]')
                    )
                    self.assertEqual(queued_checkbox.get("data-task-status"), "queued")
                    self.assertIn(
                        "排队任务将先取消", str(queued_checkbox.get("aria-label"))
                    )

    def test_task_pages_use_consistent_navigation_and_heading_hierarchy(self):
        task_pages = (
            ("/", "单文档检查", "单文档", "单文档检查"),
            ("/consistency", "多文档对照", "多文档", "多文档对照"),
            ("/language-consistency", "跨语种检查", "跨语种", "跨语种检查"),
            ("/images", "图片检查", "图片", "图片检查"),
            ("/videos", "视频检查", "视频", "视频检查"),
        )

        for route, page_title, nav_label, nav_title in task_pages:
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                navigation = _required_tag(soup.find("nav", {"aria-label": "主导航"}))
                active_link = _required_tag(navigation.select_one("a.active"))
                create_panel = _required_tag(soup.select_one(".create-panel"))
                metric_grid = _required_tag(soup.select_one(".metric-grid.five"))
                task_panels = [
                    panel
                    for panel in soup.select("section.panel")
                    if panel.select_one("[data-refresh-region='task-list']")
                ]

                self.assertEqual(
                    _required_tag(soup.select_one(".page-title h1")).get_text(
                        strip=True
                    ),
                    page_title,
                )
                self.assertEqual(active_link.get_text(strip=True), nav_label)
                self.assertEqual(active_link.get("title"), nav_title)
                self.assertEqual(
                    _required_tag(create_panel.find("h2")).get_text(strip=True),
                    "新建任务",
                )
                self.assertEqual(len(metric_grid.select(":scope > .metric")), 5)
                self.assertEqual(len(task_panels), 1)
                self.assertEqual(
                    _required_tag(task_panels[0].find("h2")).get_text(strip=True),
                    "任务记录",
                )

    def test_task_model_select_marks_thinking_disabled_options_for_badge(self):
        model_id = self._configure_provider()
        provider_id = int(model_id.split(":", 1)[0])
        with self.app.app_context():
            now = "2026-05-01 09:00:00"
            get_db().execute(
                """
                INSERT INTO user_model_configs(
                    provider_id, model_name, force_disable_thinking, sort_order, created_at, updated_at
                )
                VALUES (?, 'model-a', 1, 20, ?, ?)
                """,
                (provider_id, now, now),
            )
            get_db().commit()

        task_routes = (
            "/",
            "/consistency",
            "/language-consistency",
            "/images",
            "/videos",
            "/admin/tasks",
            "/admin/consistency",
            "/admin/language-consistency",
            "/admin/images",
            "/admin/videos",
        )
        expected_label = "测试提供商 / model-a"

        for route in task_routes:
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                options = soup.select(
                    'select[name="model_id"] option[data-model-label]'
                )
                self.assertEqual(len(options), 2)
                self.assertTrue(
                    all(
                        option.get("data-model-label") == expected_label
                        for option in options
                    )
                )
                normal_option = next(
                    option
                    for option in options
                    if option.get("data-thinking-disabled") is None
                )
                disabled_option = next(
                    option
                    for option in options
                    if option.get("data-thinking-disabled") == "true"
                )
                self.assertEqual(normal_option.get_text(strip=True), expected_label)
                self.assertEqual(
                    disabled_option.get_text(strip=True),
                    f"{expected_label}（关闭思考）",
                )

    def test_admin_metric_groups_are_categorized_and_limited_to_five_items(self):
        task_groups = (("任务概况", 5), ("AI 结果统计", 4), ("AI 质量指标", 2))
        pages = (
            (
                "/admin",
                (
                    ("使用概况", 2),
                    ("任务类型", 5),
                    ("任务状态", 5),
                    ("AI 结果统计", 4),
                    ("AI 质量指标", 2),
                ),
            ),
            ("/admin/tasks", task_groups),
            ("/admin/consistency", task_groups),
            ("/admin/language-consistency", task_groups),
            ("/admin/images", task_groups),
            ("/admin/videos", task_groups),
        )

        for route, expected_groups in pages:
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                groups = soup.select(".admin-metric-groups > .admin-metric-group")
                actual_groups = []
                for group in groups:
                    title = _required_tag(group.select_one(".admin-metric-group-title"))
                    metrics = group.select(".admin-metric-grid > .metric")
                    self.assertLessEqual(len(metrics), 5)
                    actual_groups.append((title.get_text(strip=True), len(metrics)))
                self.assertEqual(tuple(actual_groups), expected_groups)

    def test_model_page_uses_consistent_navigation_and_title(self):
        response = self.client.get("/models")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        active_link = _required_tag(
            soup.select_one("nav[aria-label='主导航'] a.active")
        )
        self.assertEqual(
            _required_tag(soup.select_one(".page-title h1")).get_text(strip=True),
            "模型管理",
        )
        self.assertEqual(active_link.get_text(strip=True), "模型")
        self.assertEqual(active_link.get("title"), "模型管理")

    def test_model_page_shows_all_models_when_provider_has_five(self):
        model_id = self._configure_provider()
        provider_id = int(model_id.split(":", 1)[0])
        with self.app.app_context():
            db = get_db()
            now = "2026-05-01 09:00:00"
            for index, model_name in enumerate(
                ("model-b", "model-c", "model-d", "model-e"), start=2
            ):
                db.execute(
                    """
                    INSERT INTO user_model_configs(
                        provider_id, model_name, force_disable_thinking, sort_order, created_at, updated_at
                    )
                    VALUES (?, ?, 0, ?, ?, ?)
                    """,
                    (provider_id, model_name, index * 10, now, now),
                )
            db.commit()

        response = self.client.get("/models")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        model_group = _required_tag(soup.select_one("[data-provider-model-group]"))
        model_chips = model_group.select("[data-provider-model]")
        self.assertEqual(
            [chip.get_text(" ", strip=True) for chip in model_chips],
            [f"model-{letter}" for letter in "abcde"],
        )
        self.assertTrue(all(not chip.has_attr("hidden") for chip in model_chips))
        self.assertIsNone(model_group.select_one("[data-provider-model-summary]"))
        self.assertIsNone(model_group.select_one("[data-provider-model-toggle]"))

    def test_model_page_collapses_provider_models_after_first_five(self):
        model_id = self._configure_provider()
        provider_id = int(model_id.split(":", 1)[0])
        with self.app.app_context():
            db = get_db()
            now = "2026-05-01 09:00:00"
            for index, model_name in enumerate(
                ("model-b", "model-c", "model-d", "model-e", "model-f", "model-g"),
                start=2,
            ):
                db.execute(
                    """
                    INSERT INTO user_model_configs(
                        provider_id, model_name, force_disable_thinking, sort_order, created_at, updated_at
                    )
                    VALUES (?, ?, 0, ?, ?, ?)
                    """,
                    (provider_id, model_name, index * 10, now, now),
                )
            db.commit()

        response = self.client.get("/models")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        model_group = _required_tag(soup.select_one("[data-provider-model-group]"))
        model_list = _required_tag(model_group.select_one("[data-provider-model-list]"))
        model_chips = model_list.select("[data-provider-model]")
        self.assertEqual(
            [chip.get_text(" ", strip=True) for chip in model_chips],
            [f"model-{letter}" for letter in "abcdefg"],
        )
        self.assertTrue(all(not chip.has_attr("hidden") for chip in model_chips[:5]))
        self.assertTrue(all(chip.has_attr("hidden") for chip in model_chips[5:]))

        summary = _required_tag(model_group.select_one("[data-provider-model-summary]"))
        remaining = _required_tag(summary.select_one("[data-provider-model-remaining]"))
        toggle = _required_tag(summary.select_one("[data-provider-model-toggle]"))
        self.assertIn("共 7 个", summary.get_text(" ", strip=True))
        self.assertEqual(remaining.get_text(" ", strip=True), "还有 2 个未显示")
        self.assertEqual(toggle.get_text(strip=True), "查看全部")
        self.assertEqual(toggle.get("aria-controls"), model_list.get("id"))
        self.assertEqual(toggle.get("aria-expanded"), "false")
        self.assertEqual(toggle.get("data-overflow-count"), "2")

    def test_diagnostics_fetch_returns_saved_state(self):
        response = self.client.post(
            "/admin/settings",
            data={"action": "diagnostics", "llm_stream_trace_enabled": "on"},
            headers={"X-Requested-With": "fetch"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"llm_stream_trace_enabled": True})
        with self.app.app_context():
            self.assertTrue(get_setting("llm_stream_trace_enabled"))

    def test_diagnostics_toggle_is_unchecked_by_default(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        toggle = _required_tag(soup.find("input", {"name": "llm_stream_trace_enabled"}))
        self.assertEqual(toggle.get("data-saved-checked"), "false")
        self.assertIsNone(toggle.get("checked"))

    def test_diagnostics_toggle_treats_text_false_as_unchecked(self):
        with self.app.app_context():
            set_setting("llm_stream_trace_enabled", "false")

        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        toggle = _required_tag(soup.find("input", {"name": "llm_stream_trace_enabled"}))
        self.assertEqual(toggle.get("data-saved-checked"), "false")
        self.assertIsNone(toggle.get("checked"))

    def test_diagnostics_fetch_can_disable_setting(self):
        self.client.post(
            "/admin/settings",
            data={"action": "diagnostics", "llm_stream_trace_enabled": "on"},
            headers={"X-Requested-With": "fetch"},
        )

        response = self.client.post(
            "/admin/settings",
            data={"action": "diagnostics", "llm_stream_trace_enabled": "off"},
            headers={"X-Requested-With": "fetch"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"llm_stream_trace_enabled": False})
        with self.app.app_context():
            self.assertFalse(get_setting("llm_stream_trace_enabled"))

    def test_diagnostics_accept_json_returns_saved_state(self):
        response = self.client.post(
            "/admin/settings",
            data={"action": "diagnostics", "llm_stream_trace_enabled": "on"},
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"llm_stream_trace_enabled": True})

    def test_admin_settings_shows_network_config(self):
        self.app.config["NETWORK"] = {
            "proxy_mode": "custom",
            "proxy": "http://127.0.0.1:7890",
            "ssl_verify": True,
        }

        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.find("form", {"class": "settings-network-form"}))
        proxy_mode_select = _required_tag(soup.find("select", {"name": "proxy_mode"}))
        selected_option = _required_tag(proxy_mode_select.find("option", selected=True))
        self.assertEqual(form.get("data-network-proxy-mode"), "custom")
        self.assertEqual(selected_option.get("value"), "custom")
        proxy_input = _required_tag(soup.find("input", {"name": "proxy"}))
        self.assertEqual(proxy_input.get("value"), "http://127.0.0.1:7890")
        self.assertIsNotNone(proxy_input.get("required"))
        ssl_verify_input = _required_tag(soup.find("input", {"name": "ssl_verify"}))
        self.assertIsNotNone(ssl_verify_input.get("checked"))

    def test_admin_settings_marks_proxy_field_hidden_by_default(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.find("form", {"class": "settings-network-form"}))
        proxy_field = soup.select_one(".settings-network-proxy-field")
        proxy_input = _required_tag(soup.find("input", {"name": "proxy"}))
        self.assertEqual(form.get("data-network-proxy-mode"), "direct")
        self.assertIsNotNone(proxy_field)
        self.assertIsNone(proxy_input.get("required"))

    def test_admin_settings_renders_searchable_report_suppression_rules(self):
        with self.app.app_context():
            db = get_db()
            for index, (enabled, category, location, description, reason) in enumerate(
                [
                    (0, "参数错误", "第5章", "功率参数前后不一致", "模型误报"),
                    (1, "格式问题", "封面", "封面日期格式需要核对", "不适用"),
                ],
                start=1,
            ):
                cursor = db.execute(
                    """
                    INSERT INTO report_suppression_rules(
                        task_type, check_code, fingerprint, item_json, reason,
                        enabled, created_at, updated_at
                    )
                    VALUES (?, 'consistency', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        DOCUMENT_TASK_TYPE,
                        f"search-rule-{index}",
                        json.dumps(
                            {
                                "category": category,
                                "location": location,
                                "description": description,
                            },
                            ensure_ascii=False,
                        ),
                        reason,
                        enabled,
                        "2026-09-08 10:00:00",
                        f"2026-09-08 10:0{index}:00",
                    ),
                )
                _insert_suppression_review_fixture(db, cursor.lastrowid)
            db.commit()

        response = self.client.get(
            "/admin/rules?rule_keyword=功率+参数&rule_status=candidate"
        )

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        section = _required_tag(soup.select_one("[data-report-suppression-rules]"))
        search = _required_tag(section.select_one("[data-report-suppression-search]"))
        status = _required_tag(section.select_one("[data-report-suppression-status]"))
        self.assertEqual(search.get("value"), "功率 参数")
        self.assertEqual(
            _required_tag(status.select_one("option[selected]")).get("value"),
            "candidate",
        )
        rows = section.select("[data-report-suppression-row]")
        self.assertEqual(len(rows), 1)
        self.assertEqual({row.get("data-rule-status") for row in rows}, {"candidate"})
        searchable_text = " ".join(
            part.get_text(" ", strip=True)
            for row in rows
            for part in row.select("[data-report-suppression-search-part]")
        )
        self.assertIn("功率参数前后不一致", searchable_text)
        self.assertNotIn("格式问题", searchable_text)
        self.assertIsNotNone(section.select_one("[data-report-suppression-empty]"))
        self.assertTrue(
            all(
                field.get("value") == "功率 参数"
                for field in section.select("[data-report-suppression-keyword-field]")
            )
        )
        self.assertTrue(
            all(
                field.get("value") == "candidate"
                for field in section.select("[data-report-suppression-status-field]")
            )
        )

    def test_report_suppression_action_keeps_filters_and_section_anchor(self):
        with self.app.app_context():
            cursor = get_db().execute(
                """
                INSERT INTO report_suppression_rules(
                    task_type, check_code, fingerprint, item_json, reason,
                    enabled, created_at, updated_at
                )
                VALUES (?, 'compliance', 'persisted-filter-rule', ?, '模型误报', 0, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps({"description": "保留搜索条件"}, ensure_ascii=False),
                    "2026-09-08 10:00:00",
                    "2026-09-08 10:00:00",
                ),
            )
            get_db().commit()
            rule_id = cursor.lastrowid
            _insert_suppression_review_fixture(get_db(), rule_id)
            get_db().commit()

        response = self.client.post(
            "/admin/rules",
            data={
                "action": "report_suppression_rule",
                "rule_id": str(rule_id),
                "operation": "enable",
                "rule_keyword": "保留 搜索",
                "rule_status": "candidate",
                "page": "2",
                "per_page": "20",
            },
        )

        self.assertEqual(response.status_code, 302)
        location = urlparse(response.headers["Location"])
        self.assertEqual(
            parse_qs(location.query),
            {
                "profile_id": ["default"],
                "rule_keyword": ["保留 搜索"],
                "rule_status": ["candidate"],
                "page": ["2"],
                "per_page": ["20"],
            },
        )
        self.assertEqual(location.fragment, "report-suppression-rules")
        with self.app.app_context():
            rule = (
                get_db()
                .execute(
                    "SELECT enabled FROM report_suppression_rules WHERE id = ?",
                    (rule_id,),
                )
                .fetchone()
            )
            self.assertEqual(rule["enabled"], 1)

    def _insert_suppression_rules(
        self, count, *, task_type=DOCUMENT_TASK_TYPE, profile_id="default"
    ):
        with self.app.app_context():
            db = get_db()
            check_code = (
                "consistency"
                if task_type == DOCUMENT_TASK_TYPE
                else db.execute(
                    "SELECT code FROM check_items WHERE task_type = ? ORDER BY id LIMIT 1",
                    (task_type,),
                ).fetchone()[0]
            )
            ids = []
            for number in range(1, count + 1):
                cursor = db.execute(
                    """INSERT INTO report_suppression_rules(
                        task_type, profile_id, check_code, fingerprint, item_json, reason,
                        enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, '模型误报', 0, ?, ?)""",
                    (
                        task_type,
                        profile_id,
                        check_code,
                        f"paged-rule-{profile_id}-{number}",
                        json.dumps({"description": f"问题 {number:03d}"}),
                        "2026-11-05 10:00:00",
                        "2026-11-05 10:00:00",
                    ),
                )
                ids.append(cursor.lastrowid)
                _insert_suppression_review_fixture(db, cursor.lastrowid)
            db.commit()
        return ids

    def test_report_suppression_rules_default_to_twenty_rows_with_stable_pages(self):
        ids = self._insert_suppression_rules(43)
        found = []
        for page, expected_count in ((1, 20), (2, 20), (3, 3)):
            response = self.client.get("/admin/rules", query_string={"page": page})
            self.assertEqual(response.status_code, 200)
            soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
            section = _required_tag(soup.select_one("[data-report-suppression-rules]"))
            rows = section.select("[data-report-suppression-row]")
            self.assertEqual(len(rows), expected_count)
            found.extend(
                int(row.select_one('input[name="rule_id"]')["value"]) for row in rows
            )
            nav = _required_tag(
                section.select_one('nav[aria-label="误报忽略规则分页"]')
            )
            self.assertEqual(
                nav.select_one('select[name="per_page"] option[selected]')["value"],
                "20",
            )
            self.assertEqual(
                nav.select_one("strong").get_text(strip=True), f"{page} / 3"
            )
            self.assertIn("共 43 条", nav.get_text(" ", strip=True))
            for link in nav.select("a[href]"):
                self.assertEqual(
                    urlparse(link["href"]).fragment, "report-suppression-rules"
                )
            for form in section.select('tr form[method="post"]'):
                self.assertEqual(
                    form.select_one('input[name="page"]')["value"], str(page)
                )
        self.assertEqual(found, list(reversed(ids)))

    def test_report_suppression_filters_search_all_pages_and_normalize_text(self):
        ids = self._insert_suppression_rules(43)
        with self.app.app_context():
            get_db().execute(
                "UPDATE report_suppression_rules SET enabled=1, item_json=? WHERE id=?",
                (json.dumps({"description": "ＡＢＣ\n参数 50%_"}), ids[0]),
            )
            get_db().commit()
        for keyword, status, expected in (
            ("abc 50%_", "enabled", 1),
            ("问题 002", "candidate", 1),
            ("abc", "candidate", 0),
            ("' OR 1=1 --", "", 0),
        ):
            with self.subTest(keyword=keyword, status=status):
                response = self.client.get(
                    "/admin/rules",
                    query_string={
                        "rule_keyword": keyword,
                        "rule_status": status,
                        "page": 99,
                    },
                )
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                section = _required_tag(
                    soup.select_one("[data-report-suppression-rules]")
                )
                self.assertEqual(
                    len(section.select("[data-report-suppression-row]")), expected
                )
                form = _required_tag(
                    section.select_one("form.report-suppression-toolbar")
                )
                self.assertEqual(form["method"], "get")
                self.assertEqual(form.select_one('input[name="page"]')["value"], "1")
                self.assertEqual(
                    form.select_one('input[name="rule_keyword"]')["value"], keyword
                )
                next_link = section.select('nav[aria-label="误报忽略规则分页"] a')[-1]
                self.assertEqual(
                    parse_qs(urlparse(next_link["href"]).query).get("rule_keyword"),
                    [keyword],
                )
                if not expected:
                    self.assertNotIn(
                        "hidden",
                        section.select_one("[data-report-suppression-empty]").attrs,
                    )

    def test_report_suppression_pages_bound_invalid_values_and_allow_page_size(self):
        self._insert_suppression_rules(43)
        for page, size, expected_page, expected_count in (
            ("invalid", "20", "1", 20),
            ("-1", "20", "1", 20),
            ("999", "20", "3", 3),
            ("9" * 5000, "20", "1", 20),
            ("1", "999", "1", 20),
            ("1", "50", "1", 43),
        ):
            with self.subTest(page=page[:20], size=size):
                response = self.client.get(
                    "/admin/rules", query_string={"page": page, "per_page": size}
                )
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                section = _required_tag(
                    soup.select_one("[data-report-suppression-rules]")
                )
                self.assertEqual(
                    len(section.select("[data-report-suppression-row]")), expected_count
                )
                self.assertEqual(
                    section.select_one('input[aria-label="跳转页码"]')["value"],
                    expected_page,
                )
                self.assertTrue(
                    all(
                        urlparse(link["href"]).path == "/admin/rules"
                        for link in section.select("nav a")
                    )
                )

    def test_deleting_last_rule_on_page_returns_to_last_available_page(self):
        ids = self._insert_suppression_rules(21)
        response = self.client.post(
            "/admin/rules",
            data={
                "action": "report_suppression_rule",
                "operation": "delete",
                "rule_id": ids[0],
                "rule_keyword": "问题",
                "rule_status": "candidate",
                "page": 2,
                "per_page": 20,
            },
        )
        self.assertEqual(response.status_code, 302)
        location = urlparse(response.headers["Location"])
        self.assertEqual(parse_qs(location.query)["page"], ["2"])
        self.assertEqual(location.fragment, "report-suppression-rules")
        soup = BeautifulSoup(
            self.client.get(response.headers["Location"]).get_data(as_text=True),
            "html.parser",
        )
        section = _required_tag(soup.select_one("[data-report-suppression-rules]"))
        self.assertEqual(len(section.select("[data-report-suppression-row]")), 20)
        self.assertEqual(
            section.select_one('input[aria-label="跳转页码"]')["value"], "1"
        )
        self.assertEqual(
            section.select_one('input[name="rule_keyword"]')["value"], "问题"
        )

    def test_admin_settings_puts_network_and_diagnostics_last(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        panels = soup.select("main.page > section.panel.settings-section")
        panel_titles = [
            _required_tag(panel.find("h2")).get_text(" ", strip=True).removesuffix(" ?")
            for panel in panels
        ]
        self.assertEqual(panel_titles[-2:], ["系统出站网络", "模型流式定位日志"])

    def test_admin_settings_saves_task_limits(self):
        response = self.client.post(
            "/admin/settings",
            data={
                "action": "concurrency",
                "global_concurrency": "4",
                "user_concurrency": "2",
                "check_item_concurrency": "3",
                "image_page_check_max_pages": "36",
                "issue_output_limit": "100",
                "task_file_retention_days": "14",
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(get_setting("global_concurrency"), 4)
            self.assertEqual(get_setting("user_concurrency"), 2)
            self.assertEqual(get_setting("check_item_concurrency"), 3)
            self.assertEqual(get_setting("image_page_check_max_pages"), 36)
            self.assertEqual(get_setting("issue_output_limit"), 30)
            self.assertEqual(get_setting("task_file_retention_days"), 14)

    def test_admin_settings_limits_global_concurrency_to_task_process_capacity(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        field = _required_tag(soup.select_one('input[name="global_concurrency"]'))
        self.assertEqual(field.get("max"), "4")

        rejected = self.client.post(
            "/admin/settings",
            data={
                "action": "concurrency",
                "global_concurrency": "5",
                "user_concurrency": "1",
                "check_item_concurrency": "1",
                "image_page_check_max_pages": "36",
                "issue_output_limit": "30",
                "task_file_retention_days": "0",
            },
        )

        self.assertEqual(rejected.status_code, 302)
        with self.app.app_context():
            self.assertEqual(get_setting("global_concurrency"), 3)

    def test_admin_settings_places_task_retention_details_in_help_tip(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        field = _required_tag(soup.select_one(".settings-task-retention-field"))
        self.assertEqual(
            _required_tag(field.select_one(".field-label")).get_text(strip=True),
            "任务数据保留天数",
        )
        tip = _required_tag(field.find("button", {"aria-label": "任务数据保留说明"}))
        self.assertIn("0 表示不自动清理", tip.get("data-tip", ""))
        self.assertIn(
            "任务历史、检查报告和人工复核结果继续保留", tip.get("data-tip", "")
        )
        self.assertNotIn("任务结束并超过保留天数", field.get_text(" ", strip=True))

    def test_admin_settings_shows_task_file_cache_summary_and_cleanup_dialog(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        cache = _required_tag(soup.select_one("[data-task-cache]"))
        self.assertEqual(cache.get("data-task-cache-url"), "/admin/settings/task-cache")
        self.assertEqual(
            cache.get("data-task-cache-cleanup-url"),
            "/admin/settings/task-cache/cleanup",
        )
        self.assertEqual(
            _required_tag(cache.select_one(".settings-task-cache-label")).get_text(
                strip=True
            ),
            "任务文件缓存",
        )
        self.assertEqual(cache.name, "details")
        self.assertIsNone(cache.get("open"))
        concurrency_section = _required_tag(cache.find_parent("section"))
        self.assertIsNotNone(
            concurrency_section.select_one(".settings-concurrency-form")
        )
        self.assertEqual(
            _required_tag(cache.select_one("[data-task-cache-total]")).get_text(
                strip=True
            ),
            "统计中...",
        )
        self.assertIsNotNone(cache.select_one("[data-task-cache-open]"))
        self.assertIsNone(cache.select_one("[data-task-cache-refresh]"))
        dialog = _required_tag(soup.find("dialog", {"id": "task-cache-modal"}))
        time_heading = _required_tag(
            dialog.select_one('[data-task-cache-sort-heading="finished_at"]')
        )
        size_heading = _required_tag(
            dialog.select_one('[data-task-cache-sort-heading="size_bytes"]')
        )
        self.assertEqual(time_heading.get("aria-sort"), "ascending")
        self.assertEqual(size_heading.get("aria-sort"), "none")

    def test_admin_task_file_cache_lists_finished_tasks_with_report_links_and_actual_sizes(
        self,
    ):
        upload_dir = Path(self.app.config["UPLOAD_FOLDER"])
        (upload_dir / "large.pdf").write_bytes(b"1234")
        (upload_dir / "small.pdf").write_bytes(b"12")
        (upload_dir / "running.pdf").write_bytes(b"running")
        large_id = self._insert_cache_task(
            original_filename="large.pdf", stored_filename="large.pdf"
        )
        small_id = self._insert_cache_task(
            original_filename="small.pdf", stored_filename="small.pdf"
        )
        self._insert_cache_task(
            original_filename="running.pdf",
            stored_filename="running.pdf",
            status="running",
        )

        response = self.client.get("/admin/settings/task-cache")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        summary = self.client.get(
            "/admin/settings/task-cache?background=1&summary=1"
        ).get_json()
        self.assertEqual(summary, {**data, "items": []})
        self.assertEqual(data["total_size_bytes"], 13)
        self.assertEqual(data["cleanable_size_bytes"], 6)
        self.assertEqual(data["cleanable_count"], 2)
        self.assertEqual([item["id"] for item in data["items"]], [small_id, large_id])
        self.assertEqual(data["items"][0]["report_url"], f"/admin/tasks/{small_id}")
        self.assertEqual(data["items"][0]["task_type_label"], "单文档检查")
        self.assertEqual(
            self.client.get(data["items"][0]["report_url"]).status_code, 200
        )

    def test_admin_task_file_cache_cleanup_preserves_report_and_removes_successful_row(
        self,
    ):
        upload_dir = Path(self.app.config["UPLOAD_FOLDER"])
        completed_file = upload_dir / "completed.pdf"
        running_file = upload_dir / "running.pdf"
        completed_file.write_bytes(b"complete")
        running_file.write_bytes(b"running")
        completed_id = self._insert_cache_task(
            original_filename="completed.pdf",
            stored_filename="completed.pdf",
        )
        running_id = self._insert_cache_task(
            original_filename="running.pdf",
            stored_filename="running.pdf",
            status="running",
        )

        response = self.client.post(
            "/admin/settings/task-cache/cleanup",
            json={"task_ids": [completed_id, running_id]},
        )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["cleaned_ids"], [completed_id])
        self.assertEqual(data["skipped_ids"], [running_id])
        self.assertFalse(completed_file.exists())
        self.assertTrue(running_file.exists())
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT * FROM tasks WHERE id = ?", (completed_id,))
                .fetchone()
            )
            self.assertIsNone(task["document_text"])
            self.assertIsNotNone(task["source_files_cleaned_at"])
            self.assertEqual(task["result_json"], '[{"result":"历史报告"}]')
        refreshed = self.client.get("/admin/settings/task-cache").get_json()
        self.assertNotIn(completed_id, [item["id"] for item in refreshed["items"]])
        self.assertEqual(
            self.client.get(f"/admin/tasks/{completed_id}").status_code, 200
        )

    def test_admin_task_file_cache_keeps_locked_task_available_for_retry(self):
        upload_dir = Path(self.app.config["UPLOAD_FOLDER"])
        locked_file = upload_dir / "locked.pdf"
        locked_file.write_bytes(b"locked")
        task_id = self._insert_cache_task(
            original_filename="locked.pdf", stored_filename="locked.pdf"
        )

        with patch(
            "app.tasks.runtime.artifacts.remove_file",
            return_value=(False, "[WinError 32] 文件正被占用"),
        ):
            response = self.client.post(
                "/admin/settings/task-cache/cleanup",
                json={"task_ids": [task_id]},
            )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["cleaned_ids"], [])
        self.assertEqual(data["failed"][0]["id"], task_id)
        self.assertTrue(locked_file.exists())
        refreshed = self.client.get("/admin/settings/task-cache").get_json()
        self.assertIn(task_id, [item["id"] for item in refreshed["items"]])

    def test_admin_settings_saves_network_to_yaml_config(self):
        response = self.client.post(
            "/admin/settings",
            data={
                "action": "network",
                "proxy_mode": "custom",
                "proxy": " http://127.0.0.1:7890 ",
                "ssl_verify": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        expected = {
            "proxy_mode": "custom",
            "proxy": "http://127.0.0.1:7890",
            "ssl_verify": True,
        }
        self.assertEqual(self.app.config["NETWORK"], expected)
        config = yaml.safe_load(
            (self.app.config["ROOT_DIR"] / CONFIG_FILENAME).read_text(encoding="utf-8")
        )
        self.assertEqual(config["network"], expected)
        with self.app.app_context():
            self.assertIsNone(get_setting("network"))

    def test_admin_settings_saves_ip_username_mapping_in_ip_mode(self):
        self._insert_task(ip="10.0.0.8")

        response = self.client.post(
            "/admin/settings",
            data={"action": "ip_username", "ip": "10.0.0.8", "username": "张三"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers["Location"].endswith("/admin/settings?tab=ip_users")
        )
        with self.app.app_context():
            self.assertEqual(get_ip_username("10.0.0.8"), "张三")

        settings_response = self.client.get("/admin/settings")
        settings_html = settings_response.get_data(as_text=True)
        self.assertIn("IP 用户标记", settings_html)
        self.assertNotIn("张三", settings_html)

        ip_tab_response = self.client.get("/admin/settings?tab=ip_users")
        ip_tab_html = ip_tab_response.get_data(as_text=True)
        ip_tab_soup = BeautifulSoup(ip_tab_html, "html.parser")
        row_form = _required_tag(ip_tab_soup.select_one(".settings-ip-row-form"))
        self.assertIn("张三", ip_tab_html)
        self.assertNotIn("系统出站网络", ip_tab_html)
        self.assertIsNone(row_form.find("button"))
        self.assertIsNotNone(row_form.find("input", {"data-ip-username-input": ""}))

        json_response = self.client.post(
            "/admin/settings",
            data={"action": "ip_username", "ip": "10.0.0.8", "username": "李四"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(json_response.status_code, 200)
        self.assertEqual(
            json_response.get_json(), {"ok": True, "ip": "10.0.0.8", "username": "李四"}
        )

    def test_admin_settings_ip_mapping_in_authenticated_console(self):
        self._insert_task(ip="10.0.0.8")

        settings_response = self.client.get("/admin/settings")
        ip_tab_response = self.client.get("/admin/settings?tab=ip_users")

        self.assertEqual(settings_response.status_code, 200)
        self.assertIn("IP 用户标记", settings_response.get_data(as_text=True))
        self.assertEqual(ip_tab_response.status_code, 200)
        ip_tab_html = ip_tab_response.get_data(as_text=True)
        self.assertIn("IP 用户标记", ip_tab_html)
        self.assertIn("10.0.0.8", ip_tab_html)
        self.assertNotIn("系统出站网络", ip_tab_html)

    def test_admin_settings_hides_ip_username_mapping_outside_ip_mode(self):
        self.app.config["AUTH"] = {
            "mode": "cookie_session",
            "cookie_session": {
                "userinfo_url": "https://example.com/api/user",
                "cookie_header_name": "cookie",
                "field_mapping": {"user_id": "employeeNum", "username": ""},
            },
        }

        with patch("app.identity.service.resolve_userinfo", return_value=(None, None)):
            response = self.client.get("/admin/settings")
            blocked = self.client.post(
                "/admin/settings",
                data={"action": "ip_username", "ip": "10.0.0.8", "username": "张三"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("IP 用户标记", response.get_data(as_text=True))
        self.assertEqual(blocked.status_code, 404)
        with self.app.app_context():
            self.assertEqual(get_ip_username("10.0.0.8"), "")

    def test_admin_settings_shows_non_document_prompt_groups(self):
        response = self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        soup = BeautifulSoup(html, "html.parser")
        self.assertNotIn("单文档检查提示词", html)
        self.assertIn("多文档对照提示词", html)
        self.assertIn("跨语种检查提示词", html)
        self.assertIn("图片检查提示词", html)
        self.assertIn("视频检查提示词", html)
        self.assertIn("consistency_check", html)
        self.assertIn("language_consistency_check", html)
        self.assertIn("image_check", html)
        self.assertIn("video_check", html)
        tab_list = _required_tag(soup.find(attrs={"data-prompt-tabs": True}))
        tabs = tab_list.select("[data-prompt-tab]")
        panels = tab_list.select("[data-prompt-panel]")
        self.assertEqual(
            [tab.get_text(strip=True) for tab in tabs],
            ["多文档对照", "跨语种检查", "图片检查", "视频检查"],
        )
        self.assertEqual(len(panels), 4)
        for index, (tab, panel) in enumerate(zip(tabs, panels, strict=True)):
            task_type = tab["data-prompt-tab"]
            self.assertEqual(panel["data-prompt-panel"], task_type)
            self.assertEqual(tab["aria-controls"], panel["id"])
            self.assertEqual(panel["aria-labelledby"], tab["id"])
            self.assertEqual(tab["aria-selected"], "true" if index == 0 else "false")
            self.assertEqual(tab["tabindex"], "0" if index == 0 else "-1")
            self.assertEqual(panel.has_attr("hidden"), index != 0)
            task_type_input = _required_tag(panel.find("input", {"name": "task_type"}))
            self.assertEqual(task_type_input.get("value"), task_type)
            self.assertIsNotNone(panel.select_one("[data-create-check-item-form]"))
        consistency_tip = _required_tag(
            soup.find("button", {"aria-label": "多文档对照提示词说明"})
        )
        language_tip = _required_tag(
            soup.find("button", {"aria-label": "跨语种检查提示词说明"})
        )
        image_tip = _required_tag(
            soup.find("button", {"aria-label": "图片检查提示词说明"})
        )
        video_tip = _required_tag(
            soup.find("button", {"aria-label": "视频检查提示词说明"})
        )
        self.assertEqual(
            consistency_tip.get("data-tip"),
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交多文档对照任务时可多选。",
        )
        self.assertEqual(
            language_tip.get("data-tip"),
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交跨语种检查任务时可多选。",
        )
        self.assertEqual(
            image_tip.get("data-tip"),
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交图片检查任务时可多选。",
        )
        self.assertEqual(
            video_tip.get("data-tip"),
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交视频检查任务时可多选。",
        )
        visible_descriptions = [
            item.get_text(strip=True)
            for item in soup.select(".settings-section-head p")
        ]
        self.assertNotIn(
            "内置检查项不可删除；扩展检查项可新增、停用或删除。", visible_descriptions
        )
        self.assertNotIn(
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交多文档对照任务时可多选。",
            visible_descriptions,
        )
        self.assertNotIn(
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交跨语种检查任务时可多选。",
            visible_descriptions,
        )
        self.assertNotIn(
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交图片检查任务时可多选。",
            visible_descriptions,
        )
        self.assertNotIn(
            "内置检查项不可删除；扩展检查项可新增、停用或删除，提交视频检查任务时可多选。",
            visible_descriptions,
        )

    def test_admin_overview_counts_tasks_in_selected_range(self):
        self._insert_task(
            ip="10.0.0.1",
            username_snapshot="测试用户A",
            created_at="2026-05-01 10:00:00",
        )
        self._insert_task(
            task_type=CONSISTENCY_TASK_TYPE,
            ip="10.0.0.1",
            username_snapshot="测试用户A",
            status="failed",
            created_at="2026-05-01 11:00:00",
        )
        self._insert_task(
            ip="10.0.0.2", status="queued", created_at="2026-05-02 08:00:00"
        )
        self._insert_task(
            task_type=LANGUAGE_CONSISTENCY_TASK_TYPE,
            ip="10.0.0.2",
            created_at="2026-05-02 09:00:00",
        )
        self._insert_task(
            task_type=VIDEO_TASK_TYPE, ip="10.0.0.2", created_at="2026-05-02 10:00:00"
        )
        self._insert_task(ip="10.0.0.3", created_at="2026-04-30 23:59:59")

        response = self.client.get("/admin?start_date=2026-05-01&end_date=2026-05-02")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("统计概览", html)
        self.assertNotIn("平台统计", html)
        self.assertNotIn("2026-05-01 至 2026-05-02", html)
        self.assertIn("<span>活跃用户</span><strong>2</strong>", html)
        self.assertIn("<span>提交任务</span><strong>5</strong>", html)
        self.assertIn("<span>单文档检查任务</span><strong>2</strong>", html)
        self.assertIn("<span>多文档对照任务</span><strong>1</strong>", html)
        self.assertIn("<span>跨语种检查任务</span><strong>1</strong>", html)
        self.assertIn("<span>视频检查任务</span><strong>1</strong>", html)
        self.assertIn("<span>排队</span><strong>1</strong>", html)
        self.assertIn("<span>失败</span><strong>1</strong>", html)
        self.assertIn("测试用户A", html)
        self.assertIn("10.0.0.2", html)
        self.assertNotIn("10.0.0.3", html)

        quick_filters = {
            link.get_text(strip=True): link
            for link in BeautifulSoup(html, "html.parser").select(
                ".overview-quick-filter"
            )
        }
        self.assertEqual(set(quick_filters), {"今天", "近7天", "近30天"})
        actions = BeautifulSoup(html, "html.parser").select_one(
            ".overview-filter-actions"
        )
        self.assertEqual(
            [
                element.name
                for element in actions.find_all(["div", "button"], recursive=False)
            ],
            ["div", "button"],
        )
        for link in quick_filters.values():
            query = parse_qs(urlparse(link["href"]).query)
            self.assertIn("start_date", query)
            self.assertIn("end_date", query)
        self.assertNotIn("active", quick_filters["今天"].get("class", []))
        self.assertNotIn("active", quick_filters["近7天"].get("class", []))
        self.assertNotIn("active", quick_filters["近30天"].get("class", []))

        today_response = self.client.get(quick_filters["今天"]["href"])
        today_soup = BeautifulSoup(today_response.get_data(as_text=True), "html.parser")
        self.assertIn("active", today_soup.select_one('[data-range="today"]')["class"])

        seven_day_response = self.client.get(quick_filters["近7天"]["href"])
        seven_day_soup = BeautifulSoup(
            seven_day_response.get_data(as_text=True), "html.parser"
        )
        self.assertIn(
            "active", seven_day_soup.select_one('[data-range="7-days"]')["class"]
        )

    def test_admin_overview_defaults_to_today_and_uses_query_label(self):
        response = self.client.get("/admin")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        start_date = _required_tag(soup.find("input", {"name": "start_date"}))
        end_date = _required_tag(soup.find("input", {"name": "end_date"}))
        self.assertEqual(start_date.get("value"), date.today().isoformat())
        self.assertEqual(end_date.get("value"), date.today().isoformat())
        self.assertIn(
            "active",
            _required_tag(soup.select_one('[data-range="today"]')).get("class", []),
        )
        overview_filter = _required_tag(soup.select_one(".overview-filter"))
        self.assertEqual(
            _required_tag(overview_filter.find("button", {"type": "submit"})).get_text(
                strip=True
            ),
            "查询",
        )

    def test_admin_overview_daily_trend_is_limited_to_30_days(self):
        for day in range(1, 32):
            self._insert_task(created_at=f"2026-05-{day:02d} 10:00:00")

        response = self.client.get("/admin?start_date=2026-05-01&end_date=2026-05-31")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        daily_panel = _required_tag(soup.select_one(".overview-grid .panel:last-child"))
        daily_rows = daily_panel.select("tbody tr")
        self.assertEqual(len(daily_rows), 30)
        self.assertEqual(daily_rows[0].find("td").get_text(strip=True), "2026-05-31")
        self.assertEqual(daily_rows[-1].find("td").get_text(strip=True), "2026-05-02")
        self.assertIn(
            "<span>提交任务</span><strong>31</strong>", response.get_data(as_text=True)
        )

    def test_admin_overview_uses_ip_username_mapping(self):
        self._insert_task(ip="10.0.0.8", created_at="2026-05-01 10:00:00")
        self.client.post(
            "/admin/settings",
            data={"action": "ip_username", "ip": "10.0.0.8", "username": "张三"},
        )

        response = self.client.get("/admin?start_date=2026-05-01&end_date=2026-05-01")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("张三", html)
        self.assertIn("IP 10.0.0.8", html)
        self.assertNotIn("ip:10.0.0.8", html)

    def test_admin_task_owner_cell_avoids_duplicate_ip_metadata(self):
        self._insert_task(ip="127.0.0.1")

        response = self.client.get("/admin/tasks")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        soup = BeautifulSoup(html, "html.parser")
        owner_cell = _required_tag(soup.select_one(".task-owner-cell"))
        self.assertEqual(owner_cell.get_text(" ", strip=True), "127.0.0.1")
        self.assertNotIn("ip:127.0.0.1 · IP 127.0.0.1", html)

    def test_admin_task_report_totals_are_cached_until_result_changes(self):
        task_id = self._insert_task()
        report = [
            {
                "code": "typo",
                "name": "错别字检查",
                "result": json.dumps(
                    {
                        "summary": "发现一项问题",
                        "items": [
                            {
                                "status": "issue",
                                "severity": "low",
                                "confidence": "high",
                                "category": "拼写错误",
                                "location": "第1页",
                                "excerpt": "示例",
                                "description": "存在错字",
                                "impact": "影响阅读",
                                "suggestion": "修改",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        ]
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json = ?, updated_at = '2026-05-01 10:01:00' WHERE id = ?",
                (json.dumps(report, ensure_ascii=False), task_id),
            )
            get_db().commit()

        with patch(
            "app.reporting.statistics.json_records", wraps=json_records
        ) as parser:
            first = self.client.get("/admin/tasks")
            second = self.client.get("/admin/tasks")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(parser.call_count, 1)
        with self.app.app_context():
            cached = (
                get_db()
                .execute(
                    "SELECT issue_count, source_updated_at FROM task_report_stats WHERE task_id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertEqual(cached["issue_count"], 1)
        self.assertEqual(cached["source_updated_at"], "2026-05-01 10:01:00")

    def test_task_result_update_invalidates_cached_report_totals(self):
        task_id = self._insert_task()
        with self.app.app_context():
            get_db().execute(
                """
                INSERT INTO task_report_stats(task_id, source_updated_at, suppression_version, updated_at)
                VALUES (?, '2026-05-01 10:00:00', '0:0:', '2026-05-01 10:00:00')
                """,
                (task_id,),
            )
            get_db().execute(
                "UPDATE tasks SET result_json = '[]' WHERE id = ?", (task_id,)
            )
            get_db().commit()
            cached = (
                get_db()
                .execute(
                    "SELECT task_id FROM task_report_stats WHERE task_id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertIsNone(cached)

    def test_report_preparation_change_invalidates_cached_report_totals(self):
        task_id = self._insert_task()
        report = [
            {
                "code": "compliance",
                "result": json.dumps(
                    {
                        "summary": "检查完成",
                        "items": [
                            {
                                "status": "non_issue",
                                "category": "非问题",
                                "description": "当前表述无需修改",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        ]
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json = ?, updated_at = '2026-05-01 10:01:00' WHERE id = ?",
                (json.dumps(report, ensure_ascii=False), task_id),
            )
            get_db().execute(
                """
                INSERT INTO task_report_stats(
                    task_id, source_updated_at, suppression_version,
                    non_issue_count, updated_at
                )
                VALUES (?, '2026-05-01 10:01:00', '0:0:', 1, '2026-05-01 10:01:00')
                """,
                (task_id,),
            )
            get_db().commit()

        response = self.client.get("/admin/tasks")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-admin-report-count="non_issue"]')
            ).get_text(strip=True),
            "0",
        )
        with self.app.app_context():
            cached = (
                get_db()
                .execute(
                    "SELECT non_issue_count, suppression_version FROM task_report_stats WHERE task_id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertEqual(cached["non_issue_count"], 0)
        self.assertTrue(
            cached["suppression_version"].startswith(
                f"{REPORT_STATS_PREPARATION_VERSION}|"
            )
        )

    def test_suppression_rule_change_refreshes_cached_report_totals(self):
        task_id = self._insert_task()
        report = [
            {
                "code": "typo",
                "name": "错别字检查",
                "result": json.dumps(
                    {
                        "summary": "发现一项问题",
                        "items": [
                            {
                                "status": "issue",
                                "severity": "low",
                                "confidence": "high",
                                "category": "拼写错误",
                                "location": "第1页",
                                "excerpt": "示例",
                                "description": "存在错字",
                                "impact": "影响阅读",
                                "suggestion": "修改",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        ]
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json = ?, updated_at = '2026-05-01 10:01:00' WHERE id = ?",
                (json.dumps(report, ensure_ascii=False), task_id),
            )
            get_db().commit()
        self.client.get("/admin/tasks")

        with self.app.app_context():
            cursor = get_db().execute(
                """
                INSERT INTO report_suppression_rules(
                    task_type, check_code, fingerprint, item_json, reason,
                    enabled, created_at, updated_at
                )
                VALUES (?, 'typo', 'fingerprint-1', ?, '模型误报', 1, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps({"description": "存在错字"}, ensure_ascii=False),
                    "2026-05-01 10:02:00",
                    "2026-05-01 10:02:00",
                ),
            )
            _insert_suppression_review_fixture(get_db(), cursor.lastrowid)
            get_db().commit()
        self.client.get("/admin/tasks")

        with self.app.app_context():
            cached = (
                get_db()
                .execute(
                    "SELECT issue_count, suppressed_count FROM task_report_stats WHERE task_id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertEqual(cached["issue_count"], 0)
        self.assertEqual(cached["suppressed_count"], 1)

    def test_admin_task_status_endpoint_returns_lightweight_progress(self):
        task_id = self._insert_task(status="running")
        response = self.client.get(
            f"/admin/task-statuses?task_type={DOCUMENT_TASK_TYPE}&ids={task_id}"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["active"])
        self.assertEqual(
            payload["tasks"],
            [
                {
                    "id": task_id,
                    "owner_profile_label": "",
                    "pending_review_item_count": 0,
                    "progress": 100,
                    "report_item_count": 0,
                    "review_key": "unavailable:0:0",
                    "final_review_key": "stale",
                    "review_status": "unavailable",
                    "review_status_label": "—",
                    "reviewed_item_count": 0,
                    "status": "running",
                    "status_label": "检查",
                }
            ],
        )

    def test_task_list_tracks_and_filters_report_review_progress(self):
        task_id = self._insert_task(original_filename="待标注文档.txt")
        empty_task_id = self._insert_task(
            original_filename="无条目文档.txt",
            created_at="2026-05-01 09:59:00",
        )
        report = [
            {
                "code": "compliance",
                "name": "文档规范性检查",
                "result": json.dumps(
                    {
                        "summary": "发现两条待复核内容",
                        "items": [
                            {
                                "status": "issue",
                                "category": "参数错误",
                                "description": "参数值前后不一致",
                                "suggestion": "统一参数值",
                            },
                            {
                                "status": "suggestion",
                                "category": "表达建议",
                                "description": "表述可以更清晰",
                                "suggestion": "补充说明",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        ]
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json = ?, updated_at = '2026-05-01 10:01:00' WHERE id = ?",
                (json.dumps(report, ensure_ascii=False), task_id),
            )
            get_db().commit()

        user_page = self.client.get("/?review_status=pending&_partial=1")
        user_soup = BeautifulSoup(user_page.get_data(as_text=True), "html.parser")
        self.assertEqual(
            {int(row["data-task-id"]) for row in user_soup.select("[data-task-id]")},
            {task_id},
        )
        pending_page = self.client.get("/admin/tasks?review_status=pending")
        pending_soup = BeautifulSoup(pending_page.get_data(as_text=True), "html.parser")
        pending_row = _required_tag(
            pending_soup.select_one(f'[data-task-id="{task_id}"]')
        )
        self.assertEqual(pending_row.get("data-task-review-key"), "pending:0:2")
        self.assertIn("未标注 0/2", pending_row.get_text(" ", strip=True))
        self.assertIsNone(pending_soup.select_one(f'[data-task-id="{empty_task_id}"]'))

        user_page = self.client.get("/?review_status=empty&_partial=1")
        user_soup = BeautifulSoup(user_page.get_data(as_text=True), "html.parser")
        self.assertEqual(
            {int(row["data-task-id"]) for row in user_soup.select("[data-task-id]")},
            {empty_task_id},
        )
        empty_page = self.client.get("/admin/tasks?review_status=empty")
        empty_soup = BeautifulSoup(empty_page.get_data(as_text=True), "html.parser")
        self.assertIsNotNone(empty_soup.select_one(f'[data-task-id="{empty_task_id}"]'))
        self.assertIsNone(empty_soup.select_one(f'[data-task-id="{task_id}"]'))

        detail = self.client.get(f"/admin/tasks/{task_id}")
        detail_soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        report_rows = detail_soup.select("[data-report-item]")
        self.assertEqual(len(report_rows), 2)
        first_row = _required_tag(report_rows[0])
        second_row = _required_tag(report_rows[1])

        first_review = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": first_row["data-result-code"],
                "item_id": first_row["data-item-id"],
                "item_type": first_row["data-item-type"],
                "acceptance_status": "accepted",
            },
        )
        self.assertEqual(first_review.status_code, 200)
        self.assertEqual(first_review.get_json()["totals"]["reviewed"], 1)
        self.assertEqual(first_review.get_json()["totals"]["pending_review"], 1)

        with patch(
            "app.reporting.statistics.json_records",
            side_effect=AssertionError("轻量接口不应解析报告正文"),
        ):
            status_response = self.client.get(
                f"/admin/task-statuses?task_type={DOCUMENT_TASK_TYPE}&ids={task_id}"
            )
        status_task = status_response.get_json()["tasks"][0]
        self.assertEqual(status_task["review_status"], "in_progress")
        self.assertEqual(status_task["review_key"], "in_progress:1:2")

        user_page = self.client.get("/?review_status=in_progress&_partial=1")
        user_soup = BeautifulSoup(user_page.get_data(as_text=True), "html.parser")
        self.assertEqual(
            {int(row["data-task-id"]) for row in user_soup.select("[data-task-id]")},
            {task_id},
        )
        in_progress_page = self.client.get("/admin/tasks?review_status=in_progress")
        in_progress_soup = BeautifulSoup(
            in_progress_page.get_data(as_text=True), "html.parser"
        )
        in_progress_row = _required_tag(
            in_progress_soup.select_one(f'[data-task-id="{task_id}"]')
        )
        self.assertIn("标注中 1/2", in_progress_row.get_text(" ", strip=True))
        self.assertIn(
            "review_status=in_progress", in_progress_page.get_data(as_text=True)
        )

        second_review = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": second_row["data-result-code"],
                "item_id": second_row["data-item-id"],
                "item_type": second_row["data-item-type"],
                "acceptance_status": "rejected",
                "rejection_reason": "evidence_insufficient",
            },
        )
        self.assertEqual(second_review.status_code, 200)
        self.assertEqual(second_review.get_json()["totals"]["reviewed"], 2)
        self.assertEqual(second_review.get_json()["totals"]["pending_review"], 0)

        user_page = self.client.get("/?review_status=completed&_partial=1")
        user_soup = BeautifulSoup(user_page.get_data(as_text=True), "html.parser")
        self.assertEqual(
            {int(row["data-task-id"]) for row in user_soup.select("[data-task-id]")},
            {task_id},
        )
        completed_page = self.client.get("/admin/tasks?review_status=completed")
        completed_soup = BeautifulSoup(
            completed_page.get_data(as_text=True), "html.parser"
        )
        completed_row = _required_tag(
            completed_soup.select_one(f'[data-task-id="{task_id}"]')
        )
        self.assertEqual(completed_row.get("data-task-review-key"), "completed:2:2")
        self.assertIn("已标注 2/2", completed_row.get_text(" ", strip=True))
        with self.app.app_context():
            cached = (
                get_db()
                .execute(
                    """
                SELECT reviewed_item_count, pending_review_item_count
                FROM task_report_stats WHERE task_id = ?
                """,
                    (task_id,),
                )
                .fetchone()
            )
        self.assertEqual(cached["reviewed_item_count"], 2)
        self.assertEqual(cached["pending_review_item_count"], 0)

    def test_admin_task_page_exposes_lightweight_refresh_metadata(self):
        task_id = self._insert_task(status="running")
        response = self.client.get("/admin/tasks")
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")

        stats = _required_tag(soup.select_one('[data-refresh-region="stats"]'))
        task_row = _required_tag(soup.select_one(f'[data-task-id="{task_id}"]'))
        self.assertIn(
            "/admin/task-statuses?task_type=document_check",
            str(stats.get("data-refresh-url")),
        )
        self.assertEqual(task_row.get("data-task-status"), "running")
        self.assertEqual(task_row.get("data-task-review-key"), "unavailable:0:0")

    def test_user_task_status_endpoint_only_returns_current_owner_tasks(self):
        own_task_id = self._insert_task(
            status="running", owner_subject="ip:127.0.0.1", owner_source="ip"
        )
        other_task_id = self._insert_task(
            ip="10.0.0.2",
            status="running",
            owner_subject="ip:10.0.0.2",
            owner_source="ip",
        )

        response = self.client.get(
            f"/task-statuses?task_type={DOCUMENT_TASK_TYPE}&ids={own_task_id},{other_task_id}"
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual([task["id"] for task in payload["tasks"]], [own_task_id])
        self.assertEqual(payload["counts"]["tasks"], 1)

    def test_user_task_page_exposes_lightweight_refresh_metadata(self):
        task_id = self._insert_task(
            status="running", owner_subject="ip:127.0.0.1", owner_source="ip"
        )

        response = self.client.get("/")
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")

        stats = _required_tag(soup.select_one('[data-refresh-region="stats"]'))
        task_row = _required_tag(soup.select_one(f'[data-task-id="{task_id}"]'))
        self.assertIn(
            "/task-statuses?task_type=document_check",
            str(stats.get("data-refresh-url")),
        )
        self.assertEqual(task_row.get("data-task-status"), "running")

    def test_cookie_session_user_list_includes_migrated_ip_tasks(self):
        self.app.config["AUTH"] = {
            "mode": "cookie_session",
            "cookie_session": {
                "userinfo_url": "https://example.com/api/user",
                "cookie_header_name": "cookie",
                "field_mapping": {
                    "user_id": "employeeNum",
                    "username": "displayCnName",
                },
                "login_url": "https://login.example.com/",
            },
        }
        # 本人的跨 IP 任务、当前 IP 的待迁移任务和其他用户任务。
        matching = self._insert_task(
            ip="10.0.0.1",
            owner_subject="cookie_session:100086",
            owner_name_snapshot="张三",
            owner_source="cookie_session",
        )
        same_ip = self._insert_task(
            ip="127.0.0.1",
            owner_subject="ip:127.0.0.1",
            owner_source="ip",
        )
        other = self._insert_task(
            ip="10.0.0.2",
            owner_subject="cookie_session:200086",
            owner_name_snapshot="李四",
            owner_source="cookie_session",
        )

        with patch("app.identity.service.resolve_userinfo") as mocked:
            mocked.return_value = (
                {"user_id": "100086", "username": "张三", "avatar": ""},
                None,
            )
            response = self.client.get("/", headers={"cookie": "session=abc"})

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        ids = {int(row["data-task-id"]) for row in soup.select("[data-task-id]")}
        # 迁移后的任务归属于当前用户。
        self.assertEqual(ids, {matching, same_ip})
        self.assertNotIn(other, ids)

    def test_admin_root_requires_login(self):
        self._logout_test_client()

        response = self.client.get("/admin")

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/admin/login"))

    def test_admin_model_route_requires_admin_login(self):
        self._logout_test_client()

        response = self.client.get("/admin/models")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers["Location"])

    def test_admin_model_page_uses_same_identity_as_user_model_page(self):
        self._configure_provider("ip:127.0.0.1")

        admin_response = self.client.get("/admin/models")
        user_response = self.client.get("/models")

        self.assertEqual(admin_response.status_code, 200)
        self.assertEqual(user_response.status_code, 200)
        self.assertIn("测试提供商", admin_response.get_data(as_text=True))
        self.assertIn("测试提供商", user_response.get_data(as_text=True))
        self.assertIn("模型管理", admin_response.get_data(as_text=True))

    def test_admin_model_page_saves_same_user_model_config(self):
        response = self.client.post(
            "/admin/models",
            data={
                "name": "Console 提供商",
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "",
                "request_timeout": "30",
                "max_input_chars": "80000",
                "is_active": "on",
                "model_configs": json.dumps(
                    [{"model_name": "console-model", "force_disable_thinking": False}],
                    ensure_ascii=False,
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/admin/models"))
        user_response = self.client.get("/models")
        self.assertIn("Console 提供商", user_response.get_data(as_text=True))
        self.assertIn("console-model", user_response.get_data(as_text=True))

    def test_ip_identity_uses_configured_real_ip_header(self):
        self.app.config["REAL_IP_HEADER"] = "X-Real-IP"
        model_id = self._configure_provider("ip:10.20.30.40")
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )

        response = self.client.post(
            "/",
            data={
                "document": (io.BytesIO("测试文档".encode("utf-8")), "doc.txt"),
                "checks": self._configure_document_scheme(item["id"]),
                "model_id": model_id,
            },
            headers={"X-Real-IP": "10.20.30.40"},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = get_db().execute("SELECT owner_subject, ip FROM tasks").fetchone()
        self.assertEqual(task["owner_subject"], "ip:10.20.30.40")
        self.assertEqual(task["ip"], "10.20.30.40")

    def test_invalid_real_ip_header_falls_back_to_remote_addr(self):
        self.app.config["REAL_IP_HEADER"] = "X-Real-IP"
        self._configure_provider("ip:127.0.0.1")

        response = self.client.get("/models", headers={"X-Real-IP": "not-an-ip"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("测试提供商", response.get_data(as_text=True))

    def test_user_root_shows_user_view(self):
        self._logout_test_client()

        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("单文档检查", html)
        self.assertIn("任务记录", html)
        self.assertIn("模型管理", html)
        self.assertNotIn("用户管理", html)
        self.assertNotIn("退出", html)

    def test_ip_user_model_page_does_not_require_admin_login(self):
        self._logout_test_client()

        response = self.client.get("/models")

        self.assertEqual(response.status_code, 200)
        self.assertIn("模型管理", response.get_data(as_text=True))

    def test_user_management_route_is_not_registered(self):
        platform_response = self.client.get("/admin/users")

        self._logout_test_client()
        local_response = self.client.get("/admin/users")

        self.assertEqual(platform_response.status_code, 404)
        self.assertEqual(local_response.status_code, 404)

    def test_model_pages_save_and_update_completed_api_urls(self):
        for page in ("/models", "/admin/models"):
            with self.subTest(page=page):
                data = {
                    "name": f"自动补全 {page}",
                    "api_base": " http://127.0.0.1:31943/ ",
                    "is_active": "on",
                    "models": "model-a",
                }
                response = self.client.post(page, data=data)
                self.assertEqual(response.status_code, 302)
                with self.app.app_context():
                    provider = (
                        get_db()
                        .execute(
                            "SELECT id, api_base FROM user_model_providers WHERE name = ?",
                            (data["name"],),
                        )
                        .fetchone()
                    )
                self.assertIsNotNone(provider)
                self.assertEqual(
                    provider["api_base"], "http://127.0.0.1:31943/v1/chat/completions"
                )
                data.update(
                    provider_id=str(provider["id"]),
                    api_base="https://example.test/proxy/v1/",
                )
                response = self.client.post(page, data=data, follow_redirects=True)
                expected = "https://example.test/proxy/v1/chat/completions"
                self.assertIn(expected, response.get_data(as_text=True))
                with self.app.app_context():
                    provider = (
                        get_db()
                        .execute(
                            "SELECT api_base FROM user_model_providers WHERE id = ?",
                            (provider["id"],),
                        )
                        .fetchone()
                    )
                self.assertEqual(provider["api_base"], expected)

    def test_model_connection_routes_reject_invalid_api_urls(self):
        for route, target in (
            ("/models/fetch", "app.web.models.fetch_models"),
            ("/models/test", "app.web.models.test_model_connection"),
        ):
            with self.subTest(route=route), patch(target) as mocked:
                response = self.client.post(
                    route,
                    json={"api_base": "https:///v1", "model_name": "model-a"},
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("http://", response.get_json()["error"])
                mocked.assert_not_called()

    def test_user_models_saves_model_thinking_configuration(self):
        response = self.client.post(
            "/models",
            data={
                "name": "测试提供商",
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "",
                "request_timeout": "30",
                "max_input_chars": "80000",
                "is_active": "on",
                "model_configs": json.dumps(
                    [
                        {
                            "model_name": "model-a",
                            "force_disable_thinking": True,
                            "reasoning_effort": "high",
                        },
                        {
                            "model_name": "model-b",
                            "force_disable_thinking": False,
                            "reasoning_effort": "invalid",
                        },
                    ],
                    ensure_ascii=False,
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            models = (
                get_db()
                .execute(
                    """
                SELECT m.model_name, m.force_disable_thinking, m.reasoning_effort
                FROM user_model_configs m
                JOIN user_model_providers p ON p.id = m.provider_id
                WHERE p.owner_subject = ?
                ORDER BY m.sort_order
                """,
                    ("ip:127.0.0.1",),
                )
                .fetchall()
            )
        self.assertEqual(
            [
                (
                    row["model_name"],
                    bool(row["force_disable_thinking"]),
                    row["reasoning_effort"],
                )
                for row in models
            ],
            [
                ("model-a", True, "high"),
                ("model-b", False, None),
            ],
        )

    def test_user_models_accepts_million_char_input_limit(self):
        response = self.client.post(
            "/models",
            data={
                "name": "测试提供商",
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "",
                "request_timeout": "30",
                "max_input_chars": "1000000",
                "is_active": "on",
                "model_configs": json.dumps(
                    [{"model_name": "model-a", "force_disable_thinking": False}],
                    ensure_ascii=False,
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            row = (
                get_db()
                .execute("SELECT max_input_chars FROM user_model_providers")
                .fetchone()
            )
        self.assertEqual(row["max_input_chars"], 1000000)

    def test_user_models_defaults_input_limit_to_five_hundred_thousand(self):
        response = self.client.post(
            "/models",
            data={
                "name": "默认上限提供商",
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "",
                "request_timeout": "30",
                "is_active": "on",
                "model_configs": json.dumps(
                    [{"model_name": "model-a", "force_disable_thinking": True}],
                    ensure_ascii=False,
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            row = (
                get_db()
                .execute("SELECT max_input_chars FROM user_model_providers")
                .fetchone()
            )
        self.assertEqual(row["max_input_chars"], 500000)

    def test_user_models_defaults_legacy_model_config_to_keep_thinking(self):
        response = self.client.post(
            "/models",
            data={
                "name": "旧格式提供商",
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "",
                "request_timeout": "30",
                "is_active": "on",
                "model_configs": json.dumps(
                    [{"model_name": "legacy-model"}], ensure_ascii=False
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            row = (
                get_db()
                .execute(
                    "SELECT force_disable_thinking, reasoning_effort FROM user_model_configs WHERE model_name = 'legacy-model'"
                )
                .fetchone()
            )
        self.assertEqual(row["force_disable_thinking"], 0)
        self.assertIsNone(row["reasoning_effort"])

    def test_user_models_allows_same_name_for_distinct_thinking_modes(self):
        response = self.client.post(
            "/models",
            data={
                "name": "测试提供商",
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "",
                "request_timeout": "30",
                "max_input_chars": "80000",
                "is_active": "on",
                "model_configs": json.dumps(
                    [
                        {
                            "model_name": "same-model",
                            "force_disable_thinking": False,
                            "reasoning_effort": "xhigh",
                        },
                        {
                            "model_name": "same-model",
                            "force_disable_thinking": True,
                            "reasoning_effort": "low",
                        },
                        {"model_name": "same-model", "force_disable_thinking": False},
                    ],
                    ensure_ascii=False,
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            saved_models = (
                get_db()
                .execute(
                    """
                SELECT m.model_name, m.force_disable_thinking
                FROM user_model_configs m
                ORDER BY m.sort_order
                """
                )
                .fetchall()
            )
        self.assertEqual(
            [
                (row["model_name"], bool(row["force_disable_thinking"]))
                for row in saved_models
            ],
            [
                ("same-model", False),
                ("same-model", True),
            ],
        )

        with self.app.app_context():
            models = get_enabled_models("ip:127.0.0.1")
            self.assertEqual(len(models), 2)
            self.assertEqual(len({model["id"] for model in models}), 2)
            by_mode = {model["force_disable_thinking"]: model for model in models}
            thinking_enabled_model = _find_enabled_model(
                by_mode[False]["id"], "ip:127.0.0.1"
            )
            thinking_disabled_model = _find_enabled_model(
                by_mode[True]["id"], "ip:127.0.0.1"
            )
            assert thinking_enabled_model is not None
            assert thinking_disabled_model is not None
            self.assertFalse(thinking_enabled_model["force_disable_thinking"])
            self.assertTrue(thinking_disabled_model["force_disable_thinking"])
            self.assertEqual(thinking_enabled_model["reasoning_effort"], "xhigh")
            self.assertEqual(thinking_disabled_model["reasoning_effort"], "low")

    def test_user_model_test_endpoint_uses_submitted_model_config(self):
        self.app.config["NETWORK"] = {
            "proxy_mode": "custom",
            "proxy": "http://127.0.0.1:7890",
            "ssl_verify": True,
        }
        with patch(
            "app.web.models.test_model_connection", return_value="模型连通性测试通过。"
        ) as mocked_test:
            response = self.client.post(
                "/models/test",
                json={
                    "api_base": "https://example.test/v1/",
                    "api_key": "sk-test",
                    "request_timeout": "30",
                    "model_name": "model-a",
                    "reasoning_effort": "high",
                    "force_disable_thinking": True,
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(), {"ok": True, "message": "模型连通性测试通过。"}
        )
        mocked_test.assert_called_once_with(
            api_base="https://example.test/v1/chat/completions",
            api_key="sk-test",
            proxy_mode="custom",
            proxy="http://127.0.0.1:7890",
            ssl_verify=True,
            request_timeout=30,
            model_name="model-a",
            reasoning_effort="high",
            force_disable_thinking=True,
        )

    def test_user_fetch_models_uses_system_network_config(self):
        self.app.config["NETWORK"] = {
            "proxy_mode": "system",
            "proxy": "",
            "ssl_verify": True,
        }
        with patch(
            "app.web.models.fetch_models", return_value=["model-a"]
        ) as mocked_fetch:
            response = self.client.post(
                "/models/fetch",
                json={
                    "api_base": "https://example.test",
                    "api_key": "sk-test",
                    "request_timeout": "30",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(), {"fetched_models": ["model-a"], "fetched_count": 1}
        )
        mocked_fetch.assert_called_once_with(
            api_base="https://example.test/v1/chat/completions",
            api_key="sk-test",
            proxy_mode="system",
            proxy="",
            ssl_verify=True,
            request_timeout=30,
        )

    def test_user_fetch_models_rejects_get_query_parameters(self):
        response = self.client.get(
            "/models/fetch",
            query_string={
                "api_base": "https://example.test/v1/chat/completions",
                "api_key": "secret",
            },
        )

        self.assertEqual(response.status_code, 405)

    def test_admin_settings_creates_consistency_check_item(self):
        response = self.client.post(
            "/admin/settings",
            data={
                "action": "create_check_item",
                "task_type": CONSISTENCY_TASK_TYPE,
                "name": "遗漏内容检查",
                "description": "检查资料是否遗漏素材关键内容",
                "prompt": "只检查资料遗漏。",
                "enabled": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    """
                SELECT task_type, code, name, description, prompt, enabled
                FROM check_items
                WHERE name = ?
                """,
                    ("遗漏内容检查",),
                )
                .fetchone()
            )
        self.assertEqual(item["task_type"], CONSISTENCY_TASK_TYPE)
        self.assertTrue(item["code"].startswith("custom-consistency-"))
        self.assertEqual(item["description"], "检查资料是否遗漏素材关键内容")
        self.assertEqual(item["prompt"], "只检查资料遗漏。")
        self.assertEqual(item["enabled"], 1)

    def test_admin_settings_creates_check_item_without_page_reload(self):
        response = self.client.post(
            "/admin/rules",
            data={
                "action": "create_check_item",
                "task_type": DOCUMENT_TASK_TYPE,
                "name": "连续创建测试项",
                "description": "用于验证局部创建",
                "prompt": "只验证局部创建。",
                "enabled": "on",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["message"], "扩展检查项已创建，可继续添加。")
        self.assertIsInstance(data["item_id"], int)
        html = BeautifulSoup(data["html"], "html.parser")
        row = _required_tag(html.select_one("[data-check-item-row]"))
        detail = _required_tag(html.select_one("[data-check-item-detail]"))
        self.assertEqual(row.get("data-check-item-id"), str(data["item_id"]))
        self.assertEqual(detail.get("data-check-item-detail"), str(data["item_id"]))
        self.assertIn("连续创建测试项", row.get_text(" ", strip=True))
        self.assertIn("只验证局部创建。", detail.get_text(" ", strip=True))
        self.assertIsNotNone(row.select_one("[data-delete-check-item-form]"))

    def test_admin_settings_deletes_check_item_without_page_reload(self):
        created = self.client.post(
            "/admin/rules",
            data={
                "action": "create_check_item",
                "task_type": DOCUMENT_TASK_TYPE,
                "name": "局部删除测试项",
                "prompt": "只验证局部删除。",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        ).get_json()

        response = self.client.post(
            "/admin/rules",
            data={"action": "delete_check_item", "item_id": str(created["item_id"])},
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "ok": True,
                "message": "扩展检查项已删除。",
                "item_id": created["item_id"],
            },
        )
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT 1 FROM check_items WHERE id = ?", (created["item_id"],)
                )
                .fetchone()
            )
        self.assertIsNone(item)

    def test_admin_settings_returns_json_error_for_invalid_check_item(self):
        response = self.client.post(
            "/admin/rules",
            data={
                "action": "create_check_item",
                "task_type": DOCUMENT_TASK_TYPE,
                "name": "缺少提示词",
                "prompt": "",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json(), {"ok": False, "error": "检查项名称和提示词不能为空。"}
        )

    def test_admin_settings_orders_new_check_items_first(self):
        for name in ("先创建的检查项", "后创建的检查项"):
            response = self.client.post(
                "/admin/rules",
                data={
                    "action": "create_check_item",
                    "task_type": DOCUMENT_TASK_TYPE,
                    "name": name,
                    "prompt": f"{name}提示词。",
                },
            )
            self.assertEqual(response.status_code, 302)

        with self.app.app_context():
            rows = (
                get_db()
                .execute(
                    """
                SELECT name
                FROM check_items
                WHERE task_type = ? AND name IN (?, ?)
                ORDER BY sort_order ASC, id ASC
                """,
                    (DOCUMENT_TASK_TYPE, "先创建的检查项", "后创建的检查项"),
                )
                .fetchall()
            )

        self.assertEqual(
            [row["name"] for row in rows], ["后创建的检查项", "先创建的检查项"]
        )

    def test_admin_settings_creates_image_check_item(self):
        response = self.client.post(
            "/admin/settings",
            data={
                "action": "create_check_item",
                "task_type": IMAGE_TASK_TYPE,
                "name": "接线颜色检查",
                "description": "检查线缆颜色是否符合图纸要求",
                "prompt": "只检查接线颜色。",
                "enabled": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    """
                SELECT task_type, code, name, description, prompt, enabled
                FROM check_items
                WHERE name = ?
                """,
                    ("接线颜色检查",),
                )
                .fetchone()
            )
        self.assertEqual(item["task_type"], IMAGE_TASK_TYPE)
        self.assertTrue(item["code"].startswith("custom-image-"))
        self.assertEqual(item["description"], "检查线缆颜色是否符合图纸要求")
        self.assertEqual(item["prompt"], "只检查接线颜色。")
        self.assertEqual(item["enabled"], 1)

    def test_admin_settings_creates_video_check_item(self):
        response = self.client.post(
            "/admin/settings",
            data={
                "action": "create_check_item",
                "task_type": VIDEO_TASK_TYPE,
                "name": "铭牌信息检查",
                "description": "检查视频中设备铭牌是否清晰",
                "prompt": "只检查铭牌清晰度。",
                "enabled": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    """
                SELECT task_type, code, name, description, prompt, enabled
                FROM check_items
                WHERE name = ?
                """,
                    ("铭牌信息检查",),
                )
                .fetchone()
            )
        self.assertEqual(item["task_type"], VIDEO_TASK_TYPE)
        self.assertTrue(item["code"].startswith("custom-video-"))
        self.assertEqual(item["description"], "检查视频中设备铭牌是否清晰")
        self.assertEqual(item["prompt"], "只检查铭牌清晰度。")
        self.assertEqual(item["enabled"], 1)

    def test_upload_destination_uses_unique_name_for_same_second_uploads(self):
        with self.app.app_context():
            first_name, _ = _upload_destination(
                "报告.txt", "127.0.0.1", "2026-05-22 12:00:00", "txt"
            )
            second_name, _ = _upload_destination(
                "报告.txt", "127.0.0.1", "2026-05-22 12:00:00", "txt"
            )

        self.assertNotEqual(first_name, second_name)
        self.assertTrue(first_name.endswith(".txt"))
        self.assertTrue(second_name.endswith(".txt"))

    def test_create_task_rejects_disabled_check_item_before_saving_file(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )
            get_db().execute(
                "UPDATE check_items SET enabled = 0 WHERE id = ?", (item["id"],)
            )
            get_db().commit()

        response = self.client.post(
            "/",
            data={
                "document": (io.BytesIO("测试文档".encode("utf-8")), "doc.txt"),
                "checks": self._configure_document_scheme(item["id"]),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_document_task_form_allows_multiple_uploads(self):
        self._configure_provider()

        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.find("form", {"data-prevent-double-submit": "true"}))
        self.assertEqual(form.get("data-submitting-label"), "提交中...")
        self.assertIn("请勿重复提交", form.get("data-submitting-message", ""))
        progress = _required_tag(form.select_one("[data-submit-progress]"))
        self.assertTrue(progress.has_attr("hidden"))
        self.assertIn("请勿重复提交", progress.get_text(strip=True))
        upload = _required_tag(soup.find("input", {"name": "document"}))
        self.assertTrue(upload.has_attr("multiple"))
        self.assertIsNone(upload.get("data-file-limit"))
        field = _required_tag(upload.find_parent(class_="multi-file-field"))
        self.assertIsNotNone(field.select_one("[data-file-list]"))
        check_names = [
            label.get_text(" ", strip=True) for label in soup.select(".check-chip")
        ]
        self.assertTrue(any("文档规范性检查" in name for name in check_names))
        self.assertTrue(any("易理解性检查" in name for name in check_names))
        self.assertTrue(any("全文一致性检查" in name for name in check_names))
        self.assertTrue(any("内容完整性检查" in name for name in check_names))
        self.assertFalse(any("错别字检查" in name for name in check_names))

    def test_video_task_forms_allow_multiple_uploads(self):
        self._configure_provider()

        for route in ("/videos", "/admin/videos"):
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                upload = _required_tag(soup.find("input", {"name": "video"}))
                self.assertTrue(upload.has_attr("multiple"))
                field = _required_tag(upload.find_parent(class_="multi-file-field"))
                self.assertIsNotNone(field.select_one("[data-file-list]"))
                help_tip = _required_tag(field.select_one(".help-tip"))
                self.assertIn("每个视频独立抽帧并创建任务", help_tip["data-tip"])

    def test_create_task_saves_check_snapshot_and_defers_text_extraction(self):
        model_id = self._configure_provider(reasoning_effort="high")
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id, code, name, prompt FROM check_items WHERE code = 'compliance'"
                )
                .fetchone()
            )

        response = self.client.post(
            "/",
            data={
                "document": (io.BytesIO("测试文档".encode("utf-8")), "doc.txt"),
                "checks": self._configure_document_scheme(item["id"]),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = get_db().execute("SELECT * FROM tasks").fetchone()
        snapshots = json.loads(task["checks_snapshot_json"])
        meta = json.loads(task["document_meta_json"])
        self._assert_task_uses_provider_reference(task, model_id, "high")
        self.assertIsNone(task["document_text"])
        self.assertEqual(meta["preprocessing"]["status"], "pending")
        self.assertEqual(
            snapshots,
            [
                {
                    "id": item["id"],
                    "code": item["code"],
                    "template_code": "compliance",
                    "name": item["name"],
                    "prompt": item["prompt"],
                }
            ],
        )

    def test_create_task_saves_long_filename_when_upload_folder_is_missing(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )

        upload_folder = (
            Path(self.app.config["ROOT_DIR"]) / ("deep-" + "x" * 50) / "uploads"
        )
        self.app.config["UPLOAD_FOLDER"] = str(upload_folder)
        if upload_folder.exists():
            shutil.rmtree(upload_folder)
        filename = (
            "PowerCube 1000 V300R008C10 Installation Guide(Site Construction,"
            "ICC330-HA1-C11,ICC330-HD1-C6,ICC360-HA1-C2,ICC800-A1-C2)_运营商专用.pdf"
        )

        response = self.client.post(
            "/",
            data={
                "document": (_pdf_with_image_bytes(), filename),
                "checks": self._configure_document_scheme(item["id"]),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = (
                get_db()
                .execute(
                    "SELECT original_filename, stored_filename, document_text FROM tasks"
                )
                .fetchone()
            )
        stored_path = upload_folder / task["stored_filename"]
        self.assertTrue(stored_path.is_file())
        self.assertLessEqual(len(str(stored_path.resolve())), UPLOAD_PATH_SAFE_CHARS)
        self.assertEqual(task["original_filename"], filename)
        self.assertIsNone(task["document_text"])

    def test_create_task_defers_model_input_limit_check_to_worker(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )
        long_text = "长文档内容。" * 20_000

        response = self.client.post(
            "/",
            data={
                "document": (io.BytesIO(long_text.encode("utf-8")), "long.txt"),
                "checks": self._configure_document_scheme(item["id"]),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
            uploaded_files = list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())
        self.assertEqual(total, 1)
        self.assertEqual(len(uploaded_files), 1)

    def test_create_task_creates_one_task_per_uploaded_document(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id, code, name, prompt FROM check_items WHERE code = 'compliance'"
                )
                .fetchone()
            )

        from app.tasks.submission import _check_snapshot_json

        with patch(
            "app.tasks.submission._check_snapshot_json", wraps=_check_snapshot_json
        ) as snapshot:
            response = self.client.post(
                "/",
                data={
                    "document": [
                        (
                            io.BytesIO(f"document {index}".encode("utf-8")),
                            f"doc-{index:02d}.txt",
                        )
                        for index in range(21)
                    ],
                    "checks": self._configure_document_scheme(item["id"]),
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
            )
        snapshot.assert_called_once()

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            tasks = (
                get_db()
                .execute(
                    """
                SELECT original_filename, document_text, status, checks_snapshot_json
                FROM tasks
                ORDER BY original_filename ASC
                """
                )
                .fetchall()
            )
            uploaded_files = list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())

        self.assertEqual(len(tasks), 21)
        self.assertEqual(tasks[0]["original_filename"], "doc-00.txt")
        self.assertEqual(tasks[-1]["original_filename"], "doc-20.txt")
        self.assertTrue(all(task["status"] == "queued" for task in tasks))
        self.assertTrue(all(task["document_text"] is None for task in tasks))
        self.assertEqual(len(uploaded_files), 21)
        snapshots = [json.loads(task["checks_snapshot_json"]) for task in tasks]
        self.assertTrue(
            all(snapshot[0]["code"] == item["code"] for snapshot in snapshots)
        )

    def test_create_task_queues_entire_batch_before_text_extraction(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )

        response = self.client.post(
            "/",
            data={
                "document": [
                    (io.BytesIO(b"valid document"), "valid.txt"),
                    (io.BytesIO(b"   "), "blank.txt"),
                ],
                "checks": self._configure_document_scheme(item["id"]),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
            uploaded_files = list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())
        self.assertEqual(total, 2)
        self.assertEqual(len(uploaded_files), 2)

    def test_create_task_does_not_parse_document_during_request(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )

        with patch(
            "app.tasks.runtime.preprocessing.extract_document",
            side_effect=ValueError("company parser failed"),
        ) as extract_mock:
            response = self.client.post(
                "/",
                data={
                    "document": (io.BytesIO("测试文档".encode("utf-8")), "doc.txt"),
                    "checks": self._configure_document_scheme(item["id"]),
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        extract_mock.assert_not_called()
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
            uploaded_files = list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())
        self.assertEqual(total, 1)
        self.assertEqual(len(uploaded_files), 1)

    def test_create_task_removes_partial_file_when_upload_save_fails(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()
            )

        def fail_after_partial_write(_upload, destination, buffer_size=16384):
            Path(destination).write_bytes(b"partial")
            raise OSError("disk write failed")

        with patch.object(
            FileStorage, "save", autospec=True, side_effect=fail_after_partial_write
        ):
            response = self.client.post(
                "/",
                data={
                    "document": (io.BytesIO("测试文档".encode("utf-8")), "doc.txt"),
                    "checks": self._configure_document_scheme(item["id"]),
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("文档上传或读取失败", response.get_data(as_text=True))
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_failed_second_insert_rolls_back_batch_and_all_files(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            db = get_db()
            item_id = db.execute(
                "SELECT id FROM check_items WHERE code='compliance'"
            ).fetchone()[0]
            db.execute("""CREATE TRIGGER abort_second BEFORE INSERT ON tasks
                          WHEN NEW.original_filename='second.txt'
                          BEGIN SELECT RAISE(ABORT,'second failed'); END""")
        with self.assertLogs("app.tasks.submission", level="ERROR"):
            response = self.client.post(
                "/",
                data={
                    "document": [
                        (io.BytesIO(b"one"), "first.txt"),
                        (io.BytesIO(b"two"), "second.txt"),
                    ],
                    "checks": self._configure_document_scheme(item_id),
                    "model_id": model_id,
                },
            )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0
            )
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_image_upload_without_extension_gets_format_message(self):
        response = self.client.post(
            "/images",
            data={"document": (io.BytesIO(b"file"), "no-extension")},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("图片检查仅支持 PDF 文件", response.text)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_create_image_task_defers_image_extraction_to_worker(self):
        model_id = self._configure_provider(reasoning_effort="high")
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id, code, name, prompt FROM check_items WHERE code = 'image-small-language-text'"
                )
                .fetchone()
            )

        response = self.client.post(
            "/images",
            data={
                "document": (_pdf_with_image_bytes(), "diagram.pdf"),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = get_db().execute("SELECT * FROM tasks").fetchone()
            image_root = (
                Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
            )
        meta = json.loads(task["document_meta_json"])
        snapshots = json.loads(task["checks_snapshot_json"])
        self._assert_task_uses_provider_reference(task, model_id, "high")
        self.assertEqual(task["task_type"], IMAGE_TASK_TYPE)
        self.assertEqual(meta["source_document"]["file_type"], "pdf")
        self.assertEqual(meta["preprocessing"]["status"], "pending")
        self.assertIsNone(task["document_text"])
        self.assertFalse(image_root.exists() and any(image_root.rglob("*")))
        self.assertEqual(
            snapshots,
            [
                {
                    "id": item["id"],
                    "code": item["code"],
                    "name": item["name"],
                    "prompt": item["prompt"],
                }
            ],
        )

    def test_create_image_task_removes_files_when_database_insert_fails(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'image-small-language-text'"
                )
                .fetchone()
            )
        self._reject_task_inserts()

        response = self.client.post(
            "/images",
            data={
                "document": (_pdf_with_image_bytes(), "diagram.pdf"),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("创建图片检查任务失败", response.get_data(as_text=True))
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        image_root = Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])
        self.assertFalse(image_root.exists() and any(image_root.rglob("*")))

    def test_create_image_task_does_not_extract_embedded_images_during_request(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'image-small-language-text'"
                )
                .fetchone()
            )

        with patch(
            "app.tasks.runtime.preprocessing.extract_images",
            side_effect=AssertionError("不应在请求中提取"),
        ) as extract_mock:
            response = self.client.post(
                "/images",
                data={
                    "document": (_pdf_with_image_bytes(), "diagram.pdf"),
                    "checks": [str(item["id"])],
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        extract_mock.assert_not_called()
        with self.app.app_context():
            task = get_db().execute("SELECT document_meta_json FROM tasks").fetchone()
        image_root = Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
        meta = json.loads(task["document_meta_json"])
        self.assertEqual(meta["preprocessing"]["status"], "pending")
        self.assertFalse(image_root.exists() and any(image_root.rglob("*")))

    def test_create_image_task_rejects_non_pdf_document(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'image-small-language-text'"
                )
                .fetchone()
            )

        response = self.client.post(
            "/images",
            data={
                "document": (io.BytesIO(b"<html></html>"), "diagram.html"),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)

    def test_create_video_task_defers_frame_extraction_to_worker(self):
        model_id = self._configure_provider(reasoning_effort="high")
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id, code, name, prompt FROM check_items WHERE code = 'video-installation-sequence'"
                )
                .fetchone()
            )

        with patch(
            "app.tasks.runtime.preprocessing.extract_video_frames",
            side_effect=AssertionError("不应在请求中抽帧"),
        ) as extract_mock:
            response = self.client.post(
                "/videos",
                data={
                    "video": (io.BytesIO(b"video-bytes"), "install.mp4"),
                    "checks": [str(item["id"])],
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        extract_mock.assert_not_called()
        with self.app.app_context():
            task = get_db().execute("SELECT * FROM tasks").fetchone()
            image_root = (
                Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
            )
        meta = json.loads(task["document_meta_json"])
        snapshots = json.loads(task["checks_snapshot_json"])
        self._assert_task_uses_provider_reference(task, model_id, "high")
        self.assertEqual(task["task_type"], VIDEO_TASK_TYPE)
        self.assertEqual(task["file_type"], "mp4")
        self.assertEqual(meta["source_video"]["file_type"], "mp4")
        self.assertEqual(meta["preprocessing"]["status"], "pending")
        self.assertIsNone(task["document_text"])
        self.assertFalse(image_root.exists() and any(image_root.rglob("*")))
        self.assertEqual(
            snapshots,
            [
                {
                    "id": item["id"],
                    "code": item["code"],
                    "name": item["name"],
                    "prompt": item["prompt"],
                }
            ],
        )

    def test_create_video_tasks_creates_one_task_per_uploaded_video(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'video-installation-sequence'"
                )
                .fetchone()
            )

        def fake_extract_video_frames(
            video_path,
            output_dir,
            *,
            source_filename="",
            max_frames=16,
            cancel_event=None,
        ):
            output_dir.mkdir(parents=True, exist_ok=True)
            frame_path = output_dir / "0001_t000001000.jpg"
            frame_path.write_bytes(_TINY_PNG)
            return (
                [
                    {
                        "id": "frame-0001",
                        "filename": frame_path.name,
                        "mime_type": "image/jpeg",
                        "position": "00:01.000",
                        "source": source_filename,
                        "size_bytes": frame_path.stat().st_size,
                        "timestamp_seconds": 1.0,
                    }
                ],
                {
                    "duration_seconds": 8.0,
                    "selected_timestamps": [1.0],
                    "max_frames": max_frames,
                    "frame_count": 1,
                    "strategy": "uniform-sampling",
                },
            )

        with patch(
            "app.tasks.runtime.preprocessing.extract_video_frames",
            side_effect=fake_extract_video_frames,
        ) as extract_mock:
            response = self.client.post(
                "/videos",
                data={
                    "video": [
                        (io.BytesIO(b"video-one"), "install-01.mp4"),
                        (io.BytesIO(b"video-two"), "install-02.mov"),
                    ],
                    "checks": [str(item["id"])],
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        extract_mock.assert_not_called()
        self.assertIn("已创建 2 个视频检查任务", response.get_data(as_text=True))
        with self.app.app_context():
            tasks = (
                get_db()
                .execute(
                    "SELECT original_filename, file_type, document_meta_json FROM tasks ORDER BY id ASC"
                )
                .fetchall()
            )
            upload_files = list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())
            image_root = (
                Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
            )
            frame_files = list(image_root.rglob("*.jpg"))

        self.assertEqual(
            [task["original_filename"] for task in tasks],
            ["install-01.mp4", "install-02.mov"],
        )
        self.assertEqual([task["file_type"] for task in tasks], ["mp4", "mov"])
        self.assertEqual(len(upload_files), 2)
        self.assertEqual(len(frame_files), 0)
        metas = [json.loads(task["document_meta_json"]) for task in tasks]
        self.assertEqual(
            [meta["source_video"]["original_filename"] for meta in metas],
            ["install-01.mp4", "install-02.mov"],
        )

    def test_create_video_tasks_defer_invalid_video_detection_to_worker(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'video-installation-sequence'"
                )
                .fetchone()
            )

        def fake_extract_video_frames(
            video_path,
            output_dir,
            *,
            source_filename="",
            max_frames=16,
            cancel_event=None,
        ):
            output_dir.mkdir(parents=True, exist_ok=True)
            if source_filename == "broken.mp4":
                raise DocumentReadError("视频局部数据损坏")
            frame_path = output_dir / "0001_t000001000.jpg"
            frame_path.write_bytes(_TINY_PNG)
            return (
                [
                    {
                        "id": "frame-0001",
                        "filename": frame_path.name,
                        "mime_type": "image/jpeg",
                        "position": "00:01.000",
                        "source": source_filename,
                        "size_bytes": frame_path.stat().st_size,
                        "timestamp_seconds": 1.0,
                    }
                ],
                {"duration_seconds": 8.0, "frame_count": 1, "max_frames": max_frames},
            )

        with patch(
            "app.tasks.runtime.preprocessing.extract_video_frames",
            side_effect=fake_extract_video_frames,
        ) as extract_mock:
            response = self.client.post(
                "/videos",
                data={
                    "video": [
                        (io.BytesIO(b"good-video"), "good.mp4"),
                        (io.BytesIO(b"broken-video"), "broken.mp4"),
                    ],
                    "checks": [str(item["id"])],
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        extract_mock.assert_not_called()
        html = response.get_data(as_text=True)
        self.assertIn("已创建 2 个视频检查任务", html)
        with self.app.app_context():
            tasks = get_db().execute("SELECT original_filename FROM tasks").fetchall()
            upload_files = list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())
            image_root = (
                Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
            )
            frame_files = list(image_root.rglob("*.jpg")) if image_root.exists() else []

        self.assertEqual(
            [task["original_filename"] for task in tasks], ["good.mp4", "broken.mp4"]
        )
        self.assertEqual(len(upload_files), 2)
        self.assertEqual(len(frame_files), 0)

    def test_create_video_task_removes_files_when_database_insert_fails(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'video-installation-sequence'"
                )
                .fetchone()
            )
        self._reject_task_inserts()

        def fake_extract_video_frames(
            video_path,
            output_dir,
            *,
            source_filename="",
            max_frames=16,
            cancel_event=None,
        ):
            output_dir.mkdir(parents=True, exist_ok=True)
            frame_path = output_dir / "0001_t000001000.jpg"
            frame_path.write_bytes(_TINY_PNG)
            return (
                [
                    {
                        "filename": frame_path.name,
                        "mime_type": "image/jpeg",
                        "position": "00:01.000",
                        "size_bytes": frame_path.stat().st_size,
                    }
                ],
                {"frame_count": 1, "max_frames": max_frames},
            )

        with patch(
            "app.tasks.runtime.preprocessing.extract_video_frames",
            side_effect=fake_extract_video_frames,
        ) as extract_mock:
            response = self.client.post(
                "/videos",
                data={
                    "video": (io.BytesIO(b"video-bytes"), "install.mp4"),
                    "checks": [str(item["id"])],
                    "model_id": model_id,
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        extract_mock.assert_not_called()
        self.assertIn("创建视频检查任务失败", response.get_data(as_text=True))
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        image_root = Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])
        self.assertFalse(image_root.exists() and any(image_root.rglob("*")))

    def test_create_video_task_rejects_unsupported_file(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'video-installation-sequence'"
                )
                .fetchone()
            )

        response = self.client.post(
            "/videos",
            data={
                "video": (io.BytesIO(b"<html></html>"), "install.html"),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)

    def test_oversized_upload_shows_chinese_limit_message(self):
        self.app.config["MAX_UPLOAD_MB"] = 1
        self.app.config["MAX_CONTENT_LENGTH"] = 1

        response = self.client.post(
            "/videos",
            data={"video": (io.BytesIO(b"video-bytes"), "install.mp4")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("上传文件过大，当前上传上限为 1MB", html)
        self.assertIn("视频检查", html)
        self.assertIn("新建任务", html)

    def test_image_task_detail_hides_extracted_image_list(self):
        with self.app.app_context():
            now = "2026-05-22 12:00:00"
            meta = {
                "images": [
                    {
                        "filename": "0001_page001-image001.png",
                        "relative_path": "task/0001_page001-image001.png",
                        "mime_type": "image/png",
                        "position": "page001-image001",
                        "size_bytes": 1024,
                    }
                ],
                "page_images": [
                    {
                        "filename": "0001_page001-screenshot.png",
                        "relative_path": "task/0001_page001-screenshot.png",
                        "mime_type": "image/png",
                        "position": "page001-screenshot",
                        "size_bytes": 2048,
                    }
                ],
            }
            result_json = [
                {
                    "code": "image-figure-table-title-standard",
                    "name": "图表标题规范检查",
                    "result": "检查结果正文：page001 表格缺少表标题。",
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, document_meta_json, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', '图纸.pdf', 'stored.pdf', 'pdf',
                        4096, ?, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    IMAGE_TASK_TYPE,
                    json.dumps(meta, ensure_ascii=False),
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        exported = self.client.get(f"/admin/tasks/{task_id}/export")

        self.assertEqual(detail.status_code, 200)
        self.assertEqual(exported.status_code, 200)
        detail_html = detail.get_data(as_text=True)
        exported_html = exported.get_data(as_text=True)
        self.assertNotIn("提取图片", detail_html)
        self.assertNotIn("0001_page001-image001.png", detail_html)
        self.assertNotIn("0001_page001-screenshot.png", detail_html)
        self.assertIn("检查结果正文：page001 表格缺少表标题。", detail_html)
        self.assertNotIn("提取图片", exported_html)
        self.assertNotIn("0001_page001-image001.png", exported_html)
        self.assertNotIn("0001_page001-screenshot.png", exported_html)

    def test_running_task_detail_uses_live_result_snapshot(self):
        task_id = self._insert_task(status="running")
        live_result = [
            {
                "code": "typo",
                "name": "错别字检查",
                "result": "这是后台实时检查结果",
            }
        ]
        with self.app.app_context():
            get_db().execute(
                """
                INSERT INTO task_live_results(task_id, result_json, summary, progress, updated_at)
                VALUES (?, ?, '正在检查', 45, '2026-08-29 12:00:00')
                """,
                (task_id, json.dumps(live_result, ensure_ascii=False)),
            )
            get_db().commit()

        detail = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(detail.status_code, 200)
        self.assertIn("这是后台实时检查结果", detail.get_data(as_text=True))

    def test_dictionary_configuration_status_has_no_ai_conclusion_or_review(self):
        for code, name, category in (
            ("sensitive-terms", "敏感词检查", "敏感词表配置"),
            ("sensitive-terms", "敏感词检查", "敏感词表读取失败"),
            ("common-terms", "常用词检查", "常用词检查表配置"),
            ("common-terms", "常用词检查", "常用词检查表读取失败"),
        ):
            with self.subTest(category=category):
                report = {
                    "summary": f"{name}结论：未配置词表或词表读取失败。",
                    "items": [
                        {
                            "category": category,
                            "location": "本地词表文件",
                            "excerpt": "",
                            "description": "未读取到有效词表规则。",
                            "impact": "本次任务无法完成词表匹配。",
                            "suggestion": "请确认词表格式和所需列。",
                            "type": "suggestion",
                        }
                    ],
                }
                old_item_id = _structured_report_items(code, report)[0]["id"]
                result = {
                    "code": code,
                    "name": name,
                    "result": json.dumps(report, ensure_ascii=False),
                    "structured_report": report,
                    "item_acceptances": {old_item_id: {"status": "accepted"}},
                }
                original_json = json.dumps([result], ensure_ascii=False)
                task_id = self._insert_task()
                with self.app.app_context():
                    db = get_db()
                    db.execute(
                        "UPDATE tasks SET result_json = ? WHERE id = ?",
                        (original_json, task_id),
                    )
                    db.execute(
                        """
                        INSERT INTO task_report_stats(
                            task_id, source_updated_at, suppression_version,
                            suggestion_count, accepted_count, reviewed_item_count,
                            updated_at
                        )
                        SELECT id, updated_at, '4|0:0:', 1, 1, 1, updated_at
                        FROM tasks WHERE id = ?
                        """,
                        (task_id,),
                    )
                    db.commit()

                listing = self.client.get("/admin/tasks")
                self.assertEqual(listing.status_code, 200)
                with self.app.app_context():
                    cache = (
                        get_db()
                        .execute(
                            "SELECT * FROM task_report_stats WHERE task_id = ?",
                            (task_id,),
                        )
                        .fetchone()
                    )
                    self.assertEqual(cache["suggestion_count"], 0)
                    self.assertEqual(cache["accepted_count"], 0)
                    self.assertEqual(cache["reviewed_item_count"], 0)
                    self.assertTrue(
                        cache["suppression_version"].startswith(
                            f"{REPORT_STATS_PREPARATION_VERSION}|"
                        )
                    )

                for url in (
                    f"/tasks/{task_id}",
                    f"/admin/tasks/{task_id}",
                    f"/admin/tasks/{task_id}/export",
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    self.assertIsNone(soup.select_one(".report-table"))
                    self.assertIsNone(soup.select_one("[data-report-item]"))
                    self.assertNotIn("是否认可 AI 结论", soup.get_text())
                    self.assertIn("检查未执行", soup.get_text())
                    self.assertIn("未读取到有效词表规则", soup.get_text())

                response = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
                self.assertEqual(response.status_code, 200)
                workbook = load_workbook(io.BytesIO(response.data), read_only=True)
                try:
                    rows = list(workbook["报告条目"].iter_rows(values_only=True))
                    columns = {label: index for index, label in enumerate(rows[0])}
                    self.assertEqual(len(rows), 2)
                    self.assertIsNone(rows[1][columns["是否认可 AI 结论"]])
                    self.assertNotIn(rows[1][columns["AI判定"]], ("问题", "建议"))
                    totals = dict(
                        workbook["统计"].iter_rows(min_row=2, values_only=True)
                    )
                    self.assertEqual(totals["建议"], 0)
                finally:
                    workbook.close()

                review = self.client.post(
                    f"/admin/tasks/{task_id}/report-items",
                    json={
                        "result_code": code,
                        "item_id": old_item_id,
                        "acceptance_status": "accepted",
                    },
                )
                self.assertEqual(review.status_code, 404)
                with self.app.app_context():
                    stored_json = (
                        get_db()
                        .execute(
                            "SELECT result_json FROM tasks WHERE id = ?", (task_id,)
                        )
                        .fetchone()[0]
                    )
                self.assertEqual(stored_json, original_json)

    def test_task_detail_renders_report_items_and_counts(self):
        with self.app.app_context():
            now = "2026-05-23 12:00:00"
            result_json = [
                {
                    "code": "consistency",
                    "name": "全文一致性检查",
                    "result": (
                        "总体结论：存在一致性风险。\n\n"
                        "1. 问题类型：参数不一致\n"
                        "位置：第1章、第2章\n"
                        "原文摘录：A 为 10；A 为 20\n"
                        "问题描述：同一参数前后不一致\n"
                        "影响说明：客户可能按错误参数配置\n"
                        "修改建议：统一参数值。\n\n"
                        "2. 建议：补充适用范围\n"
                        "位置：第3章\n"
                        "原文摘录：安装前检查环境\n"
                        "修改建议：补充温度范围。"
                    ),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        exported = self.client.get(f"/admin/tasks/{task_id}/export")

        self.assertEqual(detail.status_code, 200)
        self.assertEqual(exported.status_code, 200)
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        items = soup.select("[data-report-item]")
        self.assertEqual(len(items), 1)
        meta_labels = [
            node.get_text(strip=True)
            for node in soup.select(".report-meta-list > div > dt")
        ]
        self.assertEqual(
            meta_labels[:5], ["任务类型", "检查方案", "归属用户", "原文件", "文件名称"]
        )
        file_meta = _required_tag(soup.select_one(".report-file-meta"))
        self.assertEqual(file_meta.get_text(" ", strip=True), "文件名称 report.txt")
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="issue"]')).get_text(
                strip=True
            ),
            "1",
        )
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="suggestion"]')).get_text(
                strip=True
            ),
            "0",
        )
        self.assertIsNone(soup.select_one('[data-report-count="non_issue"]'))
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-report-count="pending_review"]')
            ).get_text(strip=True),
            "1",
        )
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-report-count="issue_item_ratio"]')
            ).get_text(strip=True),
            "100.0%",
        )
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-report-count="conclusion_acceptance_rate"]')
            ).get_text(strip=True),
            "-",
        )
        detail_text = soup.get_text(" ", strip=True)
        self.assertNotIn("可在AI判定列标记为问题、建议或非问题", detail_text)
        self.assertNotIn("共 2 条：", detail_text)
        issue_count = _required_tag(soup.select_one('[data-report-count="issue"]'))
        self.assertEqual(
            _required_tag(issue_count.parent).get_text(" ", strip=True), "问题 1"
        )

        exported_soup = BeautifulSoup(exported.get_data(as_text=True), "html.parser")
        exported_text = exported_soup.get_text(" ", strip=True)
        for report in (soup, exported_soup):
            self.assertNotIn(
                "补充适用范围",
                _required_tag(report.select_one(".report-table")).get_text(),
            )
        self.assertIn("dataset.tableColumnResizer", exported.get_data(as_text=True))
        exported_meta_labels = [
            node.get_text(strip=True)
            for node in exported_soup.select(".report-meta-list > div > dt")
        ]
        self.assertEqual(
            exported_meta_labels[:4], ["任务类型", "检查方案", "归属用户", "文件名称"]
        )
        exported_headers = [
            node.get_text(strip=True)
            for node in exported_soup.select(".report-table th")
        ]
        self.assertEqual(exported_headers[-2:], ["AI判定", "是否认可 AI 结论"])
        self.assertNotIn("不认可原因", exported_headers)
        self.assertIn("AI 检查条目统计", exported_text)
        self.assertNotIn("共 2 条：", exported_text)
        self.assertEqual(
            _required_tag(exported_soup.select_one(".report-counts span")).get_text(
                " ", strip=True
            ),
            "问题 1",
        )
        self.assertEqual(
            _required_tag(
                exported_soup.select_one(".report-table tbody .report-index-cell")
            ).get_text(strip=True),
            "1",
        )

    def test_cross_check_groups_keep_item_reviews_and_exports_independent(self):
        shared_item = {
            "id": "same-item-id",
            "status": "issue",
            "category": "术语一致性",
            "location": "第1章",
            "excerpt": "使用WebUI管理，并在Web UI页面查看状态。",
            "description": "同一界面名称存在WebUI和Web UI两种写法，应统一。",
            "suggestion": "全文统一使用“WebUI”。",
        }
        result_json = [
            {
                "code": "normative",
                "name": "文档规范性检查",
                "result": json.dumps(
                    {"summary": "检查完成。", "items": [shared_item]},
                    ensure_ascii=False,
                ),
                "item_acceptances": {"same-item-id": {"status": "accepted"}},
            },
            {
                "code": "consistency",
                "name": "全文一致性检查",
                "result": json.dumps(
                    {"summary": "检查完成。", "items": [shared_item]},
                    ensure_ascii=False,
                ),
                "item_acceptances": {
                    "same-item-id": {
                        "status": "rejected",
                        "rejection_reason": "false_positive",
                        "rejection_note": "仅记录独立复核意见",
                    }
                },
            },
        ]
        with self.app.app_context():
            now = "2026-05-23 12:00:00"
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, owner_subject, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'ip:127.0.0.1', 'cross-check.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        for prefix in ("", "/admin"):
            detail = self.client.get(f"{prefix}/tasks/{task_id}")
            exported = self.client.get(f"{prefix}/tasks/{task_id}/export")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(exported.status_code, 200)
            soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
            group = _required_tag(soup.select_one(".cross-check-group-list details"))
            self.assertEqual(
                _required_tag(
                    soup.select_one(".cross-check-group-count-summary")
                ).get_text(" ", strip=True),
                "归组折算后 1 条",
            )
            self.assertEqual(len(soup.select("[data-report-item]")), 2)
            rows = {
                row["data-result-code"]: row
                for row in soup.select("[data-report-item]")
            }
            self.assertNotEqual(
                rows["normative"].select_one("input[type=radio]")["name"],
                rows["consistency"].select_one("input[type=radio]")["name"],
            )
            for member_link in group.select(".cross-check-member-link"):
                self.assertIsNotNone(soup.select_one(member_link["href"]))
            group_text = group.get_text(" ", strip=True)
            self.assertIn("认可", group_text)
            self.assertIn("不认可", group_text)
            self.assertIn("仅记录独立复核意见", group_text)

            exported_soup = BeautifulSoup(
                exported.get_data(as_text=True), "html.parser"
            )
            self.assertEqual(
                len(exported_soup.select(".cross-check-group-list details")), 1
            )
            self.assertEqual(
                len(exported_soup.select(".report-table tbody tr.report-item")), 2
            )

        response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "normative",
                "item_id": "same-item-id",
                "item_type": "issue",
                "acceptance_status": "rejected",
                "rejection_reason": "classification_inaccurate",
            },
        )
        self.assertEqual(response.status_code, 200)
        updated_soup = BeautifulSoup(
            self.client.get(f"/admin/tasks/{task_id}").get_data(as_text=True),
            "html.parser",
        )
        updated_rows = {
            row["data-result-code"]: row
            for row in updated_soup.select("[data-report-item]")
        }
        self.assertIn("分类不准确", updated_rows["normative"].get_text(" ", strip=True))
        self.assertIn("模型误报", updated_rows["consistency"].get_text(" ", strip=True))

        workbook_response = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
        workbook = load_workbook(io.BytesIO(workbook_response.data), data_only=True)
        sheet = workbook[REPORT_EXPORT_SHEET_NAME]
        headers = [cell.value for cell in sheet[1]]
        result_code_column = headers.index(REPORT_EXPORT_RESULT_CODE_HEADER) + 1
        item_id_column = headers.index(REPORT_EXPORT_ITEM_ID_HEADER) + 1
        self.assertEqual(sheet.max_row, 3)
        self.assertEqual(
            {sheet.cell(row=row, column=result_code_column).value for row in (2, 3)},
            {"normative", "consistency"},
        )
        self.assertEqual(
            {sheet.cell(row=row, column=item_id_column).value for row in (2, 3)},
            {"same-item-id"},
        )
        workbook.close()

    def test_report_download_names_identify_document_and_task(self):
        cases = [
            (DOCUMENT_TASK_TYPE, "产品 说明.v2.docx", "产品 说明.v2"),
            (DOCUMENT_TASK_TYPE, "release.notes.txt", "release.notes"),
            (IMAGE_TASK_TYPE, "图纸.pdf", "图纸"),
            (VIDEO_TASK_TYPE, "演示视频.mp4", "演示视频"),
            (
                CONSISTENCY_TASK_TYPE,
                "素材文档：master.xlsx / 资料：related.txt",
                "素材文档：master.xlsx _ 资料：related.txt",
            ),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "跨语种检查：zh.txt / en.txt",
                "跨语种检查：zh.txt _ en.txt",
            ),
        ]
        for task_type, original_filename, name in cases:
            task_id = self._insert_task(
                task_type=task_type, original_filename=original_filename
            )
            for prefix in ("", "/admin"):
                for route, extension in (("export", "html"), ("export.xlsx", "xlsx")):
                    with self.subTest(task_type=task_type, prefix=prefix, route=route):
                        response = self.client.get(f"{prefix}/tasks/{task_id}/{route}")
                        self.assertEqual(response.status_code, 200)
                        header = response.headers["Content-Disposition"]
                        disposition, options = parse_options_header(header)
                        self.assertEqual(disposition, "attachment")
                        self.assertEqual(
                            options["filename"], f"{name}_报告_{task_id}.{extension}"
                        )
                        self.assertIn("filename*=UTF-8''", header)
                        self.assertTrue(header.isascii())
                        response.close()

    def test_report_download_names_are_stable_and_distinguish_same_named_tasks(self):
        task_ids = [
            self._insert_task(original_filename="产品说明.pdf") for _ in range(2)
        ]
        for task_id in task_ids:
            for route, extension in (("export", "html"), ("export.xlsx", "xlsx")):
                for _ in range(2):
                    with self.subTest(task_id=task_id, route=route):
                        response = self.client.get(f"/tasks/{task_id}/{route}")
                        self.assertEqual(response.status_code, 200)
                        _, options = parse_options_header(
                            response.headers["Content-Disposition"]
                        )
                        self.assertEqual(
                            options["filename"],
                            f"产品说明_报告_{task_id}.{extension}",
                        )
                        response.close()

    def test_report_download_names_handle_special_empty_and_long_names(self):
        cases = [
            ('产品:说明?"<>|*\r\n.txt', "产品_说明"),
            (" ... .txt", "文档"),
            ("说明😀" * 100 + ".txt", None),
        ]
        for original_filename, name in cases:
            task_id = self._insert_task(original_filename=original_filename)
            for route, extension in (("export", "html"), ("export.xlsx", "xlsx")):
                with self.subTest(original_filename=original_filename, route=route):
                    response = self.client.get(f"/tasks/{task_id}/{route}")
                    self.assertEqual(response.status_code, 200)
                    _, options = parse_options_header(
                        response.headers["Content-Disposition"]
                    )
                    filename = options["filename"]
                    if name is not None:
                        self.assertEqual(filename, f"{name}_报告_{task_id}.{extension}")
                    else:
                        self.assertTrue(filename.startswith("说明😀"))
                        self.assertTrue(
                            filename.endswith(f"_报告_{task_id}.{extension}")
                        )
                    self.assertLessEqual(len(filename.encode("utf-8")), 255)
                    self.assertNotRegex(filename, r'[<>:"/\\|?*\x00-\x1f\x7f]')
                    self.assertNotIn("\ufffd", filename)
                    response.close()

    def test_task_report_exports_excel_for_statistics(self):
        with self.app.app_context():
            now = "2026-05-23 12:10:00"
            structured_report = {
                "summary": "发现 1 个明确问题，1 个建议。",
                "items": [
                    {
                        "status": "issue",
                        "category": "参数不一致",
                        "location": "第1章、第2章",
                        "excerpt": "A 为 10；A 为 20",
                        "description": "同一参数前后不一致",
                        "impact": "客户可能按错误参数配置",
                        "suggestion": "统一参数值。",
                    },
                    {
                        "status": "suggestion",
                        "category": "补充说明",
                        "location": "第3章",
                        "excerpt": "安装前检查环境",
                        "description": "未说明温度范围",
                        "impact": "",
                        "suggestion": "补充适用范围。",
                    },
                ],
            }
            result_json = [
                {
                    "code": "consistency",
                    "name": "全文一致性检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        item_id = _required_tag(soup.select_one("[data-report-item]"))["data-item-id"]
        review_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "consistency",
                "item_id": item_id,
                "item_type": "issue",
                "acceptance_status": "rejected",
                "rejection_reason": "false_positive",
                "rejection_note": "上下文可解释",
            },
        )
        self.assertEqual(review_response.status_code, 200)

        exported = self.client.get(f"/admin/tasks/{task_id}/export")
        exported_soup = BeautifulSoup(exported.get_data(as_text=True), "html.parser")
        exported_acceptance = _required_tag(
            exported_soup.select_one(".report-table tbody .report-acceptance-cell")
        )
        self.assertTrue(
            exported_acceptance.get_text(" ", strip=True).startswith("不认可 初审")
        )
        self.assertEqual(
            _required_tag(
                exported_acceptance.select_one(".report-acceptance-reason")
            ).get_text(" ", strip=True),
            "模型误报：上下文可解释",
        )
        self.assertIn(
            "初审 · 不认可",
            _required_tag(exported_acceptance.select_one(".review-history")).get_text(
                " ", strip=True
            ),
        )
        self.assertIsNone(exported_soup.select_one(".report-rejection-cell"))

        response = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertEqual(
            parse_options_header(response.headers["Content-Disposition"])[1][
                "filename"
            ],
            f"report_报告_{task_id}.xlsx",
        )
        workbook = load_workbook(
            io.BytesIO(response.data), read_only=True, data_only=True
        )
        try:
            self.assertEqual(
                workbook.sheetnames,
                ["报告条目", "统计", "检查方案", "审核记录", "初审与终审"],
            )
            report_rows = list(workbook["报告条目"].iter_rows(values_only=True))
            self.assertEqual(
                report_rows[0],
                (
                    "任务ID",
                    "任务类型",
                    "文件名称",
                    "检查项",
                    "条目",
                    "严重程度",
                    "证据可信度",
                    "问题类型",
                    "位置",
                    "原文/证据",
                    "问题描述",
                    "影响",
                    "修改建议",
                    "AI判定",
                    "是否认可 AI 结论",
                    "不认可原因",
                    "人工原因",
                    "检查项编码（请勿修改）",
                    "条目标识（请勿修改）",
                    "审核版本（请勿修改）",
                ),
            )
            self.assertEqual(len(report_rows), 2)
            self.assertEqual(report_rows[1][0], task_id)
            self.assertEqual(report_rows[1][2], "report.txt")
            self.assertEqual(report_rows[1][3], "全文一致性检查")
            self.assertEqual(report_rows[1][4], "条目 1")
            self.assertEqual(report_rows[1][7], "参数不一致")
            self.assertEqual(report_rows[1][13], "问题")
            self.assertEqual(report_rows[1][14], "不认可")
            self.assertEqual(report_rows[1][15], "模型误报")
            self.assertEqual(report_rows[1][16], "上下文可解释")
            self.assertEqual(report_rows[1][17], "consistency")
            self.assertTrue(report_rows[1][18])
            stats = dict(workbook["统计"].iter_rows(min_row=2, values_only=True))
            self.assertEqual(stats["问题"], 1)
            self.assertEqual(stats["建议"], 0)
            self.assertEqual(stats["不认可结论"], 1)
            self.assertEqual(stats["问题检出率"], "100.0%")
            self.assertEqual(stats["整体结论认可率"], "0.0%")
        finally:
            workbook.close()

    def test_task_report_excel_import_persists_offline_reviews(self):
        task_id = self._insert_report_task()
        detail = self.client.get(f"/admin/tasks/{task_id}")
        detail_soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        import_form = _required_tag(detail_soup.select_one(".report-import-form"))
        self.assertEqual(
            import_form.get("action"), f"/admin/tasks/{task_id}/import.xlsx"
        )
        self.assertEqual(
            _required_tag(import_form.select_one("input")).get("accept").split(",")[0],
            ".xlsx",
        )

        exported = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
        workbook = load_workbook(io.BytesIO(exported.data))
        try:
            sheet = workbook["报告条目"]
            headers = {cell.value: cell.column for cell in sheet[1]}
            result_code_column = headers["检查项编码（请勿修改）"]
            item_id_column = headers["条目标识（请勿修改）"]
            self.assertTrue(
                sheet.column_dimensions[
                    sheet.cell(1, result_code_column).column_letter
                ].hidden
            )
            self.assertTrue(
                sheet.column_dimensions[
                    sheet.cell(1, item_id_column).column_letter
                ].hidden
            )
            self.assertEqual(len(sheet.data_validations.dataValidation), 2)
            self.assertTrue(
                all(
                    "问题" not in validation.formula1
                    for validation in sheet.data_validations.dataValidation
                )
            )

            item_id = sheet.cell(2, item_id_column).value
            sheet.cell(2, headers["AI判定"]).value = "非问题"
            sheet.cell(2, headers["是否认可 AI 结论"]).value = "不认可"
            sheet.cell(2, headers["不认可原因"]).value = "模型误报"
            sheet.cell(2, headers["人工原因"]).value = "已由业务人员确认"
            annotated = io.BytesIO()
            workbook.save(annotated)
        finally:
            workbook.close()
        annotated.seek(0)

        response = self.client.post(
            f"/admin/tasks/{task_id}/import.xlsx",
            data={"report_excel": (annotated, "annotated-report.xlsx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("已从 Excel 回填 2 条报告标注", response.get_data(as_text=True))
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT result_json FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
            stored = json.loads(task["result_json"])
            candidate = (
                get_db()
                .execute(
                    "SELECT reason FROM report_suppression_rules WHERE source_task_id = ? AND source_item_id = ?",
                    (task_id, item_id),
                )
                .fetchone()
            )
            cached = (
                get_db()
                .execute(
                    """
                SELECT reviewed_item_count, pending_review_item_count
                FROM task_report_stats WHERE task_id = ?
                """,
                    (task_id,),
                )
                .fetchone()
            )
        self.assertNotIn("item_classifications", stored[0])
        self.assertEqual(
            stored[0]["item_acceptances"][item_id],
            {
                "status": "rejected",
                "rejection_reason": "false_positive",
                "rejection_note": "已由业务人员确认",
            },
        )
        self.assertIsNone(candidate)
        self.assertEqual(cached["reviewed_item_count"], 1)
        self.assertEqual(cached["pending_review_item_count"], 1)

    def test_task_report_excel_import_rejects_invalid_rows_without_partial_update(self):
        task_id = self._insert_report_task()
        exported = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
        workbook = load_workbook(io.BytesIO(exported.data))
        try:
            sheet = workbook["报告条目"]
            headers = {cell.value: cell.column for cell in sheet[1]}
            sheet.cell(2, headers["是否认可 AI 结论"]).value = "认可"
            sheet.cell(3, headers["是否认可 AI 结论"]).value = "无法判断"
            annotated = io.BytesIO()
            workbook.save(annotated)
        finally:
            workbook.close()
        annotated.seek(0)

        response = self.client.post(
            f"/admin/tasks/{task_id}/import.xlsx",
            data={"report_excel": (annotated, "invalid-report.xlsx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("第 3 行“是否认可 AI 结论”无效", response.get_data(as_text=True))
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT result_json FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
            stored = json.loads(task["result_json"])
        self.assertNotIn("item_classifications", stored[0])
        self.assertNotIn("item_acceptances", stored[0])

        corrupt_response = self.client.post(
            f"/admin/tasks/{task_id}/import.xlsx",
            data={"report_excel": (io.BytesIO(b"not-an-xlsx"), "corrupt-report.xlsx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(corrupt_response.status_code, 200)
        self.assertIn("无法读取回填文件", corrupt_response.get_data(as_text=True))

    def test_task_report_excel_import_accepts_legacy_export_without_hidden_ids(self):
        task_id = self._insert_report_task()
        exported = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
        workbook = load_workbook(io.BytesIO(exported.data))
        try:
            sheet = workbook["报告条目"]
            headers = {cell.value: cell.column for cell in sheet[1]}
            item_id = sheet.cell(2, headers["条目标识（请勿修改）"]).value
            sheet.cell(2, headers["AI判定"]).value = "非问题"
            sheet.cell(1, headers["AI判定"]).value = "条目判定"
            sheet.cell(1, headers["是否认可 AI 结论"]).value = "是否接纳"
            sheet.cell(1, headers["不认可原因"]).value = "不接纳原因"
            sheet.cell(2, headers["是否认可 AI 结论"]).value = "接纳"
            sheet.delete_cols(headers["检查项编码（请勿修改）"], 2)
            legacy = io.BytesIO()
            workbook.save(legacy)
        finally:
            workbook.close()
        legacy.seek(0)

        response = self.client.post(
            f"/admin/tasks/{task_id}/import.xlsx",
            data={"report_excel": (legacy, "legacy-report.xlsx")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("已从 Excel 回填 2 条报告标注", response.get_data(as_text=True))
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT result_json FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
            stored = json.loads(task["result_json"])
        self.assertNotIn("item_classifications", stored[0])
        self.assertEqual(stored[0]["item_acceptances"][item_id], {"status": "accepted"})

    def test_video_task_report_exports_excel_with_document_report_columns(self):
        with self.app.app_context():
            now = "2026-05-23 12:20:00"
            structured_report = {
                "summary": "发现 1 条安装顺序问题。",
                "items": [
                    {
                        "status": "issue",
                        "category": "安装顺序",
                        "location": "视频时间 00:01.000",
                        "excerpt": "未确认接地线后直接上电",
                        "description": "画面显示未确认接地线状态即执行上电步骤。",
                        "impact": "存在安全风险",
                        "suggestion": "补充接地线确认动作",
                    }
                ],
            }
            result_json = [
                {
                    "code": "video-installation-sequence",
                    "name": "安装顺序检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'install.mp4', 'stored.mp4', 'mp4',
                        2048, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    VIDEO_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(
            io.BytesIO(response.data), read_only=True, data_only=True
        )
        try:
            rows = list(workbook["报告条目"].iter_rows(values_only=True))
            self.assertEqual(
                rows[0],
                (
                    "任务ID",
                    "任务类型",
                    "文件名称",
                    "检查项",
                    "条目",
                    "严重程度",
                    "证据可信度",
                    "问题类型",
                    "位置",
                    "原文/证据",
                    "问题描述",
                    "影响",
                    "修改建议",
                    "AI判定",
                    "是否认可 AI 结论",
                    "不认可原因",
                    "人工原因",
                    "检查项编码（请勿修改）",
                    "条目标识（请勿修改）",
                    "审核版本（请勿修改）",
                ),
            )
            self.assertEqual(len(rows[1]), 20)
            self.assertEqual(rows[1][7], "安装顺序")
            self.assertEqual(rows[1][8], "视频时间 00:01.000")
            self.assertEqual(rows[1][9], "未确认接地线后直接上电")
            self.assertIn("画面显示未确认接地线状态", rows[1][10])
            self.assertEqual(rows[1][12], "补充接地线确认动作")
            self.assertEqual(rows[1][13], "问题")
        finally:
            workbook.close()

    def test_video_report_renders_frame_evidence_and_streams_source_video(self):
        with self.app.app_context():
            now = "2026-05-23 12:25:00"
            upload_path = Path(self.app.config["UPLOAD_FOLDER"]) / "stored.mp4"
            upload_path.write_bytes(b"video-bytes")
            image_root = (
                Path(self.app.config["UPLOAD_FOLDER"]).parent / "extracted_images"
            )
            frame_dir = image_root / "task-video"
            frame_dir.mkdir(parents=True, exist_ok=True)
            (frame_dir / "0001_t000001000.jpg").write_bytes(_TINY_PNG)
            document_meta = {
                "frames": [
                    {
                        "id": "frame-0001",
                        "filename": "0001_t000001000.jpg",
                        "stored_filename": "0001_t000001000.jpg",
                        "relative_path": "task-video/0001_t000001000.jpg",
                        "mime_type": "image/png",
                        "position": "00:01.000",
                        "timestamp_seconds": 1.0,
                        "kind": "video_frame",
                    }
                ]
            }
            structured_report = {
                "summary": "发现 1 条安装顺序问题。",
                "items": [
                    {
                        "id": "video-stable-item-1",
                        "status": "issue",
                        "severity": "high",
                        "confidence": "high",
                        "category": "安装顺序",
                        "location": "视频时间 00:01.000",
                        "excerpt": "未确认接地线后直接上电",
                        "description": "画面显示未确认接地线状态即执行上电步骤。",
                        "impact": "存在安全风险",
                        "suggestion": "补充接地线确认动作",
                        "evidence_refs": [
                            {
                                "id": "frame-0001",
                                "filename": "0001_t000001000.jpg",
                                "relative_path": "task-video/0001_t000001000.jpg",
                                "mime_type": "image/png",
                                "position": "00:01.000",
                                "timestamp_seconds": 1.0,
                                "kind": "video_frame",
                            }
                        ],
                    }
                ],
            }
            result_json = [
                {
                    "code": "video-installation-sequence",
                    "name": "安装顺序检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                    "structured_report": structured_report,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, document_meta_json, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'install.mp4', 'stored.mp4', 'mp4',
                        2048, ?, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    VIDEO_TASK_TYPE,
                    json.dumps(document_meta, ensure_ascii=False),
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        headers = [
            node.get_text(strip=True) for node in soup.select(".report-table thead th")
        ]
        self.assertEqual(
            headers,
            [
                "条目",
                "严重程度",
                "证据可信度",
                "问题类型",
                "位置",
                "原文/证据",
                "问题描述",
                "影响",
                "修改建议",
                "AI判定",
                "是否认可 AI 结论",
            ],
        )
        row = _required_tag(soup.select_one(".report-table tr[data-report-item]"))
        self.assertEqual(row.get("data-item-id"), "video-stable-item-1")
        frame = _required_tag(
            row.select_one(".report-field-excerpt .video-evidence-frame img")
        )
        self.assertEqual(frame.get("src"), f"/admin/tasks/{task_id}/media/frame-0001")
        jump = _required_tag(
            row.select_one(".report-field-location [data-video-timestamp]")
        )
        self.assertEqual(jump.get("data-video-timestamp"), "1.0")
        player = _required_tag(soup.select_one("video[data-report-video-player]"))
        self.assertEqual(player.get("src"), f"/admin/tasks/{task_id}/video")

        review_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "video-installation-sequence",
                "item_id": "video-stable-item-1",
                "item_type": "issue",
                "acceptance_status": "accepted",
            },
        )
        self.assertEqual(review_response.status_code, 200)
        self.assertTrue(review_response.get_json()["ok"])

        media_response = self.client.get(f"/admin/tasks/{task_id}/media/frame-0001")
        video_response = self.client.get(f"/admin/tasks/{task_id}/video")
        self.assertEqual(media_response.status_code, 200)
        self.assertEqual(media_response.data, _TINY_PNG)
        self.assertEqual(video_response.status_code, 200)
        self.assertEqual(video_response.data, b"video-bytes")
        media_response.close()
        video_response.close()

    def test_task_detail_renders_structured_json_report_table(self):
        with self.app.app_context():
            now = "2026-05-23 12:30:00"
            structured_report = {
                "summary": "发现 1 个明确问题，1 个需人工确认项。",
                "items": [
                    {
                        "status": "issue",
                        "category": "参数不一致",
                        "location": "第1章、第2章",
                        "excerpt": "A 为 10；A 为 20",
                        "description": "同一参数前后不一致",
                        "impact": "客户可能按错误参数配置",
                        "suggestion": "统一参数值。",
                    },
                    {
                        "status": "suggestion",
                        "category": "需人工确认",
                        "location": "第3章",
                        "excerpt": "安装前检查环境",
                        "description": "未说明温度范围，证据不足需人工确认。",
                        "impact": "",
                        "suggestion": "确认后补充适用范围。",
                    },
                ],
            }
            result_json = [
                {
                    "code": "consistency",
                    "name": "全文一致性检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                    "issue_output_limit": 1,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(detail.status_code, 200)
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        headers = [
            node.get_text(strip=True) for node in soup.select(".report-table th")
        ]
        self.assertEqual(
            headers,
            [
                "条目",
                "严重程度",
                "证据可信度",
                "问题类型",
                "位置",
                "原文/证据",
                "问题描述",
                "影响",
                "修改建议",
                "AI判定",
                "是否认可 AI 结论",
            ],
        )
        self.assertIn(
            "report-field-severity_label",
            _required_tag(soup.select_one(".report-table th:nth-child(2)")).get(
                "class", []
            ),
        )
        self.assertIn(
            "report-field-confidence_label",
            _required_tag(soup.select_one(".report-table th:nth-child(3)")).get(
                "class", []
            ),
        )
        rows = soup.select("tr[data-report-item]")
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].select("[data-report-item-type]"))
        self.assertEqual(len(rows[0].select(".report-status-cell select")), 0)
        self.assertEqual(
            _required_tag(rows[0].select_one(".report-item-type-badge")).get_text(
                strip=True
            ),
            "问题",
        )
        acceptance = _required_tag(
            rows[0].select_one("[data-report-acceptance-status]")
        )
        acceptance_radios = rows[0].select(
            "input[type='radio'][data-report-acceptance-status]"
        )
        self.assertEqual(
            [radio.get("value") for radio in acceptance_radios],
            ["pending", "accepted", "rejected"],
        )
        self.assertEqual(len(rows[0].select(".report-acceptance-cell select")), 0)
        rejection_reasons = rows[0].select("[data-report-rejection-reason]")
        self.assertEqual(len(rejection_reasons), 1)
        self.assertEqual(rejection_reasons[0].get("type"), "hidden")
        rejection_choices = soup.select("[data-report-rejection-choice]")
        self.assertEqual(
            [
                choice.get("data-report-rejection-choice")
                for choice in rejection_choices
            ],
            [
                "false_positive",
                "model_hallucination",
                "evidence_insufficient",
                "not_applicable",
                "classification_inaccurate",
                "other",
            ],
        )
        self.assertIn(
            "找不到模型引用的原文、位置或事实",
            _required_tag(
                soup.select_one(".rejection-reason-model_hallucination")
            ).get_text(" ", strip=True),
        )
        self.assertEqual(
            [
                radio.get("value")
                for radio in acceptance_radios
                if radio.has_attr("checked")
            ],
            ["pending"],
        )
        self.assertEqual(acceptance.get("data-saved-value"), "pending")
        reason = _required_tag(rows[0].select_one("[data-report-rejection-reason]"))
        note = _required_tag(rows[0].select_one("[data-report-rejection-note]"))
        rejection_controls = _required_tag(
            rows[0].select_one("[data-report-rejection-controls]")
        )
        self.assertIsNotNone(
            rejection_controls.find_parent(class_="report-acceptance-cell")
        )
        self.assertTrue(rejection_controls.has_attr("hidden"))
        self.assertTrue(reason.has_attr("disabled"))
        self.assertTrue(note.has_attr("disabled"))
        self.assertEqual(
            _required_tag(rows[0].select_one(".report-index-cell")).get_text(
                strip=True
            ),
            "1",
        )
        self.assertIsNone(rows[0].select_one(".report-rejection-cell"))
        self.assertIn("同一参数前后不一致", rows[0].get_text(" ", strip=True))
        self.assertIn(
            "报告硬限制保留前 1 条，省略 1 条", soup.get_text(" ", strip=True)
        )
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="issue"]')).get_text(
                strip=True
            ),
            "1",
        )
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="suggestion"]')).get_text(
                strip=True
            ),
            "0",
        )

    def test_media_task_detail_uses_compact_report_table(self):
        with self.app.app_context():
            now = "2026-05-23 12:40:00"
            structured_report = {
                "summary": "发现 1 条图文界面问题。",
                "items": [
                    {
                        "status": "issue",
                        "category": "界面步骤一致性",
                        "location": "第25页 / 图3-1",
                        "excerpt": "系统配置表格与文字描述一致",
                        "description": "图中配置项与步骤文字一致，但按钮标注需要人工复核。",
                        "impact": "",
                        "suggestion": "",
                    }
                ],
            }
            result_json = [
                {
                    "code": "image-ui-steps",
                    "name": "图文与界面步骤一致性检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'guide.pdf', 'stored.pdf', 'pdf',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    IMAGE_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        exported = self.client.get(f"/admin/tasks/{task_id}/export")

        self.assertEqual(detail.status_code, 200)
        self.assertEqual(exported.status_code, 200)
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        headers = [
            node.get_text(strip=True)
            for node in soup.select(".report-table-media thead th")
        ]
        self.assertEqual(headers, ["条目", "AI检查结论", "AI判定", "是否认可 AI 结论"])
        self.assertIsNone(soup.select_one(".report-review-card"))
        row_text = _required_tag(
            soup.select_one(".report-table-media tr[data-report-item]")
        ).get_text(" ", strip=True)
        self.assertIn("图中配置项与步骤文字一致", row_text)
        self.assertIn("问题类型：界面步骤一致性", row_text)
        self.assertIn("位置/画面：第25页 / 图3-1", row_text)
        self.assertNotIn("原文/证据", detail.get_data(as_text=True))
        self.assertNotIn("修改建议", exported.get_data(as_text=True))

    def test_image_report_items_exclude_page_level_summary_blocks(self):
        with self.app.app_context():
            now = "2026-05-23 12:42:00"
            result_text = (
                "4. 第28页**：图3-3接线端子的实物图与内部信号示意图结合紧密，"
                "表3-2和表3-3中的脚编号与信号名称匹配。\n"
                "页面级检查结果（批次 8/27）\n"
                "覆盖图片：\n"
                "PDF第29页（page029-screenshot）：0029_page029-screenshot.png\n"
                "PDF第30页（page030-screenshot）：0030_page030-screenshot.png\n"
                "检查项：image-text-correspondence | 图文与界面步骤一致性检查\n"
                "总体判断\n"
                "未发现明确问题。本次提供的截图内容与对应文档文本描述保持一致。\n"
                "明确问题\n"
                "未发现明确问题\n"
                "需人工确认\n"
                "未发现需人工确认项\n\n"
                "5. 第29页**：“图3-4 COM口引脚”展示的 RJ45 母头示意图与"
                "“表3-5 COM引脚定义”的文字描述对应一致。"
            )
            result_json = [
                {
                    "code": "image-text-correspondence",
                    "name": "图文与界面步骤一致性检查",
                    "result": result_text,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'guide.pdf', 'stored.pdf', 'pdf',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    IMAGE_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        rows = soup.select("[data-report-item]")
        self.assertEqual(len(rows), 2)
        first_row_text = rows[0].get_text(" ", strip=True)
        second_row_text = rows[1].get_text(" ", strip=True)
        self.assertIn("第28页", first_row_text)
        self.assertIn("第29页", second_row_text)
        self.assertNotIn("页面级检查结果", first_row_text)
        self.assertNotIn("覆盖图片", first_row_text)
        self.assertNotIn("总体判断", first_row_text)

    def test_language_consistency_model_no_action_items_are_omitted(self):
        with self.app.app_context():
            now = "2026-05-23 12:45:00"
            structured_report = {
                "summary": "发现 1 个实质差异，1 个无须修改差异。",
                "items": [
                    {
                        "status": "issue",
                        "category": "缺失与增补",
                        "location": "文档B 第10页目录",
                        "excerpt": "Measurement Methods of PV Optimizers",
                        "description": "两处含义一致，不构成问题。",
                        "impact": "无实质影响。",
                        "suggestion": "无需修改。",
                    },
                    {
                        "status": "issue",
                        "category": "关键事实差异",
                        "location": "文档A 第3页 / 文档B 第4页",
                        "excerpt": "额定功率 500W / Rated power 550W",
                        "description": "同一型号的额定功率不一致。",
                        "impact": "客户可能按错误参数配置。",
                        "suggestion": "核实并统一额定功率。",
                    },
                ],
            }
            result_json = [
                {
                    "code": "language-consistency-cross-lingual",
                    "name": "跨语种内容一致性检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'cross-language.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    LANGUAGE_CONSISTENCY_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        rows = soup.select("[data-report-item]")
        self.assertEqual(len(rows), 1)
        self.assertIn("额定功率不一致", rows[0].get_text(" ", strip=True))
        self.assertEqual(
            rows[0]["data-item-type"],
            "issue",
        )
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="issue"]')).get_text(
                strip=True
            ),
            "1",
        )
        self.assertIsNone(soup.select_one('[data-report-count="non_issue"]'))
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-report-count="issue_item_ratio"]')
            ).get_text(strip=True),
            "100.0%",
        )

        for impact, suggestion in (
            ("无实际影响。", "核对标题。"),
            ("影响标题理解。", "无需修改。"),
        ):
            with self.subTest(impact=impact, suggestion=suggestion):
                structured_report["items"][0].update(
                    description="中文版目录缺少英文标题中的冠词，但不影响用户理解。",
                    impact=impact,
                    suggestion=suggestion,
                )
                result_json[0]["result"] = json.dumps(
                    structured_report, ensure_ascii=False
                )
                with self.app.app_context():
                    get_db().execute(
                        "UPDATE tasks SET result_json=? WHERE id=?",
                        (json.dumps(result_json, ensure_ascii=False), task_id),
                    )
                    get_db().commit()
                for suffix in ("", "/export"):
                    response = self.client.get(f"/admin/tasks/{task_id}{suffix}")
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    rows = soup.select(".report-table tbody tr.report-item")
                    self.assertEqual(len(rows), 1)
                    self.assertIn("额定功率不一致", rows[0].get_text())
                    self.assertNotIn("缺少英文标题中的冠词", rows[0].get_text())
                response = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
                self.assertEqual(response.status_code, 200)
                workbook = load_workbook(io.BytesIO(response.data))
                self.addCleanup(workbook.close)
                self.assertEqual(workbook["报告条目"].max_row, 2)

    def test_task_detail_parses_double_encoded_structured_json_report(self):
        with self.app.app_context():
            now = "2026-05-23 13:00:00"
            structured_report = {
                "summary": "发现错别字和标点问题。",
                "items": [
                    {
                        "status": "issue",
                        "category": "标点误用",
                        "location": "[第9页] 章节：1 安全注意事项",
                        "excerpt": "或/和",
                        "description": "“或/和”中斜杠前后存在多余空格。",
                        "impact": "影响阅读体验和文档规范性。",
                        "suggestion": "改为“或和”或按规范统一表达。",
                    }
                ],
            }
            result_json = [
                {
                    "code": "typo",
                    "name": "错别字检查",
                    "result": json.dumps(
                        json.dumps(structured_report, ensure_ascii=False),
                        ensure_ascii=False,
                    ),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        rows = soup.select("[data-report-item]")
        self.assertEqual(len(rows), 1)
        row_text = rows[0].get_text(" ", strip=True)
        self.assertIn("标点误用", row_text)
        self.assertIn("[第9页] 章节：1 安全注意事项", row_text)
        self.assertIn("“或/和”中斜杠前后存在多余空格。", row_text)
        self.assertNotIn('"items"', row_text)
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="issue"]')).get_text(
                strip=True
            ),
            "1",
        )

    def test_task_detail_parses_structured_json_with_raw_newline_in_string(self):
        with self.app.app_context():
            now = "2026-05-23 13:30:00"
            raw_json = (
                '{"summary":"发现 1 个问题","items":[{"status":"issue","category":"格式问题",'
                '"location":"第1页","excerpt":"第一行\n第二行","description":"描述包含原文换行",'
                '"impact":"影响阅读","suggestion":"删除多余换行"}]}'
            )
            result_json = [
                {
                    "code": "typo",
                    "name": "错别字检查",
                    "result": raw_json,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        row = _required_tag(soup.select_one("[data-report-item]"))
        row_text = row.get_text(" ", strip=True)
        self.assertIn("格式问题", row_text)
        self.assertIn("第一行", row_text)
        self.assertIn("第二行", row_text)
        self.assertNotIn('"items"', row_text)

    def test_task_detail_salvages_complete_items_from_truncated_structured_json(self):
        with self.app.app_context():
            now = "2026-05-23 13:35:00"
            raw_json = (
                '{"summary":"总体风险等级为中","items":['
                '{"status":"issue","category":"参数不一致","location":"第10页","excerpt":"10A",'
                '"description":"电流参数不一致。","impact":"可能误导实施","suggestion":"统一为10A"},'
                '{"status":"suggestion","category":"术语一致性","location":"第20页","excerpt":"控制器",'
                '"description":"名称表述不统一。","impact":"影响理解","suggestion":"统一名称"},'
                '{"status":"issue","category":"未完成条目","description":"响应在这里被截断'
            )
            result_json = [
                {
                    "code": "consistency",
                    "name": "全文一致性检查",
                    "result": raw_json,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        rows = soup.select("[data-report-item]")
        self.assertEqual(len(rows), 2)
        page_text = soup.get_text(" ", strip=True)
        rows_text = " ".join(row.get_text(" ", strip=True) for row in rows)
        self.assertIn("总体风险等级为中", page_text)
        self.assertIn("电流参数不一致", rows_text)
        self.assertIn("名称表述不统一", rows_text)
        self.assertNotIn("未完成条目", rows_text)
        self.assertNotIn('"items"', rows_text)

    def test_incomplete_single_report_shows_error_retained_items_and_retry(self):
        task_id = self._insert_task(status="failed")
        error = "模型输出不完整：服务以 finish_reason=length 结束。已保留部分输出，可重试该检查项。"
        raw_json = (
            '{"summary":"已生成的部分结果","items":['
            '{"status":"issue","description":"电流参数不一致。","excerpt":"10A"},'
            '{"status":"issue","description":"未完成条目'
        )
        check = {"id": 101, "code": "compliance", "name": "规范检查", "prompt": "检查"}
        result = {
            "code": "compliance",
            "name": "规范检查",
            "result": raw_json,
            "error": error,
            "output_incomplete": True,
        }
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET checks_snapshot_json=?, result_json=?, error=? WHERE id=?",
                (
                    json.dumps([check], ensure_ascii=False),
                    json.dumps([result], ensure_ascii=False),
                    error,
                    task_id,
                ),
            )
            get_db().commit()
        for route in (f"/tasks/{task_id}", f"/admin/tasks/{task_id}"):
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                self.assertIn(error, soup.select_one(".report-error").get_text())
                rows = soup.select("[data-report-item]")
                self.assertEqual(len(rows), 1)
                self.assertIn("电流参数不一致", rows[0].get_text())
                self.assertNotIn("未完成条目", rows[0].get_text())
                retry = soup.select_one('[data-retry-check="compliance"]')
                self.assertIsNotNone(retry)
                self.assertNotIn("hidden", retry.attrs)

    def test_task_detail_deduplicates_ranks_and_limits_structured_items(self):
        with self.app.app_context():
            now = "2026-05-23 13:37:00"
            structured_result = {
                "summary": "发现多个不同优先级的问题",
                "items": [
                    {
                        "status": "issue",
                        "severity": "low",
                        "confidence": "high",
                        "category": "低优先级",
                        "location": "第1页",
                        "excerpt": "低风险原文",
                        "description": "低风险问题",
                        "impact": "影响较小",
                        "suggestion": "后续修改",
                    },
                    {
                        "status": "issue",
                        "severity": "critical",
                        "confidence": "medium",
                        "category": "安全问题",
                        "location": "第20页",
                        "excerpt": "禁止带电操作",
                        "description": "安全约束前后矛盾",
                        "impact": "可能造成人身安全风险",
                        "suggestion": "立即统一安全要求",
                    },
                    {
                        "status": "issue",
                        "severity": "high",
                        "confidence": "high",
                        "category": "参数问题",
                        "location": "第10页",
                        "excerpt": "额定电流10A",
                        "description": "关键参数不一致",
                        "impact": "可能导致配置错误",
                        "suggestion": "统一关键参数",
                    },
                    {
                        "status": "issue",
                        "severity": "high",
                        "confidence": "high",
                        "category": "参数问题",
                        "location": "第30页",
                        "excerpt": "额定电流10A",
                        "description": "关键参数不一致",
                        "impact": "可能导致配置错误",
                        "suggestion": "统一关键参数",
                    },
                    {
                        "status": "non_issue",
                        "severity": "critical",
                        "confidence": "high",
                        "category": "无需修改",
                        "location": "第40页",
                        "excerpt": "当前表述正确",
                        "description": "该项不是问题",
                        "impact": "无实质影响",
                        "suggestion": "无需修改",
                    },
                ],
            }
            result_json = [
                {
                    "code": "consistency",
                    "name": "全文一致性检查",
                    "result": json.dumps(structured_result, ensure_ascii=False),
                    "issue_output_limit": 2,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'ranked.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        rows = soup.select("tr[data-report-item]")
        self.assertEqual(len(rows), 2)
        first_row = rows[0].get_text(" ", strip=True)
        second_row = rows[1].get_text(" ", strip=True)
        self.assertIn("高", first_row)
        self.assertIn("关键参数不一致", first_row)
        self.assertIn("第10页；第30页", first_row)
        self.assertIn("高", second_row)
        self.assertIn("低风险问题", second_row)
        page_text = soup.get_text(" ", strip=True)
        self.assertIn("已合并 1 条重复问题", page_text)
        self.assertIn("硬限制保留前 2 条，省略 1 条", page_text)
        self.assertNotIn(
            "安全约束前后矛盾", " ".join(row.get_text(" ", strip=True) for row in rows)
        )
        self.assertNotIn(
            "该项不是问题", " ".join(row.get_text(" ", strip=True) for row in rows)
        )

        limited_item = next(
            item
            for item in _structured_report_items("consistency", structured_result)
            if item["description"] == "安全约束前后矛盾"
        )
        initial = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "consistency",
                "item_id": limited_item["id"],
                "acceptance_status": "rejected",
                "rejection_reason": "false_positive",
            },
        )
        self.assertEqual(initial.status_code, 200)
        audit = self.client.get(f"/admin/tasks/{task_id}/reviews")
        self.assertEqual(audit.status_code, 200)
        audit_soup = BeautifulSoup(audit.data, "html.parser")
        self.assertEqual(
            [item["data-item-id"] for item in audit_soup.select("[data-audit-item]")],
            [limited_item["id"]],
        )
        self.assertIn("补充审核条目", audit_soup.get_text())
        self.assertIn("安全约束前后矛盾", audit_soup.get_text())

    def test_report_hard_limit_keeps_top_thirty_likely_issues(self):
        raw_items = [
            {
                "status": "issue",
                "category": "明确问题",
                "description": f"明确问题 {index}",
            }
            for index in range(1, 32)
        ]
        raw_items.extend(
            [
                {
                    "status": "suggestion",
                    "severity": "critical",
                    "confidence": "high",
                    "category": "建议",
                    "description": "高置信度建议",
                },
                {
                    "status": "non_issue",
                    "severity": "critical",
                    "confidence": "high",
                    "category": "非问题",
                    "description": "明确非问题",
                },
            ]
        )
        prepared = _prepare_task_results(
            [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": json.dumps(
                        {"summary": "检查完成", "items": raw_items}, ensure_ascii=False
                    ),
                    "issue_output_limit": 100,
                }
            ]
        )

        report_items = prepared[0]["report_items"]
        self.assertEqual(len(report_items), 30)
        self.assertTrue(all(item["type"] == "issue" for item in report_items))
        self.assertEqual(prepared[0]["report_limit"]["limit"], 30)
        self.assertEqual(prepared[0]["report_limit"]["omitted_count"], 2)

    def test_document_report_omits_additional_no_action_impact_variants(self):
        raw_items = [
            {
                "status": "issue",
                "category": "错别字",
                "description": "该术语结合上下文可以接受。",
                "impact": "无明确影响。",
                "suggestion": "无需修改。",
            },
            {
                "status": "issue",
                "category": "编号或交叉引用不规范",
                "description": "该交叉引用适用于当前章节。",
                "impact": "不适用。",
                "suggestion": "无需修改。",
            },
            {
                "status": "issue",
                "category": "参数问题",
                "description": "同一参数前后数值不一致。",
                "impact": "可能导致配置错误。",
                "suggestion": "核实并统一参数值。",
            },
        ]

        prepared = _prepare_task_results(
            [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": json.dumps(
                        {"summary": "检查完成", "items": raw_items}, ensure_ascii=False
                    ),
                }
            ],
            task_type=DOCUMENT_TASK_TYPE,
            suppression_rules={},
        )

        report_items = prepared[0]["report_items"]
        self.assertEqual(len(report_items), 1)
        self.assertEqual(report_items[0]["description"], "同一参数前后数值不一致。")
        self.assertEqual(prepared[0]["report_counts"]["issue"], 1)
        self.assertEqual(prepared[0]["report_counts"]["non_issue"], 0)

    def test_text_report_filters_unsupported_visual_missing_claims_only(self):
        raw_items = [
            {
                "status": "issue",
                "category": "图片缺失",
                "excerpt": "操作步骤如图 3 所示。",
                "description": "未提供对应图片。",
            },
            {
                "status": "issue",
                "category": "单位缺失",
                "excerpt": "电流 | 10",
                "description": "表格中的电流参数没有单位。",
            },
        ]
        results = [
            {
                "code": "completeness",
                "name": "内容完整性检查",
                "result": json.dumps(
                    {"summary": "发现 2 个问题", "items": raw_items}, ensure_ascii=False
                ),
            }
        ]

        text_prepared = _prepare_task_results(
            results,
            task_type=DOCUMENT_TASK_TYPE,
            suppression_rules={},
        )
        image_prepared = _prepare_task_results(
            results,
            task_type=IMAGE_TASK_TYPE,
            suppression_rules={},
        )

        self.assertEqual(
            [item["category"] for item in text_prepared[0]["report_items"]],
            ["单位缺失"],
        )
        self.assertEqual(
            text_prepared[0]["result_summary"], "检查完成，保留 1 条明确问题。"
        )
        self.assertEqual(len(image_prepared[0]["report_items"]), 2)

    def test_report_displays_original_ai_type_and_preserves_historical_classification(
        self,
    ):
        raw_item = {
            "status": "issue",
            "category": "参数问题",
            "description": "参数前后不一致",
        }
        initial = _prepare_task_results(
            [
                {
                    "code": "consistency",
                    "result": json.dumps(
                        {"summary": "检查完成", "items": [raw_item]}, ensure_ascii=False
                    ),
                }
            ]
        )
        item_id = initial[0]["report_items"][0]["id"]

        source = [
            {
                "code": "consistency",
                "result": json.dumps(
                    {"summary": "检查完成", "items": [raw_item]}, ensure_ascii=False
                ),
                "item_classifications": {item_id: "non_issue"},
            }
        ]
        prepared = _prepare_task_results(source)

        self.assertEqual(len(prepared[0]["report_items"]), 1)
        self.assertEqual(prepared[0]["report_items"][0]["type"], "issue")
        self.assertEqual(prepared[0]["report_counts"]["issue"], 1)
        self.assertEqual(source[0]["item_classifications"][item_id], "non_issue")

    def test_task_detail_repairs_duplicate_status_json_value(self):
        with self.app.app_context():
            now = "2026-05-23 13:40:00"
            raw_json = (
                '{"summary":"发现 1 个建议","items":[{"status":"issue":"suggestion",'
                '"category":"结构层级","location":"第4页","excerpt":"用户指南",'
                '"description":"文档名称和前言称谓不一致。","impact":"影响客户认知",'
                '"suggestion":"统一文档称谓。"}]}'
            )
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": raw_json,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        response = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        row = _required_tag(soup.select_one("[data-report-item]"))
        row_text = row.get_text(" ", strip=True)
        self.assertIn("结构层级", row_text)
        self.assertIn("文档名称和前言称谓不一致。", row_text)
        self.assertNotIn('"items"', row_text)
        self.assertEqual(
            row["data-item-type"],
            "suggestion",
        )

    def test_task_detail_splits_bold_numbered_compliance_items(self):
        with self.app.app_context():
            now = "2026-05-24 09:00:00"
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": (
                        "总体规范性结论：该资料存在面向客户表达风险。\n\n"
                        "---\n\n"
                        "## 问题逐条列表\n\n"
                        "**1. 问题类型：技术信息呈现（严重错误）**\n"
                        "- 位置：第29页 / 3.2 参数说明\n"
                        "- 原文摘录：支持 220V 输入。\n"
                        "- 问题描述：参数呈现与客户资料规范不一致。\n"
                        "- 客户影响：客户可能按错误信息配置。\n"
                        "- 修改建议：核实并修正文档参数。\n\n"
                        "**2. 问题类型：客户资料定位（内部口吻）**\n"
                        "- 位置：第3页 / 注意事项\n"
                        "- 原文摘录：研发确认后再发布。\n"
                        "- 问题描述：面向客户资料出现内部流程口吻。\n"
                        "- 客户影响：影响客户对资料正式性的判断。\n"
                        "- 修改建议：改为客户可理解的正式表述。"
                    ),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")

        self.assertEqual(detail.status_code, 200)
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        items = soup.select("[data-report-item]")
        self.assertEqual(len(items), 2)
        self.assertIn("技术信息呈现", items[0].get_text(" ", strip=True))
        self.assertIn("客户资料定位", items[1].get_text(" ", strip=True))
        self.assertNotIn("总体规范性结论", items[0].get_text(" ", strip=True))
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="total"]')).get_text(
                strip=True
            ),
            "2",
        )

    def test_admin_task_list_shows_report_item_totals(self):
        with self.app.app_context():
            now = "2026-05-24 10:00:00"
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": (
                        "1. 问题类型：参数错误\n"
                        "位置：第1页\n"
                        "问题描述：参数前后不一致。\n\n"
                        "2. 建议：补充适用范围\n"
                        "修改建议：增加适用范围说明。\n\n"
                        "3. 非问题：未发现客户风险\n"
                        "问题描述：该表述无需修改。"
                    ),
                }
            ]
            get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()

        response = self.client.get("/admin/tasks")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-admin-report-count="issue"]')
            ).get_text(strip=True),
            "1",
        )
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-admin-report-count="suggestion"]')
            ).get_text(strip=True),
            "0",
        )
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-admin-report-count="non_issue"]')
            ).get_text(strip=True),
            "0",
        )
        self.assertEqual(
            _required_tag(
                soup.select_one('[data-admin-report-count="total"]')
            ).get_text(strip=True),
            "1",
        )

    def test_user_task_list_pagination_allows_page_jump(self):
        for index in range(21):
            self._insert_task(created_at=f"2026-05-01 10:{index:02d}:00")

        response = self.client.get("/?page=2")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.select_one(".pagination .page-jump-form"))
        page_input = _required_tag(form.select_one('input[name="page"]'))
        self.assertEqual(form.get("method"), "get")
        self.assertEqual(form.get("action"), "/")
        self.assertEqual(page_input.get("type"), "number")
        self.assertEqual(page_input.get("min"), "1")
        self.assertEqual(page_input.get("max"), "2")
        self.assertEqual(page_input.get("value"), "2")
        self.assertIsNotNone(form.select_one('button[type="submit"]'))

    def test_user_task_list_accepts_50_and_100_items_per_page(self):
        for index in range(75):
            self._insert_task(created_at=f"2026-05-01 10:00:{index:03d}")

        second_page_response = self.client.get("/?page=2&per_page=50")

        self.assertEqual(second_page_response.status_code, 200)
        second_page_soup = BeautifulSoup(
            second_page_response.get_data(as_text=True), "html.parser"
        )
        self.assertEqual(len(second_page_soup.select("tr[data-task-id]")), 25)
        page_size_select = _required_tag(
            second_page_soup.select_one('select[name="per_page"]')
        )
        self.assertEqual(
            [option.get("value") for option in page_size_select.select("option")],
            ["20", "50", "100"],
        )
        self.assertEqual(
            _required_tag(page_size_select.select_one("option[selected]")).get("value"),
            "50",
        )
        jump_form = _required_tag(second_page_soup.select_one(".page-jump-form"))
        self.assertEqual(
            _required_tag(jump_form.select_one('input[name="per_page"]')).get("value"),
            "50",
        )
        previous_link = _required_tag(
            second_page_soup.select_one(".pagination-controls a:first-of-type")
        )
        self.assertEqual(
            parse_qs(urlparse(str(previous_link.get("href"))).query),
            {"page": ["1"], "per_page": ["50"]},
        )

        hundred_item_response = self.client.get("/?per_page=100")

        self.assertEqual(hundred_item_response.status_code, 200)
        hundred_item_soup = BeautifulSoup(
            hundred_item_response.get_data(as_text=True), "html.parser"
        )
        self.assertEqual(len(hundred_item_soup.select("tr[data-task-id]")), 75)
        self.assertEqual(
            _required_tag(
                hundred_item_soup.select_one('select[name="per_page"] option[selected]')
            ).get("value"),
            "100",
        )

    def test_task_list_rejects_unsupported_page_size(self):
        for index in range(25):
            self._insert_task(created_at=f"2026-05-01 10:00:{index:03d}")

        response = self.client.get("/?per_page=999")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        self.assertEqual(len(soup.select("tr[data-task-id]")), 20)
        self.assertEqual(
            _required_tag(
                soup.select_one('select[name="per_page"] option[selected]')
            ).get("value"),
            "20",
        )

    def test_all_task_lists_offer_page_size_choices(self):
        task_routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )

        for task_type, user_list_url, admin_list_url in task_routes:
            self._insert_task(task_type=task_type)
            for list_url in (user_list_url, admin_list_url):
                with self.subTest(task_type=task_type, list_url=list_url):
                    response = self.client.get(f"{list_url}?per_page=50")
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    page_size_form = _required_tag(
                        soup.select_one(".pagination .page-size-form")
                    )
                    page_size_select = _required_tag(
                        page_size_form.select_one('select[name="per_page"]')
                    )
                    self.assertEqual(
                        [
                            option.get("value")
                            for option in page_size_select.select("option")
                        ],
                        ["20", "50", "100"],
                    )
                    self.assertEqual(
                        _required_tag(
                            page_size_select.select_one("option[selected]")
                        ).get("value"),
                        "50",
                    )
                    self.assertEqual(
                        _required_tag(
                            page_size_form.select_one('input[name="page"]')
                        ).get("value"),
                        "1",
                    )

    def test_user_cancel_preserves_proxy_prefix_and_page(self):
        oldest_task_id = None
        for index in range(21):
            task_id = self._insert_task(
                status="running", created_at=f"2026-05-01 10:{index:02d}:00"
            )
            if index == 0:
                oldest_task_id = task_id
        with self.app.app_context():
            get_db().execute(
                """
                UPDATE tasks
                SET api_key = 'task-secret',
                    claim_token = 'worker-claim',
                    lease_expires_at = '2999-01-01 00:00:00'
                WHERE id = ?
                """,
                (oldest_task_id,),
            )
            get_db().commit()
        response = self.client.get(
            "/?page=2",
            environ_overrides={"SCRIPT_NAME": "/infoCheck"},
        )

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.select_one('form[action$="/cancel"]'))
        next_input = _required_tag(form.select_one('input[name="next"]'))
        self.assertEqual(
            form.get("action"), f"/infoCheck/tasks/{oldest_task_id}/cancel"
        )
        self.assertEqual(next_input.get("value"), "/infoCheck/?page=2")

        cancel_response = self.client.post(
            f"/tasks/{oldest_task_id}/cancel",
            data={"next": next_input.get("value")},
            environ_overrides={"SCRIPT_NAME": "/infoCheck"},
        )

        self.assertEqual(cancel_response.status_code, 302)
        self.assertEqual(cancel_response.headers["Location"], "/infoCheck/?page=2")
        with self.app.app_context():
            canceled = (
                get_db()
                .execute(
                    """
                SELECT status, cancel_requested, progress, api_key,
                       claim_token, lease_expires_at, finished_at
                FROM tasks
                WHERE id = ?
                """,
                    (oldest_task_id,),
                )
                .fetchone()
            )
        self.assertEqual(canceled["status"], "canceling")
        self.assertEqual(canceled["cancel_requested"], 1)
        self.assertEqual(canceled["progress"], 100)
        self.assertEqual(canceled["api_key"], "task-secret")
        self.assertEqual(canceled["claim_token"], "worker-claim")
        self.assertEqual(canceled["lease_expires_at"], "2999-01-01 00:00:00")
        self.assertIsNone(canceled["finished_at"])
        status_response = self.client.get(
            f"/task-statuses?task_type={DOCUMENT_TASK_TYPE}&ids={oldest_task_id}"
        )
        status_payload = status_response.get_json()
        self.assertTrue(status_payload["active"])
        self.assertEqual(status_payload["counts"]["running"], 21)
        self.assertEqual(status_payload["tasks"][0]["status"], "canceling")
        self.assertEqual(status_payload["tasks"][0]["status_label"], "取消中")

        page_response = self.client.get("/?page=2")
        page_soup = BeautifulSoup(page_response.get_data(as_text=True), "html.parser")
        stats_region = _required_tag(
            page_soup.select_one('[data-refresh-region="stats"]')
        )
        self.assertEqual(stats_region.get("data-refresh-active"), "1")
        task_row = _required_tag(
            page_soup.select_one(f'tr[data-task-id="{oldest_task_id}"]')
        )
        self.assertEqual(task_row.get("data-task-status"), "canceling")
        self.assertIn("取消中", task_row.get_text(" ", strip=True))
        self.assertIsNone(task_row.select_one('form[action$="/cancel"]'))
        self.assertIsNone(task_row.select_one('form[action$="/delete"]'))

    def test_user_retry_queues_only_failed_items_and_preserves_task_snapshots(self):
        task_id, provider_id, check_snapshot, original_results = (
            self._insert_retryable_task()
        )
        with self.app.app_context():
            get_db().execute(
                """
                UPDATE user_model_providers
                SET api_base = 'https://current-provider.test/v1/chat/completions',
                    api_key = 'current-secret',
                    request_timeout = 15,
                    max_input_chars = 999
                WHERE id = ?
                """,
                (provider_id,),
            )
            get_db().commit()

        response = self.client.post(
            f"/tasks/{task_id}/retry",
            data={"next": "/?status=partial&page=2"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?status=partial&page=2")
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["progress"], 0)
        self.assertEqual(json.loads(task["retry_check_codes_json"]), ["check-b"])
        self.assertEqual(json.loads(task["checks_snapshot_json"]), check_snapshot)
        self.assertEqual(json.loads(task["result_json"]), original_results)
        self.assertIsNone(task["api_key"])
        self.assertEqual(task["provider_name"], "原提供商快照")
        self.assertEqual(task["model_name"], "snapshot-model")
        self.assertEqual(task["api_base"], "https://snapshot.test/v1/chat/completions")
        self.assertEqual(task["request_timeout"], 77)
        self.assertEqual(task["max_input_chars"], 12345)
        self.assertEqual(task["force_disable_thinking"], 1)
        self.assertEqual(task["reasoning_effort"], "high")
        self.assertIsNone(task["error"])
        self.assertIsNone(task["started_at"])
        self.assertIsNone(task["finished_at"])

    def test_batch_retry_runs_failed_and_canceled_items_with_model_snapshot(self):
        from app.models.client import LLMError
        from app.tasks.runner import TaskRunner
        from app.tasks.supervisor import TaskSupervisor

        for prefix in ("/tasks", "/admin/tasks"):
            for model_missing in (False, True):
                with self.subTest(prefix=prefix, model_missing=model_missing):
                    task_id, provider_id, snapshot, previous = (
                        self._insert_retryable_task()
                    )
                    snapshot.append(
                        {"code": "check-c", "name": "检查 C", "prompt": "执行检查 C"}
                    )
                    previous.append(
                        {
                            "code": "check-c",
                            "name": "检查 C",
                            "result": "已接收的输出",
                            "error": "用户取消",
                            "canceled": True,
                            "execution": 2,
                        }
                    )
                    with self.app.app_context():
                        db = get_db()
                        db.execute(
                            "DELETE FROM user_model_configs WHERE provider_id=?",
                            (provider_id,),
                        )
                        db.execute(
                            "UPDATE user_model_providers SET api_base='https://changed.invalid', request_timeout=1, api_key='current-secret' WHERE id=?",
                            (provider_id,),
                        )
                        db.execute(
                            "UPDATE tasks SET checks_snapshot_json=?, result_json=?, document_text='快照正文' WHERE id=?",
                            (json.dumps(snapshot), json.dumps(previous), task_id),
                        )
                        db.commit()
                    url = f"{prefix}/{task_id}"
                    self.assertEqual(self.client.post(f"{url}/retry").status_code, 302)
                    page = BeautifulSoup(
                        self.client.get(url).get_data(as_text=True), "html.parser"
                    )
                    pending = page.select_one('[data-detail-result="check-c"]')
                    self.assertEqual(pending["data-check-execution"], "3")
                    self.assertNotIn("用户取消", pending.get_text())
                    with self.app.app_context():
                        [(claimed_id, token)] = TaskSupervisor(
                            self.app
                        )._claim_available_tasks()
                    self.assertEqual(claimed_id, task_id)
                    with patch(
                        "app.tasks.runner.run_check",
                        side_effect=LLMError("模型不存在") if model_missing else None,
                        return_value="重试成功",
                    ) as model:
                        TaskRunner(self.app).run(task_id, token)
                    calls = [call.kwargs for call in model.call_args_list]
                    self.assertEqual(
                        [call["check_name"] for call in calls], ["检查 B", "检查 C"]
                    )
                    for call in calls:
                        self.assertEqual(call["prompt"], f"执行{call['check_name']}")
                        self.assertEqual(call["model_name"], "snapshot-model")
                        self.assertEqual(
                            call["api_base"],
                            "https://snapshot.test/v1/chat/completions",
                        )
                        self.assertEqual(call["request_timeout"], 77)
                        self.assertEqual(call["api_key"], "current-secret")
                        self.assertTrue(call["force_disable_thinking"])
                        self.assertEqual(call["reasoning_effort"], "high")
                    with self.app.app_context():
                        task = (
                            get_db()
                            .execute("SELECT * FROM tasks WHERE id=?", (task_id,))
                            .fetchone()
                        )
                    results = json.loads(task["result_json"])
                    self.assertEqual(results[0], previous[0])
                    self.assertEqual(results[2]["execution"], 3)
                    self.assertFalse(results[2].get("canceled"))
                    self.assertEqual(
                        task["status"], "partial" if model_missing else "completed"
                    )
                    self.assertIsNone(task["api_key"])
                    for result in results[1:]:
                        self.assertEqual(
                            result.get("error"), "模型不存在" if model_missing else None
                        )

    def test_batch_retry_accepts_all_canceled_tasks_and_rejects_duplicate_submission(
        self,
    ):
        for prefix in ("/tasks", "/admin/tasks"):
            for has_results in (False, True):
                with self.subTest(prefix=prefix, has_results=has_results):
                    task_id, _, snapshot, _ = self._insert_retryable_task(
                        status="canceled"
                    )
                    results = (
                        [
                            {
                                "code": item["code"],
                                "name": item["name"],
                                "error": "用户取消",
                                "canceled": True,
                                "execution": 3,
                            }
                            for item in snapshot
                        ]
                        if has_results
                        else []
                    )
                    with self.app.app_context():
                        get_db().execute(
                            "UPDATE tasks SET result_json=?, cancel_requested=1 WHERE id=?",
                            (json.dumps(results), task_id),
                        )
                        get_db().commit()
                    url = f"{prefix}/{task_id}"
                    page = BeautifulSoup(
                        self.client.get(url).get_data(as_text=True), "html.parser"
                    )
                    self.assertIn(
                        "重试未完成项",
                        page.select_one(f'form[action="{url}/retry"]').get_text(),
                    )
                    self.assertEqual(self.client.post(f"{url}/retry").status_code, 302)
                    with self.app.app_context():
                        queued = dict(
                            get_db()
                            .execute("SELECT * FROM tasks WHERE id=?", (task_id,))
                            .fetchone()
                        )
                    self.assertEqual(queued["status"], "queued")
                    self.assertEqual(queued["cancel_requested"], 0)
                    self.assertEqual(
                        json.loads(queued["retry_check_codes_json"]),
                        [item["code"] for item in snapshot],
                    )
                    self.assertEqual(json.loads(queued["result_json"]), results)
                    self.assertEqual(self.client.post(f"{url}/retry").status_code, 302)
                    with self.app.app_context():
                        self.assertEqual(
                            dict(
                                get_db()
                                .execute("SELECT * FROM tasks WHERE id=?", (task_id,))
                                .fetchone()
                            ),
                            queued,
                        )

    def test_batch_retry_uses_latest_results_when_route_read_is_stale(self):
        from app.web.task_actions import _retry_task

        task_id, _, _, previous = self._insert_retryable_task()
        with self.app.test_request_context():
            db = get_db()
            stale_task = dict(
                db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            )
            previous[1].pop("error")
            previous[0].update(error="已取消", canceled=True)
            db.execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (json.dumps(previous), task_id),
            )
            db.commit()
            self.assertTrue(_retry_task(stale_task))
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            self.assertEqual(json.loads(task["retry_check_codes_json"]), ["check-a"])
            self.assertEqual(json.loads(task["result_json"]), previous)

    def test_admin_retry_failed_task_without_item_results_retries_full_snapshot(self):
        task_id, _, check_snapshot, _ = self._insert_retryable_task(
            status="failed",
            provider_api_key="",
        )

        response = self.client.post(f"/admin/tasks/{task_id}/retry")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/admin/tasks")
        with self.app.app_context():
            task = (
                get_db()
                .execute(
                    "SELECT status, api_key, result_json, retry_check_codes_json FROM tasks WHERE id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertEqual(task["status"], "queued")
        self.assertIsNone(task["api_key"])
        self.assertIsNone(task["result_json"])
        self.assertEqual(
            json.loads(task["retry_check_codes_json"]),
            [item["code"] for item in check_snapshot],
        )

    def test_admin_retry_failed_task_does_not_rerun_existing_successful_item(self):
        task_id, _, _, _ = self._insert_retryable_task(status="failed")
        successful_result = {
            "code": "check-a",
            "name": "检查 A",
            "result": "异常中断前已完成",
        }
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET result_json = ? WHERE id = ?",
                (json.dumps([successful_result], ensure_ascii=False), task_id),
            )
            get_db().commit()

        response = self.client.post(f"/admin/tasks/{task_id}/retry")

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = (
                get_db()
                .execute(
                    "SELECT result_json, retry_check_codes_json FROM tasks WHERE id = ?",
                    (task_id,),
                )
                .fetchone()
            )
        self.assertEqual(json.loads(task["result_json"]), [successful_result])
        self.assertEqual(json.loads(task["retry_check_codes_json"]), ["check-b"])

    def test_retry_rejects_missing_snapshot_provider_and_non_retryable_status(self):
        cases = []

        missing_snapshot_id, _, _, _ = self._insert_retryable_task()
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET checks_snapshot_json = NULL WHERE id = ?",
                (missing_snapshot_id,),
            )
            get_db().commit()
        cases.append((missing_snapshot_id, "原任务缺少有效的检查项快照"))

        missing_provider_id, provider_id, _, _ = self._insert_retryable_task()
        with self.app.app_context():
            get_db().execute(
                "DELETE FROM user_model_providers WHERE id = ?", (provider_id,)
            )
            get_db().commit()
        cases.append((missing_provider_id, "原任务使用的模型提供商已不存在"))

        completed_id, _, _, _ = self._insert_retryable_task()
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET status = 'completed' WHERE id = ?", (completed_id,)
            )
            get_db().commit()
        cases.append((completed_id, "仅失败、部分完成或已取消任务可重试"))

        for task_id, expected_message in cases:
            with self.subTest(task_id=task_id):
                response = self.client.post(
                    f"/tasks/{task_id}/retry", follow_redirects=True
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected_message, response.get_data(as_text=True))
                with self.app.app_context():
                    status = (
                        get_db()
                        .execute(
                            "SELECT status FROM tasks WHERE id = ?",
                            (task_id,),
                        )
                        .fetchone()["status"]
                    )
                self.assertNotEqual(status, "queued")

    def test_user_retry_cannot_access_another_users_task(self):
        task_id, _, _, _ = self._insert_retryable_task(owner_subject="ip:10.0.0.8")

        response = self.client.post(f"/tasks/{task_id}/retry")

        self.assertEqual(response.status_code, 404)
        with self.app.app_context():
            status = (
                get_db()
                .execute(
                    "SELECT status FROM tasks WHERE id = ?",
                    (task_id,),
                )
                .fetchone()["status"]
            )
        self.assertEqual(status, "partial")

    def test_retry_action_is_available_in_all_task_lists_and_details(self):
        task_routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )

        for task_type, user_list_url, admin_list_url in task_routes:
            for status in ("partial", "failed", "canceled"):
                task_id, _, _, _ = self._insert_retryable_task(
                    task_type=task_type, status=status
                )
                expected_forms = (
                    (user_list_url, f"/tasks/{task_id}/retry"),
                    (admin_list_url, f"/admin/tasks/{task_id}/retry"),
                    (f"/tasks/{task_id}", f"/tasks/{task_id}/retry"),
                    (f"/admin/tasks/{task_id}", f"/admin/tasks/{task_id}/retry"),
                )
                for page_url, action in expected_forms:
                    with self.subTest(task_type=task_type, page_url=page_url):
                        response = self.client.get(page_url)
                        self.assertEqual(response.status_code, 200)
                        soup = BeautifulSoup(
                            response.get_data(as_text=True), "html.parser"
                        )
                        form = soup.select_one(f'form[action="{action}"]')
                        self.assertIsNotNone(form)
                        self.assertIn("重试", form.get_text(" ", strip=True))

    def test_user_task_report_link_has_clean_url_and_returns_to_task_list(self):
        for index in range(21):
            self._insert_task(created_at=f"2026-05-01 10:{index:02d}:00")

        response = self.client.get("/?page=2")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        detail_link = _required_tag(soup.select_one("a.task-report-link"))
        self.assertRegex(str(detail_link.get("href")), r"^/tasks/\d+$")
        detail_response = self.client.get(str(detail_link.get("href")))

        self.assertEqual(detail_response.status_code, 200)
        detail_soup = BeautifulSoup(
            detail_response.get_data(as_text=True), "html.parser"
        )
        back_link = _required_tag(detail_soup.select_one(".report-toolbar > a"))
        self.assertEqual(back_link.get("href"), "/")

    def test_all_task_report_links_open_in_new_tabs(self):
        task_routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )

        for task_type, user_list_url, admin_list_url in task_routes:
            task_id = self._insert_task(task_type=task_type)
            for list_url, report_path in (
                (user_list_url, f"/tasks/{task_id}"),
                (admin_list_url, f"/admin/tasks/{task_id}"),
            ):
                with self.subTest(task_type=task_type, list_url=list_url):
                    response = self.client.get(list_url)
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    report_links = soup.select(f'a[href="{report_path}"]')
                    self.assertEqual(len(report_links), 2)
                    for report_link in report_links:
                        self.assertEqual(report_link.get("target"), "_blank")
                        self.assertIn("noopener", report_link.get("rel", []))

    def test_admin_task_list_page_jump_preserves_filters(self):
        for index in range(21):
            self._insert_task(
                status="completed", created_at=f"2026-05-01 10:{index:02d}:00"
            )

        response = self.client.get(
            "/admin/tasks?status=completed&owner=127.0.0.1&page=2&per_page=20"
        )

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.select_one(".pagination .page-jump-form"))
        page_input = _required_tag(form.select_one('input[name="page"]'))
        status_input = _required_tag(form.select_one('input[name="status"]'))
        keyword_input = _required_tag(form.select_one('input[name="keyword"]'))
        self.assertEqual(form.get("method"), "get")
        self.assertEqual(form.get("action"), "/admin/tasks")
        self.assertEqual(page_input.get("value"), "2")
        self.assertEqual(page_input.get("max"), "2")
        self.assertEqual(status_input.get("value"), "completed")
        self.assertEqual(keyword_input.get("value"), "127.0.0.1")
        self.assertEqual(
            _required_tag(form.select_one('input[name="per_page"]')).get("value"), "20"
        )
        page_size_form = _required_tag(soup.select_one(".pagination .page-size-form"))
        self.assertEqual(
            _required_tag(page_size_form.select_one('input[name="status"]')).get(
                "value"
            ),
            "completed",
        )
        self.assertEqual(
            _required_tag(page_size_form.select_one('input[name="keyword"]')).get(
                "value"
            ),
            "127.0.0.1",
        )
        filter_form = _required_tag(soup.select_one(".filter-bar"))
        self.assertEqual(
            _required_tag(filter_form.select_one('input[name="per_page"]')).get(
                "value"
            ),
            "20",
        )

    def test_admin_task_lists_fuzzy_search_document_name_by_keyword(self):
        task_routes = (
            (DOCUMENT_TASK_TYPE, "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/admin/consistency"),
            (LANGUAGE_CONSISTENCY_TASK_TYPE, "/admin/language-consistency"),
            (IMAGE_TASK_TYPE, "/admin/images"),
            (VIDEO_TASK_TYPE, "/admin/videos"),
        )

        for task_type, route in task_routes:
            matching_filename = f"SUN2000 {task_type} 用户手册.pdf"
            self._insert_task(task_type=task_type, original_filename=matching_filename)
            self._insert_task(
                task_type=task_type,
                original_filename=f"其他文档 {task_type}.pdf",
                created_at="2026-05-01 10:01:00",
            )

            with self.subTest(task_type=task_type):
                response = self.client.get(route, query_string={"keyword": "2000"})
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                keyword_input = _required_tag(
                    soup.select_one('.filter-bar input[name="keyword"]')
                )
                keyword_label = _required_tag(keyword_input.find_parent("label"))
                filenames = [
                    link.get_text(strip=True)
                    for link in soup.select("a.task-report-link")
                ]

                self.assertEqual(keyword_label.get_text(" ", strip=True), "关键词")
                self.assertEqual(keyword_input.get("value"), "2000")
                self.assertEqual(
                    keyword_input.get("placeholder"),
                    "按文档名称、IP 或用户搜索",
                )
                self.assertEqual(filenames, [matching_filename])

    def test_user_task_lists_search_document_names_only(self):
        task_routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )

        for task_type, user_route, admin_route in task_routes:
            owner_name = f"检索用户-{task_type}"
            task_id = self._insert_task(
                task_type=task_type,
                original_filename=f"普通文件-{task_type}.pdf",
                owner_name_snapshot=owner_name,
            )
            for keyword in (owner_name, "127.0.0.1", "ip:127.0.0.1"):
                with self.subTest(task_type=task_type, keyword=keyword):
                    response = self.client.get(
                        user_route, query_string={"keyword": keyword}
                    )
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    self.assertFalse(soup.select("[data-task-id]"))
                    keyword_input = _required_tag(
                        soup.select_one('.filter-bar input[name="keyword"]')
                    )
                    self.assertEqual(keyword_input.get("placeholder"), "按文档名称搜索")

            admin_response = self.client.get(
                admin_route, query_string={"keyword": owner_name, "_partial": "1"}
            )
            self.assertEqual(admin_response.status_code, 200)
            admin_soup = BeautifulSoup(
                admin_response.get_data(as_text=True), "html.parser"
            )
            self.assertIsNotNone(admin_soup.select_one(f'[data-task-id="{task_id}"]'))

    def test_admin_task_list_searches_all_document_names_in_metadata(self):
        document_meta = {
            "groups": [
                {
                    "label": "素材文档",
                    "files": [
                        {"original_filename": "需求说明.docx"},
                        {"original_filename": "SUN2000 隐藏参数表.xlsx"},
                    ],
                }
            ]
        }
        task_id = self._insert_cache_task(
            original_filename="多文档对照检查：素材2个",
            stored_filename="stored.docx",
            task_type=CONSISTENCY_TASK_TYPE,
            document_meta_json=json.dumps(document_meta, ensure_ascii=False),
        )

        response = self.client.get(
            "/admin/consistency", query_string={"keyword": "隐藏参数"}
        )

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        report_link = _required_tag(soup.select_one("a.task-report-link"))
        self.assertEqual(report_link.get("href"), f"/admin/tasks/{task_id}")

    def test_task_keyword_matches_names_instead_of_document_references(self):
        keyword = "ESM-48150A3 V100R025C95 用户手册"
        routes = (
            (DOCUMENT_TASK_TYPE, "/", "/admin/tasks"),
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
            (IMAGE_TASK_TYPE, "/images", "/admin/images"),
            (VIDEO_TASK_TYPE, "/videos", "/admin/videos"),
        )
        for task_type, user_route, admin_route in routes:
            matching = self._insert_task(
                task_type=task_type, original_filename=f"{keyword}.pdf"
            )
            for filename in (
                "iSitePower-A V100R025C10 站点整站 用户手册 (PVPU-86N2).pdf",
                "能量调度特性 V100R026C10 交付指导书.pdf",
            ):
                self._insert_cache_task(
                    task_type=task_type,
                    original_filename=filename,
                    stored_filename=f"{keyword}-stored.pdf",
                    document_text=f"参考文档：{keyword}",
                    document_meta_json=json.dumps(
                        {
                            "hyperlinks": [
                                {
                                    "text": keyword,
                                    "target": "https://example.test/manual",
                                }
                            ],
                            "groups": [
                                {
                                    "files": [
                                        {
                                            "original_filename": filename,
                                            "stored_filename": f"{keyword}-stored.pdf",
                                            "text": keyword,
                                        }
                                    ]
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                )
            for route in (user_route, admin_route):
                with self.subTest(route=route):
                    response = self.client.get(
                        route, query_string={"keyword": keyword, "_partial": "1"}
                    )
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    self.assertEqual(
                        {
                            int(row["data-task-id"])
                            for row in soup.select("[data-task-id]")
                        },
                        {matching},
                    )

    def test_task_keyword_reads_group_filenames_and_handles_legacy_metadata(self):
        for task_type, user_route, admin_route in (
            (CONSISTENCY_TASK_TYPE, "/consistency", "/admin/consistency"),
            (
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                "/language-consistency",
                "/admin/language-consistency",
            ),
        ):
            matching = self._insert_cache_task(
                task_type=task_type,
                original_filename="多文档任务",
                stored_filename="stored.pdf",
                document_meta_json=json.dumps(
                    {"groups": [{"files": [{"original_filename": "隐藏参数表.xlsx"}]}]},
                    ensure_ascii=True,
                ),
            )
            for raw in (
                "{}",
                "{broken",
                "null",
                '{"groups":["text",null,{"files":["text",null,{}]}]}',
            ):
                self._insert_cache_task(
                    task_type=task_type,
                    original_filename="其他任务",
                    stored_filename="stored.pdf",
                    document_meta_json=raw,
                )
            for route in (user_route, admin_route):
                with self.subTest(route=route):
                    response = self.client.get(
                        route, query_string={"keyword": "隐藏参数", "_partial": "1"}
                    )
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    self.assertEqual(
                        {
                            int(row["data-task-id"])
                            for row in soup.select("[data-task-id]")
                        },
                        {matching},
                    )

    def test_task_keyword_treats_percent_and_underscore_as_filename_characters(self):
        expected = {
            keyword: self._insert_task(original_filename=f"{keyword}.pdf")
            for keyword in ("规格_表", "容量100%", "name\\value")
        }
        self._insert_task(original_filename="规格A表 容量1000 namevalue.pdf")
        for route in ("/", "/admin/tasks"):
            for keyword, task_id in expected.items():
                with self.subTest(route=route, keyword=keyword):
                    response = self.client.get(
                        route, query_string={"keyword": keyword, "_partial": "1"}
                    )
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    self.assertEqual(
                        {
                            int(row["data-task-id"])
                            for row in soup.select("[data-task-id]")
                        },
                        {task_id},
                    )

    def test_admin_task_report_link_has_clean_url_and_returns_to_task_list(self):
        for index in range(21):
            self._insert_task(
                status="completed", created_at=f"2026-05-01 10:{index:02d}:00"
            )

        list_url = "/admin/tasks?status=completed&owner=127.0.0.1&page=2"
        response = self.client.get(list_url)

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        detail_link = _required_tag(soup.select_one("a.task-report-link"))
        self.assertRegex(str(detail_link.get("href")), r"^/admin/tasks/\d+$")
        detail_response = self.client.get(str(detail_link.get("href")))

        self.assertEqual(detail_response.status_code, 200)
        detail_soup = BeautifulSoup(
            detail_response.get_data(as_text=True), "html.parser"
        )
        back_link = _required_tag(detail_soup.select_one(".report-toolbar > a"))
        self.assertEqual(back_link.get("href"), "/admin/tasks")

    def test_report_review_preserves_ai_classification_and_updates_overall_acceptance(
        self,
    ):
        with self.app.app_context():
            now = "2026-05-24 12:00:00"
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": (
                        "1. 问题类型：内部备注残留\n"
                        "位置：第1章\n"
                        "原文摘录：TODO：研发确认\n"
                        "问题描述：面向客户资料中残留内部备注\n"
                        "影响说明：影响客户信任\n"
                        "修改建议：删除内部备注。"
                    ),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        item = _required_tag(soup.select_one("[data-report-item]"))
        item_id = item["data-item-id"]

        response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "non_issue",
                "acceptance_status": "rejected",
                "rejection_reason": "false_positive",
                "rejection_note": "原文上下文可解释",
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["totals"]["issue"], 1)
        self.assertEqual(payload["totals"]["non_issue"], 0)
        self.assertEqual(payload["item_type"], "issue")
        self.assertEqual(payload["acceptance_status"], "rejected")
        self.assertEqual(payload["rejection_reason"], "false_positive")
        self.assertEqual(payload["rejection_note"], "原文上下文可解释")
        self.assertEqual(payload["totals"]["issue_item_ratio"], "100.0%")
        self.assertEqual(payload["totals"]["conclusion_acceptance_rate"], "0.0%")
        with self.app.app_context():
            task = (
                get_db()
                .execute("SELECT result_json FROM tasks WHERE id = ?", (task_id,))
                .fetchone()
            )
            stored = json.loads(task["result_json"])
        self.assertNotIn("item_classifications", stored[0])
        self.assertEqual(
            stored[0]["item_acceptances"][item_id],
            {
                "status": "rejected",
                "rejection_reason": "false_positive",
                "rejection_note": "原文上下文可解释",
            },
        )

        accepted_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "issue",
                "acceptance_status": "accepted",
            },
        )

        self.assertEqual(accepted_response.status_code, 200)
        accepted_payload = accepted_response.get_json()
        self.assertEqual(accepted_payload["totals"]["issue"], 1)
        self.assertEqual(accepted_payload["totals"]["accepted"], 1)
        self.assertEqual(accepted_payload["totals"]["pending_review"], 0)
        self.assertEqual(accepted_payload["totals"]["issue_item_ratio"], "100.0%")
        self.assertEqual(
            accepted_payload["totals"]["conclusion_acceptance_rate"], "100.0%"
        )

    def test_report_review_keeps_limited_item_visible_and_returns_saved_acceptance(
        self,
    ):
        with self.app.app_context():
            now = "2026-05-24 12:10:00"
            structured_report = {
                "summary": "发现两个候选问题。",
                "items": [
                    {
                        "status": "issue",
                        "category": "交付内容",
                        "description": "第一条候选问题",
                        "suggestion": "修改第一条",
                    },
                    {
                        "status": "issue",
                        "category": "安全信息",
                        "description": "第二条候选问题",
                        "suggestion": "修改第二条",
                    },
                ],
            }
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": json.dumps(structured_report, ensure_ascii=False),
                    "issue_output_limit": 1,
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'limited.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        initial_row = _required_tag(soup.select_one("[data-report-item]"))
        item_id = initial_row["data-item-id"]
        self.assertIn("第一条候选问题", initial_row.get_text(" ", strip=True))
        self.assertNotIn(
            "第二条候选问题",
            " ".join(
                row.get_text(" ", strip=True)
                for row in soup.select("[data-report-item]")
            ),
        )

        type_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "non_issue",
                "acceptance_status": "pending",
            },
        )

        self.assertEqual(type_response.status_code, 200)
        self.assertEqual(type_response.get_json()["item_type"], "issue")
        refreshed = self.client.get(f"/admin/tasks/{task_id}")
        refreshed_soup = BeautifulSoup(refreshed.get_data(as_text=True), "html.parser")
        refreshed_rows = refreshed_soup.select("[data-report-item]")
        self.assertEqual(len(refreshed_rows), 1)
        self.assertEqual(refreshed_rows[0]["data-item-id"], item_id)
        self.assertIn("第一条候选问题", refreshed_rows[0].get_text(" ", strip=True))
        self.assertNotIn(
            "第二条候选问题",
            " ".join(row.get_text(" ", strip=True) for row in refreshed_rows),
        )
        self.assertEqual(
            refreshed_rows[0]["data-item-type"],
            "issue",
        )

        accepted_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "non_issue",
                "acceptance_status": "accepted",
            },
        )

        self.assertEqual(accepted_response.status_code, 200)
        self.assertEqual(accepted_response.get_json()["acceptance_status"], "accepted")

        rejected_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "non_issue",
                "acceptance_status": "rejected",
                "rejection_reason": "false_positive",
                "rejection_note": "上下文可解释",
            },
        )

        self.assertEqual(rejected_response.status_code, 200)
        rejected_payload = rejected_response.get_json()
        self.assertEqual(rejected_payload["acceptance_status"], "rejected")
        self.assertEqual(rejected_payload["rejection_reason"], "false_positive")
        self.assertEqual(rejected_payload["rejection_note"], "上下文可解释")

    def test_report_review_response_does_not_depend_on_visible_items(self):
        with self.app.app_context():
            now = "2026-05-24 12:15:00"
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": (
                        "1. 问题类型：参数错误\n"
                        "位置：第1章\n"
                        "问题描述：参数值前后不一致\n"
                        "修改建议：统一参数值。"
                    ),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'filtered.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        item_id = _required_tag(soup.select_one("[data-report-item]"))["data-item-id"]
        filtered_prepared = [
            {
                "code": "compliance",
                "report_items": [],
                "report_counts": {},
            }
        ]

        with patch(
            "app.reporting.reviews._prepare_task_results",
            return_value=filtered_prepared,
        ):
            response = self.client.post(
                f"/admin/tasks/{task_id}/report-items",
                json={
                    "result_code": "compliance",
                    "item_id": item_id,
                    "item_type": "non_issue",
                    "acceptance_status": "accepted",
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["item_type"], "issue")
        self.assertEqual(payload["acceptance_status"], "accepted")

    def test_report_review_only_saves_feedback_and_counts_classification_rejection(
        self,
    ):
        task_id = self._insert_report_task()
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET owner_subject = 'ip:127.0.0.1', owner_source = 'ip' WHERE id = ?",
                (task_id,),
            )
            get_db().commit()
        detail = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        issue, suggestion = soup.select("[data-report-item]")
        issue_payload = {"result_code": "consistency", "item_id": issue["data-item-id"]}
        type_only = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={**issue_payload, "item_type": "non_issue"},
        )
        self.assertEqual(type_only.status_code, 400)
        accepted = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={**issue_payload, "acceptance_status": "accepted"},
        )
        self.assertEqual(accepted.status_code, 200)
        rejected = self.client.post(
            f"/tasks/{task_id}/report-items",
            json={
                "result_code": "consistency",
                "item_id": suggestion["data-item-id"],
                "acceptance_status": "rejected",
                "rejection_reason": "classification_inaccurate",
            },
        )
        self.assertEqual(rejected.status_code, 200)
        payload = rejected.get_json()
        self.assertEqual(payload["item_type"], "suggestion")
        self.assertEqual(payload["rejection_reason_label"], "分类不准确")
        self.assertFalse(payload["suppression_candidate_created"])
        self.assertEqual(payload["totals"]["accepted"], 1)
        self.assertEqual(payload["totals"]["rejected"], 1)
        self.assertEqual(payload["totals"]["conclusion_acceptance_rate"], "50.0%")
        self.assertEqual(payload["totals"]["review_coverage_rate"], "100.0%")
        with self.app.app_context():
            db = get_db()
            stored = json.loads(
                db.execute(
                    "SELECT result_json FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()[0]
            )
            self.assertNotIn("item_classifications", stored[0])
            cached = db.execute(
                "SELECT accepted_count, rejected_count FROM task_report_stats WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            self.assertEqual(tuple(cached), (1, 1))
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM report_suppression_rules").fetchone()[
                    0
                ],
                0,
            )
        admin_list = self.client.get("/admin/tasks")
        admin_soup = BeautifulSoup(admin_list.get_data(as_text=True), "html.parser")
        self.assertEqual(
            _required_tag(
                admin_soup.select_one(
                    '[data-admin-report-count="conclusion_acceptance_rate"]'
                )
            ).get_text(strip=True),
            "50.0%",
        )

    def test_report_excel_rejection_requires_reason_and_other_requires_note(self):
        task_id = self._insert_report_task()
        for reason, error in (
            ("", "必须填写“不认可原因”"),
            ("其他", "必须填写人工原因"),
        ):
            with self.subTest(reason=reason):
                exported = self.client.get(f"/admin/tasks/{task_id}/export.xlsx")
                workbook = load_workbook(io.BytesIO(exported.data))
                try:
                    sheet = workbook["报告条目"]
                    headers = {cell.value: cell.column for cell in sheet[1]}
                    sheet.cell(2, headers["是否认可 AI 结论"]).value = "认可"
                    sheet.cell(3, headers["是否认可 AI 结论"]).value = "不认可"
                    sheet.cell(3, headers["不认可原因"]).value = reason
                    annotated = io.BytesIO()
                    workbook.save(annotated)
                finally:
                    workbook.close()
                annotated.seek(0)
                response = self.client.post(
                    f"/admin/tasks/{task_id}/import.xlsx",
                    data={"report_excel": (annotated, "feedback.xlsx")},
                    content_type="multipart/form-data",
                    follow_redirects=True,
                )
                self.assertIn(error, response.get_data(as_text=True))
                with self.app.app_context():
                    stored = json.loads(
                        get_db()
                        .execute(
                            "SELECT result_json FROM tasks WHERE id = ?", (task_id,)
                        )
                        .fetchone()[0]
                    )
                    self.assertNotIn("item_acceptances", stored[0])

    def test_report_suppression_candidate_can_hide_future_similar_description(self):
        result_json = [
            {
                "code": "compliance",
                "name": "文档规范性检查",
                "result": (
                    "1. 问题类型：内部备注残留\n"
                    "位置：第1章\n"
                    "原文摘录：TODO：研发确认\n"
                    "问题描述：面向客户资料中残留内部备注\n"
                    "影响说明：影响客户信任\n"
                    "修改建议：删除内部备注。"
                ),
            }
        ]
        with self.app.app_context():
            now = "2026-05-24 12:20:00"
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'source.txt', 'source.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            source_task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{source_task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        item_id = _required_tag(soup.select_one("[data-report-item]"))["data-item-id"]

        response = self.client.post(
            f"/admin/tasks/{source_task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "acceptance_status": "rejected",
                "rejection_reason": "false_positive",
                "rejection_note": "公司规范允许该表述",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["suppression_candidate_created"])
        with self.app.app_context():
            self.assertEqual(
                get_db()
                .execute("SELECT COUNT(*) FROM report_suppression_rules")
                .fetchone()[0],
                0,
            )
        final_response = self.client.post(
            f"/admin/tasks/{source_task_id}/reviews",
            json={
                "stage": "final",
                "result_code": "compliance",
                "item_id": item_id,
                "decision": "confirmed",
                "note": "已核对公司规范",
                "review_token": response.get_json()["review_token"],
            },
        )
        self.assertEqual(final_response.status_code, 200)
        with self.app.app_context():
            rule = (
                get_db()
                .execute(
                    "SELECT * FROM report_suppression_rules WHERE check_code = 'compliance'"
                )
                .fetchone()
            )
            self.assertIsNotNone(rule)
            self.assertEqual(rule["enabled"], 0)
            self.assertEqual(rule["reason"], "模型误报")
            rule_id = rule["id"]

        settings = self.client.get("/admin/rules")
        settings_html = settings.get_data(as_text=True)
        self.assertIn("误报忽略规则", settings_html)
        self.assertIn("候选", settings_html)
        self.assertIn("面向客户资料中残留内部备注", settings_html)

        future_result_json = [
            {
                "code": "compliance",
                "name": "文档规范性检查",
                "result": json.dumps(
                    {
                        "summary": "发现一个相似误报和一个无关问题。",
                        "items": [
                            {
                                "status": "issue",
                                "category": "交付内容",
                                "location": "第8章",
                                "excerpt": "研发内部备注",
                                "description": "客户交付文档仍保留研发内部备注",
                                "impact": "可能影响交付观感",
                                "suggestion": "清理备注",
                            },
                            {
                                "status": "issue",
                                "category": "安全信息",
                                "location": "第9章",
                                "excerpt": "操作前确认断电",
                                "description": "文档中缺少安全警告",
                                "impact": "可能影响安全操作",
                                "suggestion": "补充安全警告",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
        ]

        with self.app.app_context():
            now = "2026-05-24 12:25:00"
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'future.txt', 'future.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(future_result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            future_task_id = cursor.lastrowid

        detail_before_enable = self.client.get(f"/admin/tasks/{future_task_id}")
        self.assertEqual(
            len(
                BeautifulSoup(
                    detail_before_enable.get_data(as_text=True), "html.parser"
                ).select("[data-report-item]")
            ),
            2,
        )

        enable_response = self.client.post(
            "/admin/rules",
            data={
                "action": "report_suppression_rule",
                "rule_id": str(rule_id),
                "operation": "enable",
            },
            follow_redirects=True,
        )
        self.assertEqual(enable_response.status_code, 200)
        self.assertIn("已启用", enable_response.get_data(as_text=True))

        detail_after_enable = self.client.get(f"/admin/tasks/{future_task_id}")
        soup = BeautifulSoup(detail_after_enable.get_data(as_text=True), "html.parser")
        visible_items = soup.select("[data-report-item]")
        self.assertEqual(len(visible_items), 1)
        self.assertIn("文档中缺少安全警告", visible_items[0].get_text(" ", strip=True))
        self.assertEqual(
            _required_tag(soup.select_one('[data-report-count="suppressed"]')).get_text(
                strip=True
            ),
            "1",
        )
        self.assertIn("已忽略误报 1 条", detail_after_enable.get_data(as_text=True))
        self.assertIn(
            "客户交付文档仍保留研发内部备注", detail_after_enable.get_data(as_text=True)
        )
        self.assertIn("描述相似度 71%", detail_after_enable.get_data(as_text=True))
        source_after_enable = self.client.get(f"/admin/tasks/{source_task_id}")
        source_soup = BeautifulSoup(
            source_after_enable.get_data(as_text=True), "html.parser"
        )
        self.assertEqual(
            _required_tag(
                source_soup.select_one(
                    '[data-report-count="conclusion_acceptance_rate"]'
                )
            ).get_text(strip=True),
            "0.0%",
        )
        with self.app.app_context():
            updated_rule = (
                get_db()
                .execute(
                    "SELECT hit_count FROM report_suppression_rules WHERE id = ?",
                    (rule_id,),
                )
                .fetchone()
            )
            self.assertEqual(updated_rule["hit_count"], 2)

    def test_report_item_reject_requires_reason_and_other_requires_note(self):
        with self.app.app_context():
            now = "2026-05-24 12:30:00"
            result_json = [
                {
                    "code": "compliance",
                    "name": "文档规范性检查",
                    "result": (
                        "1. 问题类型：参数错误\n"
                        "位置：第1章\n"
                        "问题描述：参数错误\n"
                        "修改建议：修正参数。"
                    ),
                }
            ]
            cursor = get_db().execute(
                """
                INSERT INTO tasks(
                    task_type, ip, original_filename, stored_filename, file_type,
                    file_size, result_json, checks_json, model_name, api_base,
                    status, progress, created_at, updated_at
                )
                VALUES (?, '127.0.0.1', 'report.txt', 'stored.txt', 'txt',
                        1024, ?, '[]', 'model-a', 'https://example.test/v1/chat/completions',
                        'completed', 100, ?, ?)
                """,
                (
                    DOCUMENT_TASK_TYPE,
                    json.dumps(result_json, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            get_db().commit()
            task_id = cursor.lastrowid

        detail = self.client.get(f"/admin/tasks/{task_id}")
        soup = BeautifulSoup(detail.get_data(as_text=True), "html.parser")
        item_id = _required_tag(soup.select_one("[data-report-item]"))["data-item-id"]

        response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "issue",
                "acceptance_status": "rejected",
                "rejection_reason": "",
                "rejection_note": "",
            },
        )

        self.assertEqual(response.status_code, 400)
        payload = response.get_json()
        self.assertEqual(payload["error"], "选择不认可时必须选择原因。")

        updated_detail = self.client.get(f"/admin/tasks/{task_id}")
        updated_soup = BeautifulSoup(
            updated_detail.get_data(as_text=True), "html.parser"
        )
        rejection_controls = _required_tag(
            updated_soup.select_one("[data-report-rejection-controls]")
        )
        rejection_reason = _required_tag(
            rejection_controls.select_one("[data-report-rejection-reason]")
        )
        self.assertTrue(rejection_controls.has_attr("hidden"))
        self.assertTrue(rejection_reason.has_attr("disabled"))
        self.assertEqual(rejection_reason.name, "input")
        self.assertEqual(rejection_reason.get("type"), "hidden")

        other_response = self.client.post(
            f"/admin/tasks/{task_id}/report-items",
            json={
                "result_code": "compliance",
                "item_id": item_id,
                "item_type": "issue",
                "acceptance_status": "rejected",
                "rejection_reason": "other",
                "rejection_note": "",
            },
        )

        self.assertEqual(other_response.status_code, 400)
        self.assertEqual(
            other_response.get_json()["error"], "选择其他原因时必须填写具体原因。"
        )

    def test_task_submission_controls_stay_enabled_with_missing_configuration(self):
        routes = (
            "/",
            "/consistency",
            "/language-consistency",
            "/images",
            "/videos",
            "/admin/tasks",
            "/admin/consistency",
            "/admin/language-consistency",
            "/admin/images",
            "/admin/videos",
        )
        for models_available in (False, True):
            if models_available:
                self._configure_provider()
            for checks_available in (False, True):
                with self.app.app_context():
                    get_db().execute(
                        "UPDATE check_items SET enabled = ?", (int(checks_available),)
                    )
                    get_db().commit()
                for route in routes:
                    with self.subTest(
                        route=route,
                        models=models_available,
                        checks=checks_available,
                    ):
                        response = self.client.get(route)
                        self.assertEqual(response.status_code, 200)
                        soup = BeautifulSoup(response.text, "html.parser")
                        form = _required_tag(soup.select_one("form.create-panel"))
                        button = _required_tag(form.select_one('button[type="submit"]'))
                        model = _required_tag(
                            form.select_one('select[name="model_id"]')
                        )
                        self.assertFalse(button.has_attr("disabled"))
                        self.assertFalse(model.has_attr("disabled"))
                        self.assertTrue(model.has_attr("required"))
                        self.assertEqual(
                            any(
                                option.get("value") for option in model.select("option")
                            ),
                            models_available,
                        )
                        self.assertEqual(
                            form.select_one("[data-check-validation]") is None,
                            checks_available,
                        )
                        files = form.select('input[type="file"]')
                        self.assertTrue(files)
                        self.assertTrue(
                            all(file.has_attr("required") for file in files)
                        )

    def test_task_pages_use_expected_default_check_selection(self):
        self._configure_provider()
        response = self.client.post(
            "/admin/settings",
            data={
                "action": "create_check_item",
                "task_type": CONSISTENCY_TASK_TYPE,
                "name": "补充对照检查",
                "prompt": "检查补充对照内容。",
                "enabled": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        for route in (
            "/",
            "/consistency",
            "/language-consistency",
            "/images",
            "/videos",
            "/admin/tasks",
            "/admin/consistency",
            "/admin/language-consistency",
            "/admin/images",
            "/admin/videos",
        ):
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                checkboxes = soup.select(
                    'form.create-panel input[type="checkbox"][name="checks"]'
                )
                self.assertTrue(checkboxes)
                expected_checked = (
                    1
                    if route in ("/consistency", "/admin/consistency")
                    else len(checkboxes)
                )
                self.assertEqual(
                    sum(checkbox.has_attr("checked") for checkbox in checkboxes),
                    expected_checked,
                )
                if route in ("/consistency", "/admin/consistency"):
                    self.assertTrue(checkboxes[0].has_attr("checked"))
                    self.assertTrue(
                        all(
                            not checkbox.has_attr("checked")
                            for checkbox in checkboxes[1:]
                        )
                    )
                self.assertIsNotNone(
                    soup.select_one('form.create-panel[data-require-checks="true"]')
                )
                self.assertIsNone(soup.select_one("[data-check-select-all]"))
                self.assertIsNone(soup.select_one("[data-check-selection-count]"))

    def test_language_consistency_form_validates_checks_and_protects_submission(self):
        self._configure_provider()

        response = self.client.get("/language-consistency")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        form = _required_tag(soup.find("form", {"data-require-checks": "true"}))
        self.assertEqual(
            form.get("data-check-required-message"), "请至少选择一个跨语种检查项。"
        )
        self.assertEqual(form.get("data-prevent-double-submit"), "true")
        self.assertEqual(form.get("data-submitting-label"), "提交中...")
        self.assertIn("请勿重复提交", form.get("data-submitting-message", ""))
        submission_token = _required_tag(
            form.select_one('input[name="submission_token"]')
        )
        self.assertRegex(submission_token.get("value", ""), r"^[0-9a-f]{32}$")
        progress = _required_tag(form.select_one("[data-submit-progress]"))
        self.assertTrue(progress.has_attr("hidden"))
        self.assertIsNotNone(form.select_one('input[name="document_a"]'))
        self.assertIsNotNone(form.select_one('input[name="document_b"]'))
        checkboxes = form.select('input[name="checks"]')
        self.assertTrue(checkboxes)
        self.assertTrue(all(checkbox.has_attr("checked") for checkbox in checkboxes))

    def test_create_consistency_task_rejects_missing_checks_before_saving_file(self):
        model_id = self._configure_provider()

        response = self.client.post(
            "/consistency",
            data={
                "master_documents": (
                    io.BytesIO("素材参数 10A".encode("utf-8")),
                    "master.txt",
                ),
                "related_documents": (
                    io.BytesIO("资料参数 12A".encode("utf-8")),
                    "related.txt",
                ),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_create_consistency_task_defers_combined_text_extraction(self):
        model_id = self._configure_provider(reasoning_effort="high")
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id, code, name, prompt FROM check_items WHERE code = 'consistency-cross-document'"
                )
                .fetchone()
            )

        response = self.client.post(
            "/consistency",
            data={
                "master_documents": (
                    _xlsx_bytes(
                        [["项目", "参数"], ["素材参数", "10A"]], title="素材参数表"
                    ),
                    "master.xlsx",
                ),
                "related_documents": (
                    io.BytesIO("资料参数 12A".encode("utf-8")),
                    "related.txt",
                ),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = get_db().execute("SELECT * FROM tasks").fetchone()
        self._assert_task_uses_provider_reference(task, model_id, "high")
        self.assertEqual(task["task_type"], "consistency_check")
        self.assertEqual(
            task["original_filename"], "素材文档：master.xlsx / 资料：related.txt"
        )
        self.assertIsNone(task["document_text"])
        meta = json.loads(task["document_meta_json"])
        self.assertEqual(meta["preprocessing"]["status"], "pending")
        self.assertEqual(
            json.loads(task["checks_snapshot_json"]),
            [
                {
                    "id": item["id"],
                    "code": item["code"],
                    "name": item["name"],
                    "prompt": item["prompt"],
                }
            ],
        )
        page = self.client.get("/consistency")
        self.assertEqual(page.status_code, 200)
        self.assertIn(
            "素材文档：master.xlsx / 资料：related.txt", page.get_data(as_text=True)
        )

    def test_create_consistency_task_removes_files_when_database_insert_fails(self):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'consistency-cross-document'"
                )
                .fetchone()
            )
        self._reject_task_inserts()

        response = self.client.post(
            "/consistency",
            data={
                "master_documents": (
                    io.BytesIO("素材参数 10A".encode("utf-8")),
                    "master.txt",
                ),
                "related_documents": (
                    io.BytesIO("资料参数 12A".encode("utf-8")),
                    "related.txt",
                ),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("创建多文档对照任务失败", response.get_data(as_text=True))
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_consistency_task_title_uses_document_metadata_for_legacy_task(self):
        task = {
            "original_filename": "多文档对照检查：素材3个 / 资料1个",
            "document_meta_json": json.dumps(
                {
                    "groups": [
                        {
                            "role": "master",
                            "label": "素材文档",
                            "files": [
                                {"original_filename": "需求说明.docx"},
                                {"original_filename": "参数表.xlsx"},
                                {"original_filename": "会议纪要.pdf"},
                            ],
                        },
                        {
                            "role": "related",
                            "label": "资料",
                            "files": [{"original_filename": "投标文件.docx"}],
                        },
                    ]
                },
                ensure_ascii=False,
            ),
        }

        self.assertEqual(
            consistency_task_title(task),
            "素材文档：需求说明.docx、参数表.xlsx 等3个 / 资料：投标文件.docx",
        )
        self.assertEqual(
            consistency_task_title(task, include_all=True),
            "素材文档：需求说明.docx、参数表.xlsx、会议纪要.pdf / 资料：投标文件.docx",
        )

    def test_create_language_consistency_task_rejects_missing_checks_before_saving_file(
        self,
    ):
        model_id = self._configure_provider()

        response = self.client.post(
            "/language-consistency",
            data={
                "document_a": (io.BytesIO("中文参数 10A".encode("utf-8")), "zh.txt"),
                "document_b": (
                    io.BytesIO("English parameter 10A".encode("utf-8")),
                    "en.txt",
                ),
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_create_language_consistency_task_defers_static_precheck(self):
        model_id = self._configure_provider(reasoning_effort="high")
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id, code, name, prompt FROM check_items WHERE code = 'language-consistency-cross-lingual'"
                )
                .fetchone()
            )

        response = self.client.post(
            "/language-consistency",
            data={
                "document_a": (
                    io.BytesIO(
                        "1. 安装要求\n设备电流为 10A。\n访问 https://example.com/a。".encode(
                            "utf-8"
                        )
                    ),
                    "zh.txt",
                ),
                "document_b": (
                    io.BytesIO(
                        "1. Installation requirements\nThe device current is 12A.\nVisit https://example.com/b.".encode(
                            "utf-8"
                        )
                    ),
                    "en.txt",
                ),
                "checks": [str(item["id"])],
                "model_id": model_id,
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            task = get_db().execute("SELECT * FROM tasks").fetchone()
        self._assert_task_uses_provider_reference(task, model_id, "high")
        self.assertEqual(task["task_type"], LANGUAGE_CONSISTENCY_TASK_TYPE)
        self.assertEqual(task["file_type"], "双文档")
        self.assertIn("跨语种检查：zh.txt / en.txt", task["original_filename"])
        self.assertIsNone(task["document_text"])
        meta = json.loads(task["document_meta_json"])
        self.assertEqual(
            [group["role"] for group in meta["groups"]], ["document_a", "document_b"]
        )
        self.assertEqual(meta["preprocessing"]["status"], "pending")
        self.assertNotIn("static_precheck", meta)
        self.assertEqual(
            json.loads(task["checks_snapshot_json"]),
            [
                {
                    "id": item["id"],
                    "code": item["code"],
                    "name": item["name"],
                    "prompt": item["prompt"],
                }
            ],
        )

    def test_create_language_consistency_task_removes_files_when_database_insert_fails(
        self,
    ):
        model_id = self._configure_provider()
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'language-consistency-cross-lingual'"
                )
                .fetchone()
            )
        self._reject_task_inserts()

        response = self.client.post(
            "/language-consistency",
            data={
                "document_a": (io.BytesIO("中文参数 10A".encode("utf-8")), "zh.txt"),
                "document_b": (
                    io.BytesIO("English parameter 10A".encode("utf-8")),
                    "en.txt",
                ),
                "checks": [str(item["id"])],
                "model_id": model_id,
                "submission_token": "b" * 32,
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("创建跨语种检查任务失败", response.get_data(as_text=True))
        with self.app.app_context():
            total = (
                get_db()
                .execute("SELECT COUNT(*) AS total FROM tasks")
                .fetchone()["total"]
            )
        self.assertEqual(total, 0)
        self.assertEqual(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir()), [])

    def test_duplicate_language_consistency_submission_creates_one_task(self):
        model_id = self._configure_provider()
        submission_token = "a" * 32
        with self.app.app_context():
            item = (
                get_db()
                .execute(
                    "SELECT id FROM check_items WHERE code = 'language-consistency-cross-lingual'"
                )
                .fetchone()
            )

        def submit():
            return self.client.post(
                "/language-consistency",
                data={
                    "document_a": (
                        io.BytesIO("中文参数 10A".encode("utf-8")),
                        "zh.txt",
                    ),
                    "document_b": (
                        io.BytesIO("English parameter 10A".encode("utf-8")),
                        "en.txt",
                    ),
                    "checks": [str(item["id"])],
                    "model_id": model_id,
                    "submission_token": submission_token,
                },
                content_type="multipart/form-data",
            )

        first_response = submit()
        second_response = submit()

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)
        with self.app.app_context():
            tasks = (
                get_db()
                .execute(
                    "SELECT submission_token FROM tasks WHERE task_type = ?",
                    (LANGUAGE_CONSISTENCY_TASK_TYPE,),
                )
                .fetchall()
            )
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["submission_token"], submission_token)
        self.assertEqual(len(list(Path(self.app.config["UPLOAD_FOLDER"]).iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
