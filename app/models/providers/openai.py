"""内置 OpenAI Chat Completions 兼容提供商。"""

from dataclasses import replace

from app.models.endpoints import check_endpoint, normalize_chat_completions_endpoint
from app.models.providers.contracts import (
    BaseProvider,
    ErrorCode,
    ModelInfo,
    ModelRequest,
    ProviderContext,
    ProviderError,
)
from app.models.providers.manifest import CAPABILITIES, Manifest

OPENAI = Manifest(
    "openai",
    "OpenAI 兼容",
    "1.0.0",
    1,
    "",
    {k: k not in {"warmup_model", "verify_account"} for k in CAPABILITIES},
    [
        {"name": "api_base", "type": "text", "label": "API 地址", "required": True},
        {"name": "api_key", "type": "secret", "label": "API Key", "required": False},
    ],
)


def openai_headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


class OpenAIProvider(BaseProvider):
    def validate_config(self, ctx: ProviderContext) -> dict:
        try:
            endpoint = normalize_chat_completions_endpoint(ctx.config["api_base"])
            check_endpoint(endpoint, sensitive=bool(ctx.secret("api_key")), public=True)
            return {"api_base": endpoint}
        except ValueError as exc:
            raise ProviderError(ErrorCode.CONFIG, str(exc), field="api_base") from None

    def resolve_endpoint(self, ctx: ProviderContext) -> str:
        return self.validate_config(ctx)["api_base"]

    def prepare_request(
        self, ctx: ProviderContext, request: ModelRequest
    ) -> ModelRequest:
        return replace(
            request,
            headers={**request.headers, **openai_headers(ctx.secret("api_key"))},
        )

    def fetch_models(self, ctx: ProviderContext) -> list[ModelInfo]:
        from app.models.discovery import (
            _build_model_endpoint_candidates,
            _extract_models_from_payload,
        )

        headers = {
            "Accept": "application/json",
            **openai_headers(ctx.secret("api_key")),
        }
        for url in _build_model_endpoint_candidates(ctx.config["api_base"]):
            try:
                response = ctx.http.request("GET", url, headers=headers)
                models = _extract_models_from_payload(response.json())
                if models:
                    return [ModelInfo(id=name) for name in models]
            except ProviderError as exc:
                if exc.code not in {ErrorCode.NOT_FOUND, ErrorCode.PROTOCOL}:
                    raise
        raise ProviderError(
            ErrorCode.NOT_FOUND, "未获取到模型，请核对地址或手动添加模型 ID。"
        )
