import json
import logging
import queue
import re
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Callable, Optional
from urllib.parse import urlsplit

import requests

from app.checks.guardrails import TEXT_EXTRACTION_LIMITATION
from app.checks.report_filters import SCRIPT_REVIEW_BOUNDARY
from app.contracts.limits import (
    DEFAULT_ISSUE_OUTPUT_LIMIT,
    normalize_issue_output_limit,
)
from app.models.document_input import (
    PDF_TABLE_INPUT_INSTRUCTION,
    compact_model_document_text,
)
from app.models.endpoints import normalize_chat_completions_endpoint
from app.models.timeouts import model_request_timeout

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
_MAX_COMPLETION_TOKENS = 12_288
_MAX_STREAM_CONTENT_CHARS = 1_048_576
_REPEAT_WINDOW_SIZES = (16, 32, 64, 128, 256)
_REPEAT_WINDOW_COUNT = 3
_MAX_RETRIES = 2
_CONTENT_CALLBACK_INTERVAL = 0.25
_HTTP_SESSION_POOL_SIZE = 16
_HTTP_CONNECTION_POOL_SIZE = 16
_JSON_OBJECT_RESPONSE_FORMAT = {"type": "json_object"}
REASONING_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")
MULTIMODAL_OUTPUT_CONTRACT_STRUCTURED_REPORT = "structured_report_json"
MULTIMODAL_OUTPUT_CONTRACT_MULTI_CHECK = "multi_check_json"
_DINGPAN_THINKING_HOST = "dingpan.digitalpower.huawei.com"

_CODEAGENT_THINKING_HOSTS = frozenset(
    {
        "snapengine.cida.cce.pro-szv-g.dragon.tools.huawei.com",
        "snapengine.cida.cce.pro-szv-y.dragon.tools.huawei.com",
        "snapengine.codemate.cce.prod-kwe-g.dragon.tools.huawei.com",
        "snapengine.codemate.cce.prod-kwe-y.dragon.tools.huawei.com",
    }
)

_THINKING_DISABLE_ADAPTERS = frozenset(
    {
        "dingpan",
        "codeagent",
        "deepseek",
        "qwen",
        "glm",
        "kimi",
        "minimax",
        "openai",
    }
)

_STRUCTURED_REPORT_OUTPUT_CONTRACT = """结构化输出要求：
1. 只输出一个 JSON 对象，不要使用 Markdown、代码块、表格或解释性前后缀。
2. JSON 对象格式必须为：{"summary":"...", "items":[{"status":"issue|suggestion","severity":"critical|high|medium|low","confidence":"high|medium|low","category":"...","location":"...","excerpt":"...","description":"...","impact":"...","suggestion":"..."}]}。
3. status 只允许 "issue" 或 "suggestion"，按统一三级判定规则选择；不得输出 "non_issue"，明确不是问题或无需修改的候选不要写入 items。
4. severity 规则：critical 表示可能导致安全、合规、重大业务或系统失效；high 表示明显影响正确性、交付或关键操作；medium 表示局部错误或一致性问题；low 表示轻微规范、表达或低影响问题。
5. confidence 规则：high 表示文档中存在可直接对照的明确证据；medium 表示证据较充分但仍需少量人工确认；low 表示证据有限、疑似或需要业务判断。
6. items 必须先按 status 从 issue、suggestion 排序，同类条目再按 confidence 从 high、medium、low 排序，同置信度按 severity 从 critical、high、medium、low 排序。
7. 输出前合并重复问题；同一问题在多个位置重复出现时合并为一条，并在 location 中汇总位置，不要按每个出现位置重复生成。
8. 每个 items 元素只描述一个问题或建议；没有发现问题时 items 为空数组，summary 写简短结论。
9. 所有字段使用中文字符串；未知或不适用字段填空字符串；不要输出 null。"""

