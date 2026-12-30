"""超级管理员运行设置、IP 标记和文件缓存页面。"""

from ipaddress import ip_address

from flask import (
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from app.contracts.limits import (
    DEFAULT_DOCUMENT_CHECK_ROUNDS,
    MAX_DOCUMENT_CHECK_ROUNDS,
    MAX_ISSUE_OUTPUT_LIMIT,
    normalize_issue_output_limit,
)
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    task_type_label,
)
from app.documents.images import DEFAULT_PDF_PAGE_IMAGE_MAX_PAGES
from app.infrastructure.config import save_network_config
from app.infrastructure.network import suppress_insecure_request_warning
from app.persistence.connection import get_db
from app.persistence.settings import (
    document_check_round_settings,
    get_bool_setting,
    get_settings,
    set_ip_username,
    set_setting,
    set_settings,
)
from app.tasks.runtime.artifacts import (
    cleanup_task_file_cache,
    task_file_cache_snapshot,
    task_file_cache_snapshot_async,
)
from app.tasks.submission import _consistency_task_title
from app.web.auth import (
    _ip_username_management_enabled,
    admin_required,
)
from app.web.common import _max_task_processes, _wants_json_response
from app.web.constants import (
    CHECK_ITEM_CONCURRENCY_DEFAULT,
    ISSUE_OUTPUT_LIMIT_DEFAULT,
    TASK_FILE_RETENTION_DAYS_DEFAULT,
)

RUNTIME_ACTIONS = {"concurrency", "diagnostics", "network", "ip_username"}
LIMIT_DEFAULTS = {
    "global_concurrency": 3,
    "user_concurrency": 1,
    "check_item_concurrency": CHECK_ITEM_CONCURRENCY_DEFAULT,
    "image_page_check_max_pages": DEFAULT_PDF_PAGE_IMAGE_MAX_PAGES,
    "issue_output_limit": ISSUE_OUTPUT_LIMIT_DEFAULT,
    "task_file_retention_days": TASK_FILE_RETENTION_DAYS_DEFAULT,
    "document_check_rounds": DEFAULT_DOCUMENT_CHECK_ROUNDS,
    "document_check_max_rounds": MAX_DOCUMENT_CHECK_ROUNDS,
}


def register_task_cache_routes(app):
    admin_prefix = app.config["ADMIN_URL"]

    @app.get(f"{admin_prefix}/settings/task-cache")
    @admin_required
    def admin_task_file_cache():
        app = current_app._get_current_object()
        if request.args.get("background") == "1":
            snapshot, ready = task_file_cache_snapshot_async(app)
        else:
            try:
                snapshot = task_file_cache_snapshot(app)
            except TimeoutError:
                return {"ready": False, "items": []}, 202
            ready = True
        items = []
        for item in snapshot["items"]:
            row = dict(item)
            if row["task_type"] in {
                CONSISTENCY_TASK_TYPE,
                LANGUAGE_CONSISTENCY_TASK_TYPE,
            }:
                row["title"] = _consistency_task_title(row)
            else:
                row["title"] = str(row["original_filename"] or f"任务 #{row['id']}")
            row["task_type_label"] = task_type_label(row["task_type"])
            row["report_url"] = url_for("admin_task_detail", task_id=row["id"])
            row.pop("document_meta_json", None)
            items.append(row)
        snapshot["items"] = items
        snapshot["ready"] = ready
        return snapshot

    @app.post(f"{admin_prefix}/settings/task-cache/cleanup")
    @admin_required
    def admin_cleanup_task_file_cache():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("task_ids"), list):
            return {"ok": False, "error": "请选择需要清理的任务。"}, 400
        task_ids = []
        for value in data["task_ids"]:
            try:
                task_id = int(value)
            except (TypeError, ValueError):
                continue
            if task_id > 0 and task_id not in task_ids:
                task_ids.append(task_id)
        if not task_ids:
            return {"ok": False, "error": "请选择需要清理的任务。"}, 400
        return {"ok": True, **cleanup_task_file_cache(current_app, task_ids)}


def ip_settings_page():
    return render_template(
        "admin_settings.html",
        settings_tab="ip_users",
        ip_username_rows=_ip_username_rows(),
        active_nav="settings",
    )


def _current_limits():
    limits = get_settings(LIMIT_DEFAULTS)
    for key, default in LIMIT_DEFAULTS.items():
        try:
            limits[key] = int(limits[key])
        except (TypeError, ValueError, OverflowError):
            limits[key] = default
    limits["global_concurrency"] = min(
        _max_task_processes(), max(1, limits["global_concurrency"])
    )
    return limits


