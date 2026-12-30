"""按模型服务、代理和证书策略复用连接，等待额度时响应取消。"""

import logging
import queue
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from urllib.parse import urlsplit

import requests

from app.models.errors import LLMError, raise_if_request_canceled

logger = logging.getLogger(__name__)

_HTTP_SESSION_POOL_SIZE = 16
_HTTP_CONNECTION_POOL_SIZE = 16
_MAX_IDLE_POOLS = 64
_CANCEL_POLL_SECONDS = 0.1


def _create_http_session(proxy_mode: str):
    session = requests.Session()
    session.trust_env = proxy_mode == "system"
    mount = getattr(session, "mount", None)
    if callable(mount):
        for prefix in ("http://", "https://"):
            mount(
                prefix,
                requests.adapters.HTTPAdapter(
                    pool_connections=_HTTP_CONNECTION_POOL_SIZE,
                    pool_maxsize=_HTTP_CONNECTION_POOL_SIZE,
                    max_retries=0,
                    pool_block=True,
                ),
            )
    return session


class SessionPool:
    def __init__(self, proxy_mode, size):
        self.proxy_mode = proxy_mode
        self.users = 0
        self.slots = queue.LifoQueue(maxsize=size)
        for _ in range(size):
            self.slots.put_nowait(None)

    def acquire(self, timeout, cancel_event, check_canceled):
        deadline = time.monotonic() + timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise_if_request_canceled(cancel_event, check_canceled)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LLMError(f"模型连接池繁忙，等待可用连接超过 {timeout} 秒。")
            try:
                return self.slots.get(
                    timeout=min(remaining, _CANCEL_POLL_SECONDS)
                    if cancel_event is not None
                    else remaining
                )
            except queue.Empty:
                continue

    @contextmanager
    def session(self, timeout, cancel_event, check_canceled):
        # 空槽位按需创建会话，创建失败也归还额度。
        session = self.acquire(timeout, cancel_event, check_canceled)
        try:
            if session is None:
                session = _create_http_session(self.proxy_mode)
            yield session
        finally:
            try:
                if session is not None and hasattr(session, "cookies"):
                    session.cookies.clear()
            except Exception:
                logger.warning("清除模型会话 Cookie 失败，关闭此会话", exc_info=True)
                failed, session = session, None
                failed.close()
            finally:
                self.slots.put_nowait(session)

    def close(self):
        while True:
            try:
                session = self.slots.get_nowait()
            except queue.Empty:
                return
            close = getattr(session, "close", None)
            if close:
                close()


_pools = OrderedDict()
_lock = threading.Lock()


@contextmanager
def pooled_http_session(
    endpoint,
    proxy_mode,
    proxy,
    ssl_verify,
    *,
    timeout,
    cancel_event=None,
    check_canceled=None,
):
    mode = str(proxy_mode or "direct").strip().lower() or "direct"
    parsed = urlsplit(endpoint)
    key = (
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        mode,
        str(proxy or "").strip() if mode == "custom" else "",
        ssl_verify,
    )
    with _lock:
        pool = _pools.get(key)
        if pool is None:
            pool = _pools[key] = SessionPool(mode, _HTTP_SESSION_POOL_SIZE)
        pool.users += 1
        _pools.move_to_end(key)
    try:
        with pool.session(timeout, cancel_event, check_canceled) as session:
            yield session
    finally:
        expired = None
        with _lock:
            pool.users -= 1
            if len(_pools) > _MAX_IDLE_POOLS:
                idle = next((k for k, p in _pools.items() if not p.users), None)
                if idle is not None:
                    expired = _pools.pop(idle)
        if expired is not None:
            expired.close()


def _reset_http_session_pools():
    with _lock:
        idle = [_pools.pop(key) for key in list(_pools) if not _pools[key].users]
    for pool in idle:
        pool.close()
