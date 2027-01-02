"""按检查类型组织模型请求、重试与回调。"""

import logging
import threading
import time
import uuid
from typing import Callable, Optional

import requests

from app.checks.guardrails import TEXT_EXTRACTION_LIMITATION
from app.checks.report_filters import SCRIPT_REVIEW_BOUNDARY
from app.contracts.limits import (
    DEFAULT_ISSUE_OUTPUT_LIMIT,
)
from app.models.document_input import (
    compact_model_document_text,
)
from app.models.endpoints import normalize_chat_completions_endpoint
from app.models.errors import (
    LLMError,
    LLMIncompleteResponseError,
    LLMRequestCanceled,
    raise_if_request_canceled,
)
from app.models.payloads import (
    _apply_reasoning_effort,
    _disable_thinking_in_payload,
    _thinking_disabled_in_payload,
)
from app.models.prompt_templates import (
    MULTIMODAL_OUTPUT_CONTRACT_STRUCTURED_REPORT,
    _execution_boundary,
    _image_execution_boundary,
    _multimodal_document_prompt_text,
    _normalized_issue_output_limit,
)
from app.models.provider_errors import (
    _extract_service_error,
    _is_authentication_error,
    _is_image_input_unsupported_error,
    _is_json_response_format_unsupported_error,
    _is_output_token_limit_unsupported_error,
    _is_retryable_request_error,
    _is_retryable_service_error,
    _raise_for_http_error,
    _short_text,
)
from app.models.providers.compatibility import (
    _THINKING_DISABLE_ADAPTERS,
    _apply_json_object_response_format,
    _thinking_payload_adapter,
)
from app.models.session_pool import (
    _reset_http_session_pools as _reset_http_session_pools,
)
from app.models.session_pool import pooled_http_session
from app.models.streaming import (
    _MAX_STREAM_CONTENT_CHARS,
    _read_stream_response,
    _ReasoningOnlyResponseError,
    _StreamOutputLimitError,
)
from app.models.timeouts import model_request_timeout
from app.transport.http import close_response, force_utf8_response, watch_transfer

logger = logging.getLogger(__name__)


logger.addHandler(logging.NullHandler())


_MAX_COMPLETION_TOKENS = 12_288
_MAX_RETRIES = 2
_CONTENT_CALLBACK_INTERVAL = 0.25


def _wait_before_retry(
    delay_seconds: float,
    cancel_event: threading.Event | None,
    check_canceled: Optional[Callable[[], None]],
):
    if cancel_event is None:
        time.sleep(delay_seconds)
    else:
        cancel_event.wait(delay_seconds)
    raise_if_request_canceled(cancel_event, check_canceled, poll=True)


def run_rule_analysis(
    *, model: dict, network: dict, instructions: str, content: str
) -> str:
    """复用推理客户端，使用独立的规则分析输出格式。"""
    api_base = model["api_base"]
    name = model["model_name"]
    headers = {"Content-Type": "application/json"}
    if model["api_key"]:
        headers["Authorization"] = f"Bearer {model['api_key']}"
    payload = {
        "model": name,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": content},
        ],
        "temperature": 0,
        "max_completion_tokens": _MAX_COMPLETION_TOKENS,
    }
    _apply_reasoning_effort(payload, model.get("reasoning_effort"))
    _apply_json_object_response_format(payload, api_base=api_base, model_name=name)
    if model["force_disable_thinking"]:
        _disable_thinking_in_payload(payload, api_base=api_base, model_name=name)
    return _run_payload_with_retries(
        endpoint=_chat_completions_endpoint(api_base),
        headers=headers,
        payload=payload,
        proxy_mode=network["proxy_mode"],
        proxy=network["proxy"],
        ssl_verify=network["ssl_verify"],
        request_timeout=model["request_timeout"],
        request_id=uuid.uuid4().hex[:12],
        task_id=None,
        on_delta=None,
        on_content=None,
        stream_trace_enabled=False,
    )


