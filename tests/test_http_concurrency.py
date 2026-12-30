"""用单工作线程验证断连后可继续处理下一个请求。"""

import asyncio
import threading
import unittest
from unittest.mock import patch

from flask import Flask, Response, request, stream_with_context

from app.bootstrap.asgi import create_asgi_app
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

    async def exchange(self, path, *, receive=None, send=None):
        messages = []

        async def empty():
            return {"type": "http.request", "body": b""}

        async def capture(message):
            messages.append(message)

        scope = {
            "type": "http",
            "method": "POST" if path == "/upload" else "GET",
            "path": path,
            "http_version": "1.1",
            "query_string": b"",
            "headers": [(b"host", b"localhost")],
        }
        async with asyncio.timeout(3):
            await self.adapter(scope, receive or empty, send or capture)
        return messages

    async def assert_worker_ready(self):
        messages = await self.exchange("/")
        self.assertEqual(messages[0]["status"], 200)
        self.assertEqual(messages[1]["body"], b"ready")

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
