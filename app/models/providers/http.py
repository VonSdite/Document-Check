"""账号、目录和预热使用宿主管理的连接池与传输期限。"""

import json as jsonlib
import re
from urllib.parse import parse_qsl, urlsplit

import requests

from app.models.errors import raise_if_request_canceled
from app.models.provider_errors import upstream_failure
from app.models.providers.contracts import ErrorCode, HttpResponse, ProviderError
from app.models.session_pool import pooled_http_session
from app.models.timeouts import model_request_timeout
from app.transport.http import record_progress, watch_transfer

_MAX_BYTES = 8 * 1024 * 1024
_SENSITIVE_QUERY = re.compile(
    r"key|token|secret|password|credential|signature|authorization|^sig$", re.I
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


def request_options(network, timeout, *, sensitive):
    options = {
        "verify": True if sensitive else network["ssl_verify"],
        "timeout": model_request_timeout(timeout),
        "allow_redirects": False,
    }
    if network["proxy_mode"] == "custom":
        proxy = network.get("proxy")
        if not proxy:
            raise ProviderError(ErrorCode.CONFIG, "自定义代理模式需要填写代理地址")
        options["proxies"] = {"http": proxy, "https": proxy}
    return options


class ProviderHttp:
    def __init__(self, network, timeout, cancel_event, check_canceled, *, sensitive):
        self.network = network
        self.timeout = min(60, timeout)
        self.cancel_event = cancel_event
        self.check_canceled = check_canceled
        self.sensitive = sensitive
        self.classify = None
        self.enabled = True

    def _check(self):
        raise_if_request_canceled(self.cancel_event, self.check_canceled, poll=True)

    def request(self, method, url, *, headers=None, json=None, data=None):
        if not self.enabled:
            raise ProviderError(ErrorCode.CONFIG, "本地校验和保存阶段仅允许解析配置。")
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise ProviderError(ErrorCode.CONFIG, "提供商请求方法无效。")
        sensitive = self.sensitive or any(
            key.lower() not in {"accept", "content-type", "user-agent"}
            for key in (headers or {})
        )
        check_endpoint(url, sensitive=sensitive)
        kwargs = request_options(self.network, self.timeout, sensitive=sensitive)
        self._check()
        try:
            with (
                pooled_http_session(
                    url,
                    self.network["proxy_mode"],
                    self.network.get("proxy"),
                    kwargs["verify"],
                    timeout=self.timeout,
                    cancel_event=self.cancel_event,
                    check_canceled=self.check_canceled,
                ) as session,
                watch_transfer(self.timeout, self.cancel_event) as transfer,
                session.request(
                    method,
                    url,
                    headers=headers,
                    json=json,
                    data=data,
                    stream=True,
                    **kwargs,
                ) as response,
            ):
                transfer.reading(response)
                self._check()
                body = bytearray()
                for chunk in response.iter_content(65536):
                    self._check()
                    if len(body) + len(chunk) > _MAX_BYTES:
                        raise ProviderError(
                            ErrorCode.PROTOCOL, "提供商响应过大，请缩小目录范围。"
                        )
                    body.extend(chunk)
                    record_progress()
                status = response.status_code
                result = HttpResponse(status, bytes(body), response.headers.copy())
        except requests.Timeout:
            self._check()
            raise ProviderError(ErrorCode.TIMEOUT) from None
        except requests.RequestException:
            self._check()
            raise ProviderError(ErrorCode.NETWORK) from None
        self._check()
        if status >= 300:
            try:
                value = jsonlib.loads(body)
            except (ValueError, RecursionError):
                value = None
            raise upstream_failure(
                status, value, body.decode("utf-8", "replace"), self.classify
            )
        return result
