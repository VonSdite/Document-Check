"""在线程池与 ASGI 之间逐块传输，断连和取消均唤醒请求线程。"""

import asyncio
import contextvars
import threading
from concurrent.futures import CancelledError

from a2wsgi.wsgi import Body, WSGIMiddleware, WSGIResponder, build_environ
from werkzeug.exceptions import ClientDisconnected, RequestTimeout

HTTP_IO_TIMEOUT_SECONDS = 60
UPLOAD_QUEUE_TIMEOUT_SECONDS = 60


def _is_upload(scope):
    if scope["method"] not in {"POST", "PUT", "PATCH"}:
        return False
    for name, value in scope.get("headers", ()):
        if name == b"transfer-encoding" and b"chunked" in value.lower():
            return True
        if name == b"content-type":
            media = value.partition(b";")[0].strip().lower()
            if media.startswith(b"multipart/") or media == b"application/octet-stream":
                return True
    return False


class RequestMiddleware(WSGIMiddleware):
    def __init__(self, app, workers=10, send_queue_size=10):
        super().__init__(app, workers=workers, send_queue_size=send_queue_size)
        # 上传在线程池外等待，配置多个线程时预留一个给其他请求。
        self._uploads = asyncio.BoundedSemaphore(max(1, workers - 1))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await super().__call__(scope, receive, send)
        responder = _RequestResponder(self.app, self.executor, self.send_queue_size)
        if not _is_upload(scope):
            return await responder(scope, receive, send)
        try:
            async with asyncio.timeout(UPLOAD_QUEUE_TIMEOUT_SECONDS):
                await self._uploads.acquire()
        except TimeoutError:
            async with asyncio.timeout(HTTP_IO_TIMEOUT_SECONDS):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [
                            (b"content-type", b"text/plain; charset=utf-8"),
                            (b"retry-after", b"5"),
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": "上传繁忙，请稍后重试。".encode(),
                    }
                )
            return
        try:
            await responder(scope, receive, send)
        finally:
            self._uploads.release()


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

    def readline(self, limit=-1):
        start = 0
        while True:
            end = self.buffer.find(b"\n", start, limit if limit >= 0 else None)
            if end >= 0:
                size = end + 1
                break
            if limit >= 0 and len(self.buffer) >= limit:
                size = limit
                break
            if not self._has_more:
                size = len(self.buffer)
                break
            start = len(self.buffer)
            self.buffer.extend(self._receive_more_data())
        line = bytes(self.buffer[:size])
        del self.buffer[:size]
        return line

    def __iter__(self):
        while line := self.readline():
            yield line

    def readlines(self, hint=-1):
        lines = []
        size = 0
        for line in self:
            lines.append(line)
            size += len(line)
            if 0 < hint <= size:
                break
        return lines


class _RequestResponder(WSGIResponder):
    async def __call__(self, scope, receive, send):
        self._send = send
        self._headers = None
        self._complete_body = None
        self._end = None
        self._closed = False
        self._pending = None
        self._lock = threading.Lock()
        environ = build_environ(scope, _RequestBody(self, receive))
        context = contextvars.copy_context()
        try:
            await self.loop.run_in_executor(
                self.executor, context.run, self.wsgi, environ, self.start_response
            )
            # 普通页面和轮询由事件循环直接完成输出，流式响应只剩结束标记。
            for message in self._messages(self._end):
                async with asyncio.timeout(HTTP_IO_TIMEOUT_SECONDS):
                    await send(message)
            if self.exc_info is not None:
                raise self.exc_info[1].with_traceback(self.exc_info[2])
        finally:
            with self._lock:
                self._closed = True
                pending = self._pending
            if pending is not None:
                pending.cancel()

    def send(self, message):
        if message["type"] == "http.response.start":
            self._headers = message
            return
        if not message.get("more_body"):
            self._end = message
            return
        if self._headers and self._complete_body is None:
            # 仅保留已经完整生成的定长响应。分块和未知长度的流立即发送并等待背压。
            length = str(len(message["body"])).encode("ascii")
            if (b"content-length", length) in self._headers["headers"]:
                self._complete_body = message
                return
        self.transfer(self._send_stream, self._messages(message))

    def _messages(self, last):
        messages = (self._headers, self._complete_body, last)
        self._headers = self._complete_body = None
        return (message for message in messages if message is not None)

    async def _send_stream(self, messages):
        for message in messages:
            await self._send(message)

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
