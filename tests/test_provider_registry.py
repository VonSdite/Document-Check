"""模型提供商清单和加载生命周期的离线契约。"""

import os
import tempfile
import unittest
from pathlib import Path

import yaml

from app.models.providers.contracts import ErrorCode, ProviderError
from app.models.providers.manifest import ManifestError, parse_manifest
from app.models.providers.registry import Registry

_MANIFEST = {
    "id": "sample",
    "name": "示例",
    "version": "1.2.0",
    "api_version": 1,
    "config_version": 3,
    "entrypoint": "provider:Provider",
    "capabilities": {"manual_models": True},
    "fields": [
        {
            "name": "account",
            "type": "text",
            "label": "账号",
            "required": True,
            "max_length": 10,
        },
        {"name": "password", "type": "secret", "label": "密码", "required": True},
        {"name": "zone", "type": "select", "label": "区域", "options": ["a", "b"]},
        {
            "name": "limit",
            "type": "number",
            "label": "上限",
            "min": 1,
            "max": 99,
            "default": 10,
        },
        {"name": "fast", "type": "boolean", "label": "快速", "default": False},
    ],
}
_ENTRY = """from .helpers import VALUE
from app.models.providers.contracts import BaseProvider
class Provider(BaseProvider):
    def resolve_endpoint(self, ctx):
        return VALUE
    def prepare_request(self, ctx, request):
        return request
"""


class RegistryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.packages = self.root / "extensions" / "model_providers"

    def install(self, name="sample", source=_ENTRY, **options):
        directory = self.packages / name
        directory.mkdir(parents=True, exist_ok=True)
        manifest = {**_MANIFEST, "id": name, **options}
        (directory / "plugin.yaml").write_text(
            yaml.safe_dump(manifest), encoding="utf-8"
        )
        (directory / "provider.py").write_text(source, encoding="utf-8")
        (directory / "helpers.py").write_text(f'VALUE = "{name}"', encoding="utf-8")
        return directory

    def test_registry_namespaces_allowlist_and_public_contract(self):
        self.install()
        self.install("other")
        self.assertEqual(list(Registry(self.root, []).providers), ["openai"])
        registry = Registry(self.root, ["sample", "other"])
        self.assertEqual(
            registry.get("sample", 3).implementation.resolve_endpoint(None), "sample"
        )
        self.assertEqual(
            registry.get("other").implementation.resolve_endpoint(None), "other"
        )
        public = registry.public()[1]
        self.assertEqual(set(public), {"id", "name", "fields", "capabilities"})
        self.assertFalse(public["capabilities"]["fetch_models"])
        with self.assertRaises(ProviderError) as error:
            registry.get("sample", 2)
        self.assertEqual(error.exception.code, ErrorCode.VERSION)
        with self.assertRaises(ProviderError):
            registry.get("sample").require("fetch_models")

    def test_rejects_disabled_duplicate_invalid_reserved_before_import(self):
        marker = self.root / "imported"
        code = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        self.install("dup", code)
        self.install("openai", code)
        self.install("mismatch", code, id="other")
        self.install("bad_api", code, api_version=2)
        self.install("bad_path", code, entrypoint="../provider:Provider")
        self.install("disabled", code)
        with self.assertLogs("app.models.providers.registry", "WARNING") as logs:
            registry = Registry(
                self.root,
                [
                    "bad_path",
                    "../disabled",
                    "openai",
                    "Bad",
                    "dup",
                    "dup",
                    "mismatch",
                    "bad_api",
                    "missing",
                    "bad:name",
                    "2bad",
                    {"id": "disabled"},
                ],
            )
        self.assertFalse(marker.exists())
        self.assertEqual(list(registry.providers), ["openai"])
        self.assertIn("重复", registry.reason("dup"))
        self.assertNotIn("../disabled", str(logs.output))

    def test_failed_import_and_incomplete_implementations_are_isolated(self):
        self.install()
        self.install("bad", "raise RuntimeError('credential-never-log')")
        self.install("dependency", "import nonexisting_provider_dependency")
        self.install("incomplete", capabilities={"verify_account": True})
        self.install("bad_params", _ENTRY.replace("ctx, request", "ctx"))
        self.install("exit_now", "raise SystemExit('credential-never-log')")
        with self.assertLogs("app.models.providers.registry", "WARNING") as logs:
            registry = Registry(
                self.root,
                ["bad", "incomplete", "bad_params", "dependency", "exit_now", "sample"],
            )
        self.assertEqual(list(registry.providers), ["openai", "sample"])
        self.assertNotIn("credential-never-log", str(logs.output))
        self.assertEqual(len(registry.failures), 5)

    def test_out_of_tree_link_is_rejected(self):
        directory = self.install()
        outside = self.root / "outside"
        outside.mkdir()
        link = directory / "other"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertLogs("app.models.providers.registry", "WARNING"):
            registry = Registry(self.root, ["sample"])
        self.assertIn("链接", registry.reason("sample"))

    def test_placeholder_is_public_display_text_only(self):
        spec = {
            **_MANIFEST["fields"][0],
            "placeholder": "请输入工作账号",
            "required": False,
        }
        self.install(fields=[spec])
        registry = Registry(self.root, ["sample"])
        self.assertEqual(
            registry.public()[1]["fields"][0]["placeholder"], spec["placeholder"]
        )
        self.assertEqual(registry.get("sample").manifest.validate({}, {}), ({}, {}))
        for invalid in (False, 123, None, [], " ", "x" * 257, "a\x00b"):
            with self.subTest(invalid=invalid), self.assertRaises(ManifestError):
                parse_manifest(
                    yaml.safe_dump(
                        {**_MANIFEST, "fields": [{**spec, "placeholder": invalid}]}
                    ),
                    "sample",
                )

    def test_safe_yaml_field_schema_and_input_types(self):
        for change in (
            {
                "fields": [
                    {"name": "token", "type": "secret", "label": "密钥", "default": ""}
                ]
            },
            {"fields": [_MANIFEST["fields"][0]] * 2},
            {"fields": [{"name": "v", "type": "remote", "label": "值"}]},
            {
                "fields": [
                    {"name": "v", "type": "number", "label": "值", "max": 0, "min": 1}
                ]
            },
            {"capabilities": {"manual_models": "true"}},
            {"api_version": True},
            {"config_version": 0},
            {"version": 1},
        ):
            with self.subTest(change=change), self.assertRaises(ManifestError):
                parse_manifest(yaml.safe_dump({**_MANIFEST, **change}), "sample")
        for body in ("id: sample\nid: other", "!!python/object:untrusted {}"):
            with self.assertRaises(ManifestError):
                parse_manifest(body, "sample")
        manifest = parse_manifest(yaml.safe_dump(_MANIFEST), "sample")
        public = {"account": " ab ", "zone": "a"}
        secrets = {"password": "  password  "}
        self.assertEqual(
            manifest.validate(public, secrets),
            ({"account": "ab", "zone": "a", "fast": False, "limit": 10}, secrets),
        )
        for bad in (
            {"fast": 1},
            {"limit": True},
            {"limit": 100},
            {"limit": float("nan")},
            {"zone": "c"},
            {"account": " "},
            {"password": "leak"},
            {"path": "bad"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ProviderError):
                manifest.validate({**public, **bad}, secrets)
        with self.assertRaises(ProviderError):
            manifest.validate(public, {"password": 10})
