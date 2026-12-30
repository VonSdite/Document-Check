"""验证慢上传、断连和传输取消时的请求线程可用性。"""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, Response, request, stream_with_context

from app.bootstrap.asgi import create_asgi_app
from app.bootstrap.wsgi import RequestMiddleware, _RequestBody, _RequestResponder
from app.persistence.connection import close_db, get_db


class HttpConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(WEB_THREADS=1, DATABASE=":memory:")
        app.teardown_appcontext(close_db)
        self.saved = []
        self.closed = threading.Event()

        @app.get("/")
        def ready():
            return "ready"

        @app.post("/upload")
        def upload():
            self.saved.append(request.get_data())
            return "saved"

        @app.post("/lines")
        def lines():
            body = request.environ["wsgi.input"]
            first = body.readline(4)
            rest = body.readlines()
            return b"|".join([first, *rest])

        @app.get("/download")
        def download():
            db = get_db()

            @stream_with_context
            def stream():
                try:
                    for _ in range(64):
                        yield b"chunk"
                finally:
                    db.execute("SELECT 1")
                    self.closed.set()

            return Response(stream())

        with patch("app.bootstrap.factory.create_app", return_value=app):
            self.adapter = create_asgi_app()
        self.addCleanup(self.adapter.executor.shutdown, wait=False, cancel_futures=True)

    def use_two_threads(self):
        self.adapter = RequestMiddleware(self.adapter.app, workers=2)
        self.addCleanup(self.adapter.executor.shutdown, wait=False, cancel_futures=True)

    async def exchange(self, path, *, receive=None, send=None, headers=()):
        messages = []

        async def empty():
            return {"type": "http.request", "body": b""}

        async def capture(message):
            messages.append(message)

        scope = {
            "type": "http",
            "method": "POST" if path in {"/upload", "/lines"} else "GET",
            "path": path,
            "http_version": "1.1",
            "query_string": b"",
            "headers": [(b"host", b"localhost"), *headers],
        }
        async with asyncio.timeout(3):
            await self.adapter(scope, receive or empty, send or capture)
        return messages

    async def assert_worker_ready(self):
        messages = await self.exchange("/")
        self.assertEqual(messages[0]["status"], 200)
        self.assertEqual(messages[1]["body"], b"ready")

    async def test_slow_uploads_queue_outside_workers_and_release_after_disconnect(
        self,
    ):
        self.use_two_threads()
        first = asyncio.Event()
        second = asyncio.Event()
        release = asyncio.Event()

        async def wait_first():
            first.set()
            await release.wait()
            return {"type": "http.disconnect"}

        async def wait_second():
            second.set()
            await release.wait()
            return {"type": "http.request", "body": b"second"}

        upload1 = asyncio.create_task(
            self.exchange(
                "/upload",
                receive=wait_first,
                headers=[(b"content-type", b"Multipart/Form-Data; boundary=xyz")],
            )
        )
        await asyncio.wait_for(first.wait(), timeout=2)
        upload2 = asyncio.create_task(
            self.exchange(
                "/upload",
                receive=wait_second,
                headers=[(b"transfer-encoding", b"chunked")],
            )
        )
        try:
            await asyncio.sleep(0)
            await asyncio.wait_for(self.assert_worker_ready(), timeout=1)
            self.assertFalse(second.is_set())
        finally:
            release.set()
            one, two = await asyncio.gather(upload1, upload2)
        self.assertEqual(one[0]["status"], 400)
        self.assertEqual(two[0]["status"], 200)
        self.assertEqual(self.saved, [b"second"])

    async def test_waiting_upload_can_time_out_and_cancel_without_taking_a_slot(self):
        self.use_two_threads()
        started = asyncio.Event()

        async def block():
            started.set()
            await asyncio.Event().wait()

        headers = [(b"content-type", b"application/octet-stream")]
        active = asyncio.create_task(
            self.exchange("/upload", receive=block, headers=headers)
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        try:
            with patch("app.bootstrap.wsgi.UPLOAD_QUEUE_TIMEOUT_SECONDS", 0.05):
                messages = await self.exchange("/upload", headers=headers)
                self.assertEqual(messages[0]["status"], 503)
            queued = asyncio.create_task(self.exchange("/upload", headers=headers))
            await asyncio.sleep(0)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
            self.assertEqual(self.saved, [])
        finally:
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await active
        messages = await self.exchange("/upload", headers=headers)
        self.assertEqual(messages[0]["status"], 200)
        self.assertEqual(self.saved, [b""])

    async def test_long_line_only_scans_newly_received_bytes(self):
        class Buffer(bytearray):
            scanned = 0

            def find(self, sub, start=0, end=None):
                self.scanned += len(self) - start
                return super().find(sub, start, end)

        body = _RequestBody(
            SimpleNamespace(loop=asyncio.get_running_loop(), transfer=None), None
        )
        body.buffer = Buffer()
        chunks = iter([b"x" * 512] * 500 + [b"\n"])
        body._receive_more_data = lambda: next(chunks)
        line = body.readline()
        self.assertEqual(line, b"x" * (512 * 500) + b"\n")
        self.assertLessEqual(body.buffer.scanned, len(line))

    async def test_fixed_response_needs_no_blocking_thread_transfers(self):
        with patch.object(
            _RequestResponder,
            "transfer",
            side_effect=AssertionError("普通响应跨线程发送"),
        ):
            await self.assert_worker_ready()

    async def test_slow_fixed_response_keeps_worker_available_and_can_be_canceled(self):
        started = asyncio.Event()

        async def block(message):
            if message["type"] == "http.response.body":
                started.set()
                await asyncio.Event().wait()

        pending = asyncio.create_task(self.exchange("/", send=block))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            await asyncio.wait_for(self.assert_worker_ready(), timeout=1)
        finally:
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending

    async def test_lines_respect_limits_across_chunks_and_unterminated_tail(self):
        for chunks, expected in (
            ([b"abc", b"def\ntext\n", b"end"], b"abcd|ef\n|text\n|end"),
            ([b""], b""),
            ([b"a\n", b"b"], b"a\n|b"),
        ):
            frames = iter(
                [
                    {
                        "type": "http.request",
                        "body": chunk,
                        "more_body": i + 1 < len(chunks),
                    }
                    for i, chunk in enumerate(chunks)
                ]
            )

            async def receive():
                return next(frames)

            response = await self.exchange("/lines", receive=receive)
            self.assertEqual(response[1]["body"], expected)

    async def test_send_failure_closes_stream_and_releases_worker(self):
        async def disconnect(message):
            if message["type"] == "http.response.body":
                raise BrokenPipeError("连接已断开")

        with self.assertRaises(BrokenPipeError):
            await self.exchange("/download", send=disconnect)
        self.assertTrue(self.closed.is_set())
        await self.assert_worker_ready()

    async def test_cancel_interrupts_pending_send_and_receive(self):
        for path in ("/download", "/upload"):
            started = asyncio.Event()

            async def block(message=None):
                if message is None or message["type"] == "http.response.body":
                    started.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(self.exchange(path, receive=block, send=block))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await self.assert_worker_ready()
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.saved, [])

    async def test_incomplete_upload_is_not_saved(self):
        chunks = iter(
            [
                {"type": "http.request", "body": b"partial", "more_body": True},
                {"type": "http.disconnect"},
            ]
        )

        async def receive():
            return next(chunks)

        response = await self.exchange("/upload", receive=receive)
        self.assertEqual(response[0]["status"], 400)
        self.assertEqual(self.saved, [])
        await self.assert_worker_ready()

    async def test_idle_timeout_applies_to_individual_transfers(self):
        async def idle(message=None):
            if message is None or message["type"] == "http.response.body":
                await asyncio.Event().wait()

        with patch("app.bootstrap.wsgi.HTTP_IO_TIMEOUT_SECONDS", 0.2):
            response = await self.exchange("/upload", receive=idle)
            self.assertEqual(response[0]["status"], 408)
            with self.assertRaises(TimeoutError):
                await self.exchange("/download", send=idle)
        self.assertTrue(self.closed.is_set())
        self.assertEqual(self.saved, [])
        await self.assert_worker_ready()

    async def test_full_stream_preserves_order_and_termination(self):
        messages = await self.exchange("/download")
        self.assertEqual(messages[0]["status"], 200)
        self.assertEqual([m["body"] for m in messages[1:-1]], [b"chunk"] * 64)
        self.assertFalse(messages[-1].get("more_body"))
        self.assertTrue(self.closed.is_set())
