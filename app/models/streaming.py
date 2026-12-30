"""解析流式响应，跟踪推理和正文进度，识别异常结束。"""

import json
import logging
import threading
from typing import Callable, Optional

from app.models.errors import (
    LLMError,
    LLMIncompleteResponseError,
    raise_if_request_canceled,
)
from app.models.provider_errors import (
    _extract_service_error,
    _is_authentication_error,
    _is_retryable_service_error,
    _raise_for_http_error,
    _short_text,
)
from app.models.transport import (
    _force_utf8_response,
    record_model_progress,
)

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


_REASONING_FIELDS = (
    "reasoning",
    "reasoning_content",
    "reasoning_details",
    "reasoning_text",
    "reasoning_opaque",
)

_REASONING_ONLY_CHUNK_LIMIT = 64_000
_REASONING_ONLY_CHAR_LIMIT = 128_000
_DISABLED_THINKING_REASONING_ONLY_CHUNK_LIMIT = 64
_DISABLED_THINKING_REASONING_ONLY_CHAR_LIMIT = 256

_MAX_STREAM_CONTENT_CHARS = 1_048_576
_REPEAT_WINDOW_SIZES = (16, 32, 64, 128, 256)
_REPEAT_WINDOW_COUNT = 3
_TAIL_LIMIT = max(_REPEAT_WINDOW_SIZES) * _REPEAT_WINDOW_COUNT


class _EmptyContentError(LLMError):
    pass


class _ReasoningOnlyResponseError(_EmptyContentError):
    pass


class _StreamParseError(LLMError):
    pass


class _StreamOutputLimitError(LLMError):
    pass


def _read_stream_response(
    response,
    on_delta: Optional[Callable[[str], None]],
    *,
    request_id: str = "-",
    task_id: Optional[int] = None,
    attempt: Optional[int] = None,
    stream_trace_enabled: bool = False,
    thinking_disabled: bool = False,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
) -> str:
    raise_if_request_canceled(cancel_event, check_canceled, poll=True)
    _force_utf8_response(response)
    _raise_for_http_error(response, request_id=request_id, task_id=task_id)
    if stream_trace_enabled:
        logger.info(
            "LLM 流式定位开始读取 request_id=%s task_id=%s attempt=%s",
            request_id,
            task_id or "-",
            attempt or "-",
        )

    return _read_stream_lines(
        response.iter_lines(decode_unicode=True),
        on_delta,
        request_id=request_id,
        task_id=task_id,
        attempt=attempt,
        stream_trace_enabled=stream_trace_enabled,
        thinking_disabled=thinking_disabled,
        cancel_event=cancel_event,
        check_canceled=check_canceled,
        on_activity=on_activity,
        on_output=on_output,
    )