def run_check(
    *,
    api_base: str,
    api_key: Optional[str],
    proxy_mode: str = "direct",
    proxy: Optional[str] = None,
    ssl_verify: bool = False,
    request_timeout: int = 600,
    model_name: str,
    reasoning_effort: str | None = None,
    force_disable_thinking: bool = False,
    check_name: str,
    prompt: str,
    document_text: str,
    issue_output_limit: int | None = DEFAULT_ISSUE_OUTPUT_LIMIT,
    max_completion_tokens: int | None = _MAX_COMPLETION_TOKENS,
    on_delta: Optional[Callable[[str], None]] = None,
    on_content: Optional[Callable[[str], None]] = None,
    task_id: Optional[int] = None,
    stream_trace_enabled: bool = False,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
) -> str:
    raise_if_request_canceled(cancel_event, check_canceled, poll=True)
    document_text = compact_model_document_text(document_text)
    request_id = uuid.uuid4().hex[:12]
    endpoint = _chat_completions_endpoint(api_base)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    issue_limit = _normalized_issue_output_limit(issue_output_limit)
    output_token_limit = (
        None if max_completion_tokens is None else max(1, int(max_completion_tokens))
    )
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是文档智能门禁系统中的审查助手。请严格基于用户提供的文档内容进行检查，"
                    f"输出中文结果。{TEXT_EXTRACTION_LIMITATION}{SCRIPT_REVIEW_BOUNDARY}"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"检查项：{check_name}\n\n"
                    f"{_execution_boundary(issue_limit)}\n\n"
                    f"检查提示词：\n{prompt}\n\n"
                    f"待检查文档：\n{document_text}"
                ),
            },
        ],
        "temperature": 0,
    }
    _apply_reasoning_effort(payload, reasoning_effort)
    if output_token_limit is not None:
        payload["max_completion_tokens"] = output_token_limit
    _apply_json_object_response_format(
        payload, api_base=api_base, model_name=model_name
    )
    if force_disable_thinking:
        _disable_thinking_in_payload(payload, api_base=api_base, model_name=model_name)

    logger.info(
        "LLM 请求开始 request_id=%s task_id=%s endpoint=%s model=%s check=%s proxy_mode=%s ssl_verify=%s connect_timeout=%s read_timeout=%s force_disable_thinking=%s max_completion_tokens=%s stream_char_limit=%s prompt_chars=%s document_chars=%s",
        request_id,
        task_id or "-",
        endpoint,
        model_name,
        check_name,
        proxy_mode,
        ssl_verify,
        *model_request_timeout(request_timeout),
        force_disable_thinking,
        output_token_limit if output_token_limit is not None else "-",
        _MAX_STREAM_CONTENT_CHARS,
        len(prompt),
        len(document_text),
    )

    return _run_payload_with_retries(
        endpoint=endpoint,
        headers=headers,
        payload=payload,
        proxy_mode=proxy_mode,
        proxy=proxy,
        ssl_verify=ssl_verify,
        request_timeout=request_timeout,
        on_delta=on_delta,
        on_content=on_content,
        request_id=request_id,
        task_id=task_id,
        stream_trace_enabled=stream_trace_enabled,
        cancel_event=cancel_event,
        check_canceled=check_canceled,
        on_activity=on_activity,
        on_output=on_output,
    )


