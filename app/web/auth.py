import hmac
import logging
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import (
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.identity.permissions import ASSIGNABLE_PERMISSIONS, effective_permissions
from app.identity.service import (
    AuthenticationRequired,
    UserIdentity,
    cookie_session_enabled_for_request,
    current_identity,
    subject_label,
)
from app.persistence.settings import get_ip_username, owner_subject_from_ip
from app.web.common import (
    _current_relative_url,
    _row_value,
    _safe_next_path,
    _wants_json_response,
)
from app.web.constants import CONSOLE_USER_ENDPOINTS

logger = logging.getLogger(__name__)


def register_auth_routes(app):
    admin_prefix = app.config["ADMIN_URL"]
    app.before_request(_check_write_origin)

    @app.before_request
    def require_superadmin_for_console():
        if (
            request.endpoint
            and (
                request.path == admin_prefix
                or request.path.startswith(f"{admin_prefix}/")
            )
            and request.endpoint != "admin_login"
            and not is_superadmin()
        ):
            if request.endpoint != "admin_dashboard" and (
                current_permissions()
                or request.is_json
                or _wants_json_response()
                or request.method not in {"GET", "HEAD", "OPTIONS"}
            ):
                abort(403, description="此功能仅限超级管理员使用。")
            return redirect(url_for("admin_login"))
        return None

    @app.before_request
    def require_cookie_session_login():
        if not _cookie_session_mode_enabled() or not _needs_cookie_session_login(
            request.endpoint
        ):
            return None
        try:
            current_identity()
        except AuthenticationRequired:
            return _login_required_response()
        return None

    @app.route(f"{admin_prefix}/login", methods=["GET", "POST"])
    def admin_login():
        if request.method == "POST":
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            ok = hmac.compare_digest(
                username.encode(), current_app.config["ADMIN_USERNAME"].encode()
            ) and hmac.compare_digest(
                password.encode(), current_app.config["ADMIN_PASSWORD"].encode()
            )
            if ok:
                session["admin_logged_in"] = True
                flash("管理员已登录。", "success")
                return redirect(url_for("admin_dashboard"))
            flash("账号或密码不正确。", "error")
        return render_template("admin_login.html")

    @app.post(f"{admin_prefix}/logout")
    def admin_logout():
        session.pop("admin_logged_in", None)
        session.pop("permission_csrf_token", None)
        flash("管理员已退出。", "success")
        return redirect(url_for("admin_login"))


def _identity_label(identity: UserIdentity) -> str:
    if identity.source == "cookie_session":
        return identity.label
    if identity.display_name:
        return f"{identity.subject}-{identity.display_name}"
    return identity.label


def _auth_mode() -> str:
    auth_config = current_app.config.get("AUTH", {})
    if not isinstance(auth_config, dict):
        return "ip"
    return str(auth_config.get("mode") or "ip").strip().lower()


def _ip_username_management_enabled() -> bool:
    return _auth_mode() == "ip"


def _cookie_session_mode_enabled() -> bool:
    return cookie_session_enabled_for_request()


def _cookie_session_login_url() -> str:
    auth_config = current_app.config.get("AUTH", {})
    if not isinstance(auth_config, dict):
        return ""
    session_config = auth_config.get("cookie_session", {})
    if not isinstance(session_config, dict):
        return ""
    return str(session_config.get("login_url") or "").strip()


def _login_required_response():
    login_url = _cookie_session_login_url()
    message = "未收到有效登录信息，请通过公司统一入口访问。"
    is_fetch = request.headers.get("X-Requested-With") == "fetch" or request.is_json
    target = _safe_next_path(
        request.headers.get("X-Return-To"), _current_relative_url()
    )
    if login_url:
        parts = urlsplit(login_url)
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key != "redirect"
        ]
        query.append(("redirect", target))
        login_url = urlunsplit(parts._replace(query=urlencode(query)))
    if is_fetch:
        headers = {"X-Login-URL": login_url} if login_url else {}
        return {"error": message, "login_url": login_url}, 401, headers
    if login_url:
        return redirect(login_url)
    abort(401, description=message)


def _is_user_endpoint(endpoint: str | None) -> bool:
    return bool(endpoint and endpoint.startswith("user_"))


def _needs_cookie_session_login(endpoint: str | None) -> bool:
    # 用户端点必须登录；console 用户端点仅在管理员已登录时要求用户身份。
    if _is_user_endpoint(endpoint):
        return True
    return bool(endpoint in CONSOLE_USER_ENDPOINTS and session.get("admin_logged_in"))


def _current_user_identity() -> UserIdentity:
    try:
        return current_identity()
    except AuthenticationRequired:
        abort(401, description="未收到有效登录信息，请通过公司统一入口访问。")


