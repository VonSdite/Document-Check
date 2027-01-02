"""Web 初始化模型凭据主密钥，任务进程只读取与数据库匹配的密钥。"""

import base64
import binascii
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path

from flask import current_app

from app.persistence.settings import set_setting

KEY_FILENAME = "model_credentials.key"
KEY_FINGERPRINT = "model_credential_key_sha256"
logger = logging.getLogger(__name__)


def credential_key() -> bytes | None:
    value = current_app.config.get("MODEL_CREDENTIAL_KEY")
    if (
        not isinstance(value, str)
        or not value
        or value.strip() == current_app.secret_key
    ):
        return None
    try:
        key = base64.b64decode(value.strip(), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        return None
    return key if len(key) == 32 else None


def _create_key(path: Path) -> str:
    value = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    fd = os.open(
        path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600
    )
    with os.fdopen(fd, "wb") as output:
        output.write(value.encode("ascii") + b"\n")
        output.flush()
        os.fsync(output.fileno())
    return value


def _load_key(*, can_create: bool):
    configured = current_app.config.get("MODEL_CREDENTIAL_KEY")
    if configured not in (None, ""):
        return configured
    path = Path(current_app.config["DATABASE"]).parent / KEY_FILENAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not can_create:
            raise
        return _create_key(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
        return ""
    return path.read_text(encoding="ascii").strip()


def load_model_key(
    db: sqlite3.Connection,
    *,
    verify_existing: Callable[[sqlite3.Row], bool] | None = None,
) -> bool:
    """Web 在写事务内传入密文校验函数，串行创建文件并登记指纹。"""
    marker = db.execute(
        "SELECT value FROM settings WHERE key=?", (KEY_FINGERPRINT,)
    ).fetchone()
    if not marker and verify_existing is None:
        # 任务进程可能在独立数据库初始化后、Web 登记密钥前启动。
        current_app.config["MODEL_CREDENTIAL_KEY"] = ""
        return False
    existing = None
    if not marker:
        existing = db.execute(
            "SELECT * FROM model_credentials WHERE ciphertext IS NOT NULL OR cache IS NOT NULL LIMIT 1"
        ).fetchone()

    config = current_app.config
    try:
        config["MODEL_CREDENTIAL_KEY"] = _load_key(
            can_create=verify_existing is not None and not marker and not existing
        )
    except (OSError, UnicodeError):
        config["MODEL_CREDENTIAL_KEY"] = ""

    key = credential_key()
    if key is not None:
        fingerprint = hashlib.sha256(key).hexdigest()
        if marker:
            if marker["value"] == json.dumps(fingerprint):
                return True
        elif verify_existing is not None and (
            not existing or verify_existing(existing)
        ):
            set_setting(KEY_FINGERPRINT, fingerprint)
            return True

    config["MODEL_CREDENTIAL_KEY"] = ""
    logger.error(
        "模型凭据主密钥缺失、无效或与数据库不匹配。请核对 instance/%s、"
        "DOCUMENTCHECK_MODEL_KEY 或 model_credentials.master_key，恢复原密钥后重启服务。",
        KEY_FILENAME,
    )
    return False
