"""模型会话额度、等待退出和空闲池回收。"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from app.models import session_pool
from app.models.errors import LLMError, LLMRequestCanceled


class SessionPoolTest(unittest.TestCase):
    def setUp(self):
        session_pool._reset_http_session_pools()
        self.addCleanup(session_pool._reset_http_session_pools)
        self.pool = session_pool.SessionPool("direct", 1)
        self.addCleanup(self.pool.close)

    def test_cancel_releases_waiter_before_active_request_finishes(self):
        waiting = threading.Event()
        stopped = threading.Event()
        get = self.pool.slots.get

        def observe(*args, **kwargs):
            waiting.set()
            return get(*args, **kwargs)

        def request():
            with self.pool.session(4, stopped, None):
                self.fail("取消后不应发出模型请求")

        with (
            ThreadPoolExecutor(max_workers=1) as executor,
            self.pool.session(1, None, None) as active,
        ):
            with patch.object(self.pool.slots, "get", side_effect=observe):
                pending = executor.submit(request)
                self.assertTrue(waiting.wait(1))
                stopped.set()
                with self.assertRaises(LLMRequestCanceled):
                    pending.result(timeout=1)
        with self.pool.session(1, None, None) as reused:
            self.assertIs(reused, active)

    def test_timeout_and_upstream_stop_keep_original_error(self):
        with self.pool.session(1, None, None):
            with self.assertRaisesRegex(LLMError, "连接池繁忙"):
                with self.pool.session(0.05, None, None):
                    self.fail()
            stopped = threading.Event()
            stopped.set()

            def authentication_failed():
                raise LLMError("鉴权失败", authentication_failed=True)

            with self.assertRaisesRegex(LLMError, "鉴权失败"):
                with self.pool.session(1, stopped, authentication_failed):
                    self.fail()

    def test_construction_and_cookie_cleanup_failures_release_capacity(self):
        broken = MagicMock()
        broken.cookies.clear.side_effect = ValueError("fixture")
        with patch.object(
            session_pool,
            "_create_http_session",
            side_effect=[OSError("fixture"), broken],
        ):
            with self.assertRaises(OSError):
                with self.pool.session(1, None, None):
                    self.fail()
            with (
                self.assertLogs(session_pool.logger, level="WARNING"),
                self.pool.session(1, None, None),
            ):
                pass
            broken.close.assert_called_once()
        with self.pool.session(1, None, None) as session:
            self.assertIsNot(session, broken)

    def test_idle_pool_limit_keeps_active_leases_and_separates_tls_policies(self):
        def borrow(verify):
            return session_pool.pooled_http_session(
                "https://example.invalid/v1", "direct", None, verify, timeout=1
            )

        with patch.object(session_pool, "_MAX_IDLE_POOLS", 1):
            with borrow(True) as active, patch.object(active, "close") as close:
                active.cookies.set("session", "private")
                with borrow(False) as other:
                    self.assertIsNot(other, active)
                close.assert_not_called()
                self.assertEqual(len(session_pool._pools), 1)
            with borrow(True) as reused:
                self.assertIs(reused, active)
                self.assertFalse(reused.cookies)