def _owner_display(task) -> str:
    ip = str(_row_value(task, "ip") or "").strip()
    subject = (
        _row_value(task, "effective_owner_subject")
        or _row_value(task, "owner_subject")
        or owner_subject_from_ip(ip)
    )
    subject = str(subject)
    if subject.startswith("ip:"):
        current_ip_username = _row_value(task, "current_ip_username")
        if current_ip_username:
            return str(current_ip_username)
        if not _row_value(task, "ip_username_lookup_complete", False):
            current_ip_username = get_ip_username(ip or subject[3:])
            if current_ip_username:
                return current_ip_username
    current_owner_name = _row_value(task, "current_owner_name")
    if current_owner_name:
        return str(current_owner_name)
    owner_name_snapshot = _row_value(task, "owner_name_snapshot")
    if owner_name_snapshot:
        return str(owner_name_snapshot)
    username_snapshot = _row_value(task, "username_snapshot")
    if username_snapshot:
        return str(username_snapshot)
    return subject_label(subject)


def _owner_meta(task) -> str:
    ip = str(_row_value(task, "ip") or "").strip()
    subject = (
        _row_value(task, "effective_owner_subject")
        or _row_value(task, "owner_subject")
        or owner_subject_from_ip(ip)
    )
    subject = str(subject)
    if subject.startswith("ip:"):
        subject_ip = subject[3:].strip()
        display = _owner_display(task)
        if display and display not in {subject_ip, ip}:
            return f"IP {ip or subject_ip}"
        return ""
    if ip:
        return f"IP {ip}"
    return ""


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_superadmin():
            if current_permissions():
                abort(403, description="此功能仅限超级管理员使用。")
            return redirect(url_for("admin_login"))
        if _cookie_session_mode_enabled():
            try:
                current_identity()
            except AuthenticationRequired:
                pass
        return view(*args, **kwargs)

    return wrapped


def is_superadmin() -> bool:
    """超级管理员会话仅在配置的管理路径内生效。"""
    if not session.get("admin_logged_in"):
        return False
    admin_prefix = current_app.config["ADMIN_URL"]
    return request.path == admin_prefix or request.path.startswith(f"{admin_prefix}/")


def current_permissions() -> frozenset[str]:
    if is_superadmin():
        return frozenset(ASSIGNABLE_PERMISSIONS)
    if "user_permissions" not in g:
        try:
            identity = current_identity()
        except AuthenticationRequired:
            g.user_permissions = frozenset()
        else:
            g.user_permissions = effective_permissions(identity.subject)
    return g.user_permissions


def has_permission(permission: str) -> bool:
    return permission in current_permissions()


def task_permission_signature() -> str:
    return ":".join(
        str(int(has_permission(permission))) for permission in ASSIGNABLE_PERMISSIONS
    )


def _check_write_origin():
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("Origin")
        fetch_site = request.headers.get("Sec-Fetch-Site")
        # 浏览器提供的同源关系覆盖代理前后的协议与主机差异。
        if fetch_site == "same-origin" and origin != "null":
            return
        if fetch_site in {"cross-site", "same-site"} or (
            origin and origin.rstrip("/") != request.host_url.rstrip("/")
        ):
            abort(403, description="管理操作需要从本站页面发起。")


def can_manage_task(task) -> bool:
    if is_superadmin() or has_permission("tasks.manage_all"):
        return True
    owner = _row_value(task, "effective_owner_subject") or _row_value(
        task, "owner_subject"
    )
    try:
        return bool(owner and owner == current_identity().subject)
    except AuthenticationRequired:
        return False


def permission_required(permission: str, *, page: bool = False):
    def decorate(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if is_superadmin():
                return admin_required(view)(*args, **kwargs)
            try:
                current_identity()
            except AuthenticationRequired:
                return _login_required_response()
            if not has_permission(permission):
                if (
                    page
                    and request.method in {"GET", "HEAD"}
                    and not request.is_json
                    and not _wants_json_response()
                    and request.args.get("_partial") != "1"
                    and request.args.get("_poll") != "1"
                ):
                    return redirect(url_for(management_entry_endpoint()))
                abort(403, description="当前用户未获得此管理权限。")
            return view(*args, **kwargs)

        return wrapped

    return decorate


def management_entry_endpoint() -> str:
    if has_permission("stats.view_all"):
        return "admin_dashboard" if is_superadmin() else "user_overview"
    if has_permission("tasks.view_all"):
        return "admin_tasks" if is_superadmin() else "user_tasks"
    if has_permission("rules.manage"):
        return "admin_rules" if is_superadmin() else "user_rules"
    return "user_tasks"
