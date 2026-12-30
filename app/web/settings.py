import json
import unicodedata
import uuid

from flask import (
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from app.checks.catalog import (
    _check_item_code_prefix,
    _check_item_task_type,
    _check_items_for_task_type,
    _next_check_item_sort_order,
    _reorder_check_items,
)
from app.contracts.records import json_object, record_id, record_ids
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    TASK_TYPE_LABELS,
    VIDEO_TASK_TYPE,
    task_type_label,
)
from app.documents.skill_packages import (
    load_skill_package,
    skill_archive_path,
    skill_metadata,
    store_skill_package,
)
from app.persistence.check_item_pool import (
    LOCAL_CHECK_CODES,
    profile_check_ids,
    profile_pool_choices,
    save_profile_check_items,
)
from app.persistence.check_profiles import (
    check_profiles,
    copy_check_profile,
    save_check_profile,
)
from app.persistence.connection import get_db, now_text
from app.persistence.defaults import (
    default_check_item_codes,
    reset_default_check_item_prompt,
)
from app.reporting.suppression import (
    VERIFIED_RULE_SQL,
    enable_suppression_rule,
    refresh_suppression_reviews,
    suppression_evidence,
)
from app.web.auth import (
    _current_user_identity,
    _ip_username_management_enabled,
    admin_required,
    has_permission,
    is_superadmin,
    permission_required,
)
from app.web.common import _wants_json_response
from app.web.rule_analysis import register_rule_analysis
from app.web.runtime_settings import (
    RUNTIME_ACTIONS,
    change_runtime_settings,
    ip_settings_page,
    register_task_cache_routes,
    runtime_settings_context,
)
from app.web.task_lists import _bounded_page, _page_arg, _pagination, _per_page_arg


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
        db = get_db()
        rule_actions = {
            "report_suppression_rule",
            "create_check_item",
            "reorder_check_items",
            "delete_check_item",
            "prompt",
            "save_profile",
            "copy_profile",
        }
        profile_id = (
            request.form.get("profile_id", request.args.get("profile_id", "default"))
            if rules_only
            else "default"
        )
        allowed_task_types = (
            {DOCUMENT_TASK_TYPE}
            if rules_only
            else {
                CONSISTENCY_TASK_TYPE,
                LANGUAGE_CONSISTENCY_TASK_TYPE,
                IMAGE_TASK_TYPE,
                VIDEO_TASK_TYPE,
            }
        )
        suppression_task_types = _report_suppression_task_types()
        profile = db.execute(
            "SELECT * FROM check_profiles WHERE id = ?", (profile_id,)
        ).fetchone()
        if rules_only and profile is None:
            abort(400, description="检查方案不存在，请重新选择。")
        if request.method == "GET" and rules_only and "download_skill" in request.args:
            item = db.execute(
                "SELECT * FROM check_items WHERE id = ? AND task_type = ? AND pool_item_id = id AND check_method = 'skill'",
                (record_id(request.args.get("download_skill")), DOCUMENT_TASK_TYPE),
            ).fetchone()
            if item is None:
                abort(404)
            package = skill_metadata(item["skill_package_json"])
            try:
                archive_path = skill_archive_path(package.get("sha256"))
            except ValueError:
                abort(404)
            if not archive_path.is_file():
                abort(
                    404,
                    description="Skill 原始文件包不可用，已保存的检查内容仍可执行。",
                )
            return send_file(
                archive_path,
                as_attachment=True,
                download_name=package.get("filename") or "skill.zip",
            )
        if request.method == "POST" and request.form.get("action") in rule_actions:
            action = request.form.get("action")
            if not rules_only and (
                request.form.get("profile_id", "default") != "default"
                or action in {"save_profile", "copy_profile"}
            ):
                abort(400, description="单文档检查方案请在检查规则页面管理。")
            if action in {"create_check_item", "reorder_check_items"}:
                if (
                    _check_item_task_type(request.form.get("task_type"))
                    not in allowed_task_types
                ):
                    abort(400, description="该检查方式不属于当前页面的管理范围。")
            item_id = request.form.get("item_id")
            if action in {"prompt", "delete_check_item"} and item_id:
                item = db.execute(
                    "SELECT task_type, profile_id, pool_item_id, id FROM check_items WHERE id = ?",
                    (item_id,),
                ).fetchone()
                if (
                    item is None
                    or item["task_type"] not in allowed_task_types
                    or (rules_only and item["pool_item_id"] != item["id"])
                    or (not rules_only and item["profile_id"] != "default")
                ):
                    abort(400, description="检查项不属于当前页面或方案。")
            if action == "report_suppression_rule":
                rule_id = request.form.get("rule_id")
                if rule_id:
                    rule = db.execute(
                        "SELECT task_type, profile_id FROM report_suppression_rules WHERE id = ?",
                        (rule_id,),
                    ).fetchone()
                    if (
                        rule is None
                        or rule["task_type"] not in suppression_task_types
                        or rule["profile_id"]
                        != (
                            profile_id
                            if rule["task_type"] == DOCUMENT_TASK_TYPE
                            else "default"
                        )
                    ):
                        abort(400, description="误报规则不属于当前页面或方案。")
            if action in {"save_profile", "copy_profile"}:
                return _save_profile(profile_id, action)
        if request.method == "POST":
            action = request.form.get("action", "concurrency")
            if rules_only and action not in rule_actions:
                abort(403, description="运行设置仅限超级管理员修改。")
            if action == "report_suppression_rule":
                rule_id = request.form.get("rule_id", "")
                operation = request.form.get("operation", "")
                if record_id(rule_id) is None:
                    flash("误报忽略规则不存在。", "error")
                    return _report_suppression_rules_redirect()
                if operation == "enable":
                    if enable_suppression_rule(int(rule_id)):
                        flash("误报忽略规则已启用。", "success")
                    else:
                        flash("仅有有效终审确认的误报条目可启用。", "error")
                    return _report_suppression_rules_redirect()
                if operation == "disable":
                    db.execute(
                        "UPDATE report_suppression_rules SET enabled = 0, updated_at = ? WHERE id = ?",
                        (now_text(), int(rule_id)),
                    )
                    db.commit()
                    flash("误报忽略规则已停用。", "success")
                    return _report_suppression_rules_redirect()
                if operation == "delete":
                    db.execute(
                        "DELETE FROM report_suppression_rules WHERE id = ?",
                        (int(rule_id),),
                    )
                    db.commit()
                    flash("误报忽略规则已删除。", "success")
                    return _report_suppression_rules_redirect()
                flash("未知误报忽略规则操作。", "error")
                return _report_suppression_rules_redirect()

            if action == "create_check_item":
                task_type = _check_item_task_type(request.form.get("task_type"))
                enabled = 1 if request.form.get("enabled") == "on" else 0
                try:
                    name, description, prompt, check_method, package_json = (
                        _check_item_definition(task_type)
                    )
                except ValueError as exc:
                    if _wants_json_response():
                        return {"ok": False, "error": str(exc)}, 400
                    flash(str(exc), "error")
                    return redirect(_settings_url())
                now = now_text()
                cursor = db.execute(
                    """
                    INSERT INTO check_items(profile_id, task_type, code, name, description, prompt, check_method, skill_package_json, enabled, sort_order, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "default" if rules_only else profile_id,
                        task_type,
                        f"{_check_item_code_prefix(task_type)}-{uuid.uuid4().hex}",
                        name,
                        description,
                        prompt,
                        check_method,
                        package_json,
                        enabled,
                        _next_check_item_sort_order(db, task_type, profile_id),
                        now,
                        now,
                    ),
                )
                db.commit()
                if _wants_json_response():
                    item = db.execute(
                        "SELECT * FROM check_items WHERE id = ?", (cursor.lastrowid,)
                    ).fetchone()
                    return {
                        "ok": True,
                        "message": "扩展检查项已创建，可继续添加。",
                        "item_id": int(cursor.lastrowid),
                        "html": render_template(
                            "_check_item_rows.html",
                            item=_check_item_view(item),
                            is_builtin=False,
                            rules_only=rules_only,
                            selected_profile=dict(profile) if profile else {},
                        ),
                    }
                flash("扩展检查项已创建。", "success")
                return redirect(_settings_url())

            if action == "reorder_check_items":
                task_type = _check_item_task_type(request.form.get("task_type"))
                try:
                    item_ids = record_ids(request.form.getlist("item_ids"))
                except ValueError as exc:
                    abort(400, description=str(exc))
                if not item_ids:
                    if request.headers.get("X-Requested-With") == "fetch":
                        return Response("检查项顺序不能为空。", status=400)
                    flash("检查项顺序不能为空。", "error")
                    return redirect(_settings_url())
                try:
                    expected = (
                        record_ids(request.form.getlist("previous_ids"))
                        if "previous_ids" in request.form
                        else None
                    )
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        _reorder_check_items(
                            db, item_ids, task_type, profile_id, expected_ids=expected
                        )
                except ValueError as exc:
                    abort(400, description=str(exc))
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}, 409
                if request.headers.get("X-Requested-With") == "fetch":
                    return Response(status=204)
                flash("检查项顺序已保存。", "success")
                return redirect(_settings_url())

            if action == "delete_check_item":
                item_id = request.form.get("item_id")
                if record_id(item_id) is None:
                    if _wants_json_response():
                        return {"ok": False, "error": "检查项不存在，无法删除。"}, 400
                    flash("检查项不存在，无法删除。", "error")
                    return redirect(_settings_url())
                item = db.execute(
                    "SELECT code, template_code FROM check_items WHERE id = ?",
                    (item_id,),
                ).fetchone()
                if item is None:
                    if _wants_json_response():
                        return {"ok": False, "error": "检查项不存在，无法删除。"}, 404
                    flash("检查项不存在，无法删除。", "error")
                    return redirect(_settings_url())
                if (
                    item["template_code"] or item["code"]
                ) in default_check_item_codes():
                    if _wants_json_response():
                        return {"ok": False, "error": "内置检查项不能删除。"}, 400
                    flash("内置检查项不能删除。", "error")
                    return redirect(_settings_url())
                db.execute("DELETE FROM check_items WHERE id = ?", (item_id,))
                db.commit()
                if _wants_json_response():
                    return {
                        "ok": True,
                        "message": "扩展检查项已删除。",
                        "item_id": int(item_id),
                    }
                flash("扩展检查项已删除。", "success")
                return redirect(_settings_url())

            if action == "prompt" and request.form.get("reset_prompt") == "1":
                item_id = request.form.get("item_id")
                if record_id(item_id) is None:
                    flash("检查项不存在，无法重置。", "error")
                    return redirect(_settings_url())
                if not reset_default_check_item_prompt(int(item_id)):
                    flash("该检查项没有默认提示词可重置。", "error")
                    return redirect(_settings_url())
                flash("检查项提示词已重置为默认内容。", "success")
                return redirect(_settings_url())

            if action != "prompt":
                flash("未知设置操作。", "error")
                return redirect(_settings_url())

            item_id = request.form.get("item_id")
            enabled = 1 if request.form.get("enabled") == "on" else 0
            if record_id(item_id) is None:
                flash("检查项名称和提示词不能为空。", "error")
                return redirect(_settings_url())
            current = db.execute(
                "SELECT * FROM check_items WHERE id = ?", (item_id,)
            ).fetchone()
            if current is None:
                flash("检查项不存在，无法保存。", "error")
                return redirect(_settings_url())
            try:
                name, description, prompt, check_method, package_json = (
                    _check_item_definition(current["task_type"], current)
                )
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(_settings_url())
            db.execute(
                """
                UPDATE check_items
                SET name = ?, description = ?, prompt = ?, check_method = ?, skill_package_json = ?, enabled = ?,
                    default_selected = CASE WHEN task_type = 'document_check' THEN default_selected ELSE ? END, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    description,
                    prompt,
                    check_method,
                    package_json,
                    enabled,
                    1 if request.form.get("default_selected", "on") == "on" else 0,
                    now_text(),
                    item_id,
                ),
            )
            db.commit()
            flash("检查项已保存。", "success")
            return redirect(_settings_url())

        check_item_groups = [
            {
                "task_type": DOCUMENT_TASK_TYPE,
                "tab_title": "单文档检查",
                "title": "单文档检查项",
                "description": "内置检查项不可删除；扩展检查项可新增、停用或删除。",
                "new_title": "新增单文档检查项",
                "name_placeholder": "例如：术语一致性检查",
                "description_placeholder": "用于向用户说明该检查项的范围",
                "prompt_placeholder": "描述该检查项的审查角色、关注范围和输出要求",
                "default_check_codes": default_check_item_codes(DOCUMENT_TASK_TYPE),
            },
            {
                "task_type": CONSISTENCY_TASK_TYPE,
                "tab_title": "多文档对照",
                "title": "多文档对照提示词",
                "description": "内置检查项不可删除；扩展检查项可新增、停用或删除，提交多文档对照任务时可多选。",
                "new_title": "新增多文档对照项",
                "name_placeholder": "例如：关键参数一致性检查",
                "description_placeholder": "用于说明该多文档对照项的比对范围",
                "prompt_placeholder": "描述素材与资料的比对规则、关注范围和输出要求",
                "default_check_codes": default_check_item_codes(CONSISTENCY_TASK_TYPE),
            },
            {
                "task_type": LANGUAGE_CONSISTENCY_TASK_TYPE,
                "tab_title": "跨语种检查",
                "title": "跨语种检查提示词",
                "description": "内置检查项不可删除；扩展检查项可新增、停用或删除，提交跨语种检查任务时可多选。",
                "new_title": "新增跨语种检查项",
                "name_placeholder": "例如：翻译缺失与事实差异检查",
                "description_placeholder": "用于说明该跨语种检查项的范围",
                "prompt_placeholder": "描述两份不同语种文档的比对规则、关注范围和中文输出要求",
                "default_check_codes": default_check_item_codes(
                    LANGUAGE_CONSISTENCY_TASK_TYPE
                ),
            },
            {
                "task_type": IMAGE_TASK_TYPE,
                "tab_title": "图片检查",
                "title": "图片检查提示词",
                "description": "内置检查项不可删除；扩展检查项可新增、停用或删除，提交图片检查任务时可多选。",
                "new_title": "新增图片检查项",
                "name_placeholder": "例如：端子标识完整性检查",
                "description_placeholder": "用于说明该图片检查项的范围",
                "prompt_placeholder": "描述图片审查角色、关注范围、判断规则和输出要求",
                "default_check_codes": default_check_item_codes(IMAGE_TASK_TYPE),
            },
            {
                "task_type": VIDEO_TASK_TYPE,
                "tab_title": "视频检查",
                "title": "视频检查提示词",
                "description": "内置检查项不可删除；扩展检查项可新增、停用或删除，提交视频检查任务时可多选。",
                "new_title": "新增视频检查项",
                "name_placeholder": "例如：安装力矩与工具使用检查",
                "description_placeholder": "用于说明该视频检查项的范围",
                "prompt_placeholder": "描述视频质检角色、关注范围、判断规则和输出要求",
                "default_check_codes": default_check_item_codes(VIDEO_TASK_TYPE),
            },
        ]
        item_tab = rules_only and request.args.get("tab") == "items"
        composition = rules_only and not item_tab
        check_item_groups = [
            {
                **group,
                "items": [
                    _check_item_view(item)
                    for item in _check_items_for_task_type(
                        db, group["task_type"], profile_id
                    )
                ],
            }
            for group in check_item_groups
            if not composition and group["task_type"] in allowed_task_types
        ]
        (
            report_suppression_keyword,
            report_suppression_status,
            report_suppression_task_type,
        ) = _report_suppression_filter_values(request.args)
        report_suppression_rules, report_suppression_pagination = (
            _report_suppression_rule_rows(
                report_suppression_keyword,
                report_suppression_status,
                report_suppression_task_type,
                profile_id=profile_id,
                allowed_task_types=suppression_task_types,
            )
        )
        return render_template(
            "admin_rules.html" if rules_only else "admin_settings.html",
            can_analyze_rules=is_superadmin(),
            profiles=check_profiles() if composition else [],
            selected_profile=dict(profile) if profile else {},
            pool_items=profile_pool_choices() if composition else [],
            selected_pool_ids=profile_check_ids(profile_id) if composition else set(),
            rules_tab="items" if item_tab else "profiles",
            rules_only=rules_only,
            active_nav="rules" if rules_only else "settings",
            check_item_groups=check_item_groups,
            **({} if rules_only else runtime_settings_context()),
            report_suppression_rules=report_suppression_rules,
            report_suppression_pagination=report_suppression_pagination,
            report_suppression_keyword=report_suppression_keyword,
            report_suppression_status=report_suppression_status,
            report_suppression_task_type=report_suppression_task_type,
            report_suppression_task_types=suppression_task_types,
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


def _report_suppression_task_types() -> dict[str, str]:
    if not is_superadmin():
        return {DOCUMENT_TASK_TYPE: TASK_TYPE_LABELS[DOCUMENT_TASK_TYPE]}
    if request.endpoint == "admin_settings":
        return {
            task_type: label
            for task_type, label in TASK_TYPE_LABELS.items()
            if task_type != DOCUMENT_TASK_TYPE
        }
    return TASK_TYPE_LABELS


def _report_suppression_filter_values(values) -> tuple[str, str, str]:
    keyword = str(values.get("rule_keyword") or "").strip()[:200]
    status = str(values.get("rule_status") or "").strip()
    if status not in {"candidate", "enabled", "awaiting_final"}:
        status = ""
    task_type = str(values.get("rule_task_type") or "").strip()
    if task_type not in _report_suppression_task_types():
        task_type = ""
    return keyword, status, task_type


def _report_suppression_rules_redirect():
    keyword, status, task_type = _report_suppression_filter_values(request.form)
    url_values = {
        "_anchor": "report-suppression-rules",
    }
    if request.endpoint in {"admin_rules", "user_rules"}:
        url_values["profile_id"] = request.form.get("profile_id", "default")
    if keyword:
        url_values["rule_keyword"] = keyword
    if status:
        url_values["rule_status"] = status
    if task_type:
        url_values["rule_task_type"] = task_type
    for field in ("page", "per_page"):
        value = request.form.get(field, type=int)
        if value and value > 0:
            url_values[field] = value
    return redirect(url_for(_settings_endpoint(), **url_values))


def _suppression_query(
    keyword: str,
    status: str,
    task_type: str,
    *,
    profile_id: str,
    allowed_task_types: dict[str, str],
) -> tuple[str, str, list]:
    refresh_suppression_reviews()
    db = get_db()
    task_types = [task_type] if task_type else list(allowed_task_types)
    clauses = [
        f"r.task_type IN ({','.join('?' for _ in task_types)})",
        "r.profile_id = CASE WHEN r.task_type = ? THEN ? ELSE 'default' END",
    ]
    params = [*task_types, DOCUMENT_TASK_TYPE, profile_id]
    if status == "awaiting_final":
        clauses.append(f"NOT {VERIFIED_RULE_SQL}")
    elif status:
        clauses.append(f"r.enabled = ? AND {VERIFIED_RULE_SQL}")
        params.append(int(status == "enabled"))
    if keyword:
        terms = unicodedata.normalize("NFKC", keyword).lower().split()

        def matches(check_name, task_type, item_json, reason):
            item = json_object(item_json)
            text = " ".join(
                str(value or "-")
                for value in (
                    check_name,
                    task_type_label(task_type),
                    item.get("category"),
                    item.get("location"),
                    item.get("description") or item.get("text"),
                    reason,
                )
            )
            text = " ".join(unicodedata.normalize("NFKC", text).lower().split())
            return all(term in text for term in terms)

        db.create_function("report_rule_matches", 4, matches, deterministic=True)
        clauses.append(
            "report_rule_matches(COALESCE(NULLIF(c.name, ''), r.check_code), "
            "r.task_type, r.item_json, r.reason)"
        )
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    source = """FROM report_suppression_rules r LEFT JOIN check_items c ON c.code = r.check_code
        AND c.task_type = r.task_type AND ((r.task_type = 'document_check' AND c.pool_item_id = c.id)
        OR (r.task_type != 'document_check' AND c.profile_id = r.profile_id))"""
    return source, where, params


def _analysis_scope(data):
    allowed = dict(TASK_TYPE_LABELS)
    if data.get("settings"):
        allowed.pop(DOCUMENT_TASK_TYPE)
    filters = _report_suppression_filter_values(data)
    if filters[2] and filters[2] not in allowed:
        raise ValueError("检查功能不属于当前页面。")
    source, where, params = _suppression_query(
        *filters,
        profile_id=str(data.get("profile_id") or "default"),
        allowed_task_types=allowed,
    )
    ids = data.get("ids")
    if ids is not None:
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 200
            or not all(type(i) is int and 0 < i < 2**63 for i in ids)
        ):
            raise ValueError("请选择有效的误报条目。")
        where += f" AND r.id IN ({','.join('?' for _ in ids)})"
        params.extend(ids)
    return (
        get_db()
        .execute(
            f"""SELECT r.id, r.task_type, r.profile_id, r.check_code, c.id AS check_id,
                   {VERIFIED_RULE_SQL} AS verified
            {source} {where} ORDER BY r.id DESC""",
            params,
        )
        .fetchall()
    )


