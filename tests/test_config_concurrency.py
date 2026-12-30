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
