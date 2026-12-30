"""提供商请求参数、推理选项和结构化输出能力。"""

from urllib.parse import urlsplit

_JSON_OBJECT_RESPONSE_FORMAT = {"type": "json_object"}
REASONING_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")

_DINGPAN_THINKING_HOST = "dingpan.digitalpower.huawei.com"

_CODEAGENT_THINKING_HOSTS = frozenset(
    {
        "snapengine.cida.cce.pro-szv-g.dragon.tools.huawei.com",
        "snapengine.cida.cce.pro-szv-y.dragon.tools.huawei.com",
        "snapengine.codemate.cce.prod-kwe-g.dragon.tools.huawei.com",
        "snapengine.codemate.cce.prod-kwe-y.dragon.tools.huawei.com",
    }
)

_THINKING_DISABLE_ADAPTERS = frozenset(
    {
        "dingpan",
        "codeagent",
        "deepseek",
        "qwen",
        "glm",
        "kimi",
        "minimax",
        "openai",
    }
)


def _disable_thinking_in_payload(
    payload: dict, *, api_base: str = "", model_name: str = ""
):
    payload.pop("reasoning_effort", None)
    payload["enable_thinking"] = False
    payload["thinking"] = {"type": "disabled"}
    payload["chat_template_kwargs"] = {
        "enable_thinking": False,
        "thinking": False,
    }


def normalize_reasoning_effort(value) -> str | None:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in REASONING_EFFORT_VALUES else None


def _apply_reasoning_effort(payload: dict, value) -> None:
    normalized = normalize_reasoning_effort(value)
    if normalized:
        payload["reasoning_effort"] = normalized


def _thinking_disabled_in_payload(payload: dict) -> bool:
    if payload.get("enable_thinking") is False:
        return True
    if payload.get("reasoning_effort") == "none":
        return True
    chat_template_kwargs = payload.get("chat_template_kwargs")
    if isinstance(chat_template_kwargs, dict) and (
        chat_template_kwargs.get("enable_thinking") is False
        or chat_template_kwargs.get("thinking") is False
    ):
        return True
    thinking = payload.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "disabled"


def _apply_json_object_response_format(
    payload: dict, *, api_base: str = "", model_name: str = ""
):
    if _uses_json_object_response_format(api_base, model_name):
        payload["response_format"] = dict(_JSON_OBJECT_RESPONSE_FORMAT)


def _uses_json_object_response_format(api_base: str, model_name: str) -> bool:
    return _uses_deepseek_json_object_response_format(
        api_base, model_name
    ) or _uses_glm_json_object_response_format(api_base, model_name)


def _uses_deepseek_json_object_response_format(api_base: str, model_name: str) -> bool:
    model = str(model_name or "").strip().lower()
    model_id = model.rsplit("/", 1)[-1]
    compact_model_id = (
        model_id.replace("-", "").replace("_", "").replace(".", "").replace(" ", "")
    )
    if compact_model_id.startswith("deepseek"):
        return True

    endpoint = str(api_base or "").strip().lower()
    return "api.deepseek.com/" in endpoint


def _uses_glm_json_object_response_format(api_base: str, model_name: str) -> bool:
    model = str(model_name or "").strip().lower()
    model_id = model.rsplit("/", 1)[-1]
    compact_model_id = (
        model_id.replace("-", "").replace("_", "").replace(".", "").replace(" ", "")
    )
    if compact_model_id.startswith(("glm", "chatglm")):
        return True

    endpoint = str(api_base or "").strip().lower()
    return "bigmodel.cn/" in endpoint or "zhipuai.cn/" in endpoint


