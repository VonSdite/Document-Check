"""按模型服务响应分类鉴权、容量和协议错误。"""

import json
import logging
import re
from typing import Optional

import requests

from app.models.errors import (
    LLMError,
)
from app.models.providers.contracts import (
    MESSAGES,
    ErrorCode,
    ProviderError,
    UpstreamError,
)

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_EXPIRED_TOKEN = re.compile(
    r"\b(?:(?:access|auth|bearer)[\s_-]*)?token[\s:_-]*(?:(?:is|has|already|been)\s+)*expired\b"
    r"|\bexpired[\s_-]*(?:(?:access|auth|bearer)[\s_-]*)?token\b"
    r"|(?:令牌|token)\s*(?:已(?:经)?)?过期",
    re.I,
)


def _is_json_response_format_unsupported_error(error: Exception) -> bool:
    text = str(error or "").lower()
    if not any(
        marker in text
        for marker in ("response_format", "response format", "json_object", "json mode")
    ):
        return False
    unsupported_markers = (
        "not support",
        "not supported",
        "unsupported",
        "invalid",
        "unrecognized",
        "unknown",
        "not permitted",
        "not allowed",
        "extra inputs are not permitted",
        "不支持",
        "无效",
        "非法",
        "不允许",
        "未识别",
        "未知",
    )
    return any(marker in text for marker in unsupported_markers)


def _is_output_token_limit_unsupported_error(error: Exception) -> bool:
    text = str(error or "").lower()
    if not any(
        marker in text
        for marker in (
            "max_completion_tokens",
            "max completion tokens",
            "max_tokens",
            "max tokens",
        )
    ):
        return False
    unsupported_markers = (
        "not support",
        "not supported",
        "unsupported",
        "invalid",
        "unrecognized",
        "unknown",
        "not permitted",
        "not allowed",
        "extra inputs are not permitted",
        "不支持",
        "无效",
        "非法",
        "不允许",
        "未识别",
        "未知",
    )
    return any(marker in text for marker in unsupported_markers)


def upstream_failure(
    status: int | None, data, raw: str = "", classify=None
) -> ProviderError:
    detail = _extract_service_error(data) or _extract_http_error_detail(raw) or raw
    obj = data if isinstance(data, dict) else {}
    source = obj["error"] if isinstance(obj.get("error"), dict) else obj
    code = str(
        source.get("code") or source.get("errorCode") or source.get("type") or ""
    )
    if classify:
        specific = classify(UpstreamError(status, code, detail, data))
        if specific is not None:
            return specific
    text = f"{code} {detail}".lower()
    compact = re.sub(r"[\s_-]+", "", text)
    retryable = (
        status is None
        or status in (408, 409, 425, 429)
        or status >= 500
        and status not in (501, 505, 511)
    ) and _is_retryable_service_error(data, detail)
    category = ErrorCode.PROTOCOL
    message = ""
    if status == 403 or any(
        x in compact
        for x in (
            "forbidden",
            "permissiondenied",
            "permissionerror",
            "accessdenied",
            "权限不足",
            "无权限",
        )
    ):
        category = ErrorCode.FORBIDDEN
    elif _EXPIRED_TOKEN.search(text):
        category = ErrorCode.EXPIRED
    elif status == 401 or _is_authentication_error(data, detail):
        category = ErrorCode.INVALID
    elif status == 404 or any(
        x in compact
        for x in (
            "modelnotfound",
            "invalidmodel",
            "unknownmodel",
            "modeldoesnotexist",
            "模型不存在",
        )
    ):
        category = ErrorCode.NOT_FOUND
        retryable = False
    elif retryable and _is_provider_capacity_error(status, detail):
        category = ErrorCode.RATE_LIMIT
        message = "模型服务繁忙或触发限流，请稍后重试，或在系统设置中降低系统同时执行任务数、单用户同时执行任务数、单任务检查项并发数。"
    elif status in (408, 504) or "超时" in detail:
        category = ErrorCode.TIMEOUT
        message = "模型调用超时，请稍后重试。"
    elif _is_image_input_unsupported_error(LLMError(detail)):
        message = "当前模型不支持图片输入。"
    elif _is_json_response_format_unsupported_error(LLMError(detail)):
        message = "模型服务不支持 response_format 参数。"
    elif _is_output_token_limit_unsupported_error(LLMError(detail)):
        message = "模型服务不支持 max_completion_tokens 参数。"
    elif status and status >= 500 or "unavailable" in text:
        message = "模型服务暂时不可用，请稍后重试。"
    elif (
        "quota" in text or "balance" in text or "余额不足" in text or "配额不足" in text
    ):
        message = "当前账号额度不足，请核对用量。"
    elif "context" in text or "input too long" in text:
        message = "模型上下文长度受限，请缩短输入或更换模型。"
    prefix = f"模型服务返回 {status}：" if status else ""
    return ProviderError(
        category,
        prefix + (message or MESSAGES[category]),
        retryable=retryable,
        status_code=status,
        refresh=category == ErrorCode.EXPIRED,
    )


