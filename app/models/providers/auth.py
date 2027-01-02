"""草稿认证缓存保存在进程内存，持久绑定通过文件锁协调各任务进程刷新。"""

import math
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

import portalocker
from flask import current_app

from app.models.errors import raise_if_request_canceled
from app.models.providers import draft_state
from app.models.providers.contracts import ErrorCode, ProviderError
from app.models.providers.credentials import Binding, dump_config, persistence_issue

_DRAFT_LIMIT = 256


@dataclass(repr=False)
class AuthState:
    values: dict = field(default_factory=dict)
    generation: str = ""
    expires_at: float = 0
    lock: threading.RLock = field(default_factory=threading.RLock)
    cancel: threading.Event = field(default_factory=threading.Event)
    verified: bool | None = None

    def record(self, success: bool):
        if isinstance(self.cancel, draft_state.DraftSignal):
            self.cancel.record(success)
        self.verified = success

    def clear(self):
        self.cancel.set()
        self.values.clear()
        self.expires_at = 0


@dataclass(repr=False)
class CachedDraft:
    provider_id: int | None
    expires_at: float
    state: AuthState


class DraftPool:
    def __init__(self):
        self.items: OrderedDict[tuple[str, str], CachedDraft] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, owner, draft_id, fingerprint, provider_id):
        key = (owner, draft_id)
        row = draft_state.reserve(owner, draft_id, provider_id, fingerprint)
        with self.lock:
            now = time.time()
            for name, item in list(self.items.items()):
                if item.expires_at <= now:
                    self.items.pop(name).state.clear()
            item = self.items.get(key)
            if item is None or item.expires_at != row["expires_at"]:
                if item:
                    item.state.clear()
                signal = draft_state.DraftSignal(
                    owner, draft_id, fingerprint, row["expires_at"]
                )
                state = AuthState(cancel=signal)
                self.items[key] = CachedDraft(provider_id, signal.expires_at, state)
                if len(self.items) > _DRAFT_LIMIT:
                    self.items.popitem(last=False)[1].state.clear()
            else:
                state = item.state
            state.verified = row["verified"]
            return state

    def cancel(self, owner, draft_id):
        draft_state.revoke(owner, draft_id)
        with self.lock:
            item = self.items.pop((owner, draft_id), None)
            if item:
                item.state.clear()

    def cancel_provider(self, owner, provider_id):
        draft_state.revoke_provider(owner, provider_id)
        with self.lock:
            for key, item in list(self.items.items()):
                if key[0] == owner and item.provider_id == provider_id:
                    self.items.pop(key).state.clear()


def drafts() -> DraftPool:
    return current_app.extensions.setdefault("model_provider_drafts", DraftPool())


class ScopedCache:
    """刷新操作一次性提交缓存内容和代次，失败时整批丢弃。"""

    def __init__(
        self,
        state: AuthState,
        binding: Binding | None,
        timeout,
        cancel_event,
        check_canceled,
    ):
        self.state = state
        self.binding = (
            binding
            if binding and not persistence_issue(binding.owner_subject)
            else None
        )
        self.timeout = timeout
        self.cancel_event = cancel_event
        self.check_canceled = check_canceled
        self.refreshing = False
        self.observed = state.generation
        if self.binding:
            self._reload()
            self.observed = self.state.generation

    def _reload(self):
        if self.binding:
            row = self.binding.current()
            self.state.values = self.binding.open("cache", row["cache"])
            self.state.generation = row["auth_generation"] or ""
            self.state.expires_at = row["auth_expires_at"] or 0

    def _save(self):
        self._check()
        if self.binding:
            self.binding.save_cache(
                self.state.values, self.state.generation, self.state.expires_at
            )

    def _check(self):
        raise_if_request_canceled(self.cancel_event, self.check_canceled, poll=True)
        if self.state.cancel.is_set():
            raise ProviderError(ErrorCode.CANCELED)

    @contextmanager
    def _locked(self):
        deadline = time.monotonic() + self.timeout
        self._check()
        while not self.state.lock.acquire(timeout=0.1):
            self._check()
            if time.monotonic() >= deadline:
                raise ProviderError(ErrorCode.TIMEOUT)
        try:
            if self.binding is None:
                self._check()
                yield
                return
            folder = Path(current_app.config["ROOT_DIR"]) / "instance" / "model-auth"
            folder.mkdir(exist_ok=True, parents=True)
            lock = portalocker.Lock(
                folder / f"{self.binding.id}.lock",
                mode="a+b",
                timeout=0,
                fail_when_locked=True,
            )
            while True:
                self._check()
                try:
                    lock.acquire()
                    break
                except portalocker.exceptions.LockException:
                    if time.monotonic() >= deadline:
                        raise ProviderError(ErrorCode.TIMEOUT) from None
                    time.sleep(0.05)
            try:
                self._reload()
                yield
            finally:
                lock.release()
        finally:
            self.state.lock.release()

    def get(self, key, default=None):
        with self.state.lock:
            item = self.state.values.get(key)
            if item is None or item[0] <= time.time():
                return default
            self.observed = self.state.generation
            return deepcopy(item[1])

    def set(self, key, value, *, expires_at):
        if not isinstance(key, str) or not key or not math.isfinite(expires_at):
            raise ProviderError(ErrorCode.PROTOCOL)
        self._change(key, [expires_at, deepcopy(value)])

    def delete(self, key):
        self._change(key, None)

    def _change(self, key, value):
        if self.refreshing:
            self._edit(key, value)
        else:
            with self._locked():
                self._edit(key, value)
                self._save()

    def _edit(self, key, value):
        if value is None:
            self.state.values.pop(key, None)
        else:
            self.state.values[key] = value
        if len(dump_config(self.state.values)) > 262144:
            self.state.values.pop(key, None)
            raise ProviderError(ErrorCode.PROTOCOL, "认证缓存超过大小限制。")

    def ensure(self, refresh, *, force=False) -> float:
        if self.refreshing:
            raise ProviderError(ErrorCode.PROTOCOL, "认证刷新发生递归调用。")
        if not force and self.state.expires_at > time.time():
            self._check()
            self.observed = self.state.generation
            return self.state.expires_at
        with self._locked():
            state = self.state
            if state.expires_at > time.time() and (
                not force or self.observed != state.generation
            ):
                self.observed = state.generation
                return state.expires_at
            self.refreshing = True
            try:
                state.values = {
                    k: v for k, v in state.values.items() if v[0] > time.time()
                }
                expires_at = refresh()
                if (
                    type(expires_at) not in (float, int)
                    or not math.isfinite(expires_at)
                    or expires_at <= time.time()
                ):
                    raise ProviderError(
                        ErrorCode.PROTOCOL, "提供商返回的认证有效期无效。"
                    )
                state.expires_at = expires_at
                state.generation = self.observed = uuid.uuid4().hex
                self._save()
                return expires_at
            except Exception:
                state.values.clear()
                state.expires_at = 0
                self._save()
                raise
            finally:
                self.refreshing = False
