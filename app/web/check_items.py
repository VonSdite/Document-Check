"""管理检查项定义、排序和 Skill 包。"""

import hashlib
import json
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
    _check_items_for_task_type,
    _next_check_item_sort_order,
    _reorder_check_items,
)
from app.contracts.records import record_id, record_ids
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    TASK_TYPE_LABELS,
    VIDEO_TASK_TYPE,
)
from app.documents.skill_packages import (
    load_skill_package,
    skill_archive_path,
    skill_metadata,
    store_skill_package,
)
from app.persistence.check_item_pool import (
    LOCAL_CHECK_CODES,
)
from app.persistence.connection import get_db, now_text
from app.persistence.defaults import (
    default_check_item_codes,
    reset_default_check_item_prompt,
)
from app.web.common import _wants_json_response


def _allowed_types(rules_only):
    return (
        {DOCUMENT_TASK_TYPE}
        if rules_only
        else set(TASK_TYPE_LABELS) - {DOCUMENT_TASK_TYPE}
    )


def download_skill():
    db = get_db()
    item = db.execute(
        "SELECT skill_package_json FROM check_items WHERE id = ? AND task_type = ? AND pool_item_id = id AND check_method = 'skill'",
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


def change_check_item(action, rules_only, profile_id, profile):
    allowed = _allowed_types(rules_only)
    if action in {"create_check_item", "reorder_check_items"}:
        task_type = request.form.get("task_type", DOCUMENT_TASK_TYPE)
        if task_type not in allowed:
            abort(400, description="该检查方式不属于当前页面的管理范围。")
        if action == "create_check_item":
            return _create_check_item(task_type, rules_only, profile_id, profile)
        return _save_order(task_type, profile_id)

    item_id = record_id(request.form.get("item_id"))
    if item_id is None:
        return _item_error("检查项不存在，无法操作。", 400)
    db = get_db()
    current = db.execute("SELECT * FROM check_items WHERE id=?", (item_id,)).fetchone()
    if (
        current is None
        or current["task_type"] not in allowed
        or (rules_only and current["pool_item_id"] != current["id"])
        or (not rules_only and current["profile_id"] != "default")
    ):
        abort(400, description="检查项不属于当前页面或方案。")
    if "item_version" in request.form and request.form["item_version"] != _item_version(
        current
    ):
        return _item_conflict()

    deleting = action == "delete_check_item"
    reset = request.form.get("reset_prompt") == "1"
    if (
        deleting
        and (current["template_code"] or current["code"]) in default_check_item_codes()
    ):
        return _item_error("内置检查项不能删除。", 400)
    if not deleting and not reset:
        try:
            definition = _check_item_definition(current["task_type"], current)
        except ValueError as exc:
            return _item_error(str(exc), 400)

    # 文件读取完成后再取写锁，核对内容避免覆盖同秒发生的编辑。
    with db:
        db.execute("BEGIN IMMEDIATE")
        latest = db.execute(
            "SELECT * FROM check_items WHERE id=?", (item_id,)
        ).fetchone()
        if latest is None or any(
            latest[key] != current[key] for key in _VERSION_FIELDS
        ):
            return _item_conflict()
        if deleting:
            db.execute("DELETE FROM check_items WHERE id=?", (item_id,))
            message = "扩展检查项已删除。"
        elif reset:
            if not reset_default_check_item_prompt(item_id):
                return _item_error("该检查项没有默认提示词可重置。", 400)
            message = "检查项提示词已重置为默认内容。"
        else:
            db.execute(
                """UPDATE check_items
                SET name=?,description=?,prompt=?,check_method=?,skill_package_json=?,enabled=?,
                    default_selected=CASE WHEN task_type='document_check' THEN default_selected ELSE ? END, updated_at=?
                WHERE id=?""",
                (
                    *definition,
                    int(request.form.get("enabled") == "on"),
                    int(request.form.get("default_selected", "on") == "on"),
                    now_text(),
                    item_id,
                ),
            )
            message = "检查项已保存。"
    if deleting and _wants_json_response():
        return {"ok": True, "message": message, "item_id": item_id}
    flash(message, "success")
    if _wants_json_response():
        return {"ok": True, "message": message, "redirect": _settings_url()}
    return redirect(_settings_url())


def _item_error(message, code):
    if _wants_json_response():
        return {"ok": False, "error": message}, code
    flash(message, "error")
    return redirect(_settings_url())


def _item_conflict():
    return _item_error("检查项已被更新，请刷新后核对最新内容。", 409)


def _create_check_item(task_type, rules_only, profile_id, profile):
    db = get_db()
    enabled = 1 if request.form.get("enabled") == "on" else 0
    try:
        name, description, prompt, check_method, package_json = _check_item_definition(
            task_type
        )
    except ValueError as exc:
        return _item_error(str(exc), 400)
    now = now_text()
    with db:
        db.execute("BEGIN IMMEDIATE")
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
        item = (
            db.execute(
                "SELECT * FROM check_items WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
            if _wants_json_response()
            else None
        )
    if item is not None:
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


def _save_order(task_type, profile_id):
    db = get_db()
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


def check_item_groups(profile_id, rules_only):
    db = get_db()
    allowed_task_types = _allowed_types(rules_only)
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
        if group["task_type"] in allowed_task_types
    ]
    return check_item_groups


def _settings_endpoint():
    if request.endpoint in {"admin_rules", "user_rules"}:
        return request.endpoint
    return "admin_settings"


def _rules_endpoint():
    return "admin_rules" if request.endpoint.startswith("admin_") else "user_rules"


_VERSION_FIELDS = (
    "id",
    "profile_id",
    "task_type",
    "code",
    "pool_item_id",
    "template_code",
    "name",
    "description",
    "prompt",
    "check_method",
    "skill_package_json",
    "enabled",
    "default_selected",
)


def _item_version(item):
    data = json.dumps([item[key] for key in _VERSION_FIELDS], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _check_item_view(item):
    return {
        **dict(item),
        "item_version": _item_version(item),
        "skill_package": skill_metadata(item["skill_package_json"]),
        "local_rule": (item["template_code"] or item["code"]) in LOCAL_CHECK_CODES,
    }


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
