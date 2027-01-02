import json
import os
import tempfile
import unittest
from pathlib import Path

from flask import Flask, g

from app.identity.models import UserIdentity
from app.web.frontend import frontend_assets
from app.web.presentation import register_presentation_routes


class FrontendAssetsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        self.app = Flask(__name__, static_folder=str(self.root / "app/web/static"))

    def test_manifest_assets_and_dynamic_chunks_are_served(self):
        manifest = json.loads(
            (self.root / "app/web/static/frontend/manifest.json").read_text(
                encoding="utf-8"
            )
        )
        client = self.app.test_client()
        for chunk in manifest.values():
            for filename in [chunk["file"], *chunk.get("css", [])]:
                with self.subTest(filename=filename):
                    response = client.get(f"/static/frontend/{filename}")
                    self.assertEqual(response.status_code, 200)
                    response.close()
            for dependency in chunk.get("imports", []) + chunk.get(
                "dynamicImports", []
            ):
                self.assertIn(dependency, manifest)

    def test_assets_follow_script_prefix_and_refresh_manifest_cache(self):
        with self.app.test_request_context(
            "/", environ_overrides={"SCRIPT_NAME": "/document-check"}
        ):
            assets = frontend_assets()
            self.assertTrue(
                assets["script"].startswith("/document-check/static/frontend/assets/")
            )
            self.assertTrue(assets["styles"])
            for stylesheet in assets["styles"]:
                self.assertTrue(
                    stylesheet.startswith("/document-check/static/frontend/")
                )
            self.assertEqual(frontend_assets(), assets)
            self.app.extensions["frontend_manifest"] = (0, {})
            self.assertEqual(frontend_assets(), assets)

    def test_only_versioned_scripts_and_styles_without_a_profile_are_immutable(self):
        register_presentation_routes(self.app)
        with self.app.test_request_context("/"):
            assets = frontend_assets()
        client = self.app.test_client()
        for path in [assets["script"], *assets["styles"]]:
            with self.subTest(path=path), client.get(path) as response:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.cache_control.private)
                self.assertTrue(response.cache_control.immutable)
                self.assertEqual(response.cache_control.max_age, 31536000)
                self.assertNotIn("X-User-Profile", response.headers)
        for path in (
            "/static/frontend/manifest.json",
            "/static/frontend/report-export.css",
            "/static/frontend/assets/missing-12345678.js",
        ):
            with self.subTest(path=path), client.get(path) as response:
                self.assertFalse(response.cache_control.immutable)
        with self.app.test_request_context(assets["script"]):
            g.user_identity = UserIdentity(
                subject="cookie_session:tester",
                display_name="测试员",
                source="cookie_session",
                ip="127.0.0.1",
            )
            with self.app.full_dispatch_request() as response:
                self.assertIn("X-User-Profile", response.headers)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_manifest_refreshes_replaced_files_and_keeps_urls_scoped_to_request(self):
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir()) as root:
            self.app.static_folder = root
            manifest = Path(root) / "frontend/manifest.json"
            manifest.parent.mkdir()

            def deploy(script):
                manifest.write_text(
                    json.dumps(
                        {
                            "src/main.ts": {"file": script, "imports": ["common"]},
                            "common": {"css": ["layout.css"], "imports": ["common"]},
                        }
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
                os.utime(manifest, (1700000000, 1700000000))

            deploy("first.js")
            with self.app.test_request_context("/"):
                self.assertEqual(
                    frontend_assets()["script"], "/static/frontend/first.js"
                )
            with self.app.test_request_context(
                "/", environ_overrides={"SCRIPT_NAME": "/worker"}
            ):
                self.assertEqual(
                    frontend_assets()["styles"], ["/worker/static/frontend/layout.css"]
                )
                deploy("second.js")
                self.assertEqual(
                    frontend_assets()["script"], "/worker/static/frontend/second.js"
                )
                deploy("../outside.js")
                with self.assertRaisesRegex(ValueError, "构建目录"):
                    frontend_assets()
                manifest.unlink()
                with self.assertRaisesRegex(RuntimeError, "前端资源未构建"):
                    frontend_assets()

    def test_business_network_calls_belong_to_api_layer(self):
        for path in (self.root / "frontend/src").rglob("*"):
            if path.suffix not in {".js", ".ts", ".vue"}:
                continue
            if "api" in path.relative_to(self.root / "frontend/src").parts:
                continue
            source = path.read_text(encoding="utf-8")
            if "fetch(" in source:
                self.assertIn("request as fetch", source, str(path))


if __name__ == "__main__":
    unittest.main()
