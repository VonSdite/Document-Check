"""从当前主体和公开连接参数创建一次性探测或保存上下文。"""

import hmac
import json
import re
import uuid
from dataclasses import dataclass

from flask import current_app

from app.models.endpoints import normalize_chat_completions_endpoint
from app.models.payloads import normalize_reasoning_effort
from app.models.providers.auth import AuthState, drafts
from app.models.providers.contracts import ErrorCode, ProviderError
from app.models.providers.credentials import (
    dump_config,
    persistence_issue,
    stored_credentials,
)
from app.models.providers.manifest import valid_model_id, validate_capabilities
from app.models.providers.registry import registry_for
from app.models.providers.runtime import ProviderCall
from app.persistence.connection import get_db, savepoint

PROVIDER_TIMEOUT_DEFAULT = 600
PROVIDER_INPUT_LIMIT_DEFAULT = 500000
_DRAFT_ID = re.compile(r"[a-zA-Z0-9_-]{16,96}")


def draft_identifier(value) -> str:
    if not isinstance(value, str) or not _DRAFT_ID.fullmatch(value):
        raise ProviderError(ErrorCode.CONFIG, "连接草稿标识无效。")
    return value


def _object(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            raise ProviderError(ErrorCode.CONFIG) from None
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ProviderError(ErrorCode.CONFIG)
    return value


def integer(value, default, low, high, label):
    if value in ("", None):
        return default
    if (
        type(value) not in (int, str)
        or not re.fullmatch(r"[0-9]{1,10}", str(value))
        or not low <= int(value) <= high
    ):
        raise ProviderError(ErrorCode.CONFIG, f"{label}需为 {low}-{high} 之间的整数。")
    return int(value)


def _digest(value) -> str:
    secret = current_app.secret_key
    key = secret.encode() if isinstance(secret, str) else secret
    return hmac.digest(key, dump_config(value).encode(), "sha256").hex()


def provider_row(owner, provider_id):
    if provider_id in ("", None):
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(provider_id)):
        raise ProviderError(ErrorCode.CONFIG, "模型提供商不存在。")
    return (
        get_db()
        .execute(
            "SELECT * FROM user_model_providers WHERE id=? AND owner_subject=?",
            (str(provider_id), owner),
        )
        .fetchone()
    )


def row_config(row):
    if row["provider_type"] == "openai":
        return {"api_base": row["api_base"]}
    if row["provider_config_json"]:
        return _object(row["provider_config_json"])
    return {}


def _secrets(row):
    if row["credential_id"]:
        _, secrets = stored_credentials(
            row["owner_subject"], row["id"], row["provider_type"], row["credential_id"]
        )
        return secrets
    if row["provider_type"] == "openai":
        return {"api_key": row["api_key"]} if row["api_key"] else {}
    raise ProviderError(ErrorCode.BINDING)


def reveal_secret(owner: str, data: dict) -> str:
    if not isinstance(data, dict):
        raise ProviderError(ErrorCode.CONFIG, "请求数据格式不正确。")
    if persistence_issue(owner):
        raise ProviderError(ErrorCode.CONFIG, "当前无法查看凭据。")
    with savepoint(get_db()):
        row = provider_row(owner, data.get("provider_id"))
        if row is None or str(data.get("revision")) != str(row["revision"]):
            raise ProviderError(ErrorCode.CONFIG, "请刷新页面后重试。")
        provider = registry_for().get(row["provider_type"], row["config_version"])
        field = data.get("field")
        if not isinstance(field, str) or field not in provider.manifest.secret_names:
            raise ProviderError(ErrorCode.CONFIG, "凭据字段无效。")
        value = _secrets(row).get(field)
        if not value:
            raise ProviderError(ErrorCode.CONFIG, "该字段没有可查看的凭据。")
        return value


def _connection(data, row, provider):
    config = _object(data.get("config", {}))
    new = _object(data.get("secrets", {}))
    if provider.manifest.id == "openai":
        if "api_base" in data and "api_base" not in config:
            config["api_base"] = data["api_base"]
        if "api_key" in data and "api_key" not in new:
            new["api_key"] = data["api_key"]
        try:
            config["api_base"] = normalize_chat_completions_endpoint(
                config.get("api_base", "")
            )
        except ValueError as exc:
            raise ProviderError(ErrorCode.CONFIG, str(exc), field="api_base") from None
    elif data.get("api_key") or data.get("api_base"):
        raise ProviderError(ErrorCode.CONFIG, "请按提供商清单提交连接参数。")
    # 带缺省值的字段也参与连接身份比较。
    public, _ = provider.manifest.validate(config, new, require_secrets=False)
    previous = row_config(row) if row else None
    same = previous == public
    if row and row["provider_type"] == "openai":
        try:
            same = (
                normalize_chat_completions_endpoint(row["api_base"])
                == config["api_base"]
            )
        except ValueError:
            same = False
    secrets = _secrets(row) if row and same else {}
    if set(new) - provider.manifest.secret_names:
        raise ProviderError(ErrorCode.CONFIG, "凭据中包含未声明字段。")
    for name, value in new.items():
        if value != "":
            if not isinstance(value, str):
                raise ProviderError(
                    ErrorCode.CONFIG, "保密字段应使用文本。", field=name
                )
            secrets[name] = value.strip() if provider.manifest.id == "openai" else value
    config, secrets = provider.manifest.validate(public, secrets)
    return config, secrets, same


