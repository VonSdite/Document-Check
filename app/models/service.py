"""按用户主体管理提供商、模型选项和可执行的公开快照。"""

import json

from app.models.endpoints import check_endpoint
from app.models.payloads import normalize_reasoning_effort
from app.models.providers.auth import drafts
from app.models.providers.contracts import ErrorCode, ProviderError
from app.models.providers.credentials import (
    credential_key,
    dump_config,
    persistence_issue,
    save_credentials,
)
from app.models.providers.drafts import (
    PROVIDER_INPUT_LIMIT_DEFAULT,
    integer,
    provider_draft,
    provider_row,
    row_config,
)
from app.models.providers.registry import registry_for
from app.persistence.connection import get_db, now_text


def _form_bool(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _parse_model_configs(model_configs_json, models_text="") -> list[dict]:
    value = model_configs_json or []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            raise ProviderError(
                ErrorCode.CONFIG, "模型配置应使用 JSON 数组。"
            ) from None
    if not isinstance(value, list):
        raise ProviderError(ErrorCode.CONFIG, "模型配置应使用 JSON 数组。")
    if not value:
        value = (
            models_text
            if isinstance(models_text, list)
            else str(models_text or "").splitlines()
        )
    result = []
    seen = set()
    for item in value:
        if isinstance(item, str):
            item = {"model_name": item}
        if not isinstance(item, dict):
            raise ProviderError(ErrorCode.CONFIG, "请填写有效模型 ID。")
        name = item.get("model_name", item.get("id", ""))
        if not isinstance(name, str):
            raise ProviderError(ErrorCode.CONFIG, "模型 ID 应使用文本。")
        name = name.strip()
        disabled = _form_bool(item.get("force_disable_thinking"))
        key = (name, disabled)
        if not name or key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "model_name": name,
                "force_disable_thinking": disabled,
                "reasoning_effort": normalize_reasoning_effort(
                    item.get("reasoning_effort")
                )
                or "",
                **{k: item[k] for k in ("capabilities", "catalog_proof") if k in item},
            }
        )
    return result


def _load_user_model_providers(owner_subject: str) -> list[dict]:
    rows = (
        get_db()
        .execute(
            """SELECT p.*, b.id AS binding_id, b.secret_names_json, b.auth_status, b.auth_updated_at
           FROM user_model_providers p LEFT JOIN model_credentials b
           ON p.credential_id=b.id AND b.provider_id=p.id AND b.owner_subject=p.owner_subject
           AND b.provider_type=p.provider_type
           WHERE p.owner_subject = ? ORDER BY p.updated_at DESC, p.id DESC""",
            (owner_subject,),
        )
        .fetchall()
    )
    if not rows:
        return []
    configs_by_provider = {}
    for config in get_db().execute(
        """SELECT c.provider_id, c.model_name, c.force_disable_thinking, c.reasoning_effort, c.capabilities_json
           FROM user_model_providers p JOIN user_model_configs c ON c.provider_id = p.id
           WHERE p.owner_subject = ? ORDER BY c.provider_id, c.sort_order, c.id""",
        (owner_subject,),
    ):
        configs_by_provider.setdefault(config["provider_id"], []).append(
            _model_config_from_row(config)
        )
    return [
        _provider_from_row(row, configs_by_provider.get(row["id"], [])) for row in rows
    ]


def _model_config_from_row(row) -> dict:
    return {
        "model_name": row["model_name"],
        "force_disable_thinking": bool(row["force_disable_thinking"]),
        "reasoning_effort": normalize_reasoning_effort(row["reasoning_effort"]) or "",
        "capabilities": json.loads(row["capabilities_json"] or "{}"),
    }


def _issue(row) -> str:
    reason = registry_for().reason(row["provider_type"], row["config_version"])
    if reason:
        return reason
    if row["api_base"]:
        try:
            check_endpoint(row["api_base"], sensitive=False, public=True)
        except ProviderError:
            return "连接地址格式无效或包含保密参数，请在保密字段中单独配置凭据"
    if (
        row["credential_id"]
        and not row["binding_id"]
        or not row["credential_id"]
        and row["provider_type"] != "openai"
    ):
        return "原凭据绑定已失效"
    if row["secret_names_json"] not in (None, "[]") and not credential_key():
        return "请管理员配置凭据主密钥并重启服务"
    return ""


