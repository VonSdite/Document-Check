"""验证任务状态变化时的文件保护、取消及重试边界。"""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

from app.persistence.connection import close_db, get_db
from app.tasks import retries
from app.tasks.runtime.artifacts import _remove_task_artifacts, cleanup_task_file_cache
from app.web.task_actions import _cancel_task, _delete_task
from tests import test_routes as route_fixtures


class TaskFileLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.fixture = route_fixtures.AdminSettingsRouteTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.app = self.fixture.app
        self.app.teardown_appcontext(close_db)
        self.client = self.fixture.client
        self.source = Path(self.app.config["UPLOAD_FOLDER"]) / "stored.txt"
        self.source.write_text("保留正文", encoding="utf-8")

    def test_retry_parses_once_outside_transaction_and_checks_for_changed_results(self):
        task_id, *_ = self.fixture._insert_retryable_task()
        changed = '[{"code":"check", "result":"新审核"}]'
        real_parse = retries.json_records

        def parse(raw):
            self.assertFalse(get_db().in_transaction)
            result = real_parse(raw)
            with self.app.app_context(), get_db() as other:
                other.execute(
                    "UPDATE tasks SET result_json=? WHERE id=?", (changed, task_id)
                )
            return result

        with (
            self.app.app_context(),
            patch.object(retries, "json_records", side_effect=parse) as parser,
        ):
            with self.assertRaisesRegex(retries.TaskRetryError, "已变化"):
                retries.request_task_retry(task_id)
            parser.assert_called_once()
            db = get_db()
            self.assertFalse(db.in_transaction)
            row = db.execute(
                "SELECT status,result_json FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            self.assertEqual(row["result_json"], changed)
            self.assertNotEqual(row["status"], "queued")

    def test_cancel_follows_a_queued_task_into_running(self):
        task_id = self.fixture._insert_task(status="queued")
        with self.app.app_context():
            db = get_db()
            snapshot = db.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            with db:
                db.execute(
                    "UPDATE tasks SET status='running', claim_token='worker' WHERE id=?",
                    (task_id,),
                )
            _cancel_task(snapshot)
            current = db.execute(
                "SELECT status, cancel_requested, claim_token FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            self.assertEqual(tuple(current), ("canceling", 1, "worker"))

    def test_cleaning_blocks_only_competing_file_changes_until_timeout(self):
        task_id, *_ = self.fixture._insert_retryable_task()
        other, *_ = self.fixture._insert_retryable_task()
        other_source = self.source.with_name("other.txt")
        other_source.write_text("独立任务", encoding="utf-8")
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE tasks SET stored_filename=? WHERE id=?",
                (other_source.name, other),
            )
        started = threading.Event()
        release = threading.Event()

        def delayed_remove(app, task):
            self.assertFalse(get_db().in_transaction)
            started.set()
            self.assertTrue(release.wait(6))
            _remove_task_artifacts(app, task)

        def run(callback, *args):
            with self.app.app_context():
                return callback(*args)

        with (
            patch(
                "app.tasks.runtime.artifacts._remove_task_artifacts",
                side_effect=delayed_remove,
            ),
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            cleanup = pool.submit(run, cleanup_task_file_cache, self.app, [task_id])
            try:
                self.assertTrue(started.wait(2))
                competing = pool.submit(run, retries.request_task_retry, task_id)
                independent = pool.submit(run, retries.request_task_retry, other)
                self.assertEqual(independent.result(timeout=2), 1)
                with self.assertRaisesRegex(retries.TaskRetryError, "正在处理"):
                    competing.result(timeout=3)
            finally:
                release.set()
            self.assertEqual(cleanup.result(timeout=3)["cleaned_ids"], [task_id])
            self.assertTrue(other_source.is_file())
            self.assertFalse(self.source.exists())
            with self.assertRaisesRegex(retries.TaskRetryError, "已清理"):
                run(retries.request_task_retry, task_id)

    def test_canceled_queue_releases_pending_activity(self):
        task_id, *_ = self.fixture._insert_retryable_task()
        with self.app.app_context():
            retries.request_task_retry(task_id)
            _cancel_task({"id": task_id, "status": "queued"})
            db = get_db()
            self.assertIsNone(
                db.execute(
                    "SELECT value FROM settings WHERE key=?",
                    (f"task_activity:{task_id}",),
                ).fetchone()
            )
            current = db.execute(
                "SELECT status, api_key FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            self.assertEqual(tuple(current), ("canceled", None))

    def test_delete_uses_current_status_after_retry(self):
        task_id, *_ = self.fixture._insert_retryable_task()
        with self.app.test_request_context("/"):
            db = get_db()
            snapshot = db.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            retries.request_task_retry(task_id)
            self.assertFalse(_delete_task(snapshot))
            self.assertTrue(self.source.is_file())
            self.assertEqual(
                db.execute(
                    "SELECT status FROM tasks WHERE id=?", (task_id,)
                ).fetchone()[0],
                "queued",
            )

    def test_cleanup_validates_each_task_before_removing_files(self):
        first = self.fixture._insert_cache_task(
            original_filename="first.txt", stored_filename="first.txt"
        )
        second, *_ = self.fixture._insert_retryable_task()
        with self.app.app_context():
            removed = []

            def remove(app, task):
                removed.append(task["id"])
                if task["id"] == first:
                    retries.request_task_retry(second)

            with patch(
                "app.tasks.runtime.artifacts._remove_task_artifacts", side_effect=remove
            ):
                result = cleanup_task_file_cache(self.app, [first, second])
            self.assertEqual(removed, [first])
            self.assertEqual(result["skipped_ids"], [second])
            self.assertEqual(result["cleaned_ids"], [first])

    def test_cleaned_task_keeps_report_and_cannot_be_requeued(self):
        task_id, *_ = self.fixture._insert_retryable_task()
        with self.app.app_context():
            self.assertEqual(
                cleanup_task_file_cache(self.app, [task_id])["cleaned_ids"], [task_id]
            )
            with self.assertRaisesRegex(retries.TaskRetryError, "清理"):
                retries.request_task_retry(task_id)
            with self.assertRaisesRegex(retries.CheckRetryError, "清理"):
                retries.request_check_retry(task_id, "check-b", 0)
        for path in (
            "/",
            "/admin/tasks",
            f"/tasks/{task_id}",
            f"/admin/tasks/{task_id}",
        ):
            with self.subTest(path=path):
                page = BeautifulSoup(self.client.get(path).data, "html.parser")
                self.assertIsNone(
                    page.select_one(f'form[action$="/tasks/{task_id}/retry"]')
                )
                self.assertIsNone(page.select_one("[data-retry-check]:not([hidden])"))
                self.assertIn("清理", page.get_text())

    def test_incomplete_round_is_retryable_even_with_partial_content(self):
        task_id, _, _, results = self.fixture._insert_retryable_task()
        results[1].pop("error")
        results[1]["round_summary"] = {"planned": 3, "completed": 2}
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute(
                    "UPDATE tasks SET result_json=? WHERE id=?",
                    (json.dumps(results), task_id),
                )
            self.assertEqual(
                retries.request_check_retry(task_id, "check-b", 0)["status"], "pending"
            )
