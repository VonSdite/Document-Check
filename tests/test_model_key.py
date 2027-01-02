"""主密钥在独立运行目录中初始化、校验、恢复和跨进程读取。"""

import base64
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import yaml

from app.bootstrap.factory import create_app
from app.infrastructure.runtime import create_task_app
from app.models.providers.credentials import stored_credentials
from app.models.service import get_enabled_models
from app.persistence.connection import get_db
from app.persistence.model_key import KEY_FILENAME, KEY_FINGERPRINT
from app.persistence.schema import init_db
from app.persistence.settings import get_setting

OWNER = "ip:127.0.0.1"


def random_key():
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


class ModelKeyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / "instance" / KEY_FILENAME
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("DOCUMENTCHECK_MODEL_KEY", None)
        self.enterContext(patch("app.infrastructure.runtime._configure_logging"))
        self.enterContext(patch("app.bootstrap.factory.configure_access_logging"))

    def configure(self, **options):
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(
                {"model_credentials": {"allow_ip_credentials": True, **options}}
            ),
            encoding="utf-8",
            newline="\n",
        )

    def save(self, app, *, ok=True):
        response = app.test_client().post(
            "/models",
            data={
                "name": "服务",
                "api_base": "https://example.test",
                "api_key": "test-api-key",
                "models": "m",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(response.json["ok"], ok, response.json)

    def check_stored(self, app):
        with app.app_context():
            row = get_db().execute("SELECT * FROM model_credentials").fetchone()
            self.assertNotIn(b"test-api-key", row["ciphertext"])
            _, secrets = stored_credentials(
                OWNER, row["provider_id"], "openai", row["id"]
            )
            self.assertEqual(secrets, {"api_key": "test-api-key"})

    def test_default_install_keeps_key_outside_database_and_config(self):
        app = create_app(self.root)
        raw = self.file.read_bytes()
        key = raw.decode().strip()
        self.assertEqual(len(base64.urlsafe_b64decode(key)), 32)
        self.assertNotEqual(key, app.secret_key)
        config = (self.root / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn(key, config)
        self.assertNotIn("master_key", config)
        if os.name != "nt":
            self.assertEqual(self.file.stat().st_mode & 0o077, 0)
        with app.app_context():
            self.assertTrue(get_setting(KEY_FINGERPRINT))
            self.assertNotIn(key, "\n".join(get_db().iterdump()))
        self.save(app, ok=False)
        self.configure()
        app = create_app(self.root)
        self.save(app)
        page = app.test_client().get("/models").text
        for secret in (key, "test-api-key", "恢复凭据服务", "配置主密钥"):
            self.assertNotIn(secret, page)
        self.check_stored(create_app(self.root))
        self.check_stored(create_task_app(self.root))
        self.assertEqual(self.file.read_bytes(), raw)

    def test_missing_file_even_before_first_save_and_corrupt_file_block_regeneration(
        self,
    ):
        self.configure()
        create_app(self.root)
        original = self.file.read_bytes()
        self.file.unlink()
        with self.assertLogs("app.persistence.model_key", "ERROR"):
            self.save(create_app(self.root), ok=False)
        self.assertFalse(self.file.exists())
        self.file.write_bytes(original)
        self.save(create_app(self.root))
        for raw in (None, b"", b"\xff", random_key().encode()):
            with self.subTest(size=len(raw) if raw is not None else None):
                if raw is None:
                    self.file.unlink()
                else:
                    self.file.write_bytes(raw)
                with self.assertLogs("app.persistence.model_key", "ERROR") as logs:
                    app = create_app(self.root)
                    worker = create_task_app(self.root)
                self.assertFalse(worker.config["MODEL_CREDENTIAL_KEY"])
                self.assertNotIn(original.decode().strip(), str(logs.output))
                self.save(app, ok=False)
                with app.app_context():
                    self.assertEqual(get_enabled_models(OWNER), [])
                    self.assertEqual(
                        get_db()
                        .execute("SELECT COUNT(*) FROM model_credentials")
                        .fetchone()[0],
                        1,
                    )
                self.assertEqual(
                    self.file.read_bytes() if self.file.exists() else None, raw
                )
        self.file.write_bytes(original)
        self.check_stored(create_app(self.root))

    def test_changed_configuration_cannot_replace_local_key(self):
        self.configure()
        self.save(create_app(self.root))
        original = self.file.read_bytes()
        self.configure(master_key=random_key())
        self.check_stored(create_app(self.root))
        self.check_stored(create_task_app(self.root))
        self.assertEqual(self.file.read_bytes(), original)

    def test_external_key_precedence_and_wrong_or_missing_override(self):
        external = random_key()
        self.configure()
        os.environ["DOCUMENTCHECK_MODEL_KEY"] = external
        self.save(create_app(self.root))
        self.assertFalse(self.file.exists())
        self.configure(master_key=external)
        for key in ("", "invalid", random_key()):
            os.environ["DOCUMENTCHECK_MODEL_KEY"] = key
            with self.assertLogs("app.persistence.model_key", "ERROR") as logs:
                self.save(create_app(self.root), ok=False)
            self.assertNotIn(external, str(logs.output))
            self.assertFalse(self.file.exists())
        os.environ["DOCUMENTCHECK_MODEL_KEY"] = external
        self.check_stored(create_app(self.root))
        self.check_stored(create_task_app(self.root))
        self.assertFalse(self.file.exists())

    def test_database_without_fingerprint_checks_existing_ciphertext_first(self):
        original = random_key()
        self.configure()
        os.environ["DOCUMENTCHECK_MODEL_KEY"] = original
        app = create_app(self.root)
        self.save(app)
        with app.app_context(), get_db() as db:
            db.execute("DELETE FROM settings WHERE key=?", (KEY_FINGERPRINT,))
        for key in ("", random_key()):
            os.environ["DOCUMENTCHECK_MODEL_KEY"] = key
            with self.assertLogs("app.persistence.model_key", "ERROR"):
                blocked = create_app(self.root)
            self.assertFalse(self.file.exists())
            with blocked.app_context():
                self.assertIsNone(get_setting(KEY_FINGERPRINT))
            self.save(blocked, ok=False)
        os.environ["DOCUMENTCHECK_MODEL_KEY"] = original
        restored = create_app(self.root)
        self.check_stored(restored)
        with restored.app_context():
            self.assertTrue(get_setting(KEY_FINGERPRINT))

    def test_cache_alone_also_requires_original_key(self):
        self.configure()
        app = create_app(self.root)
        self.save(app)
        with app.app_context(), get_db() as db:
            row = db.execute("SELECT * FROM model_credentials").fetchone()
            binding, _ = stored_credentials(
                OWNER, row["provider_id"], "openai", row["id"]
            )
            cache = binding.seal("cache", {"session": "test-session"})
            db.execute(
                "UPDATE model_credentials SET ciphertext=NULL, secret_names_json='[]', cache=?",
                (cache,),
            )
            db.execute("DELETE FROM settings WHERE key=?", (KEY_FINGERPRINT,))
        original = self.file.read_bytes()
        self.file.unlink()
        with self.assertLogs("app.persistence.model_key", "ERROR"):
            self.assertFalse(create_app(self.root).config["MODEL_CREDENTIAL_KEY"])
        self.assertFalse(self.file.exists())
        self.file.write_bytes(original)
        restored = create_app(self.root)
        with restored.app_context():
            self.assertTrue(get_setting(KEY_FINGERPRINT))
            self.assertEqual(
                binding.open("cache", binding.current()["cache"]),
                {"session": "test-session"},
            )

    def test_task_startup_keeps_uninitialized_database_read_only(self):
        with create_task_app(self.root).app_context():
            init_db()
        worker = create_task_app(self.root)
        self.assertFalse(worker.config["MODEL_CREDENTIAL_KEY"])
        self.assertFalse(self.file.exists())
        with worker.app_context():
            self.assertIsNone(get_setting(KEY_FINGERPRINT))

    def test_parallel_initialization_uses_one_key(self):
        with create_task_app(self.root).app_context():
            init_db()

        def start(_):
            return create_app(self.root).config["MODEL_CREDENTIAL_KEY"]

        with ThreadPoolExecutor(max_workers=4) as workers:
            keys = list(workers.map(start, range(4)))
        self.assertEqual(keys, [self.file.read_text().strip()] * 4)