def _raise_for_http_error(
    response, *, request_id: str = "-", task_id: Optional[int] = None, classify=None
):
    if response.status_code < 300:
        return
    try:
        raw = response.text
    except requests.RequestException:
        raw = ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        data = None
    failure = upstream_failure(response.status_code, data, raw, classify)
    logger.warning(
        "LLM HTTP 错误 request_id=%s task_id=%s status=%s code=%s",
        request_id,
        task_id or "-",
        response.status_code,
        failure.code,
    )
    raise failure


def _is_image_input_unsupported_error(error: LLMError) -> bool:
    """识别服务明确返回的图片输入能力错误。"""
    text = re.sub(r"[\s_-]+", " ", str(error).lower())
    media = r"(?:images?(?: inputs?)?|image url|vision|multi ?modal(?: inputs?)?)"
    capability_only = r"(?!\s+(?:inputs?\s+)?(?:formats?|types?|sizes?|resolutions?|detail|url|schemes?|encoding))"
    patterns = (
        rf"\b(?:does not|doesn't|do not|cannot|can't) support {media}\b{capability_only}",
        rf"\b{media} (?:is |are )?(?:not supported|unsupported)\b",
        rf"\bunsupported (?:image inputs?|image url|vision|multi ?modal inputs?)\b{capability_only}",
        r"\bimage url\b.{0,60}\bonly supported by\b",
        r"\b(?:unknown variant|invalid content type|unsupported content type)"
        r"\s*:?\s*['\"`]?image url\b",
        r"\bmodel\b[^.;\n]{0,80}\bonly supports? text\b(?!\s+output)",
        r"不支持(?:图片|图像|视觉|多模态)(?:输入|消息|内容)?"
        r"(?![\u4e00-\u9fff]*(?:格式|尺寸|大小|分辨率))",
        r"(?:图片|图像|多模态)输入(?:暂)?不(?:被)?支持",
        r"(?:模型|接口)[^。；\n]{0,40}(?:仅|只)支持(?:纯)?文本(?!输出)",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def _is_retryable_request_error(error: requests.RequestException) -> bool:
    if isinstance(
        error,
        (
            requests.exceptions.InvalidURL,
            requests.exceptions.InvalidSchema,
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidHeader,
            requests.exceptions.URLRequired,
            requests.exceptions.InvalidJSONError,
            requests.exceptions.TooManyRedirects,
        ),
    ):
        return False
    if isinstance(error, requests.exceptions.SSLError):
        text = str(error).lower()
        if any(
            marker in text
            for marker in (
                "certificate verify failed",
                "certificate_verify_failed",
                "hostname mismatch",
            )
        ):
            return False
    return True


def _is_authentication_error(data, detail: str) -> bool:
    codes = {
        "invalidapikey",
        "invalidcredentials",
        "badcredentials",
        "invalidpassword",
        "wrongpassword",
        "badpassword",
        "incorrectpassword",
        "authenticationfailed",
        "authenticationerror",
        "unauthorized",
        "permissiondenied",
        "permissionerror",
        "forbidden",
        "apikeyexpired",
        "expiredapikey",
        "tokenexpired",
        "expiredtoken",
        "accesstokenexpired",
        "expiredaccesstoken",
        "invalidtoken",
    }
    messages = [detail]
    if isinstance(data, dict):
        error = data.get("error")
        sources = [data, error] if isinstance(error, dict) else [data]
        for source in sources:
            for field in ("code", "errorCode", "type"):
                code = re.sub(r"[\s_-]+", "", str(source.get(field) or "")).lower()
                if code in codes:
                    return True
            messages.extend(
                str(source.get(field) or "") for field in ("message", "msg")
            )
    text = "\n".join(messages).lower()
    if re.sub(r"[\s_-]+", "", detail).lower() in codes:
        return True
    if any(
        marker in text
        for marker in (
            "invalid api key",
            "invalid api-key",
            "api key is invalid",
            "incorrect api key",
            "invalid credentials",
            "bad credentials",
            "invalid password",
            "wrong password",
            "incorrect password",
            "invalid username or password",
            "incorrect username or password",
            "密码错误",
            "密码不正确",
            "凭据无效",
            "authentication failed",
            "unauthorized",
            "forbidden",
            "permission denied",
            "access denied",
            "密钥无效",
            "无效的密钥",
            "密钥错误",
            "鉴权失败",
            "认证失败",
            "权限不足",
            "无权限",
        )
    ):
        return True
    credential = r"(?:api[\s_-]*key|(?:access[\s_-]*|auth[\s_-]*|bearer[\s_-]*)?token|credentials?|密钥|令牌|凭证)"
    pattern = (
        rf"{credential}[\s:_-]*(?:(?:is|has|have|are|was|were|been|already)\s+)*"
        rf"(?:expired\b|(?:已(?:经)?)?(?:过期|失效))|\bexpired\s+{credential}"
    )
    return any(re.search(pattern, message.lower()) for message in messages)


def _is_retryable_service_error(data, detail: str) -> bool:
    if _is_authentication_error(data, detail):
        return False
    permanent_codes = {
        code.replace("_", "")
        for code in (
            "invalid_request_error",
            "invalid_request",
            "bad_request",
            "invalid_parameter",
            "invalid_argument",
            "unsupported_parameter",
            "model_not_found",
            "not_found_error",
            "unsupported_model",
            "model_not_supported",
            "context_length_exceeded",
            "insufficient_quota",
            "insufficient_balance",
            "account_deactivated",
            "billing_hard_limit_reached",
            "billing_not_active",
            "content_policy_violation",
            "content_filter",
            "content_filter_error",
        )
    }
    if isinstance(data, dict):
        error = data.get("error")
        sources = [error, data] if isinstance(error, dict) else [data]
        for source in sources:
            for field in ("code", "errorCode", "type"):
                code = (
                    str(source.get(field) or "")
                    .strip()
                    .lower()
                    .replace("-", "")
                    .replace("_", "")
                    .replace(" ", "")
                )
                if code in permanent_codes:
                    return False
    text = detail.lower()
    if text.replace("_", "").replace("-", "").replace(" ", "") in permanent_codes:
        return False
    if "model" in text and "does not exist" in text:
        return False
    permanent_markers = (
        "model not found",
        "model does not exist",
        "does not exist or you do not have access",
        "invalid model",
        "unknown model",
        "unsupported model",
        "invalid parameter",
        "invalid argument",
        "unsupported parameter",
        "unknown parameter",
        "unrecognized request argument",
        "maximum context length",
        "context length exceeded",
        "input too long",
        "request too large",
        "insufficient quota",
        "insufficient balance",
        "exceeded your current quota",
        "account deactivated",
        "content policy violation",
        "模型不存在",
        "模型未找到",
        "不支持的模型",
        "参数无效",
        "参数错误",
        "无效参数",
        "上下文长度超限",
        "输入过长",
        "余额不足",
        "配额不足",
        "账户已停用",
    )
    return not any(marker in text for marker in permanent_markers)


def _extract_http_error_detail(body: str) -> str:
    try:
        data = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return ""
    service_error = _extract_service_error(data)
    if service_error:
        return service_error
    if isinstance(data, dict):
        return _short_text(data.get("message") or data.get("msg") or data)
    return _short_text(data)


def _is_provider_capacity_error(status_code: int, detail: str) -> bool:
    if status_code == 429:
        return True
    text = f"{status_code} {detail}".lower()
    markers = (
        "too many requests",
        "throttled",
        "rate limit",
        "ratelimit",
        "serviceunavailable",
        "service unavailable",
        "capacity",
        "overloaded",
        "限流",
        "频率",
        "请求过多",
        "服务繁忙",
        "容量",
        "过载",
    )
    return any(marker in text for marker in markers)


def _extract_service_error(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if error:
        if isinstance(error, str):
            return _short_text(error)
        if isinstance(error, dict):
            message = (
                error.get("message") or error.get("msg") or error.get("code") or error
            )
            return _short_text(message)
        return _short_text(error)
    if data.get("success") is False:
        message = (
            data.get("message")
            or data.get("msg")
            or data.get("errorCode")
            or data.get("code")
            or data
        )
        return _short_text(message)
    message = data.get("message") or data.get("msg")
    if (
        not data.get("choices")
        and message
        and _is_authentication_error(data, str(message))
    ):
        return _short_text(message)
    return ""


def _short_text(value, limit: int = 300) -> str:
    text = str(value).strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."
