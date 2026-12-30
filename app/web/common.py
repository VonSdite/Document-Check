import posixpath
from urllib.parse import unquote, urlsplit

from flask import current_app, request, url_for


def _task_endpoint(name: str) -> str:
    endpoint = request.endpoint or ""
    if endpoint.startswith("admin_"):
        return f"admin_{name}"
    return f"user_{name}"


def _wants_json_response() -> bool:
    return (
        request.headers.get("X-Requested-With") == "fetch"
        or request.accept_mimetypes.best == "application/json"
    )


def _form_bool(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _max_upload_mb() -> int:
    try:
        return max(1, int(current_app.config.get("MAX_UPLOAD_MB") or 1))
    except (TypeError, ValueError):
        return 1


def _max_task_processes() -> int:
    try:
        return max(1, int(current_app.config.get("MAX_TASK_PROCESSES") or 4))
    except (TypeError, ValueError):
        return 4


def _request_entity_too_large_redirect() -> str:
    upload_endpoints = {
        "user_tasks",
        "user_new_task",
        "user_consistency",
        "user_language_consistency",
        "user_images",
        "user_videos",
        "admin_tasks",
        "admin_consistency",
        "admin_language_consistency",
        "admin_images",
        "admin_videos",
    }
    if request.endpoint in upload_endpoints:
        return url_for(request.endpoint)
    referrer = _same_origin_referrer_path()
    if referrer:
        return referrer
    return url_for("user_tasks")


def _same_origin_referrer_path() -> str:
    referrer = str(request.referrer or "").strip()
    if not referrer:
        return ""
    try:
        parsed = urlsplit(referrer)
    except ValueError:
        return ""
    if (parsed.scheme or parsed.netloc) and (
        parsed.scheme != request.scheme or parsed.netloc.lower() != request.host.lower()
    ):
        return ""
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return _safe_next_path(path, "")


def _current_relative_url() -> str:
    path = request.full_path if request.query_string else request.path
    script_root = request.script_root.rstrip("/")
    return f"{script_root}{path}".rstrip("?") or url_for("user_tasks")


def _safe_next_path(value, fallback: str | None = None) -> str:
    if fallback is None:
        fallback = url_for("user_tasks")
    value = str(value or "").strip()
    if not value.startswith("/") or value.startswith("//"):
        return fallback
    if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return fallback
    try:
        parsed = urlsplit(value)
    except ValueError:
        return fallback
    path = unquote(parsed.path)
    if parsed.scheme or parsed.netloc or path.startswith("//") or "\\" in path:
        return fallback
    script_root = request.script_root.rstrip("/")
    normalized = posixpath.normpath(path)
    if (
        script_root
        and normalized != script_root
        and not normalized.startswith(f"{script_root}/")
    ):
        return fallback
    return value
