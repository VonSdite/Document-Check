"""使用指南与各检查页面共用的操作说明。"""

import re
from pathlib import Path

from flask import abort, render_template, request, url_for

from app.contracts.task_types import DOCUMENT_TASK_TYPE, TASK_TYPE_LABELS
from app.models.providers.registry import registry_for
from app.web.auth import admin_required, has_permission, is_superadmin
from app.web.common import _task_endpoint
from app.web.provider_guides import (
    provider_topic,
    render_provider_guide,
    send_guide_image,
)
from app.web.submission import _task_list_endpoint

GUIDE_DIR = Path(__file__).with_name("guide")


def register_guide_routes(app):
    app.add_url_rule("/guide", "user_guide", _guide_response)
    app.add_url_rule(
        f"{app.config['ADMIN_URL']}/guide",
        "admin_guide",
        admin_required(_guide_response),
    )


def _guide_response():
    sections = {
        "入门": {"start": "快速上手", "models": "配置模型"},
        "创建任务": TASK_TYPE_LABELS,
        "核对结果": {"report": "如何看懂报告", "faq": "常见问题"},
    }
    providers = {
        provider_topic(key): provider
        for key, provider in registry_for().providers.items()
        if provider.guide
    }
    if providers:
        sections["模型提供商"] = {
            key: provider.manifest.name for key, provider in providers.items()
        }
    management = {}
    if has_permission("reports.final_review"):
        management["review"] = "报告终审"
    if has_permission("rules.manage"):
        management["rules"] = "维护检查规则"
    if is_superadmin():
        management["admin"] = "系统设置与用户授权"
    if management:
        sections["管理与协作"] = management

    topic = request.args.get("topic", "start")
    titles = {key: title for group in sections.values() for key, title in group.items()}
    if topic not in titles:
        abort(404)
    image = request.args.get("image")
    provider_html = None
    intro, parts = "", []
    if topic in providers:
        guide = providers[topic].guide
        article_url = url_for(_task_endpoint("guide"), topic=topic)
        provider_html, references = render_provider_guide(guide, article_url)
        if image is not None:
            return send_guide_image(guide, image, references)
    else:
        if image is not None:
            abort(404)
        body = (GUIDE_DIR / f"{topic}.md").read_text(encoding="utf-8")
        intro, *parts = re.split(r"(?m)(?=^### )", body)

    action = None
    if topic in TASK_TYPE_LABELS or topic == "start":
        task_type = topic if topic in TASK_TYPE_LABELS else DOCUMENT_TASK_TYPE
        action = (
            TASK_TYPE_LABELS[task_type],
            _task_list_endpoint(task_type),
        )
    elif topic in providers:
        action = ("模型管理", _task_endpoint("models"))
    elif topic in ("models", "rules", "review", "admin"):
        label, endpoint = {
            "models": ("模型管理", "models"),
            "rules": ("检查规则", "rules"),
            "review": ("报告终审", "final_reviews"),
            "admin": ("用户权限设置", "permissions"),
        }[topic]
        action = (label, _task_endpoint(endpoint))
    screenshots = {
        "start": (DOCUMENT_TASK_TYPE, "选择文档、模型、轮数和方案，确认检查项后提交"),
        **{
            key: (key, f"{name}的任务填写示例")
            for key, name in TASK_TYPE_LABELS.items()
        },
        "report": ("report", "单文档报告中高亮的原文摘录与 PDF 原页"),
    }
    fragment = request.args.get("fragment") == "1"
    return render_template(
        "_guide_article.html" if fragment else "guide.html",
        fragment=fragment,
        provider_html=provider_html,
        intro=intro.strip(),
        parts=parts,
        sections=sections,
        topic=topic,
        title=titles[topic],
        screenshot=screenshots.get(topic),
        action_url=url_for(action[1]) if action else "",
        action_label=action[0] if action else "",
        active_nav="guide",
    )