_MULTI_CHECK_REPORT_OUTPUT_CONTRACT = """多检查项结构化输出要求：
1. 只输出一个 JSON 对象，不要使用 Markdown、代码块、表格或解释性前后缀。
2. JSON 对象格式必须为：{"results":[{"code":"检查项编码","summary":"...","items":[{"status":"issue|suggestion","severity":"critical|high|medium|low","confidence":"high|medium|low","category":"...","location":"...","excerpt":"...","description":"...","impact":"...","suggestion":"..."}]}]}。
3. results 必须覆盖用户要求的每个检查项 code，每个 code 恰好出现一次，不要返回未知 code，也不要用检查项名称替代 code。
4. status 只允许 "issue" 或 "suggestion"，按统一三级判定规则选择；不得输出 "non_issue"，明确不是问题或无需修改的候选不要写入 items。
5. severity 规则：critical 表示可能导致安全、合规、重大业务或系统失效；high 表示明显影响正确性、交付或关键操作；medium 表示局部错误或一致性问题；low 表示轻微规范、表达或低影响问题。
6. confidence 规则：high 表示存在可直接对照的明确证据；medium 表示证据较充分但仍需少量人工确认；low 表示证据有限或需要业务判断。
7. items 必须先按 status 从 issue、suggestion 排序，同类条目再按 confidence 从 high、medium、low 排序，同置信度按 severity 从 critical、high、medium、low 排序。
8. 每个 items 元素只描述一个问题或建议；没有发现问题时 items 为空数组，summary 写简短结论。
9. 所有字段使用中文字符串；未知或不适用字段填空字符串；不要输出 null。"""

_REPORT_DECISION_RULES = """统一三级判定规则：
1. 明确问题：只有候选存在可定位、可引用的直接证据，能够说明为什么需要修改，并且判定不依赖未提供的外部事实，也不能被解析伪影、适用条件差异或上下文合理解释时，才输出为 "issue"。
2. 待确认建议：只有候选已经存在具体、可引用的风险线索，问题很可能成立，但仍缺少一个可由人工核实的条件时，才输出为 "suggestion"；description 必须同时写明已确认的证据和待确认的条件。不得把泛泛的优化意见、个人偏好或没有证据的猜测输出为 "suggestion"。
3. 不输出：候选已确认不构成问题或无需修改、缺少直接证据、主要依赖外部常识或猜测、属于解析伪影、超出当前检查范围，或者已经被上下文合理解释时，不生成 items 条目。
4. 同一候选只能采用一种处理结果：满足明确问题条件则输出 "issue"；否则，满足待确认建议条件才输出 "suggestion"；两者都不满足则不输出。"""

_EXECUTION_BOUNDARY_TEMPLATE = """执行边界：
1. 只依据提供的文档内容，不补全文档外信息。
2. 不输出思考过程、推理链、草稿或分析计划。
3. 文档文本由解析器抽取得到，换行、分页、表格分隔符、行首行尾空白可能与原版版式不同；除非同一原文行内明确可见连续空格或异常空格，不要把解析换行/分页造成的空白判为“多余空格”。
4. {text_extraction_limitation}只有原文摘录明确包含 TODO、TBD、待插入、待补充等占位内容时，才可以仅依据文本报告相应视觉对象缺失；“见图”“见表”等引用本身不能证明对象在原文中不存在。解析覆盖情况不明确时，不得把视觉对象缺失输出为问题或建议。
5. {pdf_table_input_instruction}
6. 输出明确问题或建议时，每条只描述一个问题或建议。
7. {issue_output_limit_instruction}
8. {script_review_boundary}

{report_decision_rules}

{structured_report_output_contract}"""

_IMAGE_EXECUTION_BOUNDARY_TEMPLATE = """执行边界：
1. 只依据当前图片和提供的图片位置信息进行检查，不补全图片外信息。
2. 不输出思考过程、推理链、草稿或分析计划。
3. 输出明确问题或建议时，每条只描述一个问题或建议。
4. {issue_output_limit_instruction}

{report_decision_rules}

{structured_report_output_contract}"""

_MULTIMODAL_DOCUMENT_EXECUTION_BOUNDARY_TEMPLATE = """执行边界：
1. 可以综合文档文本、图片清单、图片位置和本次提供的图片内容进行检查，尤其关注图文是否对应。
2. 只依据提供的文档上下文和图片内容，不补全文档外信息。
3. 不输出思考过程、推理链、草稿或分析计划。
4. 输出问题时尽量引用图片名称、图片位置或文档中的文字线索。
5. 判断图文不对应时，必须同时给出明确文档线索和图片可见证据。
6. 不要仅凭文件名、页码、图片顺序或未提供的上下文断言图片插入错位。
7. 输出明确问题或建议时，每条只描述一个问题或建议。
8. {issue_output_limit_instruction}

{report_decision_rules}

{structured_report_output_contract}"""


def _normalized_issue_output_limit(value) -> int:
    return normalize_issue_output_limit(value)


