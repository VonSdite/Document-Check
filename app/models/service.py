import json

from app.models.endpoints import normalize_chat_completions_endpoint
from app.models.payloads import normalize_reasoning_effort
from app.persistence.connection import get_db, now_text

PROVIDER_TIMEOUT_DEFAULT = 600
PROVIDER_TIMEOUT_MIN = 30
PROVIDER_TIMEOUT_MAX = 7200
PROVIDER_INPUT_LIMIT_DEFAULT = 500000
PROVIDER_INPUT_LIMIT_MIN = 5000
PROVIDER_INPUT_LIMIT_MAX = 1000000


def _form_bool(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _provider_connection_data(data: dict, name: str) -> dict | str:
    return _normalize_provider_input(
        {
            "name": name,
            "api_base": data.get("api_base", ""),
            "api_key": data.get("api_key", ""),
            "request_timeout": data.get(
                "request_timeout", str(PROVIDER_TIMEOUT_DEFAULT)
            ),
            "max_input_chars": str(PROVIDER_INPUT_LIMIT_DEFAULT),
            "is_active": True,
            "models": [{"model_name": "placeholder", "force_disable_thinking": False}],
        },
        require_models=False,
    )


def _normalize_provider_input(value: dict, *, require_models: bool) -> dict | str:
    name = str(value.get("name") or "").strip()
    api_base = str(value.get("api_base") or "").strip()
    api_key = str(value.get("api_key") or "").strip()
    if not name or not api_base:
        return "提供商名称和 API 地址不能为空。"
    try:
        api_base = normalize_chat_completions_endpoint(api_base)
    except ValueError as exc:
        return str(exc)
    try:
        request_timeout = int(value.get("request_timeout") or PROVIDER_TIMEOUT_DEFAULT)
    except (TypeError, ValueError, OverflowError):
        return "读取超时必须是整数秒。"
    try:
        max_input_chars = int(
            value.get("max_input_chars") or PROVIDER_INPUT_LIMIT_DEFAULT
        )
    except (TypeError, ValueError, OverflowError):
        return "文本上限必须是整数。"
    if request_timeout < PROVIDER_TIMEOUT_MIN or request_timeout > PROVIDER_TIMEOUT_MAX:
        return f"读取超时需在 {PROVIDER_TIMEOUT_MIN}-{PROVIDER_TIMEOUT_MAX} 秒之间。"
    if (
        max_input_chars < PROVIDER_INPUT_LIMIT_MIN
        or max_input_chars > PROVIDER_INPUT_LIMIT_MAX
    ):
        return f"文本上限需在 {PROVIDER_INPUT_LIMIT_MIN}-{PROVIDER_INPUT_LIMIT_MAX} 字之间。"
    model_configs = value.get("models") or []
    if require_models and not model_configs:
        return "至少需要填写一个模型 ID。"
    return {
        "name": name,
        "api_base": api_base,
        "api_key": api_key,
        "request_timeout": request_timeout,
        "max_input_chars": max_input_chars,
        "is_active": bool(value.get("is_active")),
        "models": model_configs,
    }


def _load_user_model_providers(owner_subject: str) -> list[dict]:
    rows = (
        get_db()
        .execute(
            """
        SELECT *
        FROM user_model_providers
        WHERE owner_subject = ?
        ORDER BY updated_at DESC, id DESC
        """,
            (owner_subject,),
        )
        .fetchall()
    )
    if not rows:
        return []
    configs_by_provider = {}
    for config in get_db().execute(
        """
        SELECT c.provider_id, c.model_name, c.force_disable_thinking, c.reasoning_effort
        FROM user_model_providers p
        JOIN user_model_configs c ON c.provider_id = p.id
        WHERE p.owner_subject = ?
        ORDER BY c.provider_id, c.sort_order, c.id
        """,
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
    }


def _provider_from_row(row, models: list[dict]) -> dict:
    return {
        "id": row["id"],
        "owner_subject": row["owner_subject"],
        "name": row["name"],
        "api_base": row["api_base"],
        "api_key": row["api_key"] or "",
        "request_timeout": row["request_timeout"],
        "max_input_chars": row["max_input_chars"],
        "is_active": bool(row["is_active"]),
        "models": models,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _save_user_model_provider(
    owner_subject: str, provider_id, provider_data: dict
) -> bool:
    """在同一事务内验证归属并保存提供商及其模型。"""
    now = now_text()
    with get_db() as db:
        if provider_id:
            row = db.execute(
                """
                UPDATE user_model_providers
                SET name = ?, api_base = ?, api_key = ?,
                    request_timeout = ?, max_input_chars = ?, is_active = ?, updated_at = ?
                WHERE id = ? AND owner_subject = ? RETURNING id
                """,
                (
                    provider_data["name"],
                    provider_data["api_base"],
                    provider_data["api_key"],
                    provider_data["request_timeout"],
                    provider_data["max_input_chars"],
                    1 if provider_data["is_active"] else 0,
                    now,
                    provider_id,
                    owner_subject,
                ),
            ).fetchone()
            if row is None:
                return False
            saved_provider_id = row["id"]
        else:
            cursor = db.execute(
                """
                INSERT INTO user_model_providers(
                    owner_subject, name, api_base, api_key,
                    request_timeout, max_input_chars, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    owner_subject,
                    provider_data["name"],
                    provider_data["api_base"],
                    provider_data["api_key"],
                    provider_data["request_timeout"],
                    provider_data["max_input_chars"],
                    1 if provider_data["is_active"] else 0,
                    now,
                    now,
                ),
            )
            saved_provider_id = cursor.lastrowid
            if saved_provider_id is None:
                raise RuntimeError("模型提供商保存失败，请稍后重试。")
        _replace_user_model_configs(saved_provider_id, provider_data["models"], now)
    return True


def _replace_user_model_configs(
    provider_id: int, model_configs: list[dict], updated_at: str
):
    db = get_db()
    db.execute("DELETE FROM user_model_configs WHERE provider_id = ?", (provider_id,))
    db.executemany(
        """
        INSERT INTO user_model_configs(
            provider_id, model_name, force_disable_thinking, reasoning_effort,
            sort_order, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            (
                provider_id,
                model["model_name"],
                int(model["force_disable_thinking"]),
                normalize_reasoning_effort(model.get("reasoning_effort")),
                index * 10,
                updated_at,
                updated_at,
            )
            for index, model in enumerate(model_configs, start=1)
        ),
    )


def _delete_user_model_provider(owner_subject: str, provider_id) -> bool:
    with get_db() as db:
        return bool(
            db.execute(
                "DELETE FROM user_model_providers WHERE id = ? AND owner_subject = ?",
                (provider_id, owner_subject),
            ).rowcount
        )


def _parse_model_configs(model_configs_json: str, models_text: str = "") -> list[dict]:
    configs = []
    try:
        value = json.loads(model_configs_json) if model_configs_json else []
    except json.JSONDecodeError:
        value = []

    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                model_name = str(item.get("model_name") or item.get("id") or "").strip()
                force_disable_thinking = _form_bool(
                    item.get("force_disable_thinking", False)
                )
                reasoning_effort = (
                    normalize_reasoning_effort(item.get("reasoning_effort")) or ""
                )
            else:
                model_name = str(item or "").strip()
                force_disable_thinking = False
                reasoning_effort = ""
            configs.append(
                {
                    "model_name": model_name,
                    "force_disable_thinking": force_disable_thinking,
                    "reasoning_effort": reasoning_effort,
                }
            )

    if not configs:
        configs = [
            {
                "model_name": line.strip(),
                "force_disable_thinking": False,
                "reasoning_effort": "",
            }
            for line in str(models_text or "").splitlines()
            if line.strip()
        ]

    result = []
    seen = set()
    for config in configs:
        model_name = str(config.get("model_name") or "").strip()
        force_disable_thinking = bool(config.get("force_disable_thinking"))
        key = (model_name, force_disable_thinking)
        if not model_name or key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "model_name": model_name,
                "force_disable_thinking": force_disable_thinking,
                "reasoning_effort": normalize_reasoning_effort(
                    config.get("reasoning_effort")
                )
                or "",
            }
        )
    return result