def _read_stream_lines(
    lines,
    on_delta: Optional[Callable[[str], None]],
    *,
    request_id: str = "-",
    task_id: Optional[int] = None,
    attempt: Optional[int] = None,
    stream_trace_enabled: bool = False,
    thinking_disabled: bool = False,
    cancel_event: threading.Event | None = None,
    check_canceled: Optional[Callable[[], None]] = None,
    on_activity: Optional[Callable[[str, int | None], None]] = None,
    on_output: Optional[Callable[[dict], None]] = None,
) -> str:
    raise_if_request_canceled(cancel_event, check_canceled)
    parts = []
    content_chars = 0
    content_tail = ""
    diagnostics = _OpenAIChatDiagnostics()
    reasoning_chunk_limit, reasoning_char_limit = _reasoning_only_limits(
        thinking_disabled
    )
    last_activity = None
    for raw_line in lines:
        raise_if_request_canceled(cancel_event, check_canceled)
        if not raw_line:
            continue
        if isinstance(raw_line, bytes):
            raw_line = raw_line.decode("utf-8", errors="replace")
        line = raw_line.strip()
        if not line or line.startswith((":", "event:", "id:", "retry:")):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
            if not line:
                continue
        if line == "[DONE]":
            diagnostics.done = True
            if stream_trace_enabled:
                logger.info(
                    "LLM 流式定位收到结束标记 request_id=%s task_id=%s attempt=%s frames=%s",
                    request_id,
                    task_id or "-",
                    attempt or "-",
                    diagnostics.frames,
                )
            break

        try:
            data = json.loads(line)
        except (ValueError, RecursionError) as exc:
            logger.warning(
                "LLM 流式帧不是 JSON request_id=%s task_id=%s frame=%s",
                request_id,
                task_id or "-",
                _short_text(line, 1000),
            )
            raise _StreamParseError(
                f"模型服务返回了非 JSON 流式分片：{_short_text(line)}"
            ) from exc

        service_error = _extract_service_error(data)
        if service_error:
            logger.warning(
                "LLM 流式帧返回错误 request_id=%s task_id=%s error=%s raw=%s",
                request_id,
                task_id or "-",
                service_error,
                _short_text(line, 1000),
            )
            raise LLMError(
                f"模型服务返回错误：{service_error}",
                retryable=_is_retryable_service_error(data, service_error),
                authentication_failed=_is_authentication_error(data, service_error),
            )

        delta, reasoning = diagnostics.observe(data, raw=line)
        if delta or reasoning:
            record_model_progress()
        if on_output and reasoning:
            on_output({"kind": "thinking", "text": reasoning})
        phase = (
            "output"
            if diagnostics.content_chunks
            else "thinking"
            if diagnostics.reasoning_chunks
            else None
        )
        if phase and phase != last_activity:
            last_activity = phase
            if on_activity:
                on_activity(phase, attempt)
        if _reasoning_only_limit_reached(
            diagnostics,
            chunk_limit=reasoning_chunk_limit,
            char_limit=reasoning_char_limit,
        ):
            logger.warning(
                "LLM 流式响应纯 reasoning 超限，提前中止 request_id=%s task_id=%s thinking_disabled=%s "
                "limit_chunks=%s limit_chars=%s %s",
                request_id,
                task_id or "-",
                thinking_disabled,
                reasoning_chunk_limit,
                reasoning_char_limit,
                diagnostics.log_summary(),
            )
            raise _ReasoningOnlyResponseError(
                _reasoning_only_limit_message(
                    diagnostics, thinking_disabled=thinking_disabled
                )
            )
        if stream_trace_enabled:
            logger.info(
                "LLM 流式定位收到响应chunk request_id=%s task_id=%s attempt=%s frame=%s %s raw=%s",
                request_id,
                task_id or "-",
                attempt or "-",
                diagnostics.frames,
                _chat_frame_trace(data),
                _short_text(line, 600),
            )
        if not delta:
            continue
        content_chars += len(delta)
        if content_chars > _MAX_STREAM_CONTENT_CHARS:
            logger.warning(
                "LLM 流式正文超过字符上限，提前中止 request_id=%s task_id=%s attempt=%s chars=%s limit=%s %s",
                request_id,
                task_id or "-",
                attempt or "-",
                content_chars,
                _MAX_STREAM_CONTENT_CHARS,
                diagnostics.log_summary(),
            )
            raise _StreamOutputLimitError(
                f"模型流式正文超过字符上限 {_MAX_STREAM_CONTENT_CHARS}，已提前终止本次请求。"
            )
        if on_output:
            on_output({"kind": "content", "text": delta})
        parts.append(delta)
        content_tail = (content_tail + delta)[-_TAIL_LIMIT:]
        if _repeated_content_tail(content_tail):
            logger.warning(
                "LLM 流式正文疑似重复输出，提前中止 request_id=%s task_id=%s attempt=%s chars=%s %s",
                request_id,
                task_id or "-",
                attempt or "-",
                content_chars,
                diagnostics.log_summary(),
            )
            raise _StreamOutputLimitError(
                "模型流式正文疑似重复输出，已提前终止本次请求。"
            )
        if on_delta:
            on_delta(delta)

    raise_if_request_canceled(cancel_event, check_canceled)
    content = "".join(parts).strip()
    logger.info(
        "LLM 流式响应结束 request_id=%s task_id=%s %s",
        request_id,
        task_id or "-",
        diagnostics.log_summary(),
    )
    if not content:
        logger.warning(
            "LLM 流式响应没有 assistant content request_id=%s task_id=%s samples=%s",
            request_id,
            task_id or "-",
            diagnostics.samples,
        )
        error_type = (
            _ReasoningOnlyResponseError
            if diagnostics.reasoning_chunks
            else _EmptyContentError
        )
        raise error_type(_empty_content_message(diagnostics))
    abnormal_finish_reasons = diagnostics.finish_reasons - {"stop"}
    if abnormal_finish_reasons:
        reasons = ",".join(sorted(abnormal_finish_reasons))
        raise LLMIncompleteResponseError(
            f"模型输出不完整：服务以 finish_reason={reasons} 结束。"
            "已保留部分输出，可重试该检查项。",
            content,
        )
    if (
        not diagnostics.done
        and not diagnostics.finish_reasons
        and not diagnostics.full_message
    ):
        raise LLMIncompleteResponseError(
            "模型输出不完整：未收到正常结束标记，连接已结束。"
            "已保留部分输出，可重试该检查项。",
            content,
        )
    return content