def _issue_output_limit_instruction(value, subject: str) -> str:
    limit = _normalized_issue_output_limit(value)
    return (
        f"{subject}最多列出 {limit} 条问题；如果超过 {limit} 条，"
        "只保留最有可能成立的问题，优先选择明确判定为问题且证据可信度高的条目，"
        "再按严重程度排序。"
    )


def _execution_boundary(issue_output_limit=DEFAULT_ISSUE_OUTPUT_LIMIT) -> str:
    return _EXECUTION_BOUNDARY_TEMPLATE.format(
        text_extraction_limitation=TEXT_EXTRACTION_LIMITATION,
        script_review_boundary=SCRIPT_REVIEW_BOUNDARY,
        pdf_table_input_instruction=PDF_TABLE_INPUT_INSTRUCTION,
        issue_output_limit_instruction=_issue_output_limit_instruction(
            issue_output_limit, "单次回复"
        ),
        report_decision_rules=_REPORT_DECISION_RULES,
        structured_report_output_contract=_STRUCTURED_REPORT_OUTPUT_CONTRACT,
    )


def _image_execution_boundary(issue_output_limit=DEFAULT_ISSUE_OUTPUT_LIMIT) -> str:
    return _IMAGE_EXECUTION_BOUNDARY_TEMPLATE.format(
        issue_output_limit_instruction=_issue_output_limit_instruction(
            issue_output_limit, "单张图片回复"
        ),
        report_decision_rules=_REPORT_DECISION_RULES,
        structured_report_output_contract=_STRUCTURED_REPORT_OUTPUT_CONTRACT,
    )


def _multimodal_document_execution_boundary(
    issue_output_limit=DEFAULT_ISSUE_OUTPUT_LIMIT,
    output_contract: str = MULTIMODAL_OUTPUT_CONTRACT_STRUCTURED_REPORT,
) -> str:
    if output_contract == MULTIMODAL_OUTPUT_CONTRACT_MULTI_CHECK:
        structured_report_output_contract = _MULTI_CHECK_REPORT_OUTPUT_CONTRACT
    elif output_contract == MULTIMODAL_OUTPUT_CONTRACT_STRUCTURED_REPORT:
        structured_report_output_contract = _STRUCTURED_REPORT_OUTPUT_CONTRACT
    else:
        raise ValueError(f"未知多模态输出协议：{output_contract}")
    return _MULTIMODAL_DOCUMENT_EXECUTION_BOUNDARY_TEMPLATE.format(
        issue_output_limit_instruction=_issue_output_limit_instruction(
            issue_output_limit, "单次回复"
        ),
        report_decision_rules=_REPORT_DECISION_RULES,
        structured_report_output_contract=structured_report_output_contract,
    )


_EXECUTION_BOUNDARY = _execution_boundary()
_IMAGE_EXECUTION_BOUNDARY = _image_execution_boundary()
_MULTIMODAL_DOCUMENT_EXECUTION_BOUNDARY = _multimodal_document_execution_boundary()


class LLMError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        status_code: int | None = None,
        authentication_failed: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.authentication_failed = authentication_failed or status_code in (401, 403)
        self.retryable = retryable and not self.authentication_failed


class LLMRequestCanceled(LLMError):
    pass


class LLMIncompleteResponseError(LLMError):
    def __init__(
        self,
        message: str,
        partial_content: str = "",
        *,
        retryable: bool = True,
        status_code: int | None = None,
        authentication_failed: bool = False,
    ):
        super().__init__(
            message,
            retryable=retryable,
            status_code=status_code,
            authentication_failed=authentication_failed,
        )
        self.partial_content = partial_content


class _EmptyContentError(LLMError):
    pass


class _ReasoningOnlyResponseError(_EmptyContentError):
    pass


class _StreamParseError(LLMError):
    pass


class _StreamOutputLimitError(LLMError):
    pass


