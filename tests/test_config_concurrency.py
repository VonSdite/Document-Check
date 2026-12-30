import sqlite3
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from unittest.mock import patch

import yaml
from flask import Flask

from app.infrastructure.config import (
    CONFIG_FILENAME,
    load_local_config,
    save_network_config,
)
from app.infrastructure.network import (
    access_urls,
    outbound_network_config,
    register_network_refresh,
)
from app.persistence.connection import close_db, get_db
from app.persistence.settings import get_setting, set_setting, set_settings
from tests import test_routes as fixtures


class ConfigConcurrencyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / CONFIG_FILENAME
        self.network = {
            "proxy_mode": "custom",
            "proxy": "http://127.0.0.1:3210",
            "ssl_verify": True,
        }

    def test_workers_initialize_one_shared_secret(self):
        with ProcessPoolExecutor(max_workers=4) as pool:
            configs = list(pool.map(load_local_config, [self.root] * 8, timeout=20))
        self.assertTrue(all(config == configs[0] for config in configs))
        self.assertEqual(yaml.safe_load(self.path.read_bytes()), configs[0])
        self.assertNotIn(b"\r", self.path.read_bytes())

    def test_interrupted_write_and_replacement_keep_configuration_complete(self):
        load_local_config(self.root)
        original = self.path.read_bytes()
        for operation in ("fsync", "replace"):
            with (
                self.subTest(operation=operation),
                patch(
                    f"app.infrastructure.config.os.{operation}",
                    side_effect=OSError("storage unavailable"),
                ),
            ):
                with self.assertRaises(OSError):
                    save_network_config(self.root, self.network)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse(list(self.root.glob(".config.yaml.*.tmp")))
        self.assertEqual(save_network_config(self.root, self.network), self.network)
        self.assertEqual(
            load_local_config(self.root)["secret_key"],
            yaml.safe_load(original)["secret_key"],
        )

    def test_invalid_config_preserves_file(self):
        self.path.write_bytes(b"- wrong\n- structure\n")
        with self.assertRaisesRegex(ValueError, "配置对象"):
            load_local_config(self.root)
        self.assertEqual(self.path.read_bytes(), b"- wrong\n- structure\n")

    def test_each_web_application_refreshes_only_network_settings(self):
        initial = load_local_config(self.root)

        def worker():
            app = Flask(__name__)
            app.config.update(
                ROOT_DIR=self.root, NETWORK=initial["network"], SECRET_KEY="worker"
            )
            register_network_refresh(app)
            app.add_url_rule("/", "network", outbound_network_config)
            return app.test_client()

        workers = [worker(), worker()]
        for client in workers:
            self.assertEqual(client.get("/").json, initial["network"])
        save_network_config(self.root, self.network)
        for client in workers:
            self.assertEqual(client.get("/").json, self.network)
            self.assertEqual(client.application.config["SECRET_KEY"], "worker")
        self.path.write_bytes(b"network: [")
        with self.assertLogs("app.infrastructure.network", level="WARNING"):
            self.assertEqual(workers[0].get("/").json, self.network)

    def test_access_url_formats_ipv6_and_wildcard(self):
        self.assertEqual(access_urls("::1", 5432), ["http://[::1]:5432"])
        self.assertEqual(access_urls("::", 5432), ["http://[::1]:5432"])


class RuntimeSettingsTest(unittest.TestCase):
    def setUp(self):
        case = fixtures.AdminSettingsRouteTest()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.app = case.app
        self.app.teardown_appcontext(close_db)
        self.client = case.client

    def test_write_failure_keeps_all_previous_limits(self):
        with self.app.app_context():
            db = get_db()
            db.execute(
                "CREATE TRIGGER fail_limit BEFORE UPDATE ON settings "
                "WHEN NEW.key='user_concurrency' BEGIN SELECT RAISE(ABORT, 'test failure'); END"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                set_settings({"global_concurrency": 4, "user_concurrency": 2})
            self.assertFalse(db.in_transaction)
            self.assertEqual(get_setting("global_concurrency"), 3)
            self.assertEqual(get_setting("user_concurrency"), 1)

    def test_partial_settings_post_keeps_other_values_and_rejects_bad_limits(self):
        with self.app.app_context():
            set_setting("user_concurrency", 2)
        self.client.post(
            "/admin/settings",
            data={"action": "concurrency", "document_check_rounds": 2},
        )
        self.client.post(
            "/admin/settings",
            data={
                "action": "concurrency",
                "user_concurrency": -1,
                "global_concurrency": 4,
            },
        )
        with self.app.app_context():
            self.assertEqual(get_setting("document_check_rounds"), 2)
            self.assertEqual(get_setting("user_concurrency"), 2)
            self.assertEqual(get_setting("global_concurrency"), 3)

    def test_ip_page_only_reads_its_own_section(self):
        with (
            patch(
                "app.web.suppression_rules._report_suppression_rule_rows",
                side_effect=AssertionError("多余的误报查询"),
            ),
            patch(
                "app.web.check_items._check_items_for_task_type",
                side_effect=AssertionError("多余的检查项查询"),
            ),
        ):
            page = self.client.get("/admin/settings?tab=ip_users")
            self.assertEqual(page.status_code, 200)
            self.assertIn("设置 IP 显示名称", page.text)