def run_image_check(
    *,
    api_base: str,
    api_key: Optional[str],
    proxy_mode: str = "direct",
    proxy: Optional[str] = None,
    ssl_verify: bool = False,
    request_timeout: int = 600,
    model_name: str,
    reasoning_effort: str | None = None,
    force_disable_thinking: bool = False,
    check_name: str,
    prompt: str,
    image_name: str,
    image_position: str,
    image_data_url: str,
    issue_output_limit: int | None = DEFAULT_ISSUE_OUTPUT_LIMIT,
    on_delta: Optional[Callable[[str], None]] = None,
    on_content: Optional[Callable[[str], None]] = None,
    task_id: Optional[int] = None,
    stream_trace_enabled: bool = False,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
) -> str:
    raise_if_request_canceled(cancel_event, check_canceled, poll=True)
    request_id = uuid.uuid4().hex[:12]
    endpoint = _chat_completions_endpoint(api_base)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    image_data_url = str(image_data_url or "").strip()
    if not image_data_url.startswith("data:image/"):
        raise LLMError("图片数据格式无效，无法发送给多模态模型。", retryable=False)

    issue_limit = _normalized_issue_output_limit(issue_output_limit)
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": "你是文档智能门禁系统中的图片审查助手。请严格基于用户提供的图片进行检查，输出中文结果。",
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"检查项：{check_name}\n\n"
                            f"{_image_execution_boundary(issue_limit)}\n\n"
                            f"图片名称：{image_name}\n"
                            f"图片位置：{image_position or '未标注'}\n\n"
                            f"检查提示词：\n{prompt}"
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": image_data_url,
                        },
                    },
                ],
            },
        ],
        "temperature": 0,
        "max_completion_tokens": _MAX_COMPLETION_TOKENS,
    }
    _apply_reasoning_effort(payload, reasoning_effort)
    _apply_json_object_response_format(
        payload, api_base=api_base, model_name=model_name
    )
    if force_disable_thinking:
        _disable_thinking_in_payload(payload, api_base=api_base, model_name=model_name)

    logger.info(
        "LLM 图片请求开始 request_id=%s task_id=%s endpoint=%s model=%s check=%s image=%s position=%s proxy_mode=%s ssl_verify=%s connect_timeout=%s read_timeout=%s force_disable_thinking=%s max_completion_tokens=%s stream_char_limit=%s prompt_chars=%s data_url_chars=%s",
        request_id,
        task_id or "-",
        endpoint,
        model_name,
        check_name,
        image_name,
        image_position or "-",
        proxy_mode,
        ssl_verify,
        *model_request_timeout(request_timeout),
        force_disable_thinking,
        _MAX_COMPLETION_TOKENS,
        _MAX_STREAM_CONTENT_CHARS,
        len(prompt),
        len(image_data_url),
    )

    return _run_payload_with_retries(
        endpoint=endpoint,
        headers=headers,
        payload=payload,
        proxy_mode=proxy_mode,
        proxy=proxy,
        ssl_verify=ssl_verify,
        request_timeout=request_timeout,
        on_delta=on_delta,
        on_content=on_content,
        request_id=request_id,
        task_id=task_id,
        stream_trace_enabled=stream_trace_enabled,
        cancel_event=cancel_event,
        check_canceled=check_canceled,
        on_activity=on_activity,
        on_output=on_output,
        image_input=True,
    )