def runtime_settings_context():
    limits = _current_limits()
    return {
        **limits,
        "max_task_processes": _max_task_processes(),
        "max_issue_output_limit": MAX_ISSUE_OUTPUT_LIMIT,
        "max_document_check_rounds": MAX_DOCUMENT_CHECK_ROUNDS,
        "document_round_settings": document_check_round_settings(limits),
        "network": current_app.config["NETWORK"],
        "llm_stream_trace_enabled": get_bool_setting("llm_stream_trace_enabled", False),
        "settings_tab": "general",
    }


def _save_limits():
    current = _current_limits()
    try:
        values = {
            key: int(request.form.get(key, value)) for key, value in current.items()
        }
    except ValueError as exc:
        raise ValueError("任务设置请填写整数。") from exc
    if (
        not 1
        <= values["document_check_rounds"]
        <= values["document_check_max_rounds"]
        <= MAX_DOCUMENT_CHECK_ROUNDS
    ):
        raise ValueError(
            f"单文档检查轮数需满足 1 ≤ 默认轮数 ≤ 最大轮数 ≤ {MAX_DOCUMENT_CHECK_ROUNDS}。"
        )
    if not 1 <= values["global_concurrency"] <= _max_task_processes():
        raise ValueError(
            f"系统同时执行任务数必须在 1 到 {_max_task_processes()} 之间。"
        )
    if any(
        value < (0 if name == "task_file_retention_days" else 1) or value >= 2**63
        for name, value in values.items()
    ):
        raise ValueError("任务文件保留天数可为 0，其余设置请填写正整数。")
    values["issue_output_limit"] = normalize_issue_output_limit(
        values["issue_output_limit"]
    )
    set_settings({key: values[key] for key in request.form if key in values})


def change_runtime_settings(action):
    if action == "concurrency":
        try:
            with get_db() as db:
                db.execute("BEGIN IMMEDIATE")
                _save_limits()
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash("任务设置已保存。", "success")
        return redirect(url_for("admin_settings"))

    if action == "diagnostics":
        llm_stream_trace_enabled = request.form.get("llm_stream_trace_enabled") == "on"
        set_setting("llm_stream_trace_enabled", llm_stream_trace_enabled)
        if _wants_json_response():
            return {"llm_stream_trace_enabled": llm_stream_trace_enabled}
        flash("定位日志设置已保存。", "success")
        return redirect(url_for("admin_settings"))

    if action == "network":
        proxy_mode = request.form.get("proxy_mode", "direct")
        proxy = request.form.get("proxy", "")
        if proxy_mode == "custom" and not str(proxy or "").strip():
            flash("自定义代理模式需要填写代理地址。", "error")
            return redirect(url_for("admin_settings"))
        network = save_network_config(
            current_app.config["ROOT_DIR"],
            {
                "proxy_mode": proxy_mode,
                "proxy": proxy,
                "ssl_verify": request.form.get("ssl_verify") == "on",
            },
        )
        refresh = current_app.extensions.get("refresh_network")
        if refresh:
            refresh()
        else:
            current_app.config["NETWORK"] = network
            suppress_insecure_request_warning(network["ssl_verify"])
        flash("系统出站网络配置已保存。", "success")
        return redirect(url_for("admin_settings"))

    if action == "ip_username":
        if not _ip_username_management_enabled():
            abort(404)
        ip = request.form.get("ip", "").strip()
        username = request.form.get("username", "").strip()
        try:
            ip = str(ip_address(ip))
        except ValueError:
            if _wants_json_response():
                return {"ok": False, "error": "请输入有效的 IP 地址。"}, 400
            flash("请输入有效的 IP 地址。", "error")
            return redirect(url_for("admin_settings", tab="ip_users"))
        set_ip_username(ip, username)
        if _wants_json_response():
            return {"ok": True, "ip": ip, "username": username}
        flash("IP 用户名已保存。" if username else "IP 用户名已清除。", "success")
        return redirect(url_for("admin_settings", tab="ip_users"))


def _ip_username_rows():
    return (
        get_db()
        .execute(
            """
        WITH known_ips AS (
            SELECT ip
            FROM tasks
            WHERE ip IS NOT NULL
              AND ip != ''
              AND instr(COALESCE(owner_subject, 'ip:' || ip), 'ip:') = 1
            UNION
            SELECT ip FROM ip_usernames
        )
        SELECT
            k.ip,
            COALESCE(u.username, '') AS username,
            COUNT(t.id) AS task_count,
            MAX(t.created_at) AS last_task_at
        FROM known_ips k
        LEFT JOIN ip_usernames u ON u.ip = k.ip
        LEFT JOIN tasks t
            ON t.ip = k.ip
           AND instr(COALESCE(t.owner_subject, 'ip:' || t.ip), 'ip:') = 1
        GROUP BY k.ip, u.username
        ORDER BY COALESCE(MAX(t.created_at), '') DESC, k.ip ASC
        """
        )
        .fetchall()
    )
