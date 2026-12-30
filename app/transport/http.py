"""按请求记录当前 HTTP 连接，取消信号和读取期限覆盖响应头及响应体。"""

import socket
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

_HTTP_CONNECTION_POOL_SIZE = 16
_active = ContextVar("http_transfer", default=None)


class _ConnectionWatch:
    def getresponse(self):
        current = _active.get()
        if current is not None:
            current.wait_for_headers(self.sock)
        return super().getresponse()


class _HTTPConnection(_ConnectionWatch, HTTPConnection):
    pass


class _HTTPSConnection(_ConnectionWatch, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


class WatchedHTTPAdapter(requests.adapters.HTTPAdapter):
    """只替换本适配器使用的标准 HTTP 和 HTTPS 连接池。"""

    @staticmethod
    def _configure(manager):
        pools = manager.pool_classes_by_scheme
        if (
            pools.get("http") is HTTPConnectionPool
            and pools.get("https") is HTTPSConnectionPool
        ):
            manager.pool_classes_by_scheme = {
                **pools,
                "http": _HTTPPool,
                "https": _HTTPSPool,
            }

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self._configure(self.poolmanager)

    def proxy_manager_for(self, proxy, **kwargs):
        manager = super().proxy_manager_for(proxy, **kwargs)
        self._configure(manager)
        return manager


def configure_session(session, proxy_mode: str):
    session.trust_env = proxy_mode == "system"
    mount = getattr(session, "mount", None)
    if callable(mount):
        for prefix in ("http://", "https://"):
            mount(
                prefix,
                WatchedHTTPAdapter(
                    pool_connections=_HTTP_CONNECTION_POOL_SIZE,
                    pool_maxsize=_HTTP_CONNECTION_POOL_SIZE,
                    max_retries=0,
                    pool_block=True,
                ),
            )
    return session


def session_for_network(network: dict) -> requests.Session:
    """使用独立会话，按当前配置选择直连、系统代理或指定代理。"""
    proxy_mode = str(network.get("proxy_mode") or "direct").strip().lower()
    session = configure_session(requests.Session(), proxy_mode)
    if proxy_mode == "custom":
        proxy = str(network.get("proxy") or "").strip()
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
    return session


class _Transfer:
    def __init__(self, timeout, cancel_event):
        self.timeout = timeout
        self.cancel = cancel_event
        self.done = threading.Event()
        self.sock = None
        self.response = None
        self.deadline = None
        self.timed_out = False

    def wait_for_headers(self, sock):
        self.sock = sock
        self.progress()
        if self.cancel is not None and self.cancel.is_set():
            raise requests.ConnectionError("HTTP 请求已取消")

    def progress(self):
        self.deadline = time.monotonic() + self.timeout

    def reading(self, response):
        self.response = response
        self.progress()

    def watch(self):
        while not self.done.wait(0.1):
            deadline = self.deadline
            if self.cancel is not None and self.cancel.is_set():
                if self.sock is None and self.response is None:
                    continue
            elif (
                deadline is not None
                and time.monotonic() >= deadline
                and self.deadline == deadline
            ):
                self.timed_out = True
            else:
                continue
            # 中断读取，连接及响应对象仍由持有会话的线程关闭。
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                if sys.platform == "win32":
                    # Windows 的阻塞 recv 需要关闭句柄才能立即结束。
                    try:
                        descriptor = self.sock.detach()
                        if descriptor >= 0:
                            socket.close(descriptor)
                    except OSError:
                        pass
            elif self.response is not None:
                self.response.close()
            return


@contextmanager
def watch_transfer(timeout, cancel_event=None):
    transfer = _Transfer(timeout, cancel_event)
    watcher = threading.Thread(
        target=transfer.watch, daemon=True, name="http-transport"
    )
    watcher.start()
    token = _active.set(transfer)
    try:
        yield transfer
    finally:
        _active.reset(token)
        transfer.done.set()
        watcher.join(timeout=0.3)
        if transfer.timed_out:
            raise requests.ReadTimeout("HTTP 响应超时")


def record_progress():
    transfer = _active.get()
    if transfer is not None:
        transfer.progress()


def force_utf8_response(response):
    response.encoding = "utf-8"


def close_response(response):
    close = getattr(response, "close", None)
    if close:
        close()
