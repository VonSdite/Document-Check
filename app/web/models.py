"""用户与管理入口共用提供商表单、探测预算和归属校验。"""

import time
from functools import wraps
from threading import BoundedSemaphore

from flask import flash, redirect, render_template, request, url_for

from app.identity.service import UserIdentity
from app.infrastructure.config import DEFAULT_WEB_THREADS
from app.infrastructure.network import outbound_network_config
from app.models.client import test_model_connection
from app.models.discovery import ModelDiscoveryError, fetch_models
from app.models.errors import LLMError, LLMRequestCanceled
from app.models.payloads import normalize_reasoning_effort
from app.models.providers.auth import drafts
from app.models.providers.contracts import ErrorCode, ProviderError
from app.models.providers.credentials import (
    credential_hint,
    persistence_issue,
    protect_existing_keys,
)
from app.models.providers.drafts import draft_identifier, provider_draft, reveal_secret
from app.models.providers.registry import registry_for
from app.models.service import (
    _delete_user_model_provider,
    _load_user_model_providers,
    _save_user_model_provider,
)
from app.models.timeouts import MODEL_CONNECT_TIMEOUT
from app.web.auth import _current_user_identity, admin_required
from app.web.common import _form_bool, _task_endpoint
from app.web.constants import MODEL_TEST_TIMEOUT_MAX
from app.web.provider_guides import provider_topic


def _error(exc):
    code = getattr(exc, "code", ErrorCode.PROTOCOL)
    if isinstance(exc, LLMRequestCanceled):
        code = ErrorCode.CANCELED
    response = {"ok": False, "error": str(exc), "code": code}
    if hint := credential_hint(str(exc)):
        response["hint"] = hint
    if getattr(exc, "field", ""):
        response["field"] = exc.field
    return response, 400


def register_models_routes(app):
    registry_for(app)
    with app.app_context():
        protect_existing_keys()
    admin_prefix = app.config["ADMIN_URL"]
    # 探测共用额度，为任务页面和取消请求保留处理线程。
    probe_slots = BoundedSemaphore(
        max(1, app.config.get("WEB_THREADS", DEFAULT_WEB_THREADS) - 1)
    )

    def limit_probes(view):
        @wraps(view)
        def limited():
            identity = _current_user_identity()
            if not probe_slots.acquire(blocking=False):
                return (
                    {
                        "ok": False,
                        "error": "模型连接测试繁忙，请稍后重试。",
                        "code": ErrorCode.RATE_LIMIT,
                    },
                    429,
                    {"Retry-After": "2"},
                )
            started = time.monotonic()
            try:
                data = request.get_json(silent=True)
                if not isinstance(data, dict):
                    raise ProviderError(ErrorCode.CONFIG, "请求数据格式不正确。")
                result = view(identity.subject, data)
                if "provider_type" in data or "draft_id" in data:
                    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                return result
            except (ModelDiscoveryError, LLMError) as exc:
                return _error(exc)
            finally:
                probe_slots.release()

        return limited

    @app.route("/models", methods=["GET", "POST"])
    def user_models():
        return _model_management_response(_current_user_identity(), "user_models")

    @app.post("/models/reveal")
    def user_reveal_model_secret():
        if request.headers.get("X-Requested-With") != "fetch":
            return {"ok": False, "error": "请从模型管理页面查看凭据。"}, 403
        try:
            value = reveal_secret(
                _current_user_identity().subject, request.get_json(silent=True)
            )
        except ProviderError as exc:
            return _error(exc)
        return {"ok": True, "value": value}

    @app.post("/models/fetch")
    @limit_probes
    def user_fetch_models(owner, data):
        network = outbound_network_config()
        draft = provider_draft(
            owner, data, "fetch_models", network=network, timeout_limit=60
        )
        call = draft.call
        call.provider.require("fetch_models")
        if _legacy(data):
            models = fetch_models(
                api_base=call.endpoint(),
                api_key=call.ctx.secret("api_key"),
                request_timeout=draft.request_timeout,
                **network,
            )
            return {"fetched_models": models, "fetched_count": len(models)}
        details = call.probe("fetch_models")
        if call.ctx.provider_type != "openai":
            for detail in details:
                capabilities = {
                    key: value for key, value in detail.items() if key != "id"
                }
                detail["catalog_proof"] = draft.proof(detail["id"], capabilities)
        return {
            "fetched_models": [entry["id"] for entry in details],
            "fetched_count": len(details),
            "model_details": details,
        }

    @app.post("/models/verify")
    @limit_probes
    def user_verify_model_provider(owner, data):
        draft = provider_draft(
            owner,
            data,
            "verify_account",
            network=outbound_network_config(),
            timeout_limit=MODEL_TEST_TIMEOUT_MAX,
        )
        try:
            message = draft.call.probe("verify_account")
        except ProviderError:
            draft.call.cache.state.record(False)
            raise
        draft.call.cache.state.record(True)
        return {"ok": True, "message": message}

    @app.post("/models/warmup")
    @limit_probes
    def user_warmup_model(owner, data):
        draft = _model_probe(owner, data, "warmup_model", outbound_network_config())
        return {"ok": True, "message": draft.call.probe("warmup_model")}

    @app.post("/models/test")
    @limit_probes
    def user_test_model(owner, data):
        network = outbound_network_config()
        draft = _model_probe(owner, data, "test_model", network)
        call = draft.call
        builtin = call.ctx.provider_type == "openai"
        message = test_model_connection(
            api_base=call.endpoint() if builtin else "",
            api_key=call.ctx.secret("api_key") if builtin else "",
            **network,
            request_timeout=min(draft.request_timeout, MODEL_TEST_TIMEOUT_MAX),
            model_name=call.ctx.model_id,
            reasoning_effort=normalize_reasoning_effort(data.get("reasoning_effort")),
            force_disable_thinking=_form_bool(data.get("force_disable_thinking")),
            **({} if _legacy(data) else {"provider_call": call}),
        )
        return {"ok": True, "message": message}

    @app.post("/models/cancel")
    def user_cancel_model_draft():
        owner = _current_user_identity().subject
        data = request.get_json(silent=True)
        try:
            draft_id = draft_identifier(
                data.get("draft_id") if isinstance(data, dict) else None
            )
        except ProviderError as exc:
            return _error(exc)
        drafts().cancel(owner, draft_id)
        return {"ok": True}

    @app.route(f"{admin_prefix}/models", methods=["GET", "POST"])
    @admin_required
    def admin_models():
        return _model_management_response(_current_user_identity(), "admin_models")


