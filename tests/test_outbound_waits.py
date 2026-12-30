"""用本地慢响应验证身份读取和超链接检查的等待边界。"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from flask import Flask

from app.checks import hyperlinks
from app.identity import cookie_session


class OutboundWaitTest(unittest.TestCase):
    def setUp(self):
        self.started = threading.Event()
        self.stop = threading.Event()
        self.received = []
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                state.received.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "42")
                self.end_headers()
                state.started.set()
                try:
                    for _ in range(40):
                        if state.stop.wait(0.1):
                            return
                        self.wfile.write(b" ")
                    self.wfile.write(b"{}")
                except OSError:
                    pass

            def do_HEAD(self):
                state.received.append(self.path)
                state.started.set()
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Note: ")
                    for _ in range(80):
                        if state.stop.wait(0.05):
                            return
                        self.wfile.write(b"a")
                    self.wfile.write(b"\r\n\r\n")
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/test"
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)

    def test_partial_userinfo_cannot_keep_a_request_thread_indefinitely(self):
        app = Flask(__name__)

        def query():
            with app.app_context():
                return cookie_session._fetch_userinfo(
                    {"timeout": 1}, self.url, "test=local"
                )

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(query)
            try:
                self.assertTrue(self.started.wait(2))
                info, error = result.result(timeout=3.5)
                self.assertIsNone(info)
                self.assertIsInstance(error, cookie_session.CookieSessionTransient)
                self.assertEqual(len(self.received), 2)
            finally:
                self.stop.set()

    def test_cancel_while_waiting_for_link_headers(self):
        cancel = threading.Event()
        with (
            patch.object(hyperlinks, "_ensure_safe_http_destination"),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            result = pool.submit(
                hyperlinks.probe_http_url, self.url, cancel_event=cancel
            )
            try:
                self.assertTrue(self.started.wait(2))
                cancel.set()
                with self.assertRaisesRegex(RuntimeError, "已取消"):
                    result.result(timeout=1.5)
                self.assertEqual(len(self.received), 1)
            finally:
                self.stop.set()

    def test_link_header_deadline_also_applies_to_slow_partial_data(self):
        with (
            patch.object(hyperlinks, "_ensure_safe_http_destination"),
            patch.object(hyperlinks, "HYPERLINK_REQUEST_TIMEOUT", (1, 0.4)),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            result = pool.submit(hyperlinks.probe_http_url, self.url)
            try:
                self.assertTrue(self.started.wait(2))
                response = result.result(timeout=1.5)
                self.assertEqual(response["state"], "suggestion")
                self.assertEqual(response["category"], "链接连接失败")
                self.assertEqual(len(self.received), 1)
            finally:
                self.stop.set()
