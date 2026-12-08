import io
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from bs4 import BeautifulSoup
from openpyxl import load_workbook

from app.persistence.connection import get_db
from app.persistence.permissions import register_subject, replace_subject_permissions
from app.web.constants import MAX_BULK_EXPORT_TASKS
from tests import test_routes as routes


class BulkReportExportTest(unittest.TestCase):
    def setUp(self):
        self.fixture = routes.AdminSettingsRouteTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.app = self.fixture.app
        self.client = self.app.test_client()

    def task(
        self, *, status="completed", owner="ip:127.0.0.1", filename="同名报告.pdf"
    ):
        task_id = self.fixture._insert_report_task(status=status)
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET owner_subject=?, original_filename=? WHERE id=?",
                (owner, filename, task_id),
            )
            get_db().commit()
        return task_id

    def test_zip_preserves_separate_reports_and_matches_single_exports(self):
        first = self.task(filename="../同名报告.pdf")
        second = self.task(status="partial", filename="../同名报告.pdf")
        response = self.client.post(
            "/tasks/bulk-export", data={"task_ids": [first, second, first]}
        )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/zip")
        self.assertEqual(response.headers["X-Report-Count"], "2")
        self.assertEqual(response.headers["X-Skipped-Count"], "0")
        self.assertIn("no-store", response.headers["Cache-Control"])
        with ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(len(archive.namelist()), 2)
            self.assertTrue(all(name.endswith(".xlsx") for name in archive.namelist()))
            self.assertTrue(all("/" not in name for name in archive.namelist()))
            for task_id in (first, second):
                name = f"同名报告_报告_{task_id}"
                single = self.client.get(f"/tasks/{task_id}/export.xlsx")
                self.addCleanup(single.close)
                workbook = load_workbook(io.BytesIO(archive.read(name + ".xlsx")))
                self.addCleanup(workbook.close)
                single_workbook = load_workbook(io.BytesIO(single.data))
                self.addCleanup(single_workbook.close)
                self.assertEqual(
                    list(workbook["报告条目"].values),
                    list(single_workbook["报告条目"].values),
                )
                self.assertEqual(workbook["报告条目"].cell(2, 1).value, task_id)
                self.assertIn("问题检出率", [row[0].value for row in workbook["统计"]])

    def test_mixed_selection_skips_unavailable_reports(self):
        finished = self.task()
        running = self.task(status="running")
        canceled = self.task(status="canceled")
        empty = self.fixture._insert_task()
        response = self.client.post(
            "/tasks/bulk-export",
            data={"task_ids": [finished, running, canceled, empty]},
        )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Report-Count"], "1")
        self.assertEqual(response.headers["X-Skipped-Count"], "3")
        with ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(len(archive.namelist()), 1)

    def test_invalid_selection_and_unavailable_reports_return_errors(self):
        for ids in (
            [],
            ["abc"],
            ["0"],
            ["-1"],
            ["1.5"],
            ["9" * 30],
            ["1"] * (MAX_BULK_EXPORT_TASKS + 1),
        ):
            with self.subTest(ids=ids[:2]):
                self.assertEqual(
                    self.client.post(
                        "/tasks/bulk-export", data={"task_ids": ids}
                    ).status_code,
                    400,
                )
        self.assertEqual(
            self.client.post(
                "/tasks/bulk-export", data={"task_ids": [999999]}
            ).status_code,
            404,
        )
        for status in ("queued", "running", "canceling", "failed", "canceled"):
            task_id = self.task(status=status)
            with self.subTest(status=status):
                response = self.client.post(
                    "/tasks/bulk-export", data={"task_ids": [task_id]}
                )
                self.assertEqual(response.status_code, 409)
                self.assertIn("暂无可下载报告", response.json["error"])

    def test_all_permissions_are_checked_before_generating_any_report(self):
        own = self.task()
        other = self.task(owner="ip:192.0.2.3")
        with patch("app.web.reports.build_report_workbook") as render:
            response = self.client.post(
                "/tasks/bulk-export", data={"task_ids": [own, other]}
            )
        self.assertEqual(response.status_code, 404)
        render.assert_not_called()

    def test_view_all_allows_download_without_granting_delete_access(self):
        other = self.task(owner="ip:192.0.2.3")
        with self.app.app_context():
            register_subject("ip:127.0.0.1")
            replace_subject_permissions("ip:127.0.0.1", {"tasks.view_all"})
        for path in ("/tasks/bulk-export",):
            response = self.client.post(path, data={"task_ids": [other]})
            self.addCleanup(response.close)
            self.assertEqual(response.status_code, 200)
        response = self.fixture.client.post(
            "/admin/tasks/bulk-export", data={"task_ids": [other]}
        )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(self.client.get("/").text, "html.parser")
        checkbox = soup.select_one(f'[data-bulk-task][value="{other}"]')
        self.assertIsNotNone(checkbox)
        self.assertEqual(checkbox["data-task-downloadable"], "1")
        self.assertEqual(checkbox["data-task-deletable"], "0")
        self.assertFalse(checkbox.has_attr("form"))
        self.assertEqual(
            self.client.post(
                "/tasks/bulk-delete", data={"task_ids": [other]}
            ).status_code,
            403,
        )

    def test_every_task_list_exposes_the_download_action(self):
        self.task()
        for path in (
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
            with self.subTest(path=path):
                soup = BeautifulSoup(self.fixture.client.get(path).text, "html.parser")
                form = soup.select_one("[data-bulk-download-form]")
                self.assertIsNotNone(form)
                self.assertTrue(form["action"].endswith("/tasks/bulk-export"))
                self.assertTrue(form.select_one("button").has_attr("disabled"))