def _repeated_content_tail(text: str) -> bool:
    for size in _REPEAT_WINDOW_SIZES:
        start = len(text) - size * _REPEAT_WINDOW_COUNT
        if start < 0:
            break
        first = text[start : start + size]
        for index in range(start + size, len(text), size):
            if not _matches_window(first, text[index : index + size]):
                break
        else:
            return True
    return False


def _matches_window(left: str, right: str) -> bool:
    """等长窗口允许至多一成字符不同，超过阈值时提前结束。"""
    if left == right:
        return True
    remaining = len(left) // 10
    for a, b in zip(left, right):
        if a != b:
            remaining -= 1
            if remaining < 0:
                return False
    return True


def _reasoning_only_limits(thinking_disabled: bool) -> tuple[int, int]:
    if thinking_disabled:
        return (
            _DISABLED_THINKING_REASONING_ONLY_CHUNK_LIMIT,
            _DISABLED_THINKING_REASONING_ONLY_CHAR_LIMIT,
        )
    return _REASONING_ONLY_CHUNK_LIMIT, _REASONING_ONLY_CHAR_LIMIT


def _reasoning_only_limit_reached(
    diagnostics, *, chunk_limit: int, char_limit: int
) -> bool:
    return diagnostics.content_chunks == 0 and (
        diagnostics.reasoning_chunks >= chunk_limit
        or diagnostics.reasoning_chars >= char_limit
    )


def _reasoning_only_limit_message(
    diagnostics, *, thinking_disabled: bool = False
) -> str:
    fields = ",".join(sorted(diagnostics.reasoning_fields)) or "reasoning"
    prefix = (
        "模型服务忽略了关闭思考设置，持续返回思考过程但没有正文"
        if thinking_disabled
        else "模型服务持续返回思考过程但没有正文"
    )
    return (
        f"{prefix}，已提前终止本次流式响应："
        f"{fields} 字段 {diagnostics.reasoning_chunks} 段/{diagnostics.reasoning_chars} 字。"
    )


class _OpenAIChatDiagnostics:
    def __init__(self):
        self.frames = 0
        self.done = False
        self.content_chunks = 0
        self.content_chars = 0
        self.reasoning_chunks = 0
        self.reasoning_chars = 0
        self.reasoning_fields = set()
        self.tool_call_chunks = 0
        self.finish_reasons = set()
        self.full_message = False
        self.usage = None
        self.response_id = ""
        self.response_model = ""
        self.samples = []

    def observe(self, data: dict, *, raw: str) -> tuple[str, str]:
        self.frames += 1
        if len(self.samples) < 3:
            self.samples.append(_short_text(raw, 1000))
        if not isinstance(data, dict):
            return "", ""

        if data.get("id"):
            self.response_id = str(data["id"])
        if data.get("model"):
            self.response_model = str(data["model"])
        if isinstance(data.get("usage"), dict):
            self.usage = _short_text(
                json.dumps(data["usage"], ensure_ascii=False), 1000
            )

        choices = data.get("choices")
        if choices is None or choices == []:
            return "", ""
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise _StreamParseError("模型服务返回的 choices 结构无效。")
        # 结束状态和输出始终跟随同一个候选答案。
        choice = choices[0]
        reason = choice.get("finish_reason")
        if reason:
            self.finish_reasons.add(str(reason))
        if isinstance(choice.get("message"), dict):
            self.full_message = True
        content = reasoning = ""
        for field in ("delta", "message"):
            message = choice.get(field)
            if not isinstance(message, dict):
                continue
            text = message.get("content")
            if not content and isinstance(text, str) and text:
                self.content_chunks += 1
                self.content_chars += len(text)
                content = text
            if not reasoning:
                reasoning_field, reasoning = _extract_reasoning(message)
                if reasoning:
                    self.reasoning_fields.add(reasoning_field)
                    self.reasoning_chunks += 1
                    self.reasoning_chars += len(reasoning)
            if isinstance(message.get("tool_calls"), list) and message["tool_calls"]:
                self.tool_call_chunks += 1
        return content, reasoning

    def log_summary(self) -> str:
        return (
            f"frames={self.frames} done={self.done} content_chunks={self.content_chunks} "
            f"content_chars={self.content_chars} reasoning_chunks={self.reasoning_chunks} "
            f"reasoning_chars={self.reasoning_chars} reasoning_fields={','.join(sorted(self.reasoning_fields)) or '-'} "
            f"tool_call_chunks={self.tool_call_chunks} "
            f"finish_reasons={','.join(sorted(self.finish_reasons)) or '-'} "
            f"usage={self.usage or '-'} response_id={self.response_id or '-'} response_model={self.response_model or '-'}"
        )


