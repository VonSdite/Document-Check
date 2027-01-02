"""已启用的提供商说明及其随包图片。"""

import re
from functools import lru_cache
from html import escape
from urllib.parse import quote, unquote

import mistune
from flask import abort, send_file
from markupsafe import Markup

from app.models.providers.registry import ProviderGuide

_IMAGE_NAME = re.compile(r"[\w-][\w.-]*\.(?:png|jpe?g|webp|gif)", re.IGNORECASE)


def provider_topic(provider_id: str) -> str:
    return f"provider.{provider_id}"


class _GuideRenderer(mistune.HTMLRenderer):
    def __init__(self, guide: ProviderGuide, article_url: str):
        super().__init__(escape=True)
        self.guide = guide
        self.article_url = article_url
        self.images = set()

    def image(self, text, url, title=None):
        source = unquote(url).removeprefix("./")
        directory, _, name = source.partition("/")
        if directory != "images" or not _IMAGE_NAME.fullmatch(name):
            return text
        if not self.guide.image_path(name):
            return text
        self.images.add(name)
        src = f"{self.article_url}&image={quote(name)}"
        return super().image(text, escape(src), title)

    def link(self, text, url, title=None):
        if not url.lower().startswith(("https://", "http://", "#")):
            return text
        return super().link(text, url, title)


@lru_cache(maxsize=16)
def render_provider_guide(
    guide: ProviderGuide, article_url: str
) -> tuple[Markup, frozenset[str]]:
    """同一入口下正文与图片请求共用解析结果。"""
    renderer = _GuideRenderer(guide, article_url)
    markdown = mistune.create_markdown(
        renderer=renderer, hard_wrap=True, plugins=["strikethrough", "table"]
    )
    html = Markup(markdown(guide.body))
    return html, frozenset(renderer.images)


def send_guide_image(guide: ProviderGuide, image: str, references: frozenset[str]):
    # 发送前重新校验包路径，确保资源仍在当前插件目录内。
    path = guide.image_path(image) if image in references else None
    if not path:
        abort(404)
    response = send_file(path)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response
