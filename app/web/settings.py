"""按管理入口组合系统设置、检查方案、检查项与误报管理。"""

from flask import (
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from app.contracts.records import record_id
from app.persistence.check_item_pool import (
    profile_check_ids,
    profile_pool_choices,
    save_profile_check_items,
)
from app.persistence.check_profiles import (
    check_profiles,
    copy_check_profile,
    save_check_profile,
)
from app.persistence.connection import get_db
from app.web.auth import (
    _ip_username_management_enabled,
    admin_required,
    permission_required,
)
from app.web.check_items import (
    _rules_endpoint,
    _settings_url,
    change_check_item,
    check_item_groups,
    download_skill,
)
from app.web.rule_analysis import register_rule_analysis
from app.web.runtime_settings import (
    RUNTIME_ACTIONS,
    change_runtime_settings,
    ip_settings_page,
    register_task_cache_routes,
    runtime_settings_context,
)
from app.web.suppression_rules import (
    _analysis_scope,
    change_suppression_rule,
    suppression_context,
)


def register_settings_routes(app):
    admin_prefix = app.config["ADMIN_URL"]
    register_rule_analysis(app, _analysis_scope)
    register_task_cache_routes(app)

    @app.route(f"{admin_prefix}/prompts", methods=["GET", "POST"])
    @admin_required
    def admin_prompts():
        return redirect(_settings_url())

    @app.route(f"{admin_prefix}/settings", methods=["GET", "POST"])
    @admin_required
    def admin_settings():
        if request.method == "POST":
            action = request.form.get("action", "concurrency")
            if action in RUNTIME_ACTIONS:
                return change_runtime_settings(action)
        elif (
            request.args.get("tab", "").strip() == "ip_users"
            and _ip_username_management_enabled()
        ):
            return ip_settings_page()
        return settings_response()

    @app.route(f"{admin_prefix}/rules", methods=["GET", "POST"])
    @admin_required
    def admin_rules():
        return settings_response(rules_only=True)

    @app.route("/rules", methods=["GET", "POST"])
    @permission_required("rules.manage", page=True)
    def user_rules():
        return settings_response(rules_only=True)


def settings_response(rules_only=False):
    profile_id = (
        request.form.get("profile_id", request.args.get("profile_id", "default"))
        if rules_only
        else "default"
    )
    profile = (
        get_db()
        .execute("SELECT * FROM check_profiles WHERE id = ?", (profile_id,))
        .fetchone()
    )
    if rules_only and profile is None:
        abort(400, description="检查方案不存在，请重新选择。")

    if request.method == "POST":
        action = request.form.get("action")
        if not rules_only and (
            request.form.get("profile_id", "default") != "default"
            or action in {"save_profile", "copy_profile"}
        ):
            abort(400, description="单文档检查方案请在检查规则页面管理。")
        if action in {"save_profile", "copy_profile"}:
            return _save_profile(profile_id, action)
        if action == "report_suppression_rule":
            return change_suppression_rule(profile_id)
        if action in {
            "create_check_item",
            "delete_check_item",
            "reorder_check_items",
            "prompt",
        }:
            return change_check_item(action, rules_only, profile_id, profile)
        if rules_only:
            abort(403, description="运行设置仅限超级管理员修改。")
        flash("未知设置操作。", "error")
        return redirect(_settings_url())

    if rules_only and "download_skill" in request.args:
        return download_skill()
    item_tab = rules_only and request.args.get("tab") == "items"
    context = {
        "selected_profile": dict(profile) if profile else {},
        "rules_only": rules_only,
        "rules_tab": "items" if item_tab else "profiles",
        "active_nav": "rules" if rules_only else "settings",
    }
    if rules_only and not item_tab:
        context.update(
            profiles=check_profiles(),
            pool_items=profile_pool_choices(),
            selected_pool_ids=profile_check_ids(profile_id),
        )
    else:
        context["check_item_groups"] = check_item_groups(profile_id, rules_only)
    if not rules_only:
        context.update(runtime_settings_context())
    if not item_tab:
        context.update(suppression_context(profile_id))

    return render_template(
        "admin_rules.html" if rules_only else "admin_settings.html", **context
    )


def _save_profile(profile_id, action):
    db = get_db()
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if "profile_revision" in request.form:
                expected = record_id(request.form["profile_revision"])
                if not db.execute(
                    "SELECT 1 FROM check_profiles WHERE id=? AND revision=?",
                    (profile_id, expected),
                ).fetchone():
                    raise ValueError("方案或检查项已被更新，请核对最新版本后再保存。")
            if action == "copy_profile":
                profile_id = copy_check_profile(
                    profile_id, request.form.get("name", "")
                )
            else:
                changed = request.form.get(
                    "save_checks"
                ) == "1" and save_profile_check_items(
                    profile_id, request.form.getlist("profile_checks")
                )
                save_check_profile(
                    profile_id,
                    request.form.get("name", ""),
                    request.form.get("description", "").strip(),
                    request.form.get("enabled") == "on",
                    advance_revision=not changed,
                )
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("检查方案已保存。", "success")
    return redirect(url_for(_rules_endpoint(), profile_id=profile_id))