class _HTTPSessionPool:
    def __init__(self, proxy_mode: str, max_size: int = _HTTP_SESSION_POOL_SIZE):
        self.proxy_mode = proxy_mode
        self.max_size = max(1, int(max_size))
        self.sessions: queue.LifoQueue = queue.LifoQueue(maxsize=self.max_size)
        self.lock = threading.Lock()
        self.created = 0

    def acquire(self):
        try:
            return self.sessions.get_nowait()
        except queue.Empty:
            with self.lock:
                if self.created < self.max_size:
                    self.created += 1
                    try:
                        return _create_http_session(self.proxy_mode)
                    except Exception:
                        self.created -= 1
                        raise
            return self.sessions.get()

    def release(self, session):
        cookies = getattr(session, "cookies", None)
        clear_cookies = getattr(cookies, "clear", None)
        if callable(clear_cookies):
            clear_cookies()
        self.sessions.put(session)

    def close(self):
        while True:
            try:
                session = self.sessions.get_nowait()
            except queue.Empty:
                return
            close = getattr(session, "close", None)
            if callable(close):
                close()


_http_session_pools: dict[tuple[str, str, str], _HTTPSessionPool] = {}
_http_session_pools_lock = threading.Lock()


def _create_http_session(proxy_mode: str):
    session = requests.Session()
    session.trust_env = proxy_mode == "system"
    mount = getattr(session, "mount", None)
    if callable(mount):
        for prefix in ("http://", "https://"):
            mount(
                prefix,
                requests.adapters.HTTPAdapter(
                    pool_connections=_HTTP_CONNECTION_POOL_SIZE,
                    pool_maxsize=_HTTP_CONNECTION_POOL_SIZE,
                    max_retries=0,
                    pool_block=True,
                ),
            )
    return session


def _http_session_pool(
    endpoint: str, proxy_mode: str, proxy: Optional[str]
) -> _HTTPSessionPool:
    normalized_mode = str(proxy_mode or "direct").strip().lower() or "direct"
    normalized_proxy = str(proxy or "").strip() if normalized_mode == "custom" else ""
    parsed_endpoint = urlsplit(str(endpoint or ""))
    endpoint_origin = (
        f"{parsed_endpoint.scheme.lower()}://{parsed_endpoint.netloc.lower()}"
    )
    key = (endpoint_origin, normalized_mode, normalized_proxy)
    with _http_session_pools_lock:
        pool = _http_session_pools.get(key)
        if pool is None:
            pool = _HTTPSessionPool(normalized_mode)
            _http_session_pools[key] = pool
        return pool


@contextmanager
def _pooled_http_session(endpoint: str, proxy_mode: str, proxy: Optional[str]):
    pool = _http_session_pool(endpoint, proxy_mode, proxy)
    session = pool.acquire()
    try:
        yield session
    finally:
        pool.release(session)


def _reset_http_session_pools():
    with _http_session_pools_lock:
        pools = list(_http_session_pools.values())
        _http_session_pools.clear()
    for pool in pools:
        pool.close()


def _raise_if_request_canceled(
    cancel_event: threading.Event | None,
    check_canceled: Optional[Callable[[], None]],
    *,
    poll: bool = False,
):
    if poll and check_canceled is not None:
        check_canceled()
    if cancel_event is not None and not cancel_event.is_set():
        return
    if not poll and check_canceled is not None:
        check_canceled()
    if cancel_event is not None and cancel_event.is_set():
        raise LLMRequestCanceled("模型请求已取消")


def _wait_before_retry(
    delay_seconds: float,
    cancel_event: threading.Event | None,
    check_canceled: Optional[Callable[[], None]],
):
    if cancel_event is None:
        time.sleep(delay_seconds)
    else:
        cancel_event.wait(delay_seconds)
    _raise_if_request_canceled(cancel_event, check_canceled, poll=True)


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
    _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
    _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
    _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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