def run_multimodal_document_check(
    *,
    api_base: str,
    api_key: Optional[str],
    proxy_mode: str = "direct",
    proxy: Optional[str] = None,
    ssl_verify: bool = False,
    request_timeout: int = 600,
    model_name: str,
    reasoning_effort: str | None = None,
    force_disable_thinking: bool = False,
    check_name: str,
    prompt: str,
    document_text: str,
    image_items: list[dict],
    batch_index: int = 1,
    batch_count: int = 1,
    issue_output_limit: int | None = DEFAULT_ISSUE_OUTPUT_LIMIT,
    output_contract: str = MULTIMODAL_OUTPUT_CONTRACT_STRUCTURED_REPORT,
    on_delta: Optional[Callable[[str], None]] = None,
    on_content: Optional[Callable[[str], None]] = None,
    task_id: Optional[int] = None,
    stream_trace_enabled: bool = False,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
) -> str:
    raise_if_request_canceled(cancel_event, check_canceled, poll=True)
    document_text = compact_model_document_text(document_text)
    request_id = uuid.uuid4().hex[:12]
    endpoint = _chat_completions_endpoint(api_base)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    if not image_items:
        raise LLMError("未提供可发送给多模态模型的图片。", retryable=False)
    normalized_images = []
    for index, image in enumerate(image_items, start=1):
        image_data_url = str(image.get("data_url") or "").strip()
        if not image_data_url.startswith("data:image/"):
            raise LLMError("图片数据格式无效，无法发送给多模态模型。", retryable=False)
        normalized_images.append(
            {
                "index": int(image.get("index") or index),
                "name": str(
                    image.get("name") or image.get("filename") or f"image-{index:04d}"
                ),
                "position": str(image.get("position") or "未标注"),
                "mime_type": str(image.get("mime_type") or ""),
                "data_url": image_data_url,
            }
        )

    content: list[dict[str, object]] = [
        {
            "type": "text",
            "text": _multimodal_document_prompt_text(
                check_name=check_name,
                prompt=prompt,
                document_text=document_text,
                image_items=normalized_images,
                batch_index=batch_index,
                batch_count=batch_count,
                issue_output_limit=issue_output_limit,
                output_contract=output_contract,
            ),
        }
    ]
    for image in normalized_images:
        content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": image["data_url"],
                },
            }
        )

    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": "你是文档智能门禁系统中的多模态审查助手。请严格基于用户提供的文档文本和图片内容进行图文联合检查，输出中文结果。",
            },
            {
                "role": "user",
                "content": content,
            },
        ],
        "temperature": 0,
        "max_completion_tokens": _MAX_COMPLETION_TOKENS,
    }
    _apply_reasoning_effort(payload, reasoning_effort)
    _apply_json_object_response_format(
        payload, api_base=api_base, model_name=model_name
    )
    if force_disable_thinking:
        _disable_thinking_in_payload(payload, api_base=api_base, model_name=model_name)

    data_url_chars = sum(len(image["data_url"]) for image in normalized_images)
    logger.info(
        "LLM 图文联合请求开始 request_id=%s task_id=%s endpoint=%s model=%s check=%s batch=%s/%s images=%s proxy_mode=%s ssl_verify=%s connect_timeout=%s read_timeout=%s force_disable_thinking=%s max_completion_tokens=%s stream_char_limit=%s prompt_chars=%s document_chars=%s data_url_chars=%s",
        request_id,
        task_id or "-",
        endpoint,
        model_name,
        check_name,
        batch_index,
        batch_count,
        len(normalized_images),
        proxy_mode,
        ssl_verify,
        *model_request_timeout(request_timeout),
        force_disable_thinking,
        _MAX_COMPLETION_TOKENS,
        _MAX_STREAM_CONTENT_CHARS,
        len(prompt),
        len(document_text),
        data_url_chars,
    )

    return _run_payload_with_retries(
        endpoint=endpoint,
        headers=headers,
        payload=payload,
        proxy_mode=proxy_mode,
        proxy=proxy,
        ssl_verify=ssl_verify,
        request_timeout=request_timeout,
        on_delta=on_delta,
        on_content=on_content,
        request_id=request_id,
        task_id=task_id,
        stream_trace_enabled=stream_trace_enabled,
        cancel_event=cancel_event,
        check_canceled=check_canceled,
        on_activity=on_activity,
        on_output=on_output,
        image_input=True,
    )


