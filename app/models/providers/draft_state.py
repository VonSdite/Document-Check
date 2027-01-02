"""多个 Web 进程共享草稿期限、撤销标记和验证结果。认证内容留在内存。"""

import sqlite3
import threading
import time
from contextlib import closing

from flask import current_app

from app.models.providers.contracts import ErrorCode, ProviderError
from app.persistence.connection import get_db, savepoint

TTL_SECONDS = 300


def reserve(owner, draft_id, provider_id, fingerprint):
    now = time.time()
    db = get_db()
    with savepoint(db):
        db.execute("DELETE FROM model_provider_drafts WHERE expires_at<=?", (now,))
        db.execute(
            """INSERT INTO model_provider_drafts(owner_subject, draft_id, provider_id, fingerprint, expires_at)
               VALUES(?, ?, ?, ?, ?) ON CONFLICT(owner_subject, draft_id) DO NOTHING""",
            (owner, draft_id, provider_id, fingerprint, now + TTL_SECONDS),
        )
        row = db.execute(
            """SELECT fingerprint, expires_at, verified FROM model_provider_drafts
               WHERE owner_subject=? AND draft_id=?""",
            (owner, draft_id),
        ).fetchone()
    if row["fingerprint"] != fingerprint:
        raise ProviderError(ErrorCode.CANCELED, "连接草稿已失效，请重新打开编辑窗口。")
    return row


def revoke(owner, draft_id):
    db = get_db()
    with savepoint(db):
        now = time.time()
        db.execute("DELETE FROM model_provider_drafts WHERE expires_at<=?", (now,))
        # 取消可能先于网络探测到达另一进程。
        db.execute(
            """INSERT OR REPLACE INTO model_provider_drafts(owner_subject, draft_id, fingerprint, expires_at)
               VALUES(?, ?, '', ?)""",
            (owner, draft_id, now + TTL_SECONDS),
        )


def revoke_provider(owner, provider_id):
    db = get_db()
    with savepoint(db):
        db.execute(
            """UPDATE model_provider_drafts SET fingerprint='', verified=NULL
               WHERE owner_subject=? AND provider_id=?""",
            (owner, provider_id),
        )


class DraftSignal(threading.Event):
    """传输监控线程使用独立短连接检查其他 Web 进程发出的撤销。"""

    def __init__(self, owner, draft_id, fingerprint, expires_at):
        super().__init__()
        self.identity = (owner, draft_id, fingerprint, expires_at)
        self.expires_at = expires_at
        self.database = current_app.config["DATABASE"]
        self.shared = current_app.config.get("WEB_WORKERS", 1) > 1
        self.next_check = time.monotonic() + 0.2

    def is_set(self):
        if super().is_set():
            return True
        if time.time() >= self.expires_at:
            self.set()
        elif self.shared and time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + 0.2
            try:
                with closing(sqlite3.connect(self.database, timeout=0.05)) as db:
                    active = db.execute(
                        """SELECT 1 FROM model_provider_drafts WHERE owner_subject=? AND draft_id=?
                           AND fingerprint=? AND expires_at=?""",
                        self.identity,
                    ).fetchone()
            except sqlite3.OperationalError:
                return super().is_set()
            if not active:
                self.set()
        return super().is_set()

    def record(self, success):
        db = get_db()
        with savepoint(db):
            db.execute(
                """UPDATE model_provider_drafts SET verified=?
                   WHERE owner_subject=? AND draft_id=? AND fingerprint=? AND expires_at=?""",
                (int(success), *self.identity),
            )
