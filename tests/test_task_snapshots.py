"""检查并发快照的写入次序、事务边界和中断后的重试范围。"""

import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.checks.common_terms import COMMON_TERMS_CHECK_CODE
from app.persistence.connection import get_db
from app.tasks.activity import finish_check_activity
from app.tasks.retries import retry_check_codes_for_task
from app.tasks.runner import TaskRunner, _run_check_items_concurrently
from app.tasks.runtime.snapshots import StreamSnapshotPolicy, TaskSnapshots
from app.tasks.runtime.state import _save_intermediate_results, _update_progress
from tests import test_tasks as fixtures


class TaskSnapshotsTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.TaskExecutionTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.app = self.fixture.app
        self.checks = [
            {"id": 1, "code": "first", "name": "第一项", "prompt": "检查"},
            {"id": 2, "code": "second", "name": "第二项", "prompt": "检查"},
        ]
        self.task_id = self.fixture._insert_running_document_task(self.checks)

    def task(self):
        return (
            get_db()
            .execute("SELECT * FROM tasks WHERE id=?", (self.task_id,))
            .fetchone()
        )

    def test_slow_write_allows_results_to_advance_and_preserves_order(self):
        snapshots = TaskSnapshots(self.app, self.task(), self.checks, [])
        first = threading.Event()
        release = threading.Event()
        written = []

        def write(db, task_id, results, *args):
            if not written:
                first.set()
                self.assertTrue(release.wait(4))
            written.append(results)

        def complete():
            snapshots.complete([{"code": "first", "result": "完成"}])
            release.set()
            snapshots.save(None, "完成")

        with (
            patch(
                "app.tasks.runtime.snapshots._save_intermediate_results",
                side_effect=write,
            ),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            incoming = {"code": "first", "result": "部分"}
            snapshots.update_partial({"first": incoming})
            partial = pool.submit(snapshots.save, None, "处理中")
            try:
                self.assertTrue(first.wait(2))
                final = pool.submit(complete)
                final.result(timeout=3)
                partial.result(timeout=3)
            finally:
                release.set()
        self.assertTrue(written[0][0]["execution_incomplete"])
        self.assertEqual(written[1], [{"code": "first", "result": "完成"}])
        self.assertNotIn("execution_incomplete", incoming)
        self.assertIsNone(snapshots.partial_result("first"))

    def test_stream_snapshots_limit_frequency_and_allow_clears_and_forced_updates(self):
        stream = StreamSnapshotPolicy()
        with patch(
            "app.tasks.runtime.snapshots.time.monotonic", side_effect=[0, 1, 5, 6, 7, 8]
        ):
            self.assertTrue(stream.should_save("开始"))
            self.assertFalse(stream.should_save("文" * 1024))
            self.assertFalse(stream.should_save("少量内容"))
            self.assertTrue(stream.should_save("文" * 1024))
            self.assertTrue(stream.should_save("文" * 1024, force=True))
            self.assertTrue(stream.should_save(""))

    def test_media_progress_advances_once_per_batch_and_keeps_group_order(self):
        snapshots = TaskSnapshots(self.app, self.task(), self.checks, [], batch_count=2)
        first = {"code": "first", "result": "完成"}
        second = {"code": "second", "result": "完成"}
        with patch("app.tasks.runtime.snapshots._save_intermediate_results") as save:
            snapshots.update_partial({"first": first}, batch_done=True)
            snapshots.save(None, "第一批结束")
            snapshots.complete([first])
            snapshots.save(None, "第一组结束")
            snapshots.complete([second], batch_done=True)
            snapshots.save(None, "第二组结束")
        self.assertEqual([call.args[4] for call in save.call_args_list], [47, 47, 90])
        self.assertEqual(snapshots.ordered(), [first, second])

    def test_round_completion_cannot_be_counted_twice_during_other_item_write(self):
        task = self.task()
        finishing_first = threading.Event()
        finished_second = threading.Event()
        stage = threading.local()
        progress = []

        def model(**kwargs):
            if kwargs["check_name"] == "第二项":
                self.assertTrue(finishing_first.wait(5))
            return '{"summary":"本轮完成","items":[]}'

        def finish(task_id, token, code, **kwargs):
            result = finish_check_activity(task_id, token, code, **kwargs)
            stage.finished = code
            if code == "second":
                finished_second.set()
            return result

        def audit(*args, **kwargs):
            if getattr(stage, "finished", None) == "first":
                finishing_first.set()
                self.assertTrue(finished_second.wait(5))
            return {}

        def record(db, task_id, results, summary, value, token):
            progress.append(value)

        with (
            patch("app.tasks.runner.run_check", side_effect=model),
            patch(
                "app.tasks.runtime.document_checks.finish_check_activity",
                side_effect=finish,
            ),
            patch(
                "app.tasks.runtime.document_checks.report_filter_audit",
                side_effect=audit,
            ),
            patch(
                "app.tasks.runtime.snapshots._save_intermediate_results",
                side_effect=record,
            ),
        ):
            results = _run_check_items_concurrently(
                self.app,
                task,
                self.checks,
                task["document_text"],
                document_meta={"check_rounds": 2},
                max_workers=2,
                stream_trace_enabled=False,
            )
        self.assertTrue(finishing_first.is_set())
        self.assertEqual(len(results), 2)
        self.assertEqual(progress[-1], 90)
        self.assertEqual(progress, sorted(progress))
        self.assertLessEqual(max(progress), 90, progress)

    def test_failed_retry_does_not_inherit_cancellation_or_incomplete_flags(self):
        task = self.task()
        item = {
            **self.checks[0],
            "executor_code": COMMON_TERMS_CHECK_CODE,
            "execution": 1,
        }
        previous = {
            "code": "first",
            "canceled": True,
            "output_incomplete": True,
            "execution_incomplete": True,
            "result": "已有内容",
        }
        with patch(
            "app.tasks.runtime.document_checks._run_common_terms_check",
            side_effect=RuntimeError("本次读取失败"),
        ):
            (result,) = _run_check_items_concurrently(
                self.app,
                task,
                [item],
                task["document_text"],
                document_meta={"check_rounds": 2},
                catalog_items=[item],
                prior_results={"first": previous},
                max_workers=1,
                stream_trace_enabled=False,
            )
        self.assertEqual(result["error"], "本次读取失败")
        self.assertEqual(result["execution"], 1)
        self.assertEqual(result["result"], "已有内容")
        for flag in ("canceled", "output_incomplete", "execution_incomplete"):
            self.assertNotIn(flag, result)
        self.assertTrue(previous["canceled"])

    def test_sql_error_rolls_back_summary_and_releases_writer(self):
        db = get_db()
        db.execute(
            "CREATE TRIGGER fail_live BEFORE INSERT ON task_live_results "
            "BEGIN SELECT RAISE(ABORT, 'snapshot failure'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "snapshot failure"):
            _save_intermediate_results(db, self.task_id, [], "不可见", 55)
        self.assertFalse(db.in_transaction)
        self.assertIsNone(self.task()["summary"])
        _update_progress(db, self.task_id, 80)
        _update_progress(db, self.task_id, 25)
        self.assertEqual(self.task()["progress"], 80)

    def test_cancel_after_streaming_retries_partial_but_keeps_success(self):
        def model(**kwargs):
            if kwargs["check_name"] == "第一项":
                return "第一项已成功"
            kwargs["on_content"]("第二项只收到部分输出")
            with get_db() as db:
                db.execute(
                    "UPDATE tasks SET cancel_requested=1, status='canceling' WHERE id=?",
                    (self.task_id,),
                )
            kwargs["check_canceled"]()

        with patch("app.tasks.runner.run_check", side_effect=model):
            TaskRunner(self.app).run(self.task_id)
        task = self.task()
        self.assertEqual(task["status"], "canceled")
        self.assertEqual(retry_check_codes_for_task(task), ["second"])
        self.assertEqual(
            json.loads(task["result_json"])[1]["result"], "第二项只收到部分输出"
        )

    def test_unrepaired_media_code_is_retryable_independently(self):
        (Path(self.app.config["IMAGE_FOLDER"]) / "frame.png").write_bytes(b"fixture")
        for kind, key in (("image_check", "images"), ("video_check", "frames")):
            with self.subTest(kind=kind):
                task_id = self.fixture._insert_running_document_task(self.checks)
                meta = {
                    key: [
                        {
                            "id": "frame",
                            "filename": "frame.png",
                            "mime_type": "image/png",
                            "position": "00:01",
                        }
                    ]
                }
                with get_db() as db:
                    db.execute(
                        "UPDATE tasks SET task_type=?, document_meta_json=? WHERE id=?",
                        (kind, json.dumps(meta), task_id),
                    )
                with patch(
                    "app.tasks.runtime.multimodal_protocol.run_multimodal_document_check",
                    return_value='{"results":[{"code":"first","summary":"完成","items":[]}]}',
                ):
                    TaskRunner(self.app).run(task_id)
                task = (
                    get_db()
                    .execute("SELECT * FROM tasks WHERE id=?", (task_id,))
                    .fetchone()
                )
                self.assertEqual(task["status"], "failed", task["error"])
                self.assertIn("补偿", task["error"])
                self.assertEqual(retry_check_codes_for_task(task), ["second"])