def _thinking_payload_adapter(api_base: str, model_name: str) -> str | None:
    hostname = _endpoint_hostname(api_base)
    if hostname == _DINGPAN_THINKING_HOST:
        return "dingpan"
    if hostname in _CODEAGENT_THINKING_HOSTS:
        return "codeagent"

    model_id = _thinking_model_id(model_name)
    compact_model_id = _compact_thinking_model_id(model_id)
    provider = _thinking_provider_from_hostname(hostname)
    if provider is None:
        provider = _thinking_provider_from_model(model_id, compact_model_id)
    if provider == "deepseek":
        if compact_model_id.startswith(("deepseekreasoner", "deepseekr1")):
            return "unsupported"
        if compact_model_id.startswith("deepseekv4"):
            return "deepseek"
        return "noop"
    if provider == "qwen":
        if (
            model_id.startswith(
                ("qwq", "qvq", "qwen3.7-max-preview", "qwen3.7-max-2026-05-17")
            )
            or "thinking" in model_id
        ):
            return "unsupported"
        if model_id.startswith("qwen3") and "instruct" in model_id:
            return "noop"
        if compact_model_id.startswith("qwen3") or model_id.startswith(
            ("qwen-max", "qwen-plus", "qwen-flash", "qwen-turbo")
        ):
            return "qwen"
        return "noop"
    if provider == "glm":
        if "thinking" in model_id or model_id.startswith("glm-z1"):
            return "unsupported"
        if any(
            model_id == prefix or model_id.startswith((f"{prefix}-", f"{prefix}v"))
            for prefix in (
                "glm-4.5",
                "glm-4.6",
                "glm-4.7",
                "glm-5",
                "glm-5.1",
                "glm-5.2",
                "glm-5.3",
            )
        ):
            return "glm"
        return "noop"
    if provider == "kimi":
        if model_id.startswith(("kimi-k3", "kimi-k2.7-code")) or "thinking" in model_id:
            return "unsupported"
        if model_id.startswith(("kimi-k2.5", "kimi-k2.6")):
            return "kimi"
        return "noop"
    if provider == "minimax":
        if compact_model_id.startswith("minimaxm2"):
            return "unsupported"
        if compact_model_id.startswith("minimaxm3"):
            return "minimax"
        return "noop"
    if provider == "openai":
        if compact_model_id.startswith("gpt56"):
            return "openai"
        if _is_openai_o_series_model(model_id) or compact_model_id.startswith(
            ("gptoss", "gpt5")
        ):
            return "unsupported"
        return "noop"
    return None


def _thinking_model_id(model_name: str) -> str:
    model = str(model_name or "").strip().lower().replace("_", "-")
    return model.rsplit("/", 1)[-1]


def _compact_thinking_model_id(model_id: str) -> str:
    return (
        str(model_id or "")
        .replace("-", "")
        .replace("_", "")
        .replace(".", "")
        .replace(" ", "")
    )


def _thinking_provider_from_hostname(hostname: str) -> str | None:
    if hostname == "api.deepseek.com":
        return "deepseek"
    if hostname in {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
    } or hostname.endswith(".maas.aliyuncs.com"):
        return "qwen"
    if hostname == "api.moonshot.cn":
        return "kimi"
    if (
        hostname == "bigmodel.cn"
        or hostname.endswith((".bigmodel.cn", ".zhipuai.cn"))
        or hostname == "api.z.ai"
        or hostname == "zhipuai.cn"
    ):
        return "glm"
    if hostname == "api.minimaxi.com":
        return "minimax"
    if hostname == "api.openai.com":
        return "openai"
    return None


def _thinking_provider_from_model(model_id: str, compact_model_id: str) -> str | None:
    if compact_model_id.startswith("deepseek"):
        return "deepseek"
    if model_id.startswith(("qwen", "qwq", "qvq")):
        return "qwen"
    if model_id.startswith(("glm", "chatglm")):
        return "glm"
    if model_id.startswith(("kimi", "moonshot")):
        return "kimi"
    if compact_model_id.startswith("minimax"):
        return "minimax"
    if (
        model_id.startswith(("gpt-", "chatgpt-"))
        or compact_model_id.startswith("gptoss")
        or _is_openai_o_series_model(model_id)
    ):
        return "openai"
    return None


def _is_openai_o_series_model(model_id: str) -> bool:
    return len(model_id) > 1 and model_id[0] == "o" and model_id[1].isdigit()


def _endpoint_hostname(api_base: str) -> str:
    try:
        return (
            (urlsplit(str(api_base or "").strip()).hostname or "").lower().rstrip(".")
        )
    except ValueError:
        return ""
