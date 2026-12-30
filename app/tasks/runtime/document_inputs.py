"""根据任务检查项构造可共享的模型视图与本地规则视图。"""

from dataclasses import dataclass

from app.checks.common_terms import COMMON_TERMS_CHECK_CODE
from app.checks.document_release import DOCUMENT_RELEASE_CHECK_CODE
from app.checks.document_scope import DocumentCheckScope, document_check_scope
from app.checks.sensitive_terms import SENSITIVE_TERMS_CHECK_CODE
from app.contracts.task_types import DOCUMENT_TASK_TYPE
from app.documents.text_semantics import strip_script_markers
from app.models.document_input import (
    compact_model_document_text,
    validate_prepared_text,
)
from app.persistence.check_item_pool import LOCAL_CHECK_CODES

_TERM_CODES = {COMMON_TERMS_CHECK_CODE, SENSITIVE_TERMS_CHECK_CODE}


@dataclass(frozen=True)
class DocumentInputs:
    scope: DocumentCheckScope | None
    model_text: str | None
    local_text: str
    term_text: str
    term_note: str

    def prompt(self, item):
        return self.scope.prompt(item["prompt"]) if self.scope else item["prompt"]

    def validate(self, checks, max_input_chars):
        ai_checks = [
            item
            for item in checks
            if item.get("executor_code", item["code"]) not in LOCAL_CHECK_CODES
        ]
        if not ai_checks:
            return
        text = self.model_text or ""
        validate_prepared_text(text, max_input_chars)
        for item in ai_checks:
            if item.get("check_method") != "skill":
                continue
            input_chars = len(self.prompt(item)) + len(text)
            if input_chars > max_input_chars:
                raise RuntimeError(
                    f"检查项“{item['name']}”的 Skill 指令、参考资料与文档合计 "
                    f"{input_chars} 字，超过当前模型文本上限 {max_input_chars} 字"
                )


def document_inputs(task_type, text, meta, checks) -> DocumentInputs:
    """可执行范围包含同一任务运行中允许用户追加重试的检查项。"""
    codes = {item.get("executor_code", item["code"]) for item in checks}
    scope = (
        document_check_scope(text)
        if task_type == DOCUMENT_TASK_TYPE and codes - {DOCUMENT_RELEASE_CHECK_CODE}
        else None
    )
    model_text = (
        compact_model_document_text(scope.ai_text if scope else text)
        if codes - LOCAL_CHECK_CODES
        else None
    )
    needs_terms = bool(codes & _TERM_CODES)
    local_text = (
        _local_rule_document_text(text, meta)
        if needs_terms or DOCUMENT_RELEASE_CHECK_CODE in codes
        else ""
    )
    term_text = term_note = ""
    if needs_terms:
        term_scope = scope
        if scope and local_text != text:
            term_scope = document_check_scope(local_text)
        term_text = term_scope.term_text() if term_scope else local_text
        term_note = term_scope.front_note if term_scope else ""
    return DocumentInputs(scope, model_text, local_text, term_text, term_note)


def _local_rule_document_text(document_text: str, document_meta: dict | None) -> str:
    if isinstance(document_meta, dict):
        plain_text = document_meta.get("plain_document_text")
        if isinstance(plain_text, str) and plain_text.strip():
            return plain_text
        text_semantics = document_meta.get("text_semantics")
        if (
            isinstance(text_semantics, dict)
            and text_semantics.get("script_marker_format") == "caret_brace_v1"
        ):
            return strip_script_markers(document_text)
    return document_text
