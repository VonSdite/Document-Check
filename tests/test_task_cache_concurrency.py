"""任务缓存扫描复用、过期结果与访问时限。"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from flask import Flask

from app.tasks.runtime import artifacts


class TaskCacheConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.started = threading.Event()
        self.release = threading.Event()
        self.count = 0

    def scan(self, _app):
        self.count += 1
        self.started.set()
        self.assertTrue(self.release.wait(8))
        return {"items": [{"id": self.count}]}

    def test_metadata_lock_does_not_cover_disk_and_database_scan(self):
        with (
            patch.object(
                artifacts, "_build_task_file_cache_snapshot", side_effect=self.scan
            ),
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            first = pool.submit(artifacts.task_file_cache_snapshot, self.app)
            try:
                self.assertTrue(self.started.wait(2))
                second = pool.submit(artifacts.task_file_cache_snapshot, self.app)
                status = pool.submit(artifacts.task_file_cache_snapshot_async, self.app)
                self.assertFalse(status.result(timeout=1)[1])
                self.assertEqual(self.count, 1)
            finally:
                self.release.set()
            first.result(timeout=2)["items"][0]["id"] = 0
            self.assertEqual(second.result(timeout=2)["items"], [{"id": 1}])
            cached, ready = artifacts.task_file_cache_snapshot_async(self.app)
            self.assertTrue(ready)
            self.assertEqual(cached["items"], [{"id": 1}])
            self.assertEqual(self.count, 1)

    def test_invalidation_during_scan_discards_previous_generation(self):
        with (
            patch.object(
                artifacts, "_build_task_file_cache_snapshot", side_effect=self.scan
            ),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(artifacts.task_file_cache_snapshot, self.app)
            try:
                self.assertTrue(self.started.wait(2))
                invalidation = pool.submit(
                    artifacts._invalidate_task_file_cache_snapshot, self.app
                )
                invalidation.result(timeout=1)
            finally:
                self.release.set()
            self.assertEqual(first.result(timeout=2)["items"], [{"id": 2}])
            self.assertEqual(
                artifacts.task_file_cache_snapshot(self.app)["items"], [{"id": 2}]
            )
            self.assertEqual(self.count, 2)

    def test_failed_thread_start_does_not_block_next_refresh(self):
        self.release.set()
        with patch(
            "threading.Thread.start", side_effect=RuntimeError("thread unavailable")
        ):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                artifacts.task_file_cache_snapshot_async(self.app)
        with patch.object(
            artifacts, "_build_task_file_cache_snapshot", side_effect=self.scan
        ):
            self.assertFalse(artifacts.task_file_cache_snapshot_async(self.app)[1])
            self.assertTrue(self.started.wait(1))
            self.assertEqual(
                artifacts.task_file_cache_snapshot(self.app)["items"], [{"id": 1}]
            )

    def test_sync_wait_is_bounded_and_does_not_launch_a_second_scan(self):
        with (
            patch.object(
                artifacts, "_build_task_file_cache_snapshot", side_effect=self.scan
            ),
            patch.object(artifacts, "TASK_FILE_CACHE_WAIT_SECONDS", 0.1),
        ):
            try:
                with self.assertRaises(TimeoutError):
                    artifacts.task_file_cache_snapshot(self.app)
                self.assertTrue(self.started.wait(2))
                self.assertFalse(artifacts.task_file_cache_snapshot_async(self.app)[1])
            finally:
                self.release.set()
            self.assertEqual(
                artifacts.task_file_cache_snapshot(self.app)["items"], [{"id": 1}]
            )

    def test_scan_failure_releases_waiters_and_allows_retry(self):
        with (
            patch.object(
                artifacts,
                "_build_task_file_cache_snapshot",
                side_effect=[OSError("io"), {"items": []}],
            ),
            self.assertLogs(artifacts.logger, level="ERROR"),
        ):
            with self.assertRaisesRegex(OSError, "io"):
                artifacts.task_file_cache_snapshot(self.app)
            self.assertEqual(artifacts.task_file_cache_snapshot(self.app)["items"], [])