def _provider_from_row(row, models: list[dict]) -> dict:
    registry = registry_for()
    kind = row["provider_type"]
    issue = _issue(row)
    plugin = registry.providers.get(kind)
    config = row_config(row) if not issue else {}
    if plugin:
        config = {k: v for k, v in config.items() if k in plugin.manifest.public_names}
    return {
        "id": row["id"],
        "name": row["name"],
        "provider_type": kind,
        "type_name": plugin.manifest.name if plugin else kind,
        "revision": row["revision"],
        "config": config,
        "connection_summary": " · ".join(
            f"{spec['label']} {config[spec['name']]}"
            for spec in (plugin.manifest.fields if plugin else [])
            if spec["name"] in config and spec["type"] != "secret"
        ),
        "unavailable": issue,
        "secret_names": json.loads(row["secret_names_json"] or "[]")
        or (["api_key"] if row["api_key"] else []),
        "auth_status": row["auth_status"],
        "auth_updated_at": row["auth_updated_at"],
        "api_base": "" if issue else row["api_base"],
        "request_timeout": row["request_timeout"],
        "max_input_chars": row["max_input_chars"],
        "is_active": bool(row["is_active"]),
        "models": models,
        "updated_at": row["updated_at"],
    }


def _save_user_model_provider(
    owner_subject: str, provider_id, provider_data: dict
) -> bool:
    """在同一事务内核对归属和修订号，更新绑定与全部模型。"""
    data = provider_data
    name = str(data.get("name") or "").strip()
    if not name or len(name) > 256:
        raise ProviderError(ErrorCode.CONFIG, "请填写 1 到 256 个字符的提供商名称。")
    limit = integer(
        data.get("max_input_chars"),
        PROVIDER_INPUT_LIMIT_DEFAULT,
        5000,
        1000000,
        "文本上限（字）",
    )
    models = _parse_model_configs(data.get("model_configs"), data.get("models"))
    if not models:
        raise ProviderError(ErrorCode.CONFIG, "至少需要填写一个模型 ID。")
    row = provider_row(owner_subject, provider_id)
    if provider_id and not row:
        return False
    draft = provider_draft(owner_subject, data, "save", row=row)
    call = draft.call
    ctx = call.ctx
    for model in models:
        model["capabilities"] = draft.check_model(model)
    endpoint = call.endpoint(optional=True)
    config_json = dump_config(dict(ctx.config))
    keep_legacy_key = (
        row
        and row["api_key"]
        and not draft.rebind
        and ctx.provider_type == "openai"
        and call.secrets.get("api_key") == row["api_key"]
        and persistence_issue(owner_subject)
    )
    now = now_text()
    with get_db() as db:
        args = (
            name,
            endpoint,
            draft.request_timeout,
            limit,
            int(_form_bool(data.get("is_active"))),
            config_json,
            now,
        )
        if row:
            cursor = db.execute(
                """UPDATE user_model_providers SET name=?, api_base=?,
                   request_timeout=?, max_input_chars=?, is_active=?, provider_config_json=?, updated_at=?, revision=revision+1
                   WHERE id=? AND owner_subject=? AND provider_type=? AND revision=?""",
                (*args, row["id"], owner_subject, ctx.provider_type, draft.revision),
            )
            if not cursor.rowcount:
                raise ProviderError(ErrorCode.CONFIG, "提供商已更改，请刷新后重试。")
            saved_id = row["id"]
        else:
            cursor = db.execute(
                """INSERT INTO user_model_providers(name, api_base, request_timeout,
                   max_input_chars, is_active, provider_config_json, updated_at, created_at,
                   owner_subject, provider_type, config_version) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (*args, now, owner_subject, ctx.provider_type, ctx.config_version),
            )
            saved_id = cursor.lastrowid
        credential_id = None
        if not keep_legacy_key:
            credential_id = save_credentials(
                db,
                owner_subject,
                saved_id,
                ctx.provider_type,
                draft.previous_id,
                call.secrets,
                rebind=draft.rebind,
            )
            db.execute(
                "UPDATE user_model_providers SET credential_id=?, api_key=NULL WHERE id=?",
                (credential_id, saved_id),
            )
        if credential_id and call.cache.state.verified is not None:
            db.execute(
                "UPDATE model_credentials SET auth_status=?, auth_updated_at=? WHERE id=?",
                (
                    "verified" if call.cache.state.verified else "failed",
                    now,
                    credential_id,
                ),
            )
        _replace_user_model_configs(saved_id, models, now)
        if row:
            drafts().cancel_provider(owner_subject, saved_id)
        elif data.get("draft_id"):
            drafts().cancel(owner_subject, ctx.draft_id)
    return True


def _replace_user_model_configs(
    provider_id: int, model_configs: list[dict], updated_at: str
):
    db = get_db()
    db.execute("DELETE FROM user_model_configs WHERE provider_id = ?", (provider_id,))
    db.executemany(
        """INSERT INTO user_model_configs(
            provider_id, model_name, force_disable_thinking, reasoning_effort,
            sort_order, created_at, updated_at, capabilities_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            (
                provider_id,
                model["model_name"],
                int(model["force_disable_thinking"]),
                normalize_reasoning_effort(model.get("reasoning_effort")),
                index * 10,
                updated_at,
                updated_at,
                dump_config(model["capabilities"]),
            )
            for index, model in enumerate(model_configs, start=1)
        ),
    )


