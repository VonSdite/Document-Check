"""提供商请求参数、推理选项和结构化输出能力。"""

REASONING_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")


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
