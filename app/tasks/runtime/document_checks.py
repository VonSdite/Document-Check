"""共享任务输入与证据索引，每次检查独立持有取消事件、轮次和流式输出状态。"""

import json
import logging

from app.checks.common_terms import COMMON_TERMS_CHECK_CODE, format_common_terms_report
from app.checks.cross_references import build_cross_reference_index
from app.checks.document_release import (
    DOCUMENT_RELEASE_CHECK_CODE,
    build_document_release_report,
)
from app.checks.guardrails import (
    build_pdf_table_evidence_index,
    sanitize_text_check_result,
)
from app.checks.hyperlinks import (
    HYPERLINK_CHECK_CODE,
    build_hyperlink_report,
    format_hyperlink_report,
    hyperlinks_from_meta,
)
from app.checks.report_filters import report_filter_audit, review_filter_scope
from app.checks.sensitive_terms import (
    SENSITIVE_TERMS_CHECK_CODE,
    format_sensitive_terms_report,
)
from app.contracts.limits import normalize_check_rounds
from app.contracts.records import row_value
from app.contracts.task_types import DOCUMENT_TASK_TYPE
from app.infrastructure.network import outbound_network_config
from app.models.errors import LLMError, LLMIncompleteResponseError
from app.models.providers.snapshots import request_binding
from app.persistence.connection import get_db
from app.reporting.items import _result_report_items
from app.tasks.activity import (
    CHECK_CANCELED_MESSAGE,
    CheckCancelEvent,
    finish_check_activity,
    start_check_activity,
    update_check_activity,
    update_check_round_activity,
)
from app.tasks.model_output import ModelOutputRecorder
from app.tasks.runtime.common import _issue_output_limit
from app.tasks.runtime.document_inputs import DocumentInputs
from app.tasks.runtime.document_rounds import run_document_rounds
from app.tasks.runtime.model_requests import TaskModelAccess
from app.tasks.runtime.report_validation import parse_check_report
from app.tasks.runtime.snapshots import StreamSnapshotPolicy, TaskSnapshots
from app.tasks.runtime.state import (
    TaskCanceled,
    _cancel_requested,
    _task_claim_token,
    _task_flag,
)
from app.tasks.runtime.term_checks import (
    _run_common_terms_check,
    _run_sensitive_terms_check,
)

logger = logging.getLogger(__name__)


class DocumentChecks:
    """一个文档任务内复用的只读输入、输出记录器与模型访问状态。"""

    def __init__(
        self,
        app,
        task,
        inputs: DocumentInputs,
        document_text,
        document_meta,
        *,
        snapshots: TaskSnapshots,
        cancel_event,
        stream_trace_enabled,
        model_request,
    ):
        self.app = app
        self.task = task
        self.task_id = task["id"]
        self.token = _task_claim_token(task)
        self.is_document = (
            row_value(task, "task_type") or DOCUMENT_TASK_TYPE
        ) == DOCUMENT_TASK_TYPE
        self.inputs = inputs
        self.meta = document_meta or {}
        self.rounds = (
            normalize_check_rounds(self.meta.get("check_rounds"))
            if self.is_document
            else 1
        )
        self.issue_limit = _issue_output_limit()
        self.snapshots = snapshots
        self.cancel_event = cancel_event
        self.stream_trace_enabled = stream_trace_enabled
        self.request = model_request
        self.output = ModelOutputRecorder(app, self.task_id)
        self.access = TaskModelAccess(self.task_id)
        self.pdf_tables = (
            build_pdf_table_evidence_index(document_text)
            if inputs.model_text is not None
            else None
        )
        self.references = (
            build_cross_reference_index(inputs.scope.ai_text)
            if inputs.model_text is not None and inputs.scope
            else None
        )

    def ensure_active(self):
        if self.cancel_event.is_set() or _cancel_requested(
            get_db(), self.task_id, self.token
        ):
            raise TaskCanceled


