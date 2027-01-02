"""执行时按任务原主体、类型与绑定读取当前凭据。"""

from app.contracts.records import json_object, row_value
from app.models.endpoints import check_endpoint, normalize_chat_completions_endpoint
from app.models.providers.contracts import ErrorCode, ProviderError
from app.models.providers.credentials import stored_credentials
from app.models.providers.registry import registry_for
from app.persistence.connection import get_db


def _same_endpoint(first, second):
    try:
        return normalize_chat_completions_endpoint(
            first
        ) == normalize_chat_completions_endpoint(second)
    except ValueError:
        return False


def check_snapshot(row, *, retry=False):
    kind = row_value(row, "provider_type", "openai")
    version = row_value(row, "config_version", 1)
    registry_for().get(kind, version)
    if kind == "openai" and row_value(row, "api_base"):
        check_endpoint(row["api_base"], sensitive=False, public=True)
    binding = row_value(row, "credential_id")
    if binding:
        stored_credentials(row["owner_subject"], row["provider_id"], kind, binding)
    elif kind != "openai":
        raise ProviderError(ErrorCode.BINDING)
    elif retry or row_value(row, "provider_config_json") is not None:
        return _legacy_provider(row)
    return None


def _legacy_provider(row):
    provider = (
        get_db()
        .execute(
            """SELECT api_key, api_base, credential_id FROM user_model_providers
        WHERE id=? AND owner_subject=? AND provider_type='openai'""",
            (row["provider_id"], row["owner_subject"]),
        )
        .fetchone()
    )
    if provider is None:
        raise ProviderError(
            ErrorCode.BINDING, "原任务使用的模型提供商已不存在，无法重试。"
        )
    if (
        row_value(row, "provider_config_json") is not None or provider["credential_id"]
    ) and not _same_endpoint(row["api_base"], provider["api_base"]):
        raise ProviderError(ErrorCode.BINDING, "提供商地址已更改，请重新提交任务。")
    if provider["credential_id"]:
        stored_credentials(
            row["owner_subject"],
            row["provider_id"],
            "openai",
            provider["credential_id"],
        )
    return provider


def request_binding(row):
    """任务与规则分析共享的模型调用参数。"""
    binding = row_value(row, "credential_id")
    api_base = row["api_base"]
    if not binding:
        if row_value(row, "provider_type", "openai") != "openai":
            raise ProviderError(ErrorCode.BINDING)
        retrying = row_value(row, "retry_check_codes_json") and row_value(
            row, "provider_id"
        )
        if row_value(row, "provider_config_json") is None and not retrying:
            return {"api_base": api_base, "api_key": row_value(row, "api_key")}
        legacy = _legacy_provider(row)
        binding = legacy["credential_id"]
        if not binding:
            return {"api_base": api_base, "api_key": legacy["api_key"]}
    return {
        "api_base": api_base,
        "api_key": None,
        "provider_snapshot": {
            "provider_type": row["provider_type"],
            "owner_subject": row["owner_subject"],
            "provider_id": row["provider_id"],
            "credential_id": binding,
            "config_version": row["config_version"],
            "config": json_object(row["provider_config_json"])
            if row["provider_config_json"] is not None
            else {"api_base": api_base},
            "capabilities": json_object(
                row_value(
                    row, "model_capabilities_json", row_value(row, "capabilities")
                )
            ),
        },
    }
