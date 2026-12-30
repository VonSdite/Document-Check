"""仅连接本地测试服务，覆盖等待响应头、响应体和复用连接时的取消。"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from app.models import client
from app.models.errors import LLMRequestCanceled


class ModelTransportTest(unittest.TestCase):
    def setUp(self):
        client._reset_http_session_pools()
        self.addCleanup(client._reset_http_session_pools)
        self.started = threading.Event()
        self.release = threading.Event()
        self.mode = "headers"
        state = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def handle(self):
                try:
                    super().handle()
                except ConnectionError:
                    pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                mode = state.mode
                try:
                    if mode == "headers":
                        state.started.set()
                        state.release.wait(6)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    if mode == "body":
                        state.started.set()
                        state.release.wait(6)
                    if mode == "progress":
                        for _ in range(6):
                            if state.release.wait(0.25):
                                break
                            self.chunk(
                                b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'
                            )
                    if mode == "heartbeat":
                        state.started.set()
                        for _ in range(60):
                            if state.release.wait(0.1):
                                break
                            self.chunk(b": heartbeat\n\n")
                    self.chunk(
                        b'data: {"choices":[{"delta":{"content":"ready"}}]}\n\ndata: [DONE]\n\n'
                    )
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (ConnectionError, OSError):
                    self.close_connection = True

            def chunk(self, body):
                self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)

    def request(self, cancel, timeout=8):
        return client.run_check(
            api_base=f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions",
            api_key="",
            model_name="test",
            check_name="检查",
            prompt="检查",
            document_text="测试",
            request_timeout=timeout,
            cancel_event=cancel,
        )

    def cancel_request(self):
        canceled = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            work = executor.submit(self.request, canceled)
            try:
                self.assertTrue(self.started.wait(2))
                canceled.set()
                with self.assertRaises(LLMRequestCanceled):
                    work.result(timeout=1.5)
            finally:
                self.release.set()
            self.mode = "ok"
            self.assertEqual(
                executor.submit(self.request, threading.Event()).result(timeout=2),
                "ready",
            )

    def test_cancel_before_headers_wakes_request_and_returns_slot(self):
        self.cancel_request()

    def test_cancel_while_reading_stream_wakes_request_and_returns_slot(self):
        self.mode = "body"
        self.cancel_request()

    def test_keepalive_comments_alone_do_not_occupy_the_worker_forever(self):
        self.mode = "heartbeat"
        with (
            patch.object(client, "_MAX_RETRIES", 0),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            work = executor.submit(self.request, threading.Event(), 1)
            try:
                self.assertTrue(self.started.wait(2))
                with self.assertRaisesRegex(client.LLMError, "超时"):
                    work.result(timeout=2.5)
            finally:
                self.release.set()

    def test_progress_can_continue_longer_than_one_idle_interval(self):
        self.mode = "progress"
        with patch.object(client, "_MAX_RETRIES", 0):
            self.assertEqual(self.request(threading.Event(), 1), "ready")

    def test_interrupting_one_connection_leaves_another_request_independent(self):
        stopped = threading.Event()
        with ThreadPoolExecutor(max_workers=2) as executor:
            blocked = executor.submit(self.request, stopped)
            try:
                self.assertTrue(self.started.wait(2))
                self.mode = "ok"
                other = executor.submit(self.request, threading.Event())
                stopped.set()
                with self.assertRaises(LLMRequestCanceled):
                    blocked.result(timeout=1.5)
                self.assertEqual(other.result(timeout=2), "ready")
            finally:
                self.release.set()

    def test_connection_check_rejects_html_or_unrelated_payload(self):
        from tests.test_llm import FakeResponse, FakeSession

        for data in (None, {"ok": True}, ["login"]):
            with self.subTest(data=data):
                client._reset_http_session_pools()
                response = FakeResponse(data=data, text="not a chat response")
                with patch.object(
                    client.requests, "Session", return_value=FakeSession([response])
                ):
                    with self.assertRaises(client.LLMError):
                        client.test_model_connection(
                            api_base="https://example.invalid",
                            model_name="test",
                            api_key="",
                        )
                self.assertTrue(response.closed)


class ModelProbeBudgetTest(unittest.TestCase):
    def test_fetch_and_connection_test_share_capacity_and_return_it(self):
        from app.persistence.connection import close_db
        from tests import test_routes as fixtures

        case = fixtures.AdminSettingsRouteTest()
        with patch("app.web.models.DEFAULT_WEB_THREADS", 2):
            case.setUp()
        self.addCleanup(case.tearDown)
        case.app.teardown_appcontext(close_db)
        started = threading.Event()
        release = threading.Event()

        def slow(**_):
            started.set()
            self.assertTrue(release.wait(5))
            return ["test"]

        data = {"api_base": "https://example.invalid", "model_name": "test"}

        def fetch():
            with case.app.test_client() as browser:
                return browser.post("/models/fetch", json=data).status_code

        with (
            patch("app.web.models.fetch_models", side_effect=slow),
            patch(
                "app.web.models.test_model_connection", return_value="成功"
            ) as test_model,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            active = pool.submit(fetch)
            try:
                self.assertTrue(started.wait(2))
                busy = case.client.post("/models/test", json=data)
                self.assertEqual(busy.status_code, 429)
                self.assertIn("Retry-After", busy.headers)
                test_model.assert_not_called()
                self.assertEqual(
                    case.client.get(
                        "/task-statuses?task_type=document_check"
                    ).status_code,
                    200,
                )
            finally:
                release.set()
            self.assertEqual(active.result(timeout=2), 200)
            response = case.client.post("/models/test", json=data)
            self.assertEqual(response.status_code, 200)
            test_model.assert_called_once()