class CheckExecution:
    """同一检查项的每次重试都创建独立执行实例。"""

    def __init__(
        self, checks: DocumentChecks, item: dict, event: CheckCancelEvent, previous
    ):
        self.checks = checks
        self.item = item
        self.code = item["code"]
        self.name = item["name"]
        self.event = event
        self.previous = previous or {}
        self.stream = StreamSnapshotPolicy()
        self.review_scope = review_filter_scope(item) if checks.is_document else ""
        self.metadata = {"code": self.code, "name": self.name}
        if event.execution:
            self.metadata["execution"] = event.execution
        if template_code := item.get("template_code") or self.review_scope:
            self.metadata["template_code"] = template_code

    def ensure_active(self):
        self.checks.ensure_active()
        if self.event.is_set():
            raise RuntimeError("本检查项已由用户取消。")

    def run(self, index: int):
        checks = self.checks
        with checks.app.app_context():
            logger.info(
                "任务检查项开始 task_id=%s item=%s index=%s/%s",
                checks.task_id,
                self.name,
                index,
                checks.snapshots.total,
            )
            try:
                if not start_check_activity(checks.task_id, checks.token, self.code):
                    self.event.set()
                self.ensure_active()
                result = self._check()
                self.ensure_active()
            except (LLMError, RuntimeError) as exc:
                if checks.cancel_event.is_set():
                    raise TaskCanceled
                incomplete = isinstance(exc, LLMIncompleteResponseError)
                if incomplete and exc.partial_content:
                    self._save_partial(exc.partial_content, force=True)
                canceled = finish_check_activity(
                    checks.task_id, checks.token, self.code, failed=True
                )
                return self.fail(
                    str(exc).strip() or type(exc).__name__,
                    canceled=canceled,
                    incomplete=incomplete,
                )

            canceled = finish_check_activity(
                checks.task_id,
                checks.token,
                self.code,
                failed=bool(result.get("error")),
            )
            if canceled:
                return self.fail("", canceled=True)
            checks.ensure_active()
            result.update(self.metadata, issue_output_limit=checks.issue_limit)
            if result.get("structured_report") is not None and self.item.get(
                "executor_code"
            ):
                result["executor_code"] = self.item["executor_code"]
            if self.item.get("check_method") == "skill":
                result["check_method"] = "skill"
                result["skill_package"] = self.item.get("skill_package", {})
            result["report_filter"] = self._audit(result)
            completed = checks.snapshots.complete([result])
            checks.snapshots.save(
                get_db(),
                f"已完成 {completed}/{checks.snapshots.total} 个检查项，继续检查中。",
            )
            logger.info(
                "任务检查项完成 task_id=%s item=%s output_chars=%s",
                checks.task_id,
                self.name,
                len(result["result"]),
            )
            return result

    def fail(self, error: str, *, canceled: bool, incomplete=False):
        checks = self.checks
        snapshots = checks.snapshots
        result = dict(
            snapshots.partial_result(self.code)
            or (self.previous if checks.rounds > 1 else {})
        )
        for flag in ("canceled", "output_incomplete", "execution_incomplete"):
            result.pop(flag, None)
        result.update(
            self.metadata,
            error=CHECK_CANCELED_MESSAGE if canceled else error,
            issue_output_limit=checks.issue_limit,
        )
        if canceled:
            result["canceled"] = True
        elif incomplete:
            result["output_incomplete"] = True
        result.setdefault("result", "")
        completed = snapshots.complete([result])
        snapshots.save(
            get_db(),
            f"{self.name}{'已取消' if canceled else '检查失败'}，已结束 {completed}/{snapshots.total} 个检查项，继续检查其他项目。",
        )
        if canceled:
            logger.info(
                "任务检查项已取消，继续其他检查 task_id=%s item=%s",
                checks.task_id,
                self.name,
            )
        else:
            logger.warning(
                "任务检查项失败，继续其他检查 task_id=%s item=%s error=%s",
                checks.task_id,
                self.name,
                error,
            )
        return result

    def _check(self):
        checks = self.checks
        inputs = checks.inputs
        scope = inputs.scope
        code = self.item.get("executor_code", self.code)
        if code == SENSITIVE_TERMS_CHECK_CODE:
            report = _run_sensitive_terms_check(
                checks.app, inputs.term_text, checks.issue_limit
            )
            content, note = format_sensitive_terms_report(report), inputs.term_note
        elif code == COMMON_TERMS_CHECK_CODE:
            report = _run_common_terms_check(
                checks.app, inputs.term_text, checks.issue_limit
            )
            content, note = format_common_terms_report(report), inputs.term_note
        elif code == HYPERLINK_CHECK_CODE:
            links = hyperlinks_from_meta(checks.meta)
            report = build_hyperlink_report(
                scope.hyperlinks(links) if scope else links,
                issue_limit=checks.issue_limit,
                network=outbound_network_config(),
                cancel_event=self.event,
            )
            content, note = (
                format_hyperlink_report(report),
                scope.front_note if scope else "",
            )
        elif code == DOCUMENT_RELEASE_CHECK_CODE:
            report = build_document_release_report(inputs.local_text)
            content, note = json.dumps(report, ensure_ascii=False), ""
        else:
            result = self._check_model()
            if checks.references is not None:
                result["cross_reference_guard"] = 1
            if scope and scope.ai_note:
                result["scope_note"] = scope.ai_note
            return result
        result = {"structured_report": report, "result": content}
        if note:
            result["scope_note"] = note
        return result

    def _audit(self, result):
        return report_filter_audit(
            _result_report_items(result), review_scope=self.review_scope
        )

    def _sanitize(self, raw):
        checks = self.checks
        sanitized, removed = sanitize_text_check_result(
            raw,
            pdf_table_evidence=checks.pdf_tables,
            cross_reference_index=checks.references,
            review_scope=self.review_scope,
        )
        if removed:
            logger.info(
                "报告后处理已过滤条目 task_id=%s item=%s count=%s",
                checks.task_id,
                self.name,
                removed,
            )
        return sanitized

    def _save_partial(self, content: str, *, force=False):
        content = content.strip()
        if not self.stream.should_save(content, force=force):
            return
        self.checks.ensure_active()
        partial = {**self.metadata, "result": content} if content else None
        snapshots = self.checks.snapshots
        if snapshots.update_partial({self.code: partial}):
            summary = (
                f"{self.name}输出不完整，已保留部分结果"
                if force
                else f"正在并发检查：{self.name}"
            )
            snapshots.save(get_db(), summary)

    def _save_round(self, snapshot):
        partial = {
            **snapshot,
            **self.metadata,
            "issue_output_limit": self.checks.issue_limit,
            "item_acceptances": self.previous.get("item_acceptances", {}),
        }
        if self.checks.references is not None:
            partial["cross_reference_guard"] = 1
        partial["report_filter"] = self._audit(partial)
        snapshots = self.checks.snapshots
        snapshots.update_partial({self.code: partial})
        snapshots.save(
            get_db(), f"{self.name}：{snapshot['structured_report']['summary']}"
        )

    def _request(self, kwargs, number=None):
        checks = self.checks
        execution = self.event.execution
        label = f"第 {execution + 1} 次执行" if execution else ""
        if number is not None:
            label = f"第 {number}/{checks.rounds} 轮检查"
        return checks.access.run(
            checks.request,
            **kwargs,
            on_content=self._save_partial if number is None else None,
            on_output=checks.output.for_checks(
                [self.code],
                label=label,
                executions={self.code: execution},
            ),
        )

    def _check_model(self):
        checks = self.checks
        task = checks.task
        checks.inputs.validate([self.item], task["max_input_chars"])
        network = outbound_network_config()
        kwargs = {
            **request_binding(task),
            "proxy_mode": network["proxy_mode"],
            "proxy": network["proxy"],
            "ssl_verify": network["ssl_verify"],
            "request_timeout": task["request_timeout"],
            "model_name": task["model_name"],
            "reasoning_effort": row_value(task, "reasoning_effort"),
            "force_disable_thinking": _task_flag(task, "force_disable_thinking"),
            "check_name": self.name,
            "prompt": checks.inputs.prompt(self.item),
            "document_text": checks.inputs.model_text,
            "issue_output_limit": checks.issue_limit,
            "task_id": checks.task_id,
            "stream_trace_enabled": checks.stream_trace_enabled,
            "on_activity": lambda phase, attempt: update_check_activity(
                checks.task_id, checks.token, [self.code], phase, attempt
            ),
            "cancel_event": self.event,
            "check_canceled": self.ensure_active,
        }
        if checks.is_document:
            kwargs["max_completion_tokens"] = None
        if checks.rounds == 1:
            content = self._request(kwargs)
            parse_check_report(content, allow_plain_text=True, label="本次")
            return {"result": self._sanitize(content)}
        result = run_document_rounds(
            code=self.code,
            planned=checks.rounds,
            previous=self.previous.get("round_results", []),
            previous_report=self.previous.get("structured_report"),
            run_round=lambda number: self._request(kwargs, number),
            ensure_active=self.ensure_active,
            on_update=self._save_round,
            on_round_start=lambda number, completed: update_check_round_activity(
                checks.task_id,
                checks.token,
                self.code,
                number,
                checks.rounds,
                completed,
            ),
            sanitize=self._sanitize,
        )
        result["item_acceptances"] = self.previous.get("item_acceptances", {})
        return result
