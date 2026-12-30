"""在线程池与 ASGI 之间逐块传输，断连和取消均唤醒请求线程。"""

import asyncio
import contextvars
import threading
from concurrent.futures import CancelledError

from a2wsgi.wsgi import Body, WSGIMiddleware, WSGIResponder, build_environ
from werkzeug.exceptions import ClientDisconnected, RequestTimeout

HTTP_IO_TIMEOUT_SECONDS = 60


class RequestMiddleware(WSGIMiddleware):
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await super().__call__(scope, receive, send)
        responder = _RequestResponder(self.app, self.executor, self.send_queue_size)
        await responder(scope, receive, send)


class _RequestBody(Body):
    def __init__(self, responder, receive):
        super().__init__(responder.loop, receive)
        self._transfer = responder.transfer

    def _receive_more_data(self):
        if not self._has_more:
            return b""
        try:
            message = self._transfer(self.receive)
        except TimeoutError as exc:
            raise RequestTimeout() from exc
        if message["type"] == "http.disconnect":
            raise ClientDisconnected()
        self._has_more = message.get("more_body", False)
        return message.get("body", b"")


class _RequestResponder(WSGIResponder):
    async def __call__(self, scope, receive, send):
        self._send = send
        self._closed = False
        self._pending = None
        self._lock = threading.Lock()
        environ = build_environ(scope, _RequestBody(self, receive))
        context = contextvars.copy_context()
        try:
            await self.loop.run_in_executor(
                self.executor, context.run, self.wsgi, environ, self.start_response
            )
            if self.exc_info is not None:
                raise self.exc_info[1].with_traceback(self.exc_info[2])
        finally:
            with self._lock:
                self._closed = True
                pending = self._pending
            if pending is not None:
                pending.cancel()

    def send(self, message):
        self.transfer(self._send, message)

    def transfer(self, operation, *args):
        # 每个请求线程只等待一次读或写。锁仅保护登记与关闭，等待期间交还锁。
        with self._lock:
            if self._closed:
                raise ClientDisconnected()
            future = asyncio.run_coroutine_threadsafe(operation(*args), self.loop)
            self._pending = future
        try:
            return future.result(timeout=HTTP_IO_TIMEOUT_SECONDS)
        except CancelledError as exc:
            raise ClientDisconnected() from exc
        except TimeoutError:
            future.cancel()
            raise
        finally:
            with self._lock:
                self._pending = None