def _legacy(data):
    return (
        not {"provider_type", "provider_id", "config", "secrets", "draft_id"}
        & data.keys()
    )


def _model_probe(owner, data, action, network):
    draft = provider_draft(
        owner, data, action, network=network, timeout_limit=MODEL_TEST_TIMEOUT_MAX
    )
    call = draft.call
    call.provider.require(action)
    call.capabilities = draft.check_model(
        {
            **data,
            "model_name": call.ctx.model_id,
            "force_disable_thinking": _form_bool(data.get("force_disable_thinking")),
        }
    )
    return draft


def _model_management_response(identity: UserIdentity, redirect_endpoint: str):
    if request.method == "POST":
        form = request.form.to_dict()
        provider_id = form.get("provider_id")
        try:
            if form.get("action") == "delete":
                saved = _delete_user_model_provider(identity.subject, provider_id)
                message = "模型提供商已删除。"
            else:
                saved = _save_user_model_provider(identity.subject, provider_id, form)
                message = "模型提供商已保存。"
            if not saved:
                raise ProviderError(ErrorCode.CONFIG, "模型提供商不存在。")
        except ProviderError as exc:
            if request.accept_mimetypes.best == "application/json":
                return _error(exc)
            flash(credential_hint(str(exc)) or str(exc), "error")
        else:
            if request.accept_mimetypes.best == "application/json":
                return {"ok": True, "message": message}
            flash(message, "success")
        return redirect(url_for(redirect_endpoint))

    providers = _load_user_model_providers(identity.subject)
    registry = registry_for()
    provider_types = registry.public()
    for item in provider_types:
        if registry.providers[item["id"]].guide:
            item["guide_url"] = url_for(
                _task_endpoint("guide"), topic=provider_topic(item["id"])
            )
    models_by_provider = {
        provider["id"]: sorted(
            provider["models"],
            key=lambda model: (model["model_name"], model["force_disable_thinking"]),
        )
        for provider in providers
    }
    return render_template(
        "user_models.html",
        providers=providers,
        provider_types=provider_types,
        load_failures=registry.failures if redirect_endpoint == "admin_models" else {},
        credential_notice=credential_hint(persistence_issue(identity.subject)),
        models_by_provider=models_by_provider,
        model_connect_timeout=MODEL_CONNECT_TIMEOUT,
        active_nav="models",
    )
