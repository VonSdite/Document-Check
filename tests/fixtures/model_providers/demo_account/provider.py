"""本地 HTTPS 演示服务的账号、目录与请求适配。"""

import os
import time

from app.models.providers.contracts import (
    AccountStatus,
    BaseProvider,
    ErrorCode,
    ModelRequest,
    ProviderContext,
    ProviderError,
    UpstreamError,
)

from .directory import available_models

ORIGIN = os.getenv("DOCUMENTCHECK_DEMO_ORIGIN", "https://127.0.0.1:9347")


class Provider(BaseProvider):
    def validate_config(self, ctx: ProviderContext) -> dict:
        if " " in ctx.config["account"]:
            raise ProviderError(
                ErrorCode.CONFIG, "账号中请使用连续字符。", field="account"
            )
        return dict(ctx.config)

    def refresh_auth(self, ctx: ProviderContext) -> float:
        result = ctx.http.request(
            "POST",
            f"{ORIGIN}/session",
            json={**ctx.config, "password": ctx.secret("password")},
        ).json()
        expires = time.time() + result["ttl"] - 1
        ctx.cache.set("access", result["access_token"], expires_at=expires)
        ctx.cache.set("route", result["route"], expires_at=expires)
        ctx.log("auth_ready")
        return expires

    def verify_account(self, ctx: ProviderContext) -> AccountStatus:
        ctx.ensure_auth()
        return AccountStatus(ctx.config["account"][:1] + "***")

    def _headers(self, ctx):
        ctx.ensure_auth()
        return {"X-Session": ctx.cache.get("access"), "X-Region": ctx.config["region"]}

    def fetch_models(self, ctx):
        response = ctx.http.request(
            "GET", f"{ORIGIN}/catalog", headers=self._headers(ctx)
        )
        return available_models(response.json())

    def resolve_endpoint(self, ctx):
        if ctx.action != "save":
            ctx.ensure_auth()
        route = ctx.cache.get("route")
        return f"{ORIGIN}/chat/{route}" if route else ""

    def prepare_request(self, ctx, request):
        body = request.body
        body.setdefault("routing", []).append(ctx.config["region"])
        return ModelRequest(
            request.endpoint, {**request.headers, **self._headers(ctx)}, body
        )

    def classify_error(self, ctx, error: UpstreamError):
        if error.code == "SESSION_STALE":
            return ProviderError(ErrorCode.EXPIRED, refresh=True)
        if error.code == "BAD_PASSWORD":
            return ProviderError(ErrorCode.INVALID)
        return None