@dataclass(repr=False)
class DraftConnection:
    call: ProviderCall
    revision: int | None
    previous_id: str | None
    rebind: bool
    request_timeout: int
    fingerprint: str
    existing: dict

    def proof(self, model: str, capabilities: dict) -> str:
        return _digest(["model", self.fingerprint, model, capabilities])

    def check_model(self, model: dict):
        name = model["model_name"]
        if not valid_model_id(name):
            raise ProviderError(ErrorCode.CONFIG, "请先填写有效模型 ID。")
        provider = self.call.provider
        previous = self.existing.get(name)
        caps = validate_capabilities(model.get("capabilities", previous or {}))
        proof = model.get("catalog_proof")
        if proof is not None:
            if not isinstance(proof, str) or not hmac.compare_digest(
                proof.encode(), self.proof(name, caps).encode()
            ):
                raise ProviderError(
                    ErrorCode.CONFIG, "模型目录已变化，请重新拉取模型。"
                )
        elif previous is not None:
            # 编辑已存模型时，以原能力或宿主签发的新目录为准。
            caps = validate_capabilities(previous)
        elif not provider.supports("manual_models"):
            raise ProviderError(
                ErrorCode.UNSUPPORTED, "请从当前账号拉取的目录中选择模型。"
            )
        if model.get("force_disable_thinking") and (
            not provider.supports("disable_thinking")
            or caps.get("disable_thinking") is False
        ):
            raise ProviderError(ErrorCode.CONFIG, "该模型不支持关闭思考。")
        effort = model.get("reasoning_effort")
        if effort and (
            not provider.supports("reasoning_effort")
            or ("reasoning_efforts" in caps and effort not in caps["reasoning_efforts"])
            or not normalize_reasoning_effort(effort)
        ):
            raise ProviderError(ErrorCode.CONFIG, "该模型不支持所选思考强度。")
        return caps


def provider_draft(
    owner, data, action, *, network=None, timeout_limit=None, row=None
) -> DraftConnection:
    if not isinstance(data, dict) or any(
        k in data for k in ("script", "module", "path", "entrypoint", "code")
    ):
        raise ProviderError(ErrorCode.CONFIG, "请求数据格式不正确。")
    if row is None and data.get("provider_id") not in ("", None):
        row = provider_row(owner, data["provider_id"])
        if row is None:
            raise ProviderError(ErrorCode.CONFIG, "模型提供商不存在。")
    provider_type = data.get("provider_type", row["provider_type"] if row else "openai")
    if not isinstance(provider_type, str) or (
        row and row["provider_type"] != provider_type
    ):
        raise ProviderError(ErrorCode.CONFIG, "编辑时须沿用原提供商类型。")
    if row and "revision" in data and str(row["revision"]) != str(data["revision"]):
        raise ProviderError(ErrorCode.CONFIG, "提供商已更改，请刷新页面后重试。")
    provider = registry_for().get(provider_type, row["config_version"] if row else None)
    timeout = integer(
        data.get("request_timeout"),
        PROVIDER_TIMEOUT_DEFAULT,
        30,
        7200,
        "读取超时（秒）",
    )
    config, secrets, same = _connection(data, row, provider)
    provider_id = row["id"] if row else None
    revision = row["revision"] if row else None
    fingerprint = _digest(
        ["draft", owner, provider_id, revision, provider_type, config, secrets]
    )
    draft_id = (
        draft_identifier(data["draft_id"]) if "draft_id" in data else uuid.uuid4().hex
    )
    state = (
        drafts().get(owner, draft_id, fingerprint, provider_id)
        if "draft_id" in data
        else AuthState()
    )
    name = data.get("model_name", "")
    if not isinstance(name, str):
        raise ProviderError(ErrorCode.CONFIG, "请填写有效模型 ID。")
    call = ProviderCall(
        provider,
        owner=owner,
        provider_id=provider_id,
        config=config,
        secrets=secrets,
        network=network,
        timeout=min(timeout, timeout_limit or timeout),
        action=action,
        model_id=name.strip(),
        draft_id=draft_id,
        state=state,
        cancel_event=state.cancel,
    )
    normalized = call.normalize()
    if row and same and normalized != row_config(row) and provider_type != "openai":
        raise ProviderError(ErrorCode.CONFIG, "连接配置已变更，请重新输入凭据。")
    existing = (
        {
            item["model_name"]: json.loads(item["capabilities_json"] or "{}")
            for item in get_db().execute(
                "SELECT model_name, capabilities_json FROM user_model_configs WHERE provider_id=?",
                (provider_id,),
            )
        }
        if row and same
        else {}
    )
    return DraftConnection(
        call,
        revision,
        row["credential_id"] if row else None,
        not same,
        timeout,
        fingerprint,
        existing,
    )