def _provider_model_options(provider: dict) -> list[dict]:
    return [
        {
            "model_name": _model_config_name(model_config),
            "force_disable_thinking": _model_config_force_disable_thinking(
                model_config
            ),
            "reasoning_effort": _model_config_reasoning_effort(model_config),
            "enabled": True,
        }
        for model_config in provider["models"]
        if _model_config_name(model_config)
    ]


def _model_config_name(model_config) -> str:
    if isinstance(model_config, dict):
        return str(
            model_config.get("model_name") or model_config.get("id") or ""
        ).strip()
    return str(model_config or "").strip()


def _model_config_force_disable_thinking(model_config) -> bool:
    if not isinstance(model_config, dict):
        return False
    return _form_bool(model_config.get("force_disable_thinking", False))


def _model_config_reasoning_effort(model_config) -> str:
    if not isinstance(model_config, dict):
        return ""
    return normalize_reasoning_effort(model_config.get("reasoning_effort")) or ""


_MODEL_FIELDS = """
    p.id AS provider_id, p.name AS provider_name, c.model_name,
    c.force_disable_thinking, c.reasoning_effort
"""
_ENABLED_MODELS = """
    FROM user_model_providers p JOIN user_model_configs c ON c.provider_id = p.id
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
    return [_model_option(row) for row in rows]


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
            f"""SELECT {_MODEL_FIELDS}, p.api_base, p.api_key, p.request_timeout, p.max_input_chars
        {_ENABLED_MODELS} AND p.id=? AND c.model_name=?
        AND (? IS NULL OR c.force_disable_thinking=?)
        ORDER BY c.sort_order, c.id LIMIT 1""",
            (owner_subject, provider_id, model_name, disabled, disabled),
        )
        .fetchone()
    )
    if row is None or str(row["provider_id"]) != provider_id:
        return None
    return {
        **_model_option(row),
        "api_base": row["api_base"],
        "api_key": row["api_key"] or "",
        "request_timeout": row["request_timeout"],
        "max_input_chars": row["max_input_chars"],
    }