def _delete_user_model_provider(owner_subject: str, provider_id) -> bool:
    with get_db() as db:
        deleted = db.execute(
            "DELETE FROM user_model_providers WHERE id = ? AND owner_subject = ? RETURNING id",
            (provider_id, owner_subject),
        ).fetchone()
        if deleted:
            drafts().cancel_provider(owner_subject, deleted["id"])
    return deleted is not None


_MODEL_FIELDS = """
    p.id AS provider_id, p.name AS provider_name, p.api_base, p.provider_type, p.config_version, p.credential_id,
    b.id AS binding_id, b.secret_names_json, c.model_name, c.capabilities_json,
    c.force_disable_thinking, c.reasoning_effort
"""
_ENABLED_MODELS = """
    FROM user_model_providers p JOIN user_model_configs c ON c.provider_id = p.id
    LEFT JOIN model_credentials b ON p.credential_id=b.id AND p.id=b.provider_id
        AND p.owner_subject=b.owner_subject AND p.provider_type=b.provider_type
    WHERE p.owner_subject = ? AND p.is_active = 1
"""


def _model_option(row):
    config = _model_config_from_row(row)
    provider_id = row["provider_id"]
    return {
        "id": f"{provider_id}:{int(config['force_disable_thinking'])}:{config['model_name']}",
        "provider_id": provider_id,
        "provider_name": row["provider_name"],
        **config,
    }


def get_enabled_models(owner_subject: str):
    rows = get_db().execute(
        f"SELECT {_MODEL_FIELDS} {_ENABLED_MODELS} "
        "ORDER BY p.name, c.model_name, c.force_disable_thinking, p.updated_at DESC, p.id DESC",
        (owner_subject,),
    )
    return [_model_option(row) for row in rows if not _issue(row)]


def _find_enabled_model(model_id: str, owner_subject: str) -> dict | None:
    provider_id, separator, model_name = model_id.partition(":")
    if not separator or not model_name:
        return None
    flag, colon, suffix = model_name.partition(":")
    disabled = None
    if colon and flag in {"0", "1"}:
        disabled, model_name = int(flag), suffix
    row = (
        get_db()
        .execute(
            f"""SELECT {_MODEL_FIELDS}, p.provider_config_json, p.request_timeout, p.max_input_chars
        {_ENABLED_MODELS} AND p.id=? AND c.model_name=?
        AND (? IS NULL OR c.force_disable_thinking=?)
        ORDER BY c.sort_order, c.id LIMIT 1""",
            (owner_subject, provider_id, model_name, disabled, disabled),
        )
        .fetchone()
    )
    if row is None or str(row["provider_id"]) != provider_id or _issue(row):
        return None
    return {
        **_model_option(row),
        "owner_subject": owner_subject,
        "provider_type": row["provider_type"],
        "config_version": row["config_version"],
        "credential_id": row["credential_id"],
        "provider_config_json": dump_config(row_config(row)),
        "api_base": row["api_base"],
        "request_timeout": row["request_timeout"],
        "max_input_chars": row["max_input_chars"],
    }