def _run_payload_with_retries(
    *,
    endpoint: str,
    headers: dict,
    payload: dict,
    proxy_mode: str,
    proxy: Optional[str],
    ssl_verify: bool,
    request_timeout: int,
    on_delta: Optional[Callable[[str], None]],
    on_content: Optional[Callable[[str], None]],
    request_id: str,
    task_id: Optional[int],
    stream_trace_enabled: bool,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
    image_input: bool = False,
) -> str:
    last_error = None
    last_incomplete_response = None
    active_payload = dict(payload)
    response_format_fallback_used = False
    output_token_fallback_used = False
    attempt = 1
    while attempt <= _MAX_RETRIES + 1:
        raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        attempt_parts = []
        last_content_callback = 0.0
        last_content_snapshot = ""

        def emit_attempt_content(*, force: bool = False):
            nonlocal last_content_callback, last_content_snapshot
            if not on_content:
                return
            now = time.monotonic()
            if not force and now - last_content_callback < _CONTENT_CALLBACK_INTERVAL:
                return
            content = "".join(attempt_parts)
            if content == last_content_snapshot:
                return
            last_content_callback = now
            last_content_snapshot = content
            on_content(content)

        def on_attempt_delta(delta: str):
            attempt_parts.append(delta)
            emit_attempt_content()

        stream_id = uuid.uuid4().hex
        stream_attempt = attempt

        def emit_output(event):
            if on_output:
                on_output(dict(event, stream=stream_id, attempt=stream_attempt))

        try:
            if on_activity:
                on_activity("waiting", attempt)
            emit_output({"kind": "start"})
            content = _run_check_attempt(
                endpoint=endpoint,
                headers=headers,
                payload=active_payload,
                proxy_mode=proxy_mode,
                proxy=proxy,
                ssl_verify=ssl_verify,
                request_timeout=request_timeout,
                on_delta=on_attempt_delta if on_content else None,
                request_id=request_id,
                task_id=task_id,
                attempt=attempt,
                stream_trace_enabled=stream_trace_enabled,
                cancel_event=cancel_event,
                check_canceled=check_canceled,
                on_activity=on_activity,
                on_output=emit_output if on_output else None,
            )
            if on_content and not attempt_parts and content:
                on_content(content)
            elif on_content and content != last_content_snapshot:
                attempt_parts[:] = [content]
                emit_attempt_content(force=True)
            if on_delta:
                on_delta(content)
            return content
        except LLMError as exc:
            raise_if_request_canceled(cancel_event, check_canceled, poll=True)
            last_error = exc
            if isinstance(exc, LLMIncompleteResponseError) and exc.partial_content:
                last_incomplete_response = exc
            if on_content and attempt_parts:
                on_content("")
            if isinstance(exc, (LLMRequestCanceled, _StreamOutputLimitError)):
                raise
            if (
                image_input
                and not exc.authentication_failed
                and _is_image_input_unsupported_error(exc)
            ):
                raise LLMError(
                    "模型选择不匹配：当前模型不支持图片输入，无法执行图片或视频检查。"
                    "任务已终止，不会自动重试。请更换支持图片识别的模型后重新提交。"
                    f"原始错误：{_short_text(str(exc), 500)}",
                    retryable=False,
                    status_code=exc.status_code,
                ) from exc
            if (
                not response_format_fallback_used
                and not exc.authentication_failed
                and exc.status_code in (None, 400, 422)
                and "response_format" in active_payload
                and _is_json_response_format_unsupported_error(exc)
            ):
                active_payload = dict(active_payload)
                active_payload.pop("response_format", None)
                response_format_fallback_used = True
                logger.warning(
                    "LLM JSON 输出模式不被模型服务支持，已降级为提示词约束 JSON request_id=%s task_id=%s attempt=%s error=%s",
                    request_id,
                    task_id or "-",
                    attempt,
                    exc,
                )
                continue
            if (
                not output_token_fallback_used
                and not exc.authentication_failed
                and exc.status_code in (None, 400, 422)
                and "max_completion_tokens" in active_payload
                and _is_output_token_limit_unsupported_error(exc)
            ):
                active_payload = dict(active_payload)
                fallback_token_limit = active_payload.pop("max_completion_tokens")
                active_payload["max_tokens"] = fallback_token_limit
                output_token_fallback_used = True
                logger.warning(
                    "LLM 服务不支持 max_completion_tokens，已降级为 max_tokens request_id=%s task_id=%s attempt=%s error=%s",
                    request_id,
                    task_id or "-",
                    attempt,
                    exc,
                )
                continue
            if not exc.retryable or attempt > _MAX_RETRIES:
                if not exc.retryable:
                    logger.warning(
                        "LLM 请求遇到永久性错误，停止自动重试 request_id=%s task_id=%s attempt=%s error=%s",
                        request_id,
                        task_id or "-",
                        attempt,
                        exc,
                    )
                if last_incomplete_response is not None and not isinstance(
                    exc, LLMIncompleteResponseError
                ):
                    raise LLMIncompleteResponseError(
                        f"模型输出不完整，后续重试失败：{exc}。已保留部分输出，可重试该检查项。",
                        last_incomplete_response.partial_content,
                        retryable=exc.retryable,
                        status_code=exc.status_code,
                        authentication_failed=exc.authentication_failed,
                    ) from exc
                raise
            if (
                isinstance(exc, _ReasoningOnlyResponseError)
                and not _thinking_disabled_in_payload(active_payload)
                and _thinking_payload_adapter(
                    endpoint, str(active_payload.get("model") or "")
                )
                in _THINKING_DISABLE_ADAPTERS
            ):
                active_payload = dict(active_payload)
                _disable_thinking_in_payload(
                    active_payload,
                    api_base=endpoint,
                    model_name=str(active_payload.get("model") or ""),
                )
                logger.warning(
                    "LLM 响应只有 reasoning、没有 assistant content，下一次重试自动关闭思考 "
                    "request_id=%s task_id=%s attempt=%s",
                    request_id,
                    task_id or "-",
                    attempt,
                )
            if on_activity:
                on_activity("retrying", attempt + 1)
            delay_seconds = attempt * 2
            logger.warning(
                "LLM 请求出错，准备重试 request_id=%s task_id=%s attempt=%s/%s delay=%ss error=%s",
                request_id,
                task_id or "-",
                attempt,
                _MAX_RETRIES + 1,
                delay_seconds,
                exc,
            )
            _wait_before_retry(delay_seconds, cancel_event, check_canceled)
            attempt += 1
        finally:
            emit_output({"kind": "end"})
    raise last_error or LLMError("模型服务请求失败")


