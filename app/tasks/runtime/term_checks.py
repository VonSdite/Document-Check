"""从运行配置加载词库并生成本地检查报告。"""

from pathlib import Path

from app.checks.common_terms import (
    COMMON_TERMS_FILENAMES,
    build_common_terms_invalid_report,
    build_common_terms_missing_report,
    build_common_terms_report,
    load_common_terms,
)
from app.checks.sensitive_terms import (
    SENSITIVE_TERMS_FILENAMES,
    build_sensitive_terms_invalid_report,
    build_sensitive_terms_missing_report,
    build_sensitive_terms_report,
    load_sensitive_terms,
)
from app.checks.term_files import term_file_candidates


def _term_file_candidates(app, config_key, filenames):
    instance = Path(app.instance_path)
    return term_file_candidates(
        filenames,
        root_dir=Path(app.config.get("ROOT_DIR") or instance.parent),
        instance_dir=instance,
        configured_path=app.config.get(config_key),
    )


def _run_sensitive_terms_check(
    app, document_text: str, issue_output_limit: int
) -> dict:
    candidates = _term_file_candidates(
        app, "SENSITIVE_TERMS_PATH", SENSITIVE_TERMS_FILENAMES
    )
    terms_path = next((path for path in candidates if path.is_file()), None)
    if terms_path is None:
        return build_sensitive_terms_missing_report(candidates=candidates)

    try:
        rules = load_sensitive_terms(terms_path)
    except Exception as exc:
        return build_sensitive_terms_invalid_report(
            source_path=terms_path, error=str(exc)
        )
    if not rules:
        return build_sensitive_terms_invalid_report(
            source_path=terms_path,
            error="未读取到有效敏感词规则，请确认表头包含“不规范用语”和“规范用语”两列。",
        )
    return build_sensitive_terms_report(
        document_text,
        rules,
        source_path=terms_path,
        issue_limit=issue_output_limit,
    )


def _run_common_terms_check(app, document_text: str, issue_output_limit: int) -> dict:
    candidates = _term_file_candidates(app, "COMMON_TERMS_PATH", COMMON_TERMS_FILENAMES)
    terms_path = next((path for path in candidates if path.is_file()), None)
    if terms_path is None:
        return build_common_terms_missing_report(candidates=candidates)

    try:
        rules = load_common_terms(terms_path)
    except Exception as exc:
        return build_common_terms_invalid_report(
            source_path=terms_path,
            error=str(exc),
        )
    if not rules:
        return build_common_terms_invalid_report(
            source_path=terms_path,
            error="未读取到有效常用词规则，请确认表头包含“常用词”和“常见错误/不推荐用法”两列。",
        )
    return build_common_terms_report(
        document_text,
        rules,
        source_path=terms_path,
        issue_limit=issue_output_limit,
    )
