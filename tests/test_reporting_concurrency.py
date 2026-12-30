"""验证并发访问报告的写锁、命中去重和统计版本。"""

import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

from app.persistence.connection import close_db, get_db
from app.reporting.service import _prepare_task_results, _report_suppression_versions
from tests import test_routes as fixtures


class ReportingConcurrencyTest(unittest.TestCase):
    def setUp(self):
        case = fixtures.AdminSettingsRouteTest()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.app = case.app
        self.app.teardown_appcontext(close_db)
        self.task_id = case._insert_task()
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
