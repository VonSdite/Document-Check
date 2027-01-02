"""同一调用在每次发送前基于通用请求生成提供商请求。"""

import logging
import re
from copy import deepcopy
from dataclasses import replace
from types import MappingProxyType

from app.models.endpoints import check_endpoint
from app.models.errors import LLMRequestCanceled, raise_if_request_canceled
from app.models.providers.auth import AuthState, ScopedCache
from app.models.providers.contracts import (
    AccountStatus,
    BaseProvider,
    ErrorCode,
    ModelRequest,
    ProviderContext,
    ProviderError,
)
from app.models.providers.credentials import Binding, stored_credentials
from app.models.providers.http import ProviderHttp
from app.models.providers.manifest import model_details
from app.models.providers.registry import RegisteredProvider, registry_for

logger = logging.getLogger(__name__)


def _strings(value):
    if isinstance(value, str) and value:
        yield value
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    if isinstance(value, (tuple, list)):
        for item in value:
            yield from _strings(item)


class ProviderCall:
    def __init__(
        self,
        provider: RegisteredProvider,
        *,
        owner,
        provider_id,
        config,
        secrets,
        network,
        timeout,
        action,
        model_id="",
        capabilities=None,
        binding: Binding | None = None,
        draft_id=None,
        state: AuthState | None = None,
        cancel_event=None,
        check_canceled=None,
    ):
        self.provider = provider
        self.binding = binding
        self.secrets = dict(secrets)
        self.capabilities = capabilities or {}
        self.check_canceled = check_canceled
        self.cache = ScopedCache(
            state or AuthState(), binding, timeout, cancel_event, check_canceled
        )
        self.http = ProviderHttp(
            network,
            timeout,
            cancel_event,
            check_canceled,
            sensitive=bool(secrets) or action == "verify_account",
        )
        self.http.classify = self.classify
        self.http.enabled = action != "save"
        self.ctx = ProviderContext(
            provider.manifest.id,
            owner,
            provider_id,
            draft_id,
            provider.manifest.config_version,
            MappingProxyType(dict(config)),
            model_id,
            action,
            0,
            cancel_event,
            lambda name: self.secrets.get(name, ""),
            self.cache,
            self.http,
            self._log,
            self.ensure_auth,
        )
        self.refreshed = False

    def _log(self, event):
        if event in (
            "auth_started",
            "auth_ready",
            "catalog_ready",
            "request_ready",
            "warmup_ready",
        ):
            logger.info(
                "模型提供商 id=%s action=%s event=%s",
                self.ctx.provider_type,
                self.ctx.action,
                event,
            )

    def _safe(self, text, *, model_metadata=False):
        if not isinstance(text, str) or re.search(
            r"[\r\n\x00]|bearer\s|authorization\s*[:=]", text, re.I
        ):
            return False
        public = set(self.ctx.config.values())
        cached = (s for s in _strings(self.cache.state.values) if s not in public)
        for secret in (*self.secrets.values(), *cached):
            # 模型名可能包含与短密码相同的单个字符。
            if (
                secret == text
                or (not model_metadata or len(secret) >= 4)
                and secret in text
            ):
                return False
        return True

    def _public_error(self, error):
        message = str(error)
        if not self._safe(message) or len(message) > 300:
            message = ""
        return ProviderError(
            error.code,
            message,
            field=error.field
            if error.field
            in self.provider.manifest.public_names | self.provider.manifest.secret_names
            else "",
            refresh=error.refresh,
            retryable=error.retryable,
            status_code=error.status_code,
        )

    def invoke(self, method, *args):
        raise_if_request_canceled(self.ctx.cancel_event, self.check_canceled, poll=True)
        try:
            func = getattr(self.provider.implementation, method)
            result = func(self.ctx, *args)
        except ProviderError as exc:
            raise self._public_error(exc) from None
        except LLMRequestCanceled:
            raise
        except (Exception, SystemExit):
            raise_if_request_canceled(
                self.ctx.cancel_event, self.check_canceled, poll=True
            )
            logger.warning(
                "提供商调用失败 id=%s method=%s", self.ctx.provider_type, method
            )
            raise ProviderError(
                ErrorCode.PROTOCOL, "提供商执行失败，请管理员检查扩展和依赖。"
            ) from None
        raise_if_request_canceled(self.ctx.cancel_event, self.check_canceled, poll=True)
        return result

    def normalize(self) -> dict:
        self.http.enabled = False
        try:
            value = self.invoke("validate_config")
            config, _ = self.provider.manifest.validate(value, self.secrets)
            if any(
                isinstance(v, str) and v in self.secrets.values()
                for v in config.values()
            ):
                raise ProviderError(ErrorCode.CONFIG, "公开配置中含有保密字段内容。")
            self.ctx = replace(self.ctx, config=MappingProxyType(config))
            return config
        finally:
            self.http.enabled = self.ctx.action != "save"

    def endpoint(self, *, optional=False):
        endpoint = self.invoke("resolve_endpoint")
        if optional and endpoint in ("", None):
            return ""
        check_endpoint(endpoint, sensitive=bool(self.secrets), public=True)
        if any(
            secret in endpoint for secret in self.secrets.values() if len(secret) >= 6
        ):
            raise ProviderError(ErrorCode.CONFIG, "服务地址仅允许包含公开连接参数。")
        return endpoint

    def ensure_auth(self, *, force=False):
        if not self.http.enabled:
            raise ProviderError(
                ErrorCode.CONFIG, "本地校验使用公开配置，认证地址可在首次请求时解析。"
            )
        self.http.sensitive = True
        previous = self.cache.state.generation
        try:
            result = self.cache.ensure(lambda: self.invoke("refresh_auth"), force=force)
        except ProviderError as error:
            if error.authentication_failed:
                if self.binding:
                    self.binding.record_auth(False)
                else:
                    self.cache.state.record(False)
            # 认证请求自身失败时直接停止。
            error.refresh = False
            error.retryable = False
            raise
        if self.cache.state.generation != previous:
            if self.binding:
                self.binding.record_auth(True)
            else:
                self.cache.state.record(True)
        return result

    def refresh_once(self, error):
        if (
            not isinstance(error, ProviderError)
            or not error.refresh
            or self.refreshed
            or error.status_code == 403
        ):
            return False
        method = getattr(self.provider.implementation, "refresh_auth", None)
        if (
            method is None
            or getattr(method, "__func__", None) is BaseProvider.refresh_auth
        ):
            return False
        self.refreshed = True
        self.ensure_auth(force=True)
        return True

    def classify(self, error):
        if error.status_code == 403:
            return ProviderError(ErrorCode.FORBIDDEN, status_code=403)
        if not callable(getattr(self.provider.implementation, "classify_error", None)):
            return None
        result = self.invoke("classify_error", error)
        if result is None:
            return None
        if not isinstance(result, ProviderError):
            raise ProviderError(ErrorCode.PROTOCOL)
        if error.message and error.message in str(result):
            return ProviderError(
                result.code,
                refresh=result.refresh,
                retryable=result.retryable,
                status_code=error.status_code,
            )
        return self._public_error(result)

    def prepare(self, body, attempt):
        self.ctx = replace(self.ctx, retry_count=attempt - 1)
        request = ModelRequest(
            self.endpoint(optional=True),
            {"Content-Type": "application/json"},
            {
                **deepcopy(body),
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        )
        result = self.invoke("prepare_request", request)
        if (
            not isinstance(result, ModelRequest)
            or result.stream is not True
            or not isinstance(result.body, dict)
            or not isinstance(result.headers, dict)
            or not all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in result.headers.items()
            )
        ):
            raise ProviderError(ErrorCode.PROTOCOL, "提供商应返回有效的流式请求。")
        check_endpoint(result.endpoint, sensitive=self.sensitive(result))
        return result

    def sensitive(self, request):
        return self.http.sensitive or any(
            k.lower() not in {"content-type", "user-agent", "accept"}
            for k in request.headers
        )

    def probe(self, method):
        self.provider.require(method)
        for attempt in range(2):
            self.ctx = replace(self.ctx, retry_count=attempt)
            try:
                if method == "fetch_models":
                    models = self.invoke(method)
                    if not isinstance(models, list):
                        raise ProviderError(ErrorCode.PROTOCOL)
                    entries = {}
                    for model in models:
                        detail = model_details(model)
                        if not self.provider.supports("reasoning_effort"):
                            detail.pop("reasoning_efforts", None)
                        if not self.provider.supports("disable_thinking"):
                            detail.pop("disable_thinking", None)
                        if not all(
                            self._safe(detail.get(k, ""), model_metadata=True)
                            for k in ("id", "display_name")
                        ):
                            raise ProviderError(ErrorCode.PROTOCOL)
                        entries.setdefault(detail["id"], detail)
                    return list(entries.values())
                if method == "verify_account":
                    status = self.invoke(method)
                    if not isinstance(status, AccountStatus):
                        raise ProviderError(ErrorCode.PROTOCOL)
                    label = status.display_name
                    return "账号验证通过" + (
                        f"（{label}）"
                        if label and self._safe(label) and len(label) <= 80
                        else "。"
                    )
                if method == "warmup_model":
                    self.invoke(method, self.ctx.model_id)
                    return "模型已预热。"
                raise ProviderError(ErrorCode.UNSUPPORTED)
            except ProviderError as exc:
                if not self.refresh_once(exc):
                    raise


def bound_call(
    snapshot: dict,
    *,
    network,
    timeout,
    action,
    model_id,
    cancel_event=None,
    check_canceled=None,
):
    provider = registry_for().get(snapshot["provider_type"], snapshot["config_version"])
    binding, secrets = stored_credentials(
        snapshot["owner_subject"],
        snapshot["provider_id"],
        snapshot["provider_type"],
        snapshot["credential_id"],
    )
    config, secrets = provider.manifest.validate(snapshot["config"], secrets)
    return ProviderCall(
        provider,
        owner=binding.owner_subject,
        provider_id=binding.provider_id,
        config=config,
        secrets=secrets,
        network=network,
        timeout=timeout,
        action=action,
        model_id=model_id,
        capabilities=snapshot.get("capabilities"),
        binding=binding,
        cancel_event=cancel_event,
        check_canceled=check_canceled,
    )
