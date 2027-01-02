"""绑定、版本及密文均在提供商事务内更新。"""

import base64
import binascii
import json
import os
import uuid
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from flask import current_app

from app.models.endpoints import check_endpoint
from app.models.providers.contracts import ErrorCode, ProviderError
from app.persistence.connection import get_db, now_text

_KEY_HELP = "请管理员配置独立的 model_credentials.master_key 或 DOCUMENTCHECK_MODEL_KEY 并重启服务。"
_IP_HELP = "当前使用 IP 身份。请使用稳定登录身份，或由管理员确认 IP 独享并开启 model_credentials.allow_ip_credentials。"


def credential_key() -> bytes | None:
    value = current_app.config.get("MODEL_CREDENTIAL_KEY")
    if not isinstance(value, str) or not value or value == current_app.secret_key:
        return None
    try:
        key = base64.b64decode(value.strip(), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        return None
    return key if len(key) == 32 else None


def persistence_issue(owner: str) -> str:
    if credential_key() is None:
        return _KEY_HELP
    if owner.startswith("ip:") and not current_app.config.get("ALLOW_IP_CREDENTIALS"):
        return _IP_HELP
    return ""


def credential_hint(issue: str) -> str:
    """表单使用面向填写者的简短提示，接口错误保留部署说明。"""
    if issue == _KEY_HELP:
        return "暂时无法保存新凭据，请联系管理员启用凭据加密。"
    if issue == _IP_HELP:
        return "当前 IP 身份无法保存新凭据，请使用登录账号。"
    return ""


def _cipher():
    key = credential_key()
    if key is None:
        raise ProviderError(ErrorCode.CONFIG, _KEY_HELP)
    return AESGCM(key)


def dump_config(value) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


@dataclass(frozen=True)
class Binding:
    id: str
    provider_id: int
    provider_type: str
    owner_subject: str = field(repr=False)
    version: int

    @classmethod
    def from_row(cls, row):
        return cls(
            row["id"],
            row["provider_id"],
            row["provider_type"],
            row["owner_subject"],
            row["version"],
        )

    def _aad(self, purpose: str) -> bytes:
        # 绑定随身份归属迁移，缓存额外绑定当前主体。
        owner = self.owner_subject if purpose == "cache" else ""
        return dump_config(
            [
                purpose,
                self.provider_id,
                self.provider_type,
                self.id,
                self.version,
                owner,
            ]
        ).encode()

    def seal(self, purpose: str, data: dict) -> bytes:
        nonce = os.urandom(12)
        return nonce + _cipher().encrypt(
            nonce, dump_config(data).encode(), self._aad(purpose)
        )

    def open(self, purpose: str, data: bytes | None) -> dict:
        if data is None:
            return {}
        try:
            payload = _cipher().decrypt(data[:12], data[12:], self._aad(purpose))
            return json.loads(payload)
        except (InvalidTag, TypeError, ValueError):
            raise ProviderError(
                ErrorCode.BINDING, "凭据解密失败，请管理员核对原部署主密钥。"
            ) from None

    def params(self):
        return (
            self.id,
            self.provider_id,
            self.provider_type,
            self.owner_subject,
            self.version,
        )

    def current(self):
        row = (
            get_db()
            .execute(
                "SELECT * FROM model_credentials WHERE id=? AND provider_id=? AND provider_type=? AND owner_subject=? AND version=?",
                self.params(),
            )
            .fetchone()
        )
        if row is None:
            raise ProviderError(ErrorCode.BINDING)
        return row

    def save_cache(self, values: dict, generation: str, expires_at: float):
        data = self.seal("cache", values) if values else None
        with get_db() as db:
            updated = db.execute(
                """UPDATE model_credentials SET cache=?, auth_generation=?, auth_expires_at=?
                    WHERE id=? AND provider_id=? AND provider_type=? AND owner_subject=? AND version=?""",
                (data, generation, expires_at, *self.params()),
            )
            if not updated.rowcount:
                raise ProviderError(ErrorCode.BINDING)

    def record_auth(self, success: bool):
        with get_db() as db:
            db.execute(
                """UPDATE model_credentials SET auth_status=?, auth_updated_at=?
                    WHERE id=? AND provider_id=? AND provider_type=? AND owner_subject=? AND version=?""",
                ("verified" if success else "failed", now_text(), *self.params()),
            )


def stored_credentials(
    owner: str, provider_id: int, provider_type: str, credential_id: str
) -> tuple[Binding, dict]:
    row = (
        get_db()
        .execute(
            """SELECT c.* FROM model_credentials c JOIN user_model_providers p
           ON p.id=c.provider_id AND p.credential_id=c.id AND p.owner_subject=c.owner_subject
           AND p.provider_type=c.provider_type
           WHERE c.id=? AND c.provider_id=? AND c.provider_type=? AND c.owner_subject=?""",
            (credential_id, provider_id, provider_type, owner),
        )
        .fetchone()
    )
    if row is None:
        raise ProviderError(ErrorCode.BINDING)
    if row["ciphertext"] is not None and (issue := persistence_issue(owner)):
        raise ProviderError(ErrorCode.CONFIG, issue)
    binding = Binding.from_row(row)
    return binding, binding.open("credentials", row["ciphertext"])


def save_credentials(
    db,
    owner: str,
    provider_id: int,
    provider_type: str,
    previous_id: str | None,
    secrets: dict,
    *,
    rebind: bool,
) -> str:
    if secrets and (issue := persistence_issue(owner)):
        raise ProviderError(ErrorCode.CONFIG, issue)
    previous = db.execute(
        "SELECT * FROM model_credentials WHERE id=? AND provider_id=? AND owner_subject=? AND provider_type=?",
        (previous_id, provider_id, owner, provider_type),
    ).fetchone()
    if previous_id and previous is None:
        raise ProviderError(ErrorCode.BINDING)
    if previous and not rebind:
        old = Binding.from_row(previous)
        if old.open("credentials", previous["ciphertext"]) == secrets:
            return old.id
        binding = Binding(old.id, provider_id, provider_type, owner, old.version + 1)
    else:
        binding = Binding(uuid.uuid4().hex, provider_id, provider_type, owner, 1)
    if previous:
        db.execute("DELETE FROM model_credentials WHERE id=?", (previous_id,))
    db.execute(
        """INSERT INTO model_credentials(id, provider_id, provider_type, owner_subject, version, secret_names_json, ciphertext)
           VALUES(?, ?, ?, ?, ?, ?, ?)""",
        (
            *binding.params(),
            dump_config(sorted(secrets)),
            binding.seal("credentials", secrets) if secrets else None,
        ),
    )
    return binding.id


def protect_existing_keys():
    """部署密钥和归属策略就绪时，将已有内置密钥纳入绑定管理。"""
    if credential_key() is None:
        return
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """SELECT id, owner_subject, api_key, api_base FROM user_model_providers
               WHERE provider_type='openai' AND credential_id IS NULL AND COALESCE(api_key,'') <> ''"""
        ).fetchall()
        for row in rows:
            owner = row["owner_subject"]
            if persistence_issue(owner):
                continue
            try:
                check_endpoint(row["api_base"], sensitive=False, public=True)
            except ProviderError:
                continue
            binding_id = save_credentials(
                db,
                owner,
                row["id"],
                "openai",
                None,
                {"api_key": row["api_key"]},
                rebind=True,
            )
            db.execute(
                "UPDATE user_model_providers SET credential_id=?, api_key=NULL, provider_config_json=? WHERE id=?",
                (binding_id, dump_config({"api_base": row["api_base"]}), row["id"]),
            )
            db.execute(
                """UPDATE tasks SET credential_id=?, api_key=NULL, provider_config_json=?
                   WHERE provider_id=? AND owner_subject=? AND provider_type='openai'
                   AND credential_id IS NULL AND api_base=? AND (api_key IS NULL OR api_key=?)""",
                (
                    binding_id,
                    dump_config({"api_base": row["api_base"]}),
                    row["id"],
                    owner,
                    row["api_base"],
                    row["api_key"],
                ),
            )
