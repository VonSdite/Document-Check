"""插件指南的入口、内容与随包图片。"""

import json
import unittest

from bs4 import BeautifulSoup

from app.models.providers.registry import Registry
from tests import test_routes
from tests.fixtures.provider_demo import TYPES, copy_demo


class ProviderGuideTest(unittest.TestCase):
    def setUp(self):
        fixture = test_routes.AdminSettingsRouteTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.app = fixture.app
        self.client = fixture.client
        self.root = self.app.config["ROOT_DIR"]
        self.account, self.workspace = [copy_demo(self.root, name) for name in TYPES]
        self.topic = "provider.demo_account"
        self.url = f"/guide?topic={self.topic}"
        self.enable(TYPES)

    def enable(self, names):
        self.app.extensions["model_providers"] = Registry(self.root, names)

    def page(self, url, **options):
        response = self.client.get(url, **options)
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.text, "html.parser")

    def test_guide_follows_workspace_and_mount_prefix(self):
        for console in ("", "/admin"):
            with self.subTest(console=console):
                env = {"SCRIPT_NAME": "/site"}
                models = self.page(console + "/models", environ_overrides=env)
                types = json.loads(
                    models.select_one("[data-provider-types]")["data-provider-types"]
                )
                links = {
                    item["id"]: item["guide_url"]
                    for item in types
                    if "guide_url" in item
                }
                self.assertEqual(links, {"demo_account": "/site" + console + self.url})
                guide = self.page(console + self.url, environ_overrides=env)
                current = guide.select_one(".guide-index [aria-current]")
                self.assertEqual(current.text, "示例账号服务")
                self.assertEqual(current["href"], links["demo_account"])
                self.assertIn("模型提供商", guide.select_one(".guide-index").text)
                self.assertNotIn("示例工作区", guide.select_one(".guide-index").text)
                self.assertEqual(
                    guide.select_one(".guide-actions .primary-button")["href"],
                    "/site" + console + "/models",
                )
                self.assertEqual(
                    guide.select_one("article img")["src"],
                    links["demo_account"] + "&image=account.png",
                )
                fragment = self.page(console + self.url + "&fragment=1")
                self.assertIsNone(fragment.select_one(".guide-index"))
                self.assertEqual(fragment.select_one("article code").text, "alice")
                with self.client.get(fragment.select_one("img")["src"]) as response:
                    self.assertEqual(response.mimetype, "image/png")
                    self.assertEqual(
                        response.data,
                        (self.account / "images/account.png").read_bytes(),
                    )
                    self.assertIn("no-store", response.headers["Cache-Control"])
                    self.assertEqual(
                        response.headers["X-Content-Type-Options"], "nosniff"
                    )

    def test_multiple_guides_keep_their_own_images_and_order(self):
        (self.workspace / "guide.md").write_text(
            "![设置](images/account.png)", encoding="utf-8"
        )
        self.enable(["demo_workspace", "demo_account"])
        guide = self.page("/guide?topic=provider.demo_workspace")
        self.assertEqual(
            [a.text for a in guide.select('.guide-index a[href*="provider."]')],
            ["示例工作区", "示例账号服务"],
        )
        self.assertIsNone(guide.select_one("article img"))
        image_url = self.page(self.url).select_one("article img")["src"]
        (self.account / "images/account.png").unlink()
        self.assertEqual(self.client.get(image_url).status_code, 404)

    def test_disabled_or_failed_plugins_have_no_article_or_images(self):
        for names in (["demo_workspace"], TYPES):
            if names == TYPES:
                (self.account / "plugin.yaml").write_text("{}", encoding="utf-8")
            self.enable(names)
            self.assertNotIn(
                "模型提供商", self.page("/guide").select_one(".guide-index").text
            )
            for suffix in ("", "&fragment=1", "&image=account.png"):
                self.assertEqual(self.client.get(self.url + suffix).status_code, 404)
        self.assertEqual(
            self.client.get("/guide?topic=provider.demo_workspace").status_code, 404
        )

    def test_malformed_optional_guide_keeps_provider_available(self):
        for body in (b" ", b"\xff", b"\x00", b"a" * (256 * 1024 + 1)):
            (self.account / "guide.md").write_bytes(body)
            self.enable(TYPES)
            self.assertIsNone(
                self.app.extensions["model_providers"].get("demo_account").guide
            )
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_only_referenced_local_images_and_safe_markdown_are_rendered(self):
        (self.account / "images/private.png").write_bytes(b"private")
        (self.account / "guide.md").write_text(
            "<script>alert(1)</script>\n\n"
            "![示例](./images/account.png) ![远程](https://example.org/image.png) "
            "![越界](images/%2e%2e/provider.py) ![缺失](images/missing.png) "
            "![附件](images/file.svg) [无效](javascript:alert) [官网](https://example.org)",
            encoding="utf-8",
            newline="\n",
        )
        self.enable(TYPES)
        article = self.page(self.url).select_one(".provider-guide")
        self.assertFalse(article.select("script"))
        self.assertEqual(
            [a["href"] for a in article.select("a")], ["https://example.org"]
        )
        self.assertEqual([img["alt"] for img in article.select("img")], ["示例"])
        for name in (
            "../plugin.yaml",
            "private.png",
            "file.svg",
            "missing.png",
            r"..\provider.py",
        ):
            response = self.client.get(
                "/guide", query_string={"topic": self.topic, "image": name}
            )
            self.assertEqual(response.status_code, 404)
