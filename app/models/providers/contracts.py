"""模型提供商 v1 接口。每个入口实例无状态，每次操作使用独立上下文。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Event
from typing import Any, Protocol

from app.models.errors import LLMError

API_VERSION = 1


class ErrorCode(StrEnum):
    CONFIG = "invalid_config"
    EXPIRED = "auth_expired"
    INVALID = "invalid_credentials"
    FORBIDDEN = "permission_denied"
    NOT_FOUND = "model_not_found"
    RATE_LIMIT = "rate_limited"
    TIMEOUT = "network_timeout"
    NETWORK = "network_error"
    PROTOCOL = "protocol_error"
    UNAVAILABLE = "provider_unavailable"
    BINDING = "binding_invalid"
    VERSION = "config_incompatible"
    UNSUPPORTED = "unsupported_action"
    CANCELED = "canceled"


MESSAGES = {
    ErrorCode.CONFIG: "请核对提供商配置。",
    ErrorCode.EXPIRED: "认证已过期，请重新验证账号后重试。",
    ErrorCode.INVALID: "凭据无效，请检查账号和密钥或密码。",
    ErrorCode.FORBIDDEN: "当前账号无权限，请核对模型授权。",
    ErrorCode.NOT_FOUND: "模型不存在，请核对模型 ID。",
    ErrorCode.RATE_LIMIT: "模型服务繁忙或触发限流，请稍后重试。",
    ErrorCode.TIMEOUT: "模型服务请求超时，请检查网络和超时设置。",
    ErrorCode.NETWORK: "连接模型服务失败，请检查网络、地址及证书。",
    ErrorCode.PROTOCOL: "服务响应格式异常，请检查提供商与接口版本。",
    ErrorCode.UNAVAILABLE: "提供商扩展不可用，请恢复并启用兼容扩展，重启服务后重试。",
    ErrorCode.BINDING: "原提供商的凭据绑定已失效，请核对账号后重新提交任务。",
    ErrorCode.VERSION: "配置版本不兼容，请恢复匹配的扩展并重启服务后重试。",
    ErrorCode.UNSUPPORTED: "提供商未声明此能力，请选择可用操作。",
    ErrorCode.CANCELED: "操作已取消。",
}


class ProviderError(LLMError):
    """仅传入可直接展示的提示，field 为清单中的字段名。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str = "",
        *,
        field: str = "",
        refresh: bool = False,
        retryable: bool = False,
        status_code: int | None = None,
    ):
        self.code = ErrorCode(code)
        self.field = field
        self.refresh = bool(refresh and self.code == ErrorCode.EXPIRED)
        super().__init__(
            message or MESSAGES[self.code],
            status_code=status_code,
            retryable=retryable,
            authentication_failed=self.code
            in {ErrorCode.INVALID, ErrorCode.EXPIRED, ErrorCode.FORBIDDEN},
        )


@dataclass(frozen=True)
class UpstreamError:
    """仅供分类使用的上游错误。"""

    status_code: int | None
    code: str = field(default="", repr=False)
    message: str = field(default="", repr=False)
    body: Any = field(default=None, repr=False)


@dataclass(frozen=True)
class AccountStatus:
    """认证成功后的脱敏标识。失败时抛出 ProviderError。"""

    display_name: str = ""


@dataclass(frozen=True)
class ModelInfo:
    id: str
    display_name: str | None = None
    context_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    supports_images: bool | None = None
    reasoning_efforts: list[str] | None = None
    disable_thinking: bool | None = None


@dataclass(frozen=True, repr=False)
class ModelRequest:
    endpoint: str
    headers: dict[str, str]
    body: dict[str, Any]
    stream: bool = True


@dataclass(frozen=True, repr=False)
class HttpResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str]

    def json(self) -> Any:
        import json

        try:
            return json.loads(self.body)
        except (ValueError, RecursionError):
            raise ProviderError(ErrorCode.PROTOCOL) from None


class HttpClient(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        data: bytes | str | dict | None = None,
    ) -> HttpResponse: ...


class AuthCache(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any, *, expires_at: float) -> None: ...
    def delete(self, key: str) -> None: ...


@dataclass(frozen=True, repr=False)
class ProviderContext:
    provider_type: str
    owner_subject: str
    provider_id: int | None
    draft_id: str | None
    config_version: int
    config: Mapping[str, Any]
    model_id: str
    action: str
    retry_count: int
    cancel_event: Event | None
    secret: Callable[[str], str]
    cache: AuthCache
    http: HttpClient
    log: Callable[[str], None]
    ensure_auth: Callable[[], float]


class BaseProvider:
    """插件可继承本类或实现同签名方法。过期时间使用 Unix 秒。"""

    def validate_config(self, ctx: ProviderContext) -> dict:
        return dict(ctx.config)

    def resolve_endpoint(self, ctx: ProviderContext) -> str:
        raise NotImplementedError

    def prepare_request(
        self, ctx: ProviderContext, request: ModelRequest
    ) -> ModelRequest:
        raise NotImplementedError

    def verify_account(self, ctx: ProviderContext) -> AccountStatus:
        raise ProviderError(ErrorCode.UNSUPPORTED)

    def fetch_models(self, ctx: ProviderContext) -> list[ModelInfo]:
        raise ProviderError(ErrorCode.UNSUPPORTED)

    def warmup_model(self, ctx: ProviderContext, model_id: str) -> None:
        raise ProviderError(ErrorCode.UNSUPPORTED)

    def classify_error(
        self, ctx: ProviderContext, error: UpstreamError
    ) -> ProviderError | None:
        return None

    def refresh_auth(self, ctx: ProviderContext) -> float:
        raise ProviderError(ErrorCode.UNSUPPORTED)