def test_model_connection(
    *,
    api_base: str,
    api_key: Optional[str],
    proxy_mode: str = "direct",
    proxy: Optional[str] = None,
    ssl_verify: bool = False,
    request_timeout: int = 30,
    model_name: str,
    reasoning_effort: str | None = None,
    force_disable_thinking: bool = False,
) -> str:
    connect_timeout, read_timeout = model_request_timeout(request_timeout)
    endpoint = _chat_completions_endpoint(api_base)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "请只回复 OK。"}],
        "temperature": 0,
        "max_tokens": 16,
    }
    _apply_reasoning_effort(payload, reasoning_effort)
    if force_disable_thinking:
        _disable_thinking_in_payload(payload, api_base=api_base, model_name=model_name)

    try:
        with pooled_http_session(
            endpoint, proxy_mode, proxy, ssl_verify, timeout=connect_timeout
        ) as session:
            request_kwargs = {
                "headers": headers,
                "timeout": (connect_timeout, read_timeout),
                "verify": ssl_verify,
            }
            if proxy_mode == "custom":
                if not proxy:
                    raise LLMError("自定义代理模式需要填写代理地址", retryable=False)
                request_kwargs["proxies"] = {"http": proxy, "https": proxy}

            with watch_transfer(read_timeout):
                response = session.post(endpoint, json=payload, **request_kwargs)
            try:
                force_utf8_response(response)
                _raise_for_http_error(response)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise LLMError(
                        "模型服务响应无法解析，请核对 API 地址和返回格式。",
                        retryable=False,
                    ) from exc
                service_error = _extract_service_error(data)
                if service_error:
                    raise LLMError(
                        f"模型服务返回错误：{service_error}",
                        retryable=_is_retryable_service_error(data, service_error),
                        authentication_failed=_is_authentication_error(
                            data, service_error
                        ),
                    )
                if not isinstance(data, dict) or not isinstance(
                    data.get("choices"), list
                ):
                    raise LLMError(
                        "模型服务未返回有效的对话响应，请核对 API 地址和模型 ID。",
                        retryable=False,
                    )
                return "模型连通性测试通过。"
            finally:
                close_response(response)
    except requests.ConnectTimeout as exc:
        raise LLMError(f"模型服务连接超时：{connect_timeout} 秒内未建立连接") from exc
    except requests.ReadTimeout as exc:
        raise LLMError(
            f"模型服务测试读取超时：连续 {read_timeout} 秒未收到响应数据"
        ) from exc
    except requests.RequestException as exc:
        raise LLMError(
            f"模型服务测试失败：{exc}", retryable=_is_retryable_request_error(exc)
        ) from exc


