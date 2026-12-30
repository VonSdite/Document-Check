"""验证并发访问报告的写锁、命中去重和统计版本。"""

import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import patch

from app.persistence.connection import close_db, get_db
from app.reporting import reviews, statistics
from app.reporting.service import _prepare_task_results
from app.reporting.suppression import _report_suppression_versions
from tests import test_routes as fixtures


class ReportingConcurrencyTest(unittest.TestCase):
    def setUp(self):
        case = fixtures.AdminSettingsRouteTest()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.app = case.app
        self.app.teardown_appcontext(close_db)
        self.task_id = case._insert_task()
        self.case = case
        self.rule_id = case._insert_suppression_rules(1)[0]
        self.description = "交付文档中仍然保留内部备注"
        self.results = [
            {
                "code": "consistency",
                "structured_report": {
                    "items": [
                        {"status": "issue", "description": f"{self.description} {num}"}
                        for num in range(4)
                    ]
                },
            }
        ]
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        with get_db() as db:
            db.execute(
                "UPDATE report_suppression_rules SET enabled=1, item_json=? WHERE id=?",
                (json.dumps({"description": self.description}), self.rule_id),
            )

    def prepare(self):
        return _prepare_task_results(
            self.results,
            task_type="document_check",
            task_id=self.task_id,
            record_suppression_hits=True,
        )

    def assert_counts(self, expected):
        db = get_db()
        self.assertEqual(
            db.execute(
                "SELECT hit_count FROM report_suppression_rules WHERE id=?",
                (self.rule_id,),
            ).fetchone()[0],
            expected,
        )
        self.assertEqual(
            db.execute("SELECT COUNT(*) FROM report_suppression_hits").fetchone()[0],
            expected,
        )

    def test_background_refresh_does_not_replace_same_second_edit(self):
        db = get_db()
        with db:
            db.execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (json.dumps(self.results), self.task_id),
            )
        prepare = statistics._prepare_task_results

        def edit(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            with (
                closing(
                    sqlite3.connect(self.app.config["DATABASE"], timeout=0.1)
                ) as other,
                other,
            ):
                other.execute(
                    "UPDATE tasks SET result_json='[]' WHERE id=?", (self.task_id,)
                )
                other.execute(
                    "INSERT INTO task_report_stats(task_id, source_updated_at, issue_count, updated_at) SELECT id,updated_at,0,updated_at FROM tasks WHERE id=?",
                    (self.task_id,),
                )
            return prepared

        with patch.object(statistics, "_prepare_task_results", side_effect=edit):
            statistics._refresh_stat_ids([self.task_id], {})
        counts = db.execute(
            "SELECT suppressed_count FROM task_report_stats WHERE task_id=?",
            (self.task_id,),
        ).fetchone()
        self.assertEqual(counts[0], 0)

    def test_refresh_skips_task_removed_after_read(self):
        db = get_db()
        with db:
            db.execute("UPDATE tasks SET result_json='[]' WHERE id=?", (self.task_id,))

        def remove(*args, **kwargs):
            with (
                closing(
                    sqlite3.connect(self.app.config["DATABASE"], timeout=0.1)
                ) as other,
                other,
            ):
                other.execute("DELETE FROM tasks WHERE id=?", (self.task_id,))
            return []

        with patch.object(statistics, "_prepare_task_results", side_effect=remove):
            statistics._refresh_stat_ids([self.task_id], {})
        self.assertFalse(db.in_transaction)
        self.assertIsNone(db.execute("SELECT * FROM task_report_stats").fetchone())

    def test_final_review_cache_calculates_outside_writer_and_rechecks_source(self):
        db = get_db()
        with db:
            db.execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (json.dumps(self.results), self.task_id),
            )
        calculate = reviews.review_context
        called = False

        def edit(task, **kwargs):
            nonlocal called
            self.assertFalse(db.in_transaction)
            result = calculate(task, **kwargs)
            if not called:
                called = True
                with (
                    closing(
                        sqlite3.connect(self.app.config["DATABASE"], timeout=0.1)
                    ) as other,
                    other,
                ):
                    other.execute(
                        "UPDATE tasks SET result_json='[]' WHERE id=?", (self.task_id,)
                    )
            return result

        with patch.object(reviews, "review_context", side_effect=edit):
            progress = reviews.final_review_progress([self.task_id])
        self.assertEqual(progress[self.task_id]["total"], 0)
        self.assertEqual(
            reviews.final_review_progress([self.task_id])[self.task_id]["total"], 0
        )

    def test_cold_final_review_reads_tasks_and_histories_in_batches(self):
        db = get_db()
        with db:
            for _ in range(11):
                db.execute(
                    """INSERT INTO tasks(ip,owner_subject,original_filename,stored_filename,file_type,
                    file_size,checks_json,model_name,api_base,status,created_at,updated_at,result_json)
                    SELECT ip,owner_subject,original_filename,stored_filename,file_type,
                    file_size,checks_json,model_name,api_base,status,created_at,updated_at,'[]' FROM tasks WHERE id=?""",
                    (self.task_id,),
                )
        ids = [row[0] for row in db.execute("SELECT id FROM tasks")]
        sql = []
        db.set_trace_callback(sql.append)
        try:
            data = reviews.final_review_progress(ids)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(set(data), set(ids))
        self.assertLessEqual(
            sum(query.lstrip().startswith("SELECT") for query in sql), 5
        )

    def test_same_second_rule_swaps_with_identical_counts_and_id_sums_change_version(
        self,
    ):
        ids = self.case._insert_suppression_rules(4, profile_id="software")
        db = get_db()

        def active(first, second):
            with db:
                db.execute(
                    "UPDATE report_suppression_rules SET enabled=(id IN (?, ?)), updated_at='2026-11-05 10:00:00'",
                    (first, second),
                )
            return _report_suppression_versions({"document_check"})

        outer = active(ids[0], ids[3])
        inner = active(ids[1], ids[2])
        self.assertNotEqual(outer, inner)
        self.assertEqual(outer, active(ids[0], ids[3]))

    def test_reopening_report_is_readonly_and_leaves_writer_available(self):
        version = _report_suppression_versions({"document_check"})
        self.assertEqual(len(self.prepare()[0]["suppressed_report_items"]), 4)
        db = get_db()
        statements = []
        db.set_trace_callback(statements.append)
        try:
            self.prepare()
        finally:
            db.set_trace_callback(None)
        self.assertFalse(db.in_transaction)
        self.assertTrue(all(sql.lstrip().startswith("SELECT") for sql in statements))
        with closing(
            sqlite3.connect(self.app.config["DATABASE"], timeout=0.1)
        ) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.rollback()
        self.assert_counts(4)
        self.assertEqual(_report_suppression_versions({"document_check"}), version)

    def test_multiple_readers_record_each_hit_once(self):
        ready = Barrier(6)

        def read():
            with self.app.app_context():
                ready.wait(timeout=3)
                self.prepare()
                self.assertFalse(get_db().in_transaction)

        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = [pool.submit(read) for _ in range(6)]
            for job in jobs:
                job.result(timeout=5)
        self.assert_counts(4)

    def test_hit_failure_rolls_back_and_preserves_callers_transaction(self):
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        self.prepare()
        self.assert_counts(4)
        db.rollback()
        self.assert_counts(0)
        db.execute(
            "CREATE TRIGGER fail_count BEFORE UPDATE OF hit_count ON report_suppression_rules BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test failure"):
            self.prepare()
        self.assert_counts(0)
        self.assertFalse(db.in_transaction)