def _report_suppression_rule_rows(
    keyword, status, task_type, *, profile_id, allowed_task_types
):
    source, where, params = _suppression_query(
        keyword,
        status,
        task_type,
        profile_id=profile_id,
        allowed_task_types=allowed_task_types,
    )
    db = get_db()
    total = db.execute(f"SELECT COUNT(*) {source} {where}", params).fetchone()[0]
    per_page = _per_page_arg()
    page = _bounded_page(_page_arg(), total, per_page)
    rows = db.execute(
        f"""
        SELECT r.*, c.name AS check_name, {VERIFIED_RULE_SQL} AS review_confirmed
        {source} {where}
        ORDER BY r.enabled ASC, r.updated_at DESC, r.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, per_page, (page - 1) * per_page],
    ).fetchall()
    evidence = suppression_evidence([row["id"] for row in rows])
    sources = _report_suppression_sources(rows, evidence)
    result = []
    for row in rows:
        snapshot = json_object(row["item_json"])
        rule_sources = sources.get(row["id"], [])
        viewable_task_ids = {
            source["task_id"] for source in rule_sources if source["can_view"]
        }
        result.append(
            {
                "id": row["id"],
                "enabled": bool(row["enabled"] and row["review_confirmed"]),
                "review_confirmed": bool(row["review_confirmed"]),
                "evidence": [
                    {**item, "can_view": item["task_id"] in viewable_task_ids}
                    for item in evidence.get(row["id"], [])
                ],
                "sources": rule_sources,
                "task_type": row["task_type"],
                "task_type_label": task_type_label(row["task_type"]),
                "check_code": row["check_code"],
                "check_name": row["check_name"] or row["check_code"],
                "reason": row["reason"] or "",
                "hit_count": row["hit_count"],
                "last_hit_at": row["last_hit_at"] or "",
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "item": snapshot,
            }
        )
    return result, _pagination(page, total, per_page)


def _report_suppression_sources(rows, evidence) -> dict[int, list[dict]]:
    """批量解析规则来源，优先展示有权限查看的报告并保留来源快照。"""
    snapshots = {}
    for row in rows:
        filenames = {}
        for item in evidence.get(row["id"], []):
            if item["source_task_id"] is not None:
                filenames.setdefault(item["source_task_id"], item.get("filename") or "")
        if row["source_task_id"] is not None:
            filenames.setdefault(row["source_task_id"], "")
        snapshots[row["id"]] = filenames
    task_ids = {task_id for filenames in snapshots.values() for task_id in filenames}
    if not task_ids:
        return {}
    tasks = {
        task["id"]: task
        for task in get_db().execute(
            "SELECT id, original_filename, owner_subject FROM tasks "
            f"WHERE id IN ({','.join('?' for _ in task_ids)})",
            tuple(task_ids),
        )
    }
    view_all = has_permission("tasks.view_all")
    subject = None if view_all else _current_user_identity().subject
    result = {}
    for rule_id, filenames in snapshots.items():
        sources = []
        for task_id, filename in filenames.items():
            task = tasks.get(task_id)
            can_view = task is not None and (
                view_all or task["owner_subject"] == subject
            )
            sources.append(
                {
                    "task_id": task_id,
                    "filename": (task["original_filename"] if can_view else filename)
                    or filename,
                    "exists": task is not None,
                    "can_view": can_view,
                }
            )
        result[rule_id] = sorted(
            sources, key=lambda source: (not source["can_view"], not source["exists"])
        )
    return result


def _settings_endpoint():
    if request.endpoint in {"admin_rules", "user_rules"}:
        return request.endpoint
    return "admin_settings"


def _rules_endpoint():
    return "admin_rules" if request.endpoint.startswith("admin_") else "user_rules"


def _check_item_view(item):
    return {**dict(item), "skill_package": skill_metadata(item["skill_package_json"])}


def _check_item_definition(task_type, current=None):
    current = dict(current) if current is not None else {}
    method = request.form.get("check_method", current.get("check_method", "prompt"))
    if method not in {"prompt", "skill"}:
        raise ValueError("请选择提示词或 Skill 包检查方式。")
    if method == "skill" and (
        task_type != DOCUMENT_TASK_TYPE
        or (current.get("template_code") or current.get("code")) in LOCAL_CHECK_CODES
    ):
        raise ValueError(
            "Skill 包适用于单文档的模型检查项，本地规则检查保持当前执行方式。"
        )
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    upload = request.files.get("skill_package")
    package = None
    if method == "skill":
        if upload and upload.filename:
            package = load_skill_package(upload)
            prompt = package.prompt
            package_json = json.dumps(package.metadata, ensure_ascii=False)
            name = name or package.metadata["name"]
            if not current:
                description = description or package.metadata["description"]
        elif current.get("check_method") == "skill":
            prompt = current["prompt"]
            package_json = current["skill_package_json"]
        else:
            raise ValueError("请选择包含 SKILL.md 和参考资料的 Skill 文件包。")
        if not name:
            raise ValueError("请输入检查项名称，或在 SKILL.md 中填写 name。")
    else:
        if upload and upload.filename:
            raise ValueError("上传 Skill 文件包时，请选择 Skill 包检查方式。")
        prompt = request.form.get("prompt", "").strip()
        package_json = "{}"
        if not name or not prompt:
            raise ValueError("检查项名称和提示词不能为空。")
    if package is not None:
        try:
            store_skill_package(package)
        except OSError as exc:
            raise ValueError("Skill 文件包保存失败，请检查本地存储。") from exc
    return name, description, prompt, method, package_json


def _settings_url():
    if request.endpoint in {
        "admin_rules",
        "user_rules",
        "admin_prompts",
    }:
        return url_for(
            _rules_endpoint(),
            tab=request.form.get("tab", request.args.get("tab")),
            profile_id=request.form.get(
                "profile_id", request.args.get("profile_id", "default")
            ),
        )
    return url_for(_settings_endpoint())
