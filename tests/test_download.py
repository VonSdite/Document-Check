"""从不同工作目录直接运行单文件更新程序，全程使用本地 ZIP。"""

import ctypes
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from textwrap import dedent

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "Document-Check-master"
REQUIRED = ("run.py", "pyproject.toml", "uv.lock", "app/bootstrap/factory.py")


def snapshot(root):
    def describe(path):
        details = path.stat()
        return (
            details.st_ino,
            details.st_mtime_ns,
            details.st_file_attributes,
            hashlib.sha256(path.read_bytes()).digest() if path.is_file() else None,
        )

    return {
        path.relative_to(root).as_posix(): describe(path)
        for path in (root, *root.rglob("*"))
    }


@unittest.skipUnless(
    sys.platform == "win32" and shutil.which("pwsh.exe"), "需要 Windows 和 PowerShell 7"
)
class DownloadScriptTest(unittest.TestCase):
    def setUp(self):
        temp_root = ROOT / "tmp"
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temp_root, prefix="更新测试 ")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "安装 基准'目录"
        self.base.mkdir()
        self.script = self.base / "download.cmd"
        shutil.copyfile(ROOT / "download.cmd", self.script)
        self.install = self.base / PROJECT
        self.extensions = self.install / "extensions"
        self.archive = Path(self.temp.name) / "本地 安装包'测试.zip"
        self.sibling = self.base / "extensions"
        self.sibling.mkdir()
        (self.sibling / "旁边的文件").write_bytes(b"outside installation")
        self.before = snapshot(self.sibling)

    def build(self, extra=(), *, required=REQUIRED, source="new", root=PROJECT):
        with zipfile.ZipFile(
            self.archive, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            archive.writestr(root + "/", "")
            for name in required:
                archive.writestr(f"{root}/{name}", source)
            for name in extra:
                archive.writestr(
                    f"{root}/{name}", "" if name.endswith("/") else "archive"
                )

    def update(self, *, ok=True, message=None):
        result = subprocess.run(
            [str(self.script)],
            cwd=self.temp.name,
            env={
                **os.environ,
                "DOCUMENTCHECK_UPDATE_ZIP": str(self.archive),
                "DOCUMENTCHECK_UPDATE_NO_PAUSE": "1",
            },
            capture_output=True,
            timeout=120,
        )
        output = (result.stdout + result.stderr).decode("utf-8", "replace")
        self.assertEqual(result.returncode, 0 if ok else 1, output)
        self.assertFalse(list(self.base.glob(".document-check-*")), output)
        self.assertEqual(snapshot(self.sibling), self.before)
        if ok:
            self.assertIn(str(self.install), output)
            self.assertIn("已原地保留本地扩展", output)
        else:
            self.assertIn("更新失败", output)
        if message:
            self.assertIn(message, output)
        return output

    def populate(self):
        folder = self.extensions / "model_providers" / "local_plugin"
        folder.mkdir(parents=True)
        (folder / "provider.py").write_bytes("自编插件".encode())
        (folder / "plugin.yaml").write_bytes(b"enabled: false")
        (self.extensions / "other" / "empty").mkdir(parents=True)
        hidden = self.extensions / "other" / "hidden.txt"
        hidden.write_bytes(bytes(range(256)))
        self.assertTrue(
            ctypes.windll.kernel32.SetFileAttributesW(
                str(hidden), stat.FILE_ATTRIBUTE_HIDDEN
            )
        )
        self.assertTrue(hidden.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
        (self.install / "instance").mkdir()
        (self.install / "instance" / "data.sqlite3").write_bytes(b"user data")
        (self.install / "config.yaml").write_bytes(b"private config")
        (self.install / "run.py").write_bytes(b"old")
        return snapshot(self.extensions)

    def test_repeat_merge_excludes_all_case_variants_files_and_local_data(self):
        expected = self.populate()
        key_file = self.install / "instance" / "model_credentials.key"
        key_file.write_bytes(b"private key")
        self.build(
            [
                "extensions",
                "Extensions/",
                "eXtEnSiOnS/model_providers/local_plugin/provider.py",
                "EXTENSIONS/new-plugin/config.py",
                "extensions/other/hidden.txt",
                "extensions/new-empty/",
                "CONFIG.YAML",
                "Instance/data.sqlite3",
                "instance/model_credentials.key",
                "instance/new-file",
                "sub/extensions/file.txt",
                "empty/",
            ]
        )
        for _ in range(2):
            self.update()
            self.assertEqual(snapshot(self.extensions), expected)
            self.assertEqual((self.install / "run.py").read_bytes(), b"new")
            self.assertEqual(
                (self.install / "config.yaml").read_bytes(), b"private config"
            )
            self.assertEqual(
                (self.install / "instance" / "data.sqlite3").read_bytes(), b"user data"
            )
            self.assertFalse((self.install / "instance" / "new-file").exists())
            self.assertEqual(key_file.read_bytes(), b"private key")
            self.assertTrue((self.install / "empty").is_dir())
            self.assertTrue((self.install / "sub/extensions/file.txt").is_file())
        plugin = self.extensions / "model_providers/local_plugin/provider.py"
        plugin.write_bytes(b"local edits")
        expected = snapshot(self.extensions)
        self.build(source="next")
        self.update()
        self.assertEqual(snapshot(self.extensions), expected)
        self.assertEqual((self.install / "pyproject.toml").read_bytes(), b"next")

    def test_download_archive_extraction_and_partial_copy_failure_then_retry(self):
        expected = self.populate()
        self.update(ok=False, message="下载")
        self.archive.write_bytes(b"truncated")
        self.update(ok=False, message="校验压缩包")
        self.assertEqual(snapshot(self.extensions), expected)
        self.build()
        with zipfile.ZipFile(self.archive) as archive:
            entry = archive.getinfo(PROJECT + "/run.py")
            offset = entry.header_offset + 30 + len(entry.filename.encode())
        data = bytearray(self.archive.read_bytes())
        data[offset] = 0xFF
        self.archive.write_bytes(data)
        self.update(ok=False, message="解压到暂存目录")
        self.assertEqual((self.install / "run.py").read_bytes(), b"old")
        self.assertEqual(snapshot(self.extensions), expected)
        self.build(["extensions/model_providers/new/provider.py"])
        locked = self.install / "pyproject.toml"
        locked.write_bytes(b"old")
        with locked.open("rb"):
            output = self.update(ok=False, message="合并主程序")
        self.assertIn("已写入部分主程序文件", output)
        self.assertEqual((self.install / "run.py").read_bytes(), b"new")
        self.assertEqual(locked.read_bytes(), b"old")
        self.assertEqual(snapshot(self.extensions), expected)
        self.update()
        self.assertEqual(locked.read_bytes(), b"new")
        self.assertEqual(snapshot(self.extensions), expected)

    def test_stored_entry_crc_mismatch_stops_before_merging(self):
        expected = self.populate()
        with zipfile.ZipFile(
            self.archive, "w", compression=zipfile.ZIP_STORED
        ) as archive:
            for path in REQUIRED:
                archive.writestr(f"{PROJECT}/{path}", "original-content")
        data = self.archive.read_bytes().replace(
            b"original-content", b"modified-content", 1
        )
        self.archive.write_bytes(data)
        self.update(ok=False, message="CRC")
        self.assertEqual((self.install / "run.py").read_bytes(), b"old")
        self.assertEqual(snapshot(self.extensions), expected)

    def test_unsafe_archives_stop_before_merging(self):
        expected = self.populate()
        for entries in (
            ["../outside"],
            [r"app\..\..\outside"],
            ["extra", "Extra/name"],
            ["app/BOOTSTRAP/factory.PY"],
            ["folder./file"],
            ["run.py:stream"],
            ["EXTENS~1/model_providers/alias.py"],
            ["app/AUX.txt"],
        ):
            with self.subTest(entries=entries):
                self.build(entries)
                self.update(ok=False, message="尚未写入")
        self.build(root="wrong-root")
        self.update(ok=False, message="顶层目录")
        self.build(required=REQUIRED[1:])
        self.update(ok=False, message="缺少主程序文件")
        for name in ("C:/outside", "/outside", PROJECT + "/app/link"):
            with self.subTest(name=name):
                self.build()
                entry = zipfile.ZipInfo(name)
                if name.endswith("/link"):
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                with zipfile.ZipFile(self.archive, "a") as archive:
                    archive.writestr(entry, "../../outside")
                self.update(ok=False, message="尚未写入")
        self.assertEqual((self.install / "run.py").read_bytes(), b"old")
        self.assertFalse((self.base / "outside").exists())
        self.assertEqual(snapshot(self.extensions), expected)

    def test_reparse_points_and_aliases_never_modify_external_content(self):
        import _winapi

        self.install.mkdir()
        other = Path(self.temp.name) / "outside"
        other.mkdir()
        local = other / "keep"
        local.write_bytes(b"original")
        _winapi.CreateJunction(str(other), str(self.extensions))
        expected = snapshot(other)
        self.build(["extensions/keep"])
        self.update(message="请人工核对")
        self.assertTrue(self.extensions.is_junction())
        self.assertEqual(snapshot(other), expected)
        link = self.install / "app" / "outside"
        _winapi.CreateJunction(str(other), str(link))
        self.build(["app/outside/keep"], source="dangerous")
        self.update(ok=False, message="重解析点")
        self.assertEqual((self.install / "run.py").read_bytes(), b"new")
        self.assertEqual(snapshot(other), expected)
        self.extensions.rmdir()
        self.extensions.write_bytes(b"user file")
        self.build(["Extensions/incoming"])
        self.update(message="请人工核对")
        self.assertEqual(self.extensions.read_bytes(), b"user file")
        self.assertEqual(snapshot(other), expected)

    def test_install_root_junction_and_destination_conflict(self):
        import _winapi

        self.build()
        other = Path(self.temp.name) / "outside"
        other.mkdir()
        _winapi.CreateJunction(str(other), str(self.install))
        self.update(ok=False, message="重解析点")
        self.assertEqual(list(other.iterdir()), [])
        self.install.rmdir()
        expected = self.populate()
        (self.install / "app").write_bytes(b"file in the way")
        self.update(ok=False, message="类型冲突")
        self.assertEqual(snapshot(self.extensions), expected)
        self.assertEqual((self.install / "run.py").read_bytes(), b"old")

    def test_replacing_main_file_does_not_overwrite_hard_link_to_extension(self):
        self.extensions.mkdir(parents=True)
        keep = self.extensions / "mine.py"
        keep.write_bytes(b"local script")
        (self.install / "run.py").hardlink_to(keep)
        expected = snapshot(self.extensions)
        self.build()
        self.update()
        self.assertEqual(snapshot(self.extensions), expected)
        self.assertEqual((self.install / "run.py").read_bytes(), b"new")

    def test_clean_install_boot_and_reload_user_edited_package_after_upgrade(self):
        import yaml

        from tests.fixtures.provider_server import demo_server

        def boot(code):
            program = (
                "from pathlib import Path\n"
                "from app.bootstrap.factory import create_app\n"
                "from app.models.providers.registry import registry_for\n"
                "app=create_app(Path.cwd())\nclient=app.test_client()\n"
                "assert client.get('/models').status_code == 200\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", program + code],
                cwd=self.install,
                env={
                    **os.environ,
                    "DOCUMENTCHECK_ROOT_DIR": str(self.install),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1",
                },
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(
                result.returncode, 0, result.stderr.decode("utf-8", "replace")
            )

        with zipfile.ZipFile(
            self.archive, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for item in [
                ROOT / "run.py",
                ROOT / "pyproject.toml",
                ROOT / "uv.lock",
                ROOT / "config.example.yaml",
                *(ROOT / "app").rglob("*"),
            ]:
                if item.is_file() and "__pycache__" not in item.parts:
                    archive.write(
                        item, PROJECT + "/" + item.relative_to(ROOT).as_posix()
                    )
            archive.writestr(
                PROJECT + "/Extensions/model_providers/demo_workspace/plugin.yaml",
                "from zip",
            )
        self.update()
        self.assertFalse((self.extensions / "model_providers").exists())
        boot("assert list(registry_for(app).providers)==['openai']")
        local = self.extensions / "model_providers/demo_workspace"
        shutil.copytree(
            ROOT / "tests/fixtures/model_providers/demo_workspace",
            local,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        with (local / "provider.py").open(
            "a", encoding="utf-8", newline="\n"
        ) as package:
            package.write("\n    user_revision = 17\n")
        config = self.install / "config.yaml"
        settings = yaml.safe_load(config.read_text(encoding="utf-8"))
        settings["extensions"] = {"model_providers": {"enabled": ["demo_workspace"]}}
        settings["network"] = {"proxy_mode": "system", "ssl_verify": True}
        config.write_text(yaml.safe_dump(settings), encoding="utf-8", newline="\n")
        expected = snapshot(self.extensions)
        probe = dedent(
            """
            import json
            from app.models.service import get_enabled_models

            assert registry_for(app).get("demo_workspace").implementation.user_revision == 17
            connection = {"provider_type": "demo_workspace", "config": {"workspace": "local"}}
            response = client.post("/models/fetch", json=connection)
            assert response.json["fetched_models"] == ["workspace-vision"], response.json
            """
        )
        save = dedent(
            """
            detail = response.json["model_details"][0]
            model = {
                "model_name": detail.pop("id"),
                "catalog_proof": detail.pop("catalog_proof"),
                "capabilities": detail,
            }
            saved = client.post("/models", data={
                "name": "本地演示",
                "provider_type": connection["provider_type"],
                "config": json.dumps(connection["config"]),
                "model_configs": json.dumps([model]),
            }, headers={"Accept": "application/json"})
            assert saved.json["ok"], saved.json
            """
        )
        reuse = dedent(
            """
            with app.app_context():
                [saved] = get_enabled_models("ip:127.0.0.1")
            assert saved["provider_name"] == "本地演示"
            assert saved["model_name"] == "workspace-vision"
            tested = client.post("/models/test", json={
                **connection,
                "provider_id": saved["provider_id"],
                "model_name": saved["model_name"],
            })
            assert tested.json["ok"], tested.json
            """
        )
        with demo_server(Path(self.temp.name) / "https") as server:
            boot(probe + save)
            (self.install / "run.py").write_bytes(b"previous version")
            self.update()
            self.assertEqual(
                (self.install / "run.py").read_bytes(), (ROOT / "run.py").read_bytes()
            )
            boot(probe + reuse)
            [request] = server.requests("/workspace/chat")
            self.assertTrue(request["stream"])
            self.assertEqual(request["options"]["workspace"], "local")
        self.assertEqual(snapshot(self.extensions), expected)
