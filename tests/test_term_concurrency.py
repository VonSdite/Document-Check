"""词库并发、缓存失效与文本匹配行为。"""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.checks.common_terms import CommonTermRule, build_common_terms_report
from app.checks.sensitive_terms import SensitiveTermRule, build_sensitive_terms_report
from app.checks.term_cache import clear_term_file_cache, load_cached_terms


class TermCacheConcurrencyTest(unittest.TestCase):
    def setUp(self):
        clear_term_file_cache()
        self.addCleanup(clear_term_file_cache)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "terms.csv"
        self.path.write_text("第一版", encoding="utf-8")
        self.started = threading.Event()
        self.release = threading.Event()

    def delayed(self, path):
        self.started.set()
        self.assertTrue(self.release.wait(5))
        return [path.read_text(encoding="utf-8")]

    def test_one_slow_loader_only_delays_readers_of_its_own_dictionary(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            a = pool.submit(load_cached_terms, "common", self.path, self.delayed)
            self.assertTrue(self.started.wait(2))
            b = pool.submit(
                load_cached_terms, "common", self.path, lambda _: self.fail("重复加载")
            )
            c = pool.submit(
                load_cached_terms, "sensitive", self.path, lambda _: ["另一词库"]
            )
            try:
                self.assertEqual(c.result(timeout=1), ["另一词库"])
            finally:
                self.release.set()
            self.assertEqual(a.result(timeout=2), b.result(timeout=2))
            a.result().clear()
            self.assertEqual(b.result(), ["第一版"])

    def test_clearing_during_load_fences_old_data(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            old = pool.submit(load_cached_terms, "common", self.path, self.delayed)
            self.assertTrue(self.started.wait(2))
            try:
                pool.submit(clear_term_file_cache).result(timeout=1)
                self.assertEqual(
                    load_cached_terms("common", self.path, lambda _: ["新数据"]),
                    ["新数据"],
                )
            finally:
                self.release.set()
            old.result(timeout=2)
            self.assertEqual(
                load_cached_terms("common", self.path, lambda _: self.fail("已缓存")),
                ["新数据"],
            )

    def test_repeatedly_changing_file_stays_out_of_cache(self):
        def changing(path):
            original = path.read_text(encoding="utf-8")
            path.write_text(original + "增", encoding="utf-8")
            return [original]

        with self.assertRaisesRegex(OSError, "正在更新"):
            load_cached_terms("common", self.path, changing)
        self.assertEqual(
            load_cached_terms(
                "common", self.path, lambda p: [p.read_text(encoding="utf-8")]
            ),
            ["第一版增增"],
        )

    def test_overlapping_terms_prefer_longer_then_explicit_discouraged(self):
        report = build_common_terms_report(
            "已登陆页面，登陆，OPENAI。" * 12,
            [
                CommonTermRule("登录", ("登陆",)),
                CommonTermRule("入口", ("登陆页面",)),
                CommonTermRule("OpenAI", ("OPENAI",)),
            ],
            source_path=self.path,
            issue_limit=2,
        )
        self.assertIn("合计 36 处", report["summary"])
        self.assertIn("登陆页面", report["items"][0]["description"])
        self.assertIn("共 12 处", report["items"][1]["description"])
        self.assertEqual(len(report["items"][0]["location"].split("；")), 5)

    def test_sensitive_term_locations_are_computed_only_for_visible_matches(self):
        with patch(
            "app.checks.sensitive_terms.excerpt_for", return_value="原文"
        ) as excerpt:
            report = build_sensitive_terms_report(
                "甲甲乙" * 1000,
                [SensitiveTermRule("乙", "丙"), SensitiveTermRule("甲甲", "丁")],
                source_path=self.path,
                issue_limit=1,
            )
        self.assertEqual(excerpt.call_count, 5)
        self.assertIn("合计 2000 处", report["summary"])
        self.assertIn("甲甲", report["items"][0]["description"])