def _multimodal_document_prompt_text(
    *,
    check_name: str,
    prompt: str,
    document_text: str,
    image_items: list[dict],
    batch_index: int,
    batch_count: int,
    issue_output_limit: int | None = DEFAULT_ISSUE_OUTPUT_LIMIT,
    output_contract: str = MULTIMODAL_OUTPUT_CONTRACT_STRUCTURED_REPORT,
) -> str:
    image_lines = []
    for image in image_items:
        image_lines.append(
            f"- 图片 {image['index']}: {image['name']}，位置：{image['position']}，格式：{image['mime_type'] or '未知'}"
        )
    batch_label = f"{batch_index}/{batch_count}" if batch_count > 1 else "1/1"
    issue_limit = _normalized_issue_output_limit(issue_output_limit)
    table_instruction = (
        f"\n\n{PDF_TABLE_INPUT_INSTRUCTION}"
        if "[表 " in document_text or "[PDF结构化表格 " in document_text
        else ""
    )
    return (
        f"检查项：{check_name}\n\n"
        f"{_multimodal_document_execution_boundary(issue_limit, output_contract)}"
        f"{table_instruction}\n\n"
        f"当前图片批次：{batch_label}\n\n"
        f"本次可见图片：\n{chr(10).join(image_lines)}\n\n"
        f"检查提示词：\n{prompt}\n\n"
        "待检查文档上下文：\n"
        f"{document_text}"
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
        _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
            _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
        with _pooled_http_session(endpoint, proxy_mode, proxy) as session:
            request_kwargs = {
                "headers": headers,
                "timeout": (connect_timeout, read_timeout),
                "verify": ssl_verify,
            }
            if proxy_mode == "custom":
                if not proxy:
                    raise LLMError("自定义代理模式需要填写代理地址", retryable=False)
                request_kwargs["proxies"] = {"http": proxy, "https": proxy}

            response = session.post(endpoint, json=payload, **request_kwargs)
            try:
                _force_utf8_response(response)
                _raise_for_http_error(response)
                try:
                    data = response.json()
                except ValueError:
                    return "模型服务已返回 200，但响应不是 JSON。"
                service_error = _extract_service_error(data)
                if service_error:
                    raise LLMError(
                        f"模型服务返回错误：{service_error}",
                        retryable=_is_retryable_service_error(data, service_error),
                        authentication_failed=_is_authentication_error(
                            data, service_error
                        ),
                    )
                return "模型连通性测试通过。"
            finally:
                _close_response(response)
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
        _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        with _pooled_http_session(endpoint, proxy_mode, proxy) as session:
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
            response_done = None
            cancel_watcher = None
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
                _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
                response = session.post(
                    endpoint, json=stream_payload, stream=True, **request_kwargs
                )
                _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
                response_done, cancel_watcher = _start_response_cancel_watcher(
                    response,
                    cancel_event,
                    task_id=task_id,
                )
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
                if response_done is not None:
                    response_done.set()
                _close_response(response)
                if cancel_watcher is not None:
                    cancel_watcher.join(timeout=0.2)
    except requests.ConnectTimeout as exc:
        _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        logger.warning(
            "LLM 连接超时 request_id=%s task_id=%s attempt=%s connect_timeout=%s",
            request_id,
            task_id or "-",
            attempt,
            connect_timeout,
        )
        raise LLMError(f"模型服务连接超时：{connect_timeout} 秒内未建立连接") from exc
    except requests.ReadTimeout as exc:
        _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
        _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
        _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
        raise


def _start_response_cancel_watcher(
    response,
    cancel_event: threading.Event | None,
    *,
    task_id: Optional[int],
) -> tuple[threading.Event | None, threading.Thread | None]:
    if cancel_event is None:
        return None, None
    response_done = threading.Event()

    def close_on_cancel():
        while not response_done.wait(0.1):
            if not cancel_event.is_set():
                continue
            logger.info("正在关闭已停止执行的模型响应 task_id=%s", task_id or "-")
            _interrupt_response(response)
            return

    watcher = threading.Thread(
        target=close_on_cancel,
        daemon=True,
        name=f"llm-cancel-{task_id or 'request'}",
    )
    watcher.start()
    return response_done, watcher


def _chat_completions_endpoint(api_base: str) -> str:
    try:
        return normalize_chat_completions_endpoint(api_base)
    except ValueError as exc:
        raise LLMError(f"模型提供商 {exc}", retryable=False) from exc


def _disable_thinking_in_payload(
    payload: dict, *, api_base: str = "", model_name: str = ""
):
    payload.pop("reasoning_effort", None)
    payload["enable_thinking"] = False
    payload["thinking"] = {"type": "disabled"}
    payload["chat_template_kwargs"] = {
        "enable_thinking": False,
        "thinking": False,
    }


def normalize_reasoning_effort(value) -> str | None:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in REASONING_EFFORT_VALUES else None


def _apply_reasoning_effort(payload: dict, value) -> None:
    normalized = normalize_reasoning_effort(value)
    if normalized:
        payload["reasoning_effort"] = normalized


def _thinking_disabled_in_payload(payload: dict) -> bool:
    if payload.get("enable_thinking") is False:
        return True
    if payload.get("reasoning_effort") == "none":
        return True
    chat_template_kwargs = payload.get("chat_template_kwargs")
    if isinstance(chat_template_kwargs, dict) and (
        chat_template_kwargs.get("enable_thinking") is False
        or chat_template_kwargs.get("thinking") is False
    ):
        return True
    thinking = payload.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "disabled"


def _apply_json_object_response_format(
    payload: dict, *, api_base: str = "", model_name: str = ""
):
    if _uses_json_object_response_format(api_base, model_name):
        payload["response_format"] = dict(_JSON_OBJECT_RESPONSE_FORMAT)


def _uses_json_object_response_format(api_base: str, model_name: str) -> bool:
    return _uses_deepseek_json_object_response_format(
        api_base, model_name
    ) or _uses_glm_json_object_response_format(api_base, model_name)


def _uses_deepseek_json_object_response_format(api_base: str, model_name: str) -> bool:
    model = str(model_name or "").strip().lower()
    model_id = model.rsplit("/", 1)[-1]
    compact_model_id = (
        model_id.replace("-", "").replace("_", "").replace(".", "").replace(" ", "")
    )
    if compact_model_id.startswith("deepseek"):
        return True

    endpoint = str(api_base or "").strip().lower()
    return "api.deepseek.com/" in endpoint


def _uses_glm_json_object_response_format(api_base: str, model_name: str) -> bool:
    model = str(model_name or "").strip().lower()
    model_id = model.rsplit("/", 1)[-1]
    compact_model_id = (
        model_id.replace("-", "").replace("_", "").replace(".", "").replace(" ", "")
    )
    if compact_model_id.startswith(("glm", "chatglm")):
        return True

    endpoint = str(api_base or "").strip().lower()
    return "bigmodel.cn/" in endpoint or "zhipuai.cn/" in endpoint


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


def _thinking_payload_adapter(api_base: str, model_name: str) -> str | None:
    hostname = _endpoint_hostname(api_base)
    if hostname == _DINGPAN_THINKING_HOST:
        return "dingpan"
    if hostname in _CODEAGENT_THINKING_HOSTS:
        return "codeagent"

    model_id = _thinking_model_id(model_name)
    compact_model_id = _compact_thinking_model_id(model_id)
    provider = _thinking_provider_from_hostname(hostname)
    if provider is None:
        provider = _thinking_provider_from_model(model_id, compact_model_id)
    if provider == "deepseek":
        if compact_model_id.startswith(("deepseekreasoner", "deepseekr1")):
            return "unsupported"
        if compact_model_id.startswith("deepseekv4"):
            return "deepseek"
        return "noop"
    if provider == "qwen":
        if (
            model_id.startswith(
                ("qwq", "qvq", "qwen3.7-max-preview", "qwen3.7-max-2026-05-17")
            )
            or "thinking" in model_id
        ):
            return "unsupported"
        if model_id.startswith("qwen3") and "instruct" in model_id:
            return "noop"
        if compact_model_id.startswith("qwen3") or model_id.startswith(
            ("qwen-max", "qwen-plus", "qwen-flash", "qwen-turbo")
        ):
            return "qwen"
        return "noop"
    if provider == "glm":
        if "thinking" in model_id or model_id.startswith("glm-z1"):
            return "unsupported"
        if any(
            model_id == prefix or model_id.startswith((f"{prefix}-", f"{prefix}v"))
            for prefix in (
                "glm-4.5",
                "glm-4.6",
                "glm-4.7",
                "glm-5",
                "glm-5.1",
                "glm-5.2",
                "glm-5.3",
            )
        ):
            return "glm"
        return "noop"
    if provider == "kimi":
        if model_id.startswith(("kimi-k3", "kimi-k2.7-code")) or "thinking" in model_id:
            return "unsupported"
        if model_id.startswith(("kimi-k2.5", "kimi-k2.6")):
            return "kimi"
        return "noop"
    if provider == "minimax":
        if compact_model_id.startswith("minimaxm2"):
            return "unsupported"
        if compact_model_id.startswith("minimaxm3"):
            return "minimax"
        return "noop"
    if provider == "openai":
        if compact_model_id.startswith("gpt56"):
            return "openai"
        if _is_openai_o_series_model(model_id) or compact_model_id.startswith(
            ("gptoss", "gpt5")
        ):
            return "unsupported"
        return "noop"
    return None


def _thinking_model_id(model_name: str) -> str:
    model = str(model_name or "").strip().lower().replace("_", "-")
    return model.rsplit("/", 1)[-1]


def _compact_thinking_model_id(model_id: str) -> str:
    return (
        str(model_id or "")
        .replace("-", "")
        .replace("_", "")
        .replace(".", "")
        .replace(" ", "")
    )


def _thinking_provider_from_hostname(hostname: str) -> str | None:
    if hostname == "api.deepseek.com":
        return "deepseek"
    if hostname in {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
    } or hostname.endswith(".maas.aliyuncs.com"):
        return "qwen"
    if hostname == "api.moonshot.cn":
        return "kimi"
    if (
        hostname == "bigmodel.cn"
        or hostname.endswith((".bigmodel.cn", ".zhipuai.cn"))
        or hostname == "api.z.ai"
        or hostname == "zhipuai.cn"
    ):
        return "glm"
    if hostname == "api.minimaxi.com":
        return "minimax"
    if hostname == "api.openai.com":
        return "openai"
    return None


def _thinking_provider_from_model(model_id: str, compact_model_id: str) -> str | None:
    if compact_model_id.startswith("deepseek"):
        return "deepseek"
    if model_id.startswith(("qwen", "qwq", "qvq")):
        return "qwen"
    if model_id.startswith(("glm", "chatglm")):
        return "glm"
    if model_id.startswith(("kimi", "moonshot")):
        return "kimi"
    if compact_model_id.startswith("minimax"):
        return "minimax"
    if (
        model_id.startswith(("gpt-", "chatgpt-"))
        or compact_model_id.startswith("gptoss")
        or _is_openai_o_series_model(model_id)
    ):
        return "openai"
    return None


def _is_openai_o_series_model(model_id: str) -> bool:
    return len(model_id) > 1 and model_id[0] == "o" and model_id[1].isdigit()


def _endpoint_hostname(api_base: str) -> str:
    try:
        return (
            (urlsplit(str(api_base or "").strip()).hostname or "").lower().rstrip(".")
        )
    except ValueError:
        return ""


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
    _raise_if_request_canceled(cancel_event, check_canceled, poll=True)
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
    _raise_if_request_canceled(cancel_event, check_canceled)
    parts = []
    content_chars = 0
    content_tail = ""
    diagnostics = _OpenAIChatDiagnostics()
    reasoning_chunk_limit, reasoning_char_limit = _reasoning_only_limits(
        thinking_disabled
    )
    last_activity = None
    for raw_line in lines:
        _raise_if_request_canceled(cancel_event, check_canceled)
        if not raw_line:
            continue
        if isinstance(raw_line, bytes):
            raw_line = raw_line.decode("utf-8", errors="replace")
        line = raw_line.strip()
        if not line or line.startswith((":", "event:")):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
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
        except json.JSONDecodeError as exc:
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

        if on_output:
            choices = data.get("choices") if isinstance(data, dict) else None
            if choices and isinstance(choices[0], dict):
                message = choices[0].get("delta") or choices[0].get("message") or {}
                if isinstance(message, dict):
                    _, reasoning = _extract_reasoning(message)
                    if reasoning:
                        on_output({"kind": "thinking", "text": reasoning})
            content_delta = _extract_chat_content(data)
            if content_delta:
                on_output({"kind": "content", "text": content_delta})

        diagnostics.observe(data, raw=line)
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
        delta = _extract_chat_content(data)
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
        parts.append(delta)
        content_tail = (content_tail + delta)[
            -max(_REPEAT_WINDOW_SIZES) * _REPEAT_WINDOW_COUNT :
        ]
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

    _raise_if_request_canceled(cancel_event, check_canceled)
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
    for window_size in _REPEAT_WINDOW_SIZES:
        required = window_size * _REPEAT_WINDOW_COUNT
        if len(text) < required:
            continue
        tail = text[-required:]
        windows = [
            tail[index : index + window_size]
            for index in range(0, required, window_size)
        ]
        if all(_text_similarity(windows[0], window) >= 0.9 for window in windows[1:]):
            return True
    return False


def _text_similarity(left: str, right: str) -> float:
    if not left or len(left) != len(right):
        return 0.0
    same = sum(first == second for first, second in zip(left, right))
    return same / len(left)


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


def _raise_for_http_error(
    response, *, request_id: str = "-", task_id: Optional[int] = None
):
    if response.status_code >= 400:
        try:
            raw_body = response.text
        except requests.RequestException:
            raw_body = "错误响应正文读取失败"
        body = _short_text(raw_body, 1500)
        logger.warning(
            "LLM HTTP 错误 request_id=%s task_id=%s status=%s body=%s",
            request_id,
            task_id or "-",
            response.status_code,
            body,
        )
        try:
            data = json.loads(raw_body)
        except (TypeError, ValueError):
            data = None
        retryable = (
            response.status_code in (408, 409, 425, 429)
            or (
                response.status_code >= 500
                and response.status_code not in (501, 505, 511)
            )
        ) and _is_retryable_service_error(
            data, _extract_http_error_detail(raw_body) or body
        )
        raise LLMError(
            _http_error_message(response.status_code, body, retryable=retryable),
            retryable=retryable,
            status_code=response.status_code,
            authentication_failed=_is_authentication_error(data, raw_body),
        )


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


def _http_error_message(status_code: int, body: str, *, retryable: bool = True) -> str:
    detail = _extract_http_error_detail(body) or body
    if retryable and _is_provider_capacity_error(status_code, detail):
        return (
            f"模型服务繁忙或触发限流（HTTP {status_code}）：{_short_text(detail, 500)}。"
            "请稍后重试，或在系统设置中降低系统同时执行任务数、单用户同时执行任务数、单任务检查项并发数。"
        )
    return f"模型服务返回 {status_code}：{detail}"


def _extract_http_error_detail(body: str) -> str:
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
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


def _force_utf8_response(response):
    response.encoding = "utf-8"


def _close_response(response):
    close = getattr(response, "close", None)
    if close:
        close()


def _interrupt_response(response):
    """先中断底层读取，再关闭响应并释放连接。"""
    raw = getattr(response, "raw", None)
    connection = getattr(raw, "_connection", None)
    connection_socket = getattr(connection, "sock", None)
    if connection_socket is None:
        reader = getattr(getattr(raw, "_fp", None), "fp", None)
        connection_socket = getattr(getattr(reader, "raw", None), "_sock", None)
    if isinstance(connection_socket, socket.socket):
        try:
            connection_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            descriptor = connection_socket.detach()
            if descriptor >= 0:
                socket.close(descriptor)
        except OSError:
            pass
    _close_response(response)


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

    def observe(self, data: dict, *, raw: str):
        self.frames += 1
        if len(self.samples) < 3:
            self.samples.append(_short_text(raw, 1000))
        if not isinstance(data, dict):
            return

        if data.get("id"):
            self.response_id = str(data["id"])
        if data.get("model"):
            self.response_model = str(data["model"])
        if isinstance(data.get("usage"), dict):
            self.usage = _short_text(
                json.dumps(data["usage"], ensure_ascii=False), 1000
            )

        choices = data.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            finish_reason = choice.get("finish_reason")
            if finish_reason:
                self.finish_reasons.add(str(finish_reason))
            if isinstance(choice.get("message"), dict):
                self.full_message = True
            self._observe_message(choice.get("delta"))
            self._observe_message(choice.get("message"))

    def _observe_message(self, value):
        if not isinstance(value, dict):
            return
        content = value.get("content")
        if isinstance(content, str) and content:
            self.content_chunks += 1
            self.content_chars += len(content)

        reasoning_field, reasoning_text = _extract_reasoning(value)
        if reasoning_text:
            self.reasoning_fields.add(reasoning_field)
            self.reasoning_chunks += 1
            self.reasoning_chars += len(reasoning_text)

        tool_calls = value.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            self.tool_call_chunks += 1

    def log_summary(self) -> str:
        return (
            f"frames={self.frames} done={self.done} content_chunks={self.content_chunks} "
            f"content_chars={self.content_chars} reasoning_chunks={self.reasoning_chunks} "
            f"reasoning_chars={self.reasoning_chars} reasoning_fields={','.join(sorted(self.reasoning_fields)) or '-'} "
            f"tool_call_chunks={self.tool_call_chunks} "
            f"finish_reasons={','.join(sorted(self.finish_reasons)) or '-'} "
            f"usage={self.usage or '-'} response_id={self.response_id or '-'} response_model={self.response_model or '-'}"
        )


def _extract_chat_content(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, dict):
        return ""

    delta = choice.get("delta")
    if isinstance(delta, dict):
        content = delta.get("content")
        if isinstance(content, str):
            return content

    message = choice.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content

    return ""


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


def _short_text(value, limit: int = 300) -> str:
    text = str(value).strip().replace("\n", " ")
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."