def _extract_reasoning(message: dict) -> tuple[str, str]:
    for field in _REASONING_FIELDS:
        value = message.get(field)
        if isinstance(value, str) and value:
            return field, value
        if isinstance(value, list) and value:
            parts = []
            for part in value:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict):
                    text = part.get("text") or part.get("summary")
                    parts.append(
                        text
                        if isinstance(text, str)
                        else json.dumps(part, ensure_ascii=False)
                    )
                else:
                    parts.append(str(part))
            return field, "".join(parts)
    return "", ""


def _chat_frame_trace(data: dict) -> str:
    if not isinstance(data, dict):
        return f"type={type(data).__name__}"

    parts = []
    if data.get("object"):
        parts.append(f"object={_short_text(data['object'], 80)}")

    choices = data.get("choices")
    if isinstance(choices, list):
        roles = set()
        finish_reasons = set()
        content_chars = 0
        reasoning_chars = 0
        reasoning_fields = set()
        tool_call_chunks = 0
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            finish_reason = choice.get("finish_reason")
            if finish_reason:
                finish_reasons.add(str(finish_reason))
            for message in (choice.get("delta"), choice.get("message")):
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role:
                    roles.add(str(role))
                content = message.get("content")
                if isinstance(content, str):
                    content_chars += len(content)
                reasoning_field, reasoning_text = _extract_reasoning(message)
                if reasoning_text:
                    reasoning_fields.add(reasoning_field)
                    reasoning_chars += len(reasoning_text)
                tool_calls = message.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    tool_call_chunks += 1

        parts.append(f"choices={len(choices)}")
        parts.append(f"content_delta_chars={content_chars}")
        parts.append(f"reasoning_delta_chars={reasoning_chars}")
        if reasoning_fields:
            parts.append(f"reasoning_fields={','.join(sorted(reasoning_fields))}")
        if roles:
            parts.append(f"roles={','.join(sorted(roles))}")
        if finish_reasons:
            parts.append(f"finish_reasons={','.join(sorted(finish_reasons))}")
        if tool_call_chunks:
            parts.append(f"tool_call_chunks={tool_call_chunks}")
    else:
        parts.append("choices=-")

    if isinstance(data.get("usage"), dict):
        parts.append("usage=1")
    return " ".join(parts)


def _empty_content_message(diagnostics: _OpenAIChatDiagnostics) -> str:
    details = [
        "按 OpenAI Chat Completions 结构解析后没有得到 choices[0].delta.content 或 choices[0].message.content"
    ]
    if diagnostics.reasoning_chunks:
        fields = ",".join(sorted(diagnostics.reasoning_fields)) or "reasoning"
        details.append(
            f"服务返回了 {fields} 字段 {diagnostics.reasoning_chunks} 段/{diagnostics.reasoning_chars} 字"
        )
    if diagnostics.tool_call_chunks:
        details.append("服务返回了 tool_calls 而不是文本")
    if diagnostics.finish_reasons:
        details.append(f"finish_reason={','.join(sorted(diagnostics.finish_reasons))}")
    if diagnostics.usage:
        details.append(f"usage={diagnostics.usage}")
    if diagnostics.frames:
        details.append(f"已收到 {diagnostics.frames} 个 JSON 数据帧")
    else:
        details.append("未收到 JSON 数据帧")
    return f"模型服务没有返回可用内容：{'；'.join(details)}"
