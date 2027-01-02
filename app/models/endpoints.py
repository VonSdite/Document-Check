import re
from urllib.parse import parse_qsl, urlsplit

from app.models.providers.contracts import ErrorCode, ProviderError


def normalize_chat_completions_endpoint(api_base: str) -> str:
    """将服务根地址或 API 基础路径补全为 Chat Completions 请求地址。"""
    endpoint = str(api_base or "").strip()
    error = "API 地址必须是有效的 http:// 或 https:// URL。"
    try:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or any(char.isspace() for char in endpoint)
        ):
            raise ValueError(error)
        # 访问端口属性以校验端口格式和范围。
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(error) from exc

    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1/chat/completions"
    elif path.endswith("/chat/completions"):
        pass
    elif path.endswith("/chat"):
        path += "/completions"
    else:
        path += "/chat/completions"
    return parsed._replace(path=path).geturl()


_SENSITIVE_QUERY = re.compile(
    r"key|token|secret|password|passwd|credential|signature|authorization|bearer|^auth$|^sig$",
    re.I,
)


def check_endpoint(endpoint: str, *, sensitive: bool, public=False):
    try:
        if (
            not isinstance(endpoint, str)
            or "\\" in endpoint
            or any(c.isspace() or ord(c) < 32 for c in endpoint)
        ):
            raise ValueError
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
        ):
            raise ValueError
        _ = parsed.port
        if public and (
            parsed.fragment
            or any(
                _SENSITIVE_QUERY.search(k)
                for k, _ in parse_qsl(parsed.query, keep_blank_values=True)
            )
        ):
            raise ProviderError(
                ErrorCode.CONFIG, "请在保密字段中填写凭据，服务地址仅填写公开参数。"
            )
    except ValueError:
        raise ProviderError(
            ErrorCode.CONFIG, "提供商地址必须是有效的 http:// 或 https:// URL。"
        ) from None
    if sensitive and parsed.scheme != "https":
        raise ProviderError(
            ErrorCode.CONFIG, "携带凭据的模型请求需要受信任的 HTTPS 地址。"
        )
