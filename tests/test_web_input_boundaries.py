"""页面参数、批量操作与文件响应边界。"""

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app.persistence.connection import get_db
from app.web import task_media
from app.web.common import _safe_next_path, _same_origin_referrer_path
from tests import test_routes as fixtures


class WebInputBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.AdminSettingsRouteTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.app = self.fixture.app
        self.client = self.fixture.client

    def create(self, **values):
        path = Path(self.app.config["UPLOAD_FOLDER"]) / "doc.pdf"
        path.write_bytes(b"file")
        task_id = self.fixture._insert_cache_task(
            original_filename="原文.pdf", stored_filename=path.name, **values
        )
        return task_id, path

    def test_cleanup_rejects_entire_request_before_any_files_change(self):
        task_id, path = self.create()
        for invalid in (True, 1.99, None, "²", -1, 2**63, "1_0", {}, []):
            with self.subTest(invalid=invalid):
                response = self.client.post(
                    "/admin/settings/task-cache/cleanup",
                    json={"task_ids": [task_id, invalid]},
                )
                self.assertEqual(response.status_code, 400)
                self.assertTrue(path.exists())
        with self.app.app_context():
            self.assertIsNone(
                get_db()
                .execute(
                    "SELECT source_files_cleaned_at FROM tasks WHERE id=?", (task_id,)
                )
                .fetchone()[0]
            )

    def test_delete_rejects_mixed_valid_and_invalid_identifiers(self):
        task_id, path = self.create()
        response = self.client.post(
            "/tasks/bulk-delete", data={"task_ids": [task_id, "wrong"]}
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(path.exists())
        self.assertEqual(self.client.get(f"/tasks/{task_id}").status_code, 200)

    def test_status_poll_skips_unusable_ids_and_keeps_valid_unique_ids(self):
        task_id, _ = self.create()
        response = self.client.get(
            "/admin/task-statuses",
            query_string={
                "task_type": "document_check",
                "ids": f"²,0,{task_id},{2**63},{task_id}," + "8" * 4500,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.get_json()["tasks"]], [task_id])

    def test_out_of_range_filter_and_task_input(self):
        response = self.client.get(
            "/admin/overview?start_date=9999-12-31&end_date=9999-12-31"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.client.get("/admin/rules?download_skill=" + str(2**63)).status_code,
            404,
        )
        for value in ("²", str(2**63), "1_0"):
            with self.subTest(value=value):
                response = self.client.post("/images", data={"checks": [value]})
                self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/models/fetch",
            json={
                "api_base": "https://example.invalid",
                "request_timeout": float("inf"),
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_local_return_path_rejects_malformed_hosts_and_preserves_mount_prefix(self):
        with self.app.test_request_context(
            "/", environ_overrides={"SCRIPT_NAME": "/gate"}
        ):
            for value in (
                "http://[",
                "//[",
                "/gate\\test",
                "/gate/line\nbreak",
                "/gate/../outside",
                "/gate/%2e%2e/outside",
                "/other",
            ):
                with self.subTest(value=value):
                    self.assertEqual(
                        _safe_next_path(value, "/gate/fallback"), "/gate/fallback"
                    )
            self.assertEqual(_safe_next_path("/gate?tab=tasks"), "/gate?tab=tasks")
            self.assertEqual(
                _safe_next_path("/gate/tasks?keyword=文档"), "/gate/tasks?keyword=文档"
            )
        for ref in (
            "http://[",
            "https://localhost/path",
            "https://example.invalid/evil",
        ):
            with self.app.test_request_context("/", headers={"Referer": ref}):
                self.assertFalse(_same_origin_referrer_path())

    def test_download_after_cleanup_never_redirects_to_other_site_or_returns_restored_bytes(
        self,
    ):
        task_id, path = self.create()
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE tasks SET source_files_cleaned_at='2026-01-02' WHERE id=?",
                (task_id,),
            )
        self.assertTrue(path.exists())
        with self.client.get(
            f"/admin/tasks/{task_id}/document",
            headers={"Referer": "https://external.invalid/other"},
        ) as response:
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, f"/admin/tasks/{task_id}")

    def test_document_archive_spools_large_content_and_closes_when_response_closes(
        self,
    ):
        raw = json.dumps(
            {
                "groups": [
                    {
                        "label": "材料",
                        "files": [
                            {
                                "stored_filename": "doc.pdf",
                                "original_filename": "文档.pdf",
                            }
                        ]
                        * 2,
                    }
                ]
            },
            ensure_ascii=False,
        )
        task_id, _ = self.create(task_type="consistency_check", document_meta_json=raw)
        buffers = []

        def spooled(*, max_size, mode):
            self.assertGreater(max_size, 0)
            stream = tempfile.SpooledTemporaryFile(max_size=1, mode=mode)
            buffers.append(stream)
            return stream

        with patch.object(
            task_media, "SpooledTemporaryFile", side_effect=spooled, create=True
        ):
            with self.client.get(f"/tasks/{task_id}/document") as response:
                self.assertEqual(response.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                    self.assertEqual(
                        archive.namelist(), ["材料/文档.pdf", "材料/文档-2.pdf"]
                    )
                    self.assertEqual(archive.read("材料/文档.pdf"), b"file")
        self.assertEqual(len(buffers), 1)
        self.assertTrue(buffers[0].closed)

    def test_file_disappearing_during_pack_returns_local_message_and_closes_archive(
        self,
    ):
        raw = json.dumps({"groups": [{"files": [{"stored_filename": "doc.pdf"}]}]})
        task_id, _ = self.create(task_type="consistency_check", document_meta_json=raw)
        with patch.object(zipfile.ZipFile, "write", side_effect=FileNotFoundError):
            response = self.client.get(
                f"/tasks/{task_id}/document",
                headers={"Referer": "http://localhost/consistency?page=2"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/consistency?page=2")