def _run_check_attempt(
    *,
    endpoint: str,
    headers: dict,
    payload: dict,
    proxy_mode: str,
    proxy: Optional[str],
    ssl_verify: bool,
    request_timeout: int,
    on_delta: Optional[Callable[[str], None]],
    request_id: str,
    task_id: Optional[int],
    attempt: int,
    stream_trace_enabled: bool,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
) -> str:
    connect_timeout, read_timeout = model_request_timeout(request_timeout)
    try:
        raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        with pooled_http_session(
            endpoint,
            proxy_mode,
            proxy,
            ssl_verify,
            timeout=read_timeout,
            cancel_event=cancel_event,
            check_canceled=check_canceled,
        ) as session:
            request_kwargs = {
                "headers": headers,
                "timeout": (connect_timeout, read_timeout),
                "verify": ssl_verify,
            }
            if proxy_mode == "custom":
                if not proxy:
                    raise LLMError("自定义代理模式需要填写代理地址", retryable=False)
                request_kwargs["proxies"] = {"http": proxy, "https": proxy}

            stream_payload = dict(payload)
            stream_payload["stream"] = True
            stream_payload["stream_options"] = {"include_usage": True}
            response = None
            try:
                if stream_trace_enabled:
                    logger.info(
                        "LLM 流式定位请求发送 request_id=%s task_id=%s attempt=%s endpoint=%s connect_timeout=%s read_timeout=%s proxy_mode=%s ssl_verify=%s",
                        request_id,
                        task_id or "-",
                        attempt,
                        endpoint,
                        connect_timeout,
                        read_timeout,
                        proxy_mode,
                        ssl_verify,
                    )
                started_at = time.monotonic()
                raise_if_request_canceled(cancel_event, check_canceled, poll=True)
                with watch_transfer(read_timeout, cancel_event) as transfer:
                    response = session.post(
                        endpoint, json=stream_payload, stream=True, **request_kwargs
                    )
                    raise_if_request_canceled(cancel_event, check_canceled, poll=True)
                    transfer.reading(response)
                    if stream_trace_enabled:
                        headers = getattr(response, "headers", {}) or {}
                        logger.info(
                            "LLM 流式定位响应建立 request_id=%s task_id=%s attempt=%s status=%s content_type=%s elapsed_ms=%s",
                            request_id,
                            task_id or "-",
                            attempt,
                            getattr(response, "status_code", "-"),
                            headers.get("content-type")
                            or headers.get("Content-Type")
                            or "-",
                            int((time.monotonic() - started_at) * 1000),
                        )
                    content = _read_stream_response(
                        response,
                        on_delta,
                        request_id=request_id,
                        task_id=task_id,
                        attempt=attempt,
                        stream_trace_enabled=stream_trace_enabled,
                        thinking_disabled=_thinking_disabled_in_payload(stream_payload),
                        cancel_event=cancel_event,
                        check_canceled=check_canceled,
                        on_activity=on_activity,
                        on_output=on_output,
                    )
                logger.info(
                    "LLM 请求完成 request_id=%s task_id=%s attempt=%s mode=stream output_chars=%s",
                    request_id,
                    task_id or "-",
                    attempt,
                    len(content),
                )
                return content
            finally:
                close_response(response)
    except requests.ConnectTimeout as exc:
        raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        logger.warning(
            "LLM 连接超时 request_id=%s task_id=%s attempt=%s connect_timeout=%s",
            request_id,
            task_id or "-",
            attempt,
            connect_timeout,
        )
        raise LLMError(f"模型服务连接超时：{connect_timeout} 秒内未建立连接") from exc
    except requests.ReadTimeout as exc:
        raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        logger.warning(
            "LLM 读取超时 request_id=%s task_id=%s attempt=%s read_timeout=%s",
            request_id,
            task_id or "-",
            attempt,
            read_timeout,
        )
        raise LLMError(
            f"模型服务读取超时：连续 {read_timeout} 秒未收到响应数据"
        ) from exc
    except requests.RequestException as exc:
        raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        logger.warning(
            "LLM 请求失败 request_id=%s task_id=%s attempt=%s error=%s",
            request_id,
            task_id or "-",
            attempt,
            exc,
        )
        raise LLMError(
            f"模型服务请求失败：{exc}", retryable=_is_retryable_request_error(exc)
        ) from exc
    except Exception:
        raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        raise


def _chat_completions_endpoint(api_base: str) -> str:
    try:
        return normalize_chat_completions_endpoint(api_base)
    except ValueError as exc:
        raise LLMError(f"模型提供商 {exc}", retryable=False) from exc
