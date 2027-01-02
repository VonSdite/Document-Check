"""用单独的工作区参数和目录演示可选能力。"""

import os

from app.models.providers.contracts import BaseProvider, ModelInfo, ModelRequest

ORIGIN = os.getenv("DOCUMENTCHECK_DEMO_ORIGIN", "https://127.0.0.1:9347")


class Provider(BaseProvider):
    def fetch_models(self, ctx):
        rows = ctx.http.request("GET", f"{ORIGIN}/workspaces").json()
        return [ModelInfo(id=row, supports_images=True) for row in rows]

    def resolve_endpoint(self, ctx):
        return f"{ORIGIN}/workspace/chat"

    def prepare_request(self, ctx, request):
        return ModelRequest(
            request.endpoint,
            request.headers,
            {**request.body, "options": dict(ctx.config)},
        )

    def warmup_model(self, ctx, model_id):
        ctx.http.request(
            "POST", f"{ORIGIN}/warmup", json={"model": model_id, **ctx.config}
        )
