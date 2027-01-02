"""通过实际 HTTP、HTTPS 和任务进程验收独立复制的 v1 提供商。"""

import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import yaml

from app.bootstrap.factory import create_app
from app.models.client import (
    run_check,
    run_image_check,
    run_multimodal_document_check,
    run_rule_analysis,
)
from app.models.errors import LLMRequestCanceled
from app.models.providers.contracts import ProviderError
from app.models.providers.credentials import stored_credentials
from app.models.providers.runtime import bound_call
from app.models.providers.snapshots import check_snapshot, request_binding
from app.models.service import _find_enabled_model, get_enabled_models
from app.models.session_pool import _reset_http_session_pools
from app.persistence.connection import get_db
from app.persistence.schema import init_db
from app.persistence.settings import migrate_ip_owner_to_subject, set_setting
from app.tasks.processes import TaskWorkerProcess
from app.tasks.retries import TaskRetryError, request_task_retry
from app.tasks.runner import TaskRunner
from tests.fixtures.provider_demo import (
    PASSWORD,
    TYPES,
    account_data,
    copy_demo,
    save_form,
)
from tests.fixtures.provider_server import demo_server

OWNER = "ip:127.0.0.1"
OTHER = "ip:192.0.2.25"


def write_demo_config(root, enabled, *, network=None):
    if network is None:
        network = {"proxy_mode": "system", "ssl_verify": True}
    (root / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "extensions": {"model_providers": {"enabled": enabled}},
                "model_credentials": {"allow_ip_credentials": True},
                "network": network,
            }
        ),
        encoding="utf-8",
        newline="\n",
    )


class PluginTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.server = self.enterContext(demo_server(self.root / "https"))
        self.enterContext(patch("app.infrastructure.runtime._configure_logging"))
        self.enterContext(patch("app.bootstrap.factory.configure_access_logging"))
        self.enterContext(patch("app.models.client._wait_before_retry"))
        self.addCleanup(_reset_http_session_pools)
        for kind in TYPES:
            copy_demo(self.root, kind)
        self.enterContext(patch.dict(os.environ, {"DOCUMENTCHECK_MODEL_KEY": ""}))
        self.restart()
        self.key = self.app.config["MODEL_CREDENTIAL_KEY"]

    def restart(self, enabled=TYPES):
        write_demo_config(self.root, enabled)
        self.app = create_app(self.root)
        self.app.testing = True
        self.client = self.app.test_client()

    def save(self, payload=None, *, models=None, owner=OWNER, ok=True):
        response = self.client.post(
            "/models",
            data=save_form(payload or account_data(), models),
            environ_overrides={"REMOTE_ADDR": owner.removeprefix("ip:")},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 200 if ok else 400, response.data)
        self.assertEqual(response.json["ok"], ok)
        return response.json

    def query(self, sql, params=()):
        with self.app.app_context():
            return [dict(row) for row in get_db().execute(sql, params)]

    def model(self, owner=OWNER, index=0):
        with self.app.app_context():
            option = get_enabled_models(owner)[index]
            return _find_enabled_model(option["id"], owner)

    def invoke(self, model, **kwargs):
        with self.app.app_context():
            return run_check(
                **request_binding(model),
                **self.app.config["NETWORK"],
                model_name=model["model_name"],
                check_name="检查",
                prompt="检查",
                document_text="待检查文档",
                **kwargs,
            )

    def test_documented_minimal_provider_loads_and_runs_streamed_requests(self):
        guide = (
            Path(__file__).resolve().parents[1] / "docs/model-providers.md"
        ).read_text(encoding="utf-8")
        example = guide.split("### 最小可运行包", 1)[1].split("### 清单与能力", 1)[0]
        folder = self.root / "extensions/model_providers/sample"
        folder.mkdir()
        for kind, name in (("yaml", "plugin.yaml"), ("python", "provider.py")):
            source = example.split(f"```{kind}\n", 1)[1].split("```", 1)[0]
            (folder / name).write_text(source, encoding="utf-8", newline="\n")
        self.restart(["sample"])
        connection = {"provider_type": "sample"}
        row = {"model_name": "compatible"}
        result = self.client.post("/models/test", json={**connection, **row})
        self.assertTrue(result.json["ok"], result.json)
        self.save(connection, models=[row])
        self.assertTrue(self.invoke(self.model()))
        requests = self.server.requests("/v1/chat/completions")
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(payload["stream"] for payload in requests))

    def test_account_draft_authorized_directory_manual_inference_and_safe_storage(self):
        data = account_data(draft_id=uuid.uuid4().hex)
        self.assertEqual(self.client.get("/models").status_code, 200)
        self.assertFalse(self.server.calls)
        response = self.client.post("/models/verify", json=data)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertIn("a***", response.json["message"])
        self.assertEqual(len(self.server.calls), 1)
        response = self.client.post("/models/fetch", json=data)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(
            response.json["fetched_models"], ["vision-a", "vision-b", "text-only"]
        )
        detail = response.json["model_details"][0]
        self.assertEqual(detail["context_tokens"], 8192)
        self.assertEqual(response.json["fetched_count"], 3)
        self.assertNotIn(PASSWORD, response.text)
        model = {"model_name": "manual-model", "reasoning_effort": "high"}
        test = self.client.post("/models/test", json={**data, **model})
        self.assertEqual(test.status_code, 200, test.json)
        self.assertIn("elapsed_ms", test.json)
        self.assertEqual(len(self.server.requests("/session")), 1)
        payload = self.server.requests("/chat/east")[0]
        self.assertEqual(
            payload["messages"], [{"role": "user", "content": "请只回复 OK。"}]
        )
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertEqual(payload["routing"], ["east"])
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.save(
            data, models=[model, {**model, "force_disable_thinking": True}, model]
        )
        saved = self.query("SELECT * FROM user_model_providers")[0]
        self.assertEqual(saved["provider_type"], "demo_account")
        self.assertIsNone(saved["api_key"])
        self.assertNotIn(PASSWORD, str(saved))
        with self.app.app_context():
            self.assertEqual(len(get_enabled_models(OWNER)), 2)
        self.assertIn("演示检查通过", self.invoke(self.model()))
        self.assertEqual(len(self.server.requests("/session")), 2)
        credentials = self.query("SELECT * FROM model_credentials")[0]
        self.assertEqual(credentials["auth_status"], "verified")
        html = self.client.get("/models").text
        for secret in (PASSWORD, "private-token-", "private-response"):
            self.assertNotIn(secret, html)
            self.assertNotIn(secret, str(credentials))
        self.assertEqual(len(self.server.requests("/session")), 2)
        self.assertFalse(self.client.post("/models/verify", json=data).json["ok"])

    def test_reveal_only_current_owners_saved_secret(self):
        self.save()
        row = self.query("SELECT id, revision FROM user_model_providers")[0]
        url = "/models/reveal"
        headers = {"X-Requested-With": "fetch"}
        body = {
            "provider_id": row["id"],
            "revision": row["revision"],
            "field": "password",
        }
        result = self.client.post(url, headers=headers, json=body)
        self.assertEqual(result.json, {"ok": True, "value": PASSWORD})
        self.assertTrue(result.cache_control.no_store)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, json=body).status_code, 403)
        for change, extra in (
            ({"field": "account"}, {}),
            ({"field": "token"}, {}),
            ({"field": ["password"]}, {}),
            ({"revision": None}, {}),
            ({"revision": row["revision"] + 1}, {}),
            ({}, {"environ_overrides": {"REMOTE_ADDR": OTHER.removeprefix("ip:")}}),
            ({}, {"headers": {**headers, "Origin": "https://other.invalid"}}),
        ):
            result = self.client.post(
                url, json={**body, **change}, **({"headers": headers} | extra)
            )
            self.assertIn(result.status_code, (400, 403))
            self.assertNotIn(PASSWORD, result.text)
        self.app.config["ALLOW_IP_CREDENTIALS"] = False
        result = self.client.post(url, headers=headers, json=body)
        self.assertEqual(result.status_code, 400)
        self.assertNotIn(PASSWORD, result.text)
        self.assertFalse(self.server.calls)

    def test_short_secret_does_not_hide_unrelated_model_names(self):
        response = self.client.post(
            "/models/fetch", json=account_data(secrets={"password": "a"})
        )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertIn("vision-a", response.json["fetched_models"])

    def test_unsupported_and_narrowed_capabilities_and_second_manifest(self):
        data = {
            "provider_type": "demo_workspace",
            "config": {"workspace": "lab", "priority": 4, "compact": False},
        }
        self.assertEqual(
            self.client.post("/models/verify", json=data).json["code"],
            "unsupported_action",
        )
        self.assertEqual(
            self.client.post(
                "/models/test", json={**data, "model_name": "manual"}
            ).status_code,
            400,
        )
        self.assertEqual(self.save(data, ok=False)["code"], "unsupported_action")
        fetch = self.client.post("/models/fetch", json=data)
        self.assertEqual(fetch.status_code, 200, fetch.json)
        detail = fetch.json["model_details"][0]
        row = {
            "model_name": detail["id"],
            "catalog_proof": detail["catalog_proof"],
            "capabilities": {"supports_images": True},
        }
        tampered = {**row, "capabilities": {"supports_images": False}}
        self.assertEqual(
            self.save(data, models=[tampered], ok=False)["code"], "invalid_config"
        )
        for path in ("warmup", "test"):
            result = self.client.post("/models/" + path, json={**data, **row})
            self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.server.requests("/warmup")[0]["workspace"], "lab")
        self.assertEqual(
            self.server.requests("/workspace/chat")[0]["options"], data["config"]
        )
        self.save(data, models=[row])
        self.assertEqual(self.model()["config_version"], 2)
        self.assertIn("演示检查通过", self.invoke(self.model()))
        for changes in ({"reasoning_effort": "high"}, {"force_disable_thinking": True}):
            self.save(data, models=[{**row, **changes}], ok=False)
            self.save(
                account_data(),
                models=[
                    {
                        **changes,
                        "model_name": "text-only",
                        "capabilities": {
                            "disable_thinking": False,
                            "reasoning_efforts": [],
                        },
                    }
                ],
                ok=False,
            )
        self.assertEqual(
            self.client.post(
                "/models/warmup", json={**account_data(), "model_name": "a"}
            ).status_code,
            400,
        )

    def test_failed_empty_and_canceled_discovery_allow_manual_save_without_login(self):
        for account, status in (("offline", 400), ("empty", 200)):
            data = account_data(config={"account": account, "region": "west"})
            result = self.client.post("/models/fetch", json=data)
            self.assertEqual(result.status_code, status, result.data)
            self.assertNotIn("private-response", result.text)
            if status == 200:
                self.assertEqual(result.json["model_details"], [])
            count = len(self.server.calls)
            self.save(data)
            self.assertEqual(len(self.server.calls), count)
        self.assertTrue(
            all(
                row["api_base"] == ""
                for row in self.query("SELECT api_base FROM user_model_providers")
            )
        )
        slow = account_data(
            config={"account": "slow", "region": "east"}, draft_id=uuid.uuid4().hex
        )
        with ThreadPoolExecutor(1) as pool:
            work = pool.submit(self.app.test_client().post, "/models/fetch", json=slow)
            try:
                self.assertTrue(self.server.waiting.wait(5))
                canceled = self.client.post(
                    "/models/cancel", json={"draft_id": slow["draft_id"]}
                )
                self.assertTrue(canceled.json["ok"])
                self.assertEqual(work.result(timeout=3).json["code"], "canceled")
            finally:
                self.server.release.set()

    def test_owner_type_target_and_draft_boundaries(self):
        self.save()
        row = self.query("SELECT * FROM user_model_providers")[0]
        edit = account_data(provider_id=row["id"], secrets={})
        for bad in (
            {**edit, "provider_type": "openai"},
            {**edit, "config": {"account": "bob", "region": "east"}},
            {**edit, "config": {"account": "alice", "region": "west"}},
            {**edit, "config": {**edit["config"], "password": "bad"}},
            {**edit, "secrets": {"undeclared": "password"}},
            {**edit, "revision": row["revision"] + 1},
            {**edit, "entrypoint": "bad:Code"},
        ):
            with self.subTest(data=bad):
                self.assertEqual(
                    self.client.post("/models/verify", json=bad).status_code, 400
                )
        self.assertEqual(
            self.client.post(
                "/models/verify",
                json=edit,
                environ_overrides={"REMOTE_ADDR": "192.0.2.25"},
            ).status_code,
            400,
        )
        self.assertFalse(self.server.calls)
        draft = {**edit, "draft_id": uuid.uuid4().hex}
        self.assertTrue(self.client.post("/models/verify", json=draft).json["ok"])
        self.assertEqual(
            self.client.post(
                "/models/verify", json={**draft, "secrets": {"password": "another"}}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/models/verify", json={**edit, "secrets": {"password": "wrong"}}
            ).json["code"],
            "invalid_credentials",
        )
        self.assertEqual(self.query("SELECT * FROM user_model_providers")[0], row)
        self.assertIn("演示检查通过", self.invoke(self.model()))
        self.assertEqual(self.server.requests("/session")[-1]["password"], PASSWORD)

    def test_web_workers_share_verification_and_cancellation_without_storing_draft_tokens(
        self,
    ):
        first = self.app
        first.config["WEB_WORKERS"] = 2
        self.app = create_app(self.root)
        self.app.testing = True
        self.client = self.app.test_client()
        self.app.config["WEB_WORKERS"] = 2
        data = account_data(draft_id=uuid.uuid4().hex)
        result = first.test_client().post("/models/verify", json=data)
        self.assertTrue(result.json["ok"])
        markers = self.query("SELECT * FROM model_provider_drafts")
        self.assertEqual(markers[0]["verified"], 1)
        for secret in (PASSWORD, "private-token-", "alice"):
            self.assertNotIn(secret, str(markers))
        changed = {**data, "secrets": {"password": "changed"}}
        self.assertEqual(
            self.client.post("/models/fetch", json=changed).json["code"], "canceled"
        )
        self.save(data)
        self.assertEqual(
            self.query("SELECT auth_status FROM model_credentials")[0]["auth_status"],
            "verified",
        )
        self.assertEqual(
            first.test_client().post("/models/fetch", json=data).json["code"],
            "canceled",
        )
        slow = account_data(
            config={"account": "slow", "region": "east"}, draft_id=uuid.uuid4().hex
        )
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(first.test_client().post, "/models/fetch", json=slow)
            try:
                self.assertTrue(self.server.waiting.wait(5))
                self.client.post("/models/cancel", json={"draft_id": slow["draft_id"]})
                self.assertEqual(pending.result(timeout=3).json["code"], "canceled")
            finally:
                self.server.release.set()

    def test_draft_timeout_clears_auth_state_and_verification(self):
        data = account_data(draft_id=uuid.uuid4().hex)
        self.assertTrue(self.client.post("/models/verify", json=data).json["ok"])
        with self.app.app_context(), get_db() as db:
            db.execute("UPDATE model_provider_drafts SET expires_at=0")
        self.assertEqual(self.client.post("/models/fetch", json=data).status_code, 200)
        self.assertEqual(len(self.server.requests("/session")), 2)

    def test_missing_key_ip_policy_credential_rotation_rebinding_and_owner_migration(
        self,
    ):
        self.app.config["MODEL_CREDENTIAL_KEY"] = ""
        failure = self.save(ok=False)
        self.assertIn("恢复原加密密钥", failure["error"])
        self.assertIn("恢复凭据服务", failure["hint"])
        page = self.client.get("/models").text
        self.assertIn(failure["hint"], page)
        self.assertNotIn("model_credentials.master_key", page)
        self.assertNotIn("DOCUMENTCHECK_MODEL_KEY", page)
        self.app.config.update(
            MODEL_CREDENTIAL_KEY=self.key, ALLOW_IP_CREDENTIALS=False
        )
        failure = self.save(ok=False)
        self.assertIn("allow_ip_credentials", failure["error"])
        self.assertIn("登录账号", failure["hint"])
        self.assertEqual(self.query("SELECT * FROM user_model_providers"), [])
        self.app.config["ALLOW_IP_CREDENTIALS"] = True
        self.save()
        original = self.model()
        self.invoke(original)
        provider_id = original["provider_id"]
        self.save(
            account_data(provider_id=provider_id, secrets={"password": "rotated"})
        )
        current = self.model()
        self.assertEqual(current["credential_id"], original["credential_id"])
        binding = self.query("SELECT * FROM model_credentials")[0]
        self.assertEqual(binding["version"], 2)
        self.assertIsNone(binding["cache"])
        self.invoke(original)
        self.assertEqual(self.server.requests("/session")[-1]["password"], "rotated")
        self.save(
            account_data(
                provider_id=provider_id, config={"account": "bob", "region": "west"}
            )
        )
        self.assertNotEqual(self.model()["credential_id"], original["credential_id"])
        with self.assertRaises(ProviderError):
            self.invoke(original)
        self.invoke(self.model())
        target = "cookie_session:alice"
        with self.app.app_context():
            self.assertTrue(migrate_ip_owner_to_subject("127.0.0.1", target))
            self.assertFalse(get_enabled_models(OWNER))
        self.assertIsNone(self.query("SELECT * FROM model_credentials")[0]["cache"])
        self.assertIn("演示检查通过", self.invoke(self.model(target)))
        with self.app.app_context():
            with self.assertRaises(ProviderError):
                stored_credentials(
                    OWNER,
                    provider_id,
                    "demo_account",
                    self.model(target)["credential_id"],
                )

    def test_disabling_ip_credentials_suspends_existing_bindings_and_private_cache(
        self,
    ):
        self.save()
        original = self.model()
        with patch.dict(self.app.config, ALLOW_IP_CREDENTIALS=False):
            self.assertIn("allow_ip_credentials", self.client.get("/models").text)
            with self.app.app_context():
                self.assertFalse(get_enabled_models(OWNER))
                self.assertIsNone(_find_enabled_model(original["id"], OWNER))
                with self.assertRaisesRegex(ProviderError, "allow_ip_credentials"):
                    check_snapshot(original, retry=True)
            with self.assertRaisesRegex(ProviderError, "allow_ip_credentials"):
                self.invoke(original)
            self.assertFalse(self.server.calls)
            self.save({"api_base": os.environ["DOCUMENTCHECK_DEMO_ORIGIN"]})
            anonymous = self.model()
            with self.app.app_context():
                call = bound_call(
                    request_binding(anonymous)["provider_snapshot"],
                    network=self.app.config["NETWORK"],
                    timeout=30,
                    action="inference",
                    model_id=anonymous["model_name"],
                )
                call.ctx.cache.set("session", "local", expires_at=4102444800)
                self.assertEqual(call.ctx.cache.get("session"), "local")
            self.assertFalse(
                self.query("SELECT id FROM model_credentials WHERE cache IS NOT NULL")
            )
        self.assertIn("演示检查通过", self.invoke(original))

    def test_http_supports_api_key_and_plugin_password(self):
        server = self.enterContext(demo_server(None))
        self.restart()
        builtin = {
            "api_base": os.environ["DOCUMENTCHECK_DEMO_ORIGIN"],
            "api_key": PASSWORD,
        }
        self.assertTrue(builtin["api_base"].startswith("http://"))
        with patch.object(server, "handle", wraps=server.handle) as handle:
            for data in (builtin, {**builtin, "provider_type": "openai"}):
                result = self.client.post("/models/fetch", json=data)
                self.assertEqual(result.json["fetched_models"], ["compatible"])
                self.assertEqual(
                    handle.call_args.args[1]["Authorization"], f"Bearer {PASSWORD}"
                )
            result = self.client.post(
                "/models/test", json={**builtin, "model_name": "compatible"}
            )
            self.assertTrue(result.json["ok"], result.json)
            self.save(builtin, models=[{"model_name": "compatible"}])
            self.assertIn("演示检查通过", self.invoke(self.model()))
            self.assertEqual(
                handle.call_args.args[1]["Authorization"], f"Bearer {PASSWORD}"
            )

        account = account_data()
        result = self.client.post("/models/verify", json=account)
        self.assertTrue(result.json["ok"], result.json)
        self.assertEqual(server.requests("/session")[0]["password"], PASSWORD)
        result = self.client.post("/models/fetch", json=account)
        self.assertIn("vision-a", result.json["fetched_models"])
        self.save(account, owner=OTHER)
        self.assertIn("演示检查通过", self.invoke(self.model(OTHER)))
        self.assertTrue(server.requests("/chat/east"))

    def test_model_requests_follow_global_ssl_verification(self):
        # 直连使用系统信任库，演示服务的自签名证书仅在关闭校验时可用。
        builtin = {
            "provider_type": "openai",
            "api_base": os.environ["DOCUMENTCHECK_DEMO_ORIGIN"],
            "api_key": PASSWORD,
        }
        self.save()
        model = self.model()
        for network in ({}, {"ssl_verify": True}, {"ssl_verify": False}):
            verify = network.get("ssl_verify", False)
            write_demo_config(self.root, TYPES, network=network)
            calls = len(self.server.calls)
            for action, data in (
                ("verify", account_data()),
                ("fetch", account_data()),
                ("fetch", builtin),
                ("test", {**builtin, "model_name": "compatible"}),
            ):
                with self.subTest(
                    network=network, action=action, provider=data["provider_type"]
                ):
                    response = self.client.post(f"/models/{action}", json=data)
                    self.assertNotIn(PASSWORD, response.text)
                    if verify:
                        self.assertEqual(
                            response.json["code"], "network_error", response.json
                        )
                    else:
                        self.assertEqual(response.status_code, 200, response.json)
            if verify:
                with self.assertRaises(ProviderError) as error:
                    self.invoke(model)
                self.assertEqual(error.exception.code, "network_error")
                self.assertEqual(len(self.server.calls), calls)
            else:
                self.assertIn("演示检查通过", self.invoke(model))

    def test_wrong_deployment_key_and_mismatched_record_stop_before_network(self):
        self.save()
        original = self.model()
        self.save(account_data(config={"account": "bob", "region": "west"}))
        with patch.dict(
            self.app.config,
            MODEL_CREDENTIAL_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
        ):
            with self.assertRaisesRegex(ProviderError, "原部署主密钥") as error:
                self.invoke(original)
            self.assertEqual(error.exception.code, "binding_invalid")
        with self.app.app_context(), get_db() as db:
            db.execute(
                """UPDATE model_credentials SET ciphertext=(
                   SELECT ciphertext FROM model_credentials WHERE id<>? LIMIT 1)
                   WHERE id=?""",
                (original["credential_id"], original["credential_id"]),
            )
        with self.assertRaises(ProviderError) as error:
            self.invoke(original)
        self.assertEqual(error.exception.code, "binding_invalid")
        self.assertNotIn(PASSWORD, str(error.exception))
        self.assertFalse(self.server.calls)

    def test_isolation_parallel_refresh_and_cancellation(self):
        self.save()
        self.save(account_data(config={"account": "bob", "region": "west"}))
        self.save(
            account_data(config={"account": "carol", "region": "west"}), owner=OTHER
        )
        first, second, other = self.model(), self.model(index=1), self.model(OTHER)
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(self.invoke, [first] * 6 + [second, other]))
            self.assertTrue(all("演示检查通过" in result for result in results))
            self.assertCountEqual(
                [row["account"] for row in self.server.requests("/session")],
                ["alice", "bob", "carol"],
            )
            self.server.expire.update(self.server.sessions)
            results = list(pool.map(self.invoke, [first] * 8))
            self.assertEqual(len(self.server.requests("/session")), 4)
            self.assertTrue(all("演示检查通过" in result for result in results))
            canceled = threading.Event()
            request = pool.submit(
                self.invoke, {**first, "model_name": "wait"}, cancel_event=canceled
            )
            try:
                self.assertTrue(self.server.waiting.wait(5))
                canceled.set()
                with self.assertRaises(LLMRequestCanceled):
                    request.result(timeout=3)
            finally:
                self.server.release.set()

    def test_refresh_budget_output_boundary_and_safe_errors(self):
        data = account_data(draft_id=uuid.uuid4().hex)
        with self.assertLogs("app.models", level="INFO") as logs:
            for name, ok, count, code in (
                ("expire-once", True, 2, ""),
                ("expired", False, 2, "auth_expired"),
                ("token-expired", True, 2, ""),
                ("bad-login", False, 1, "invalid_credentials"),
                ("forbidden", False, 1, "permission_denied"),
                ("missing", False, 1, "model_not_found"),
                ("busy", False, 3, "rate_limited"),
                ("redirect", False, 1, "protocol_error"),
                ("partial-expired", False, 1, "auth_expired"),
                ("thinking", True, 2, ""),
                ("blank", False, 3, "protocol_error"),
            ):
                with self.subTest(name=name):
                    response = self.client.post(
                        "/models/test", json={**data, "model_name": name}
                    )
                    self.assertEqual(response.json["ok"], ok, response.json)
                    if code:
                        self.assertEqual(response.json["code"], code, response.json)
                    calls = [
                        item
                        for item in self.server.requests("/chat/east")
                        if item["model"] == name
                    ]
                    self.assertEqual(len(calls), count)
                    if name == "thinking":
                        self.assertFalse(calls[-1]["enable_thinking"])
                    self.assertTrue(all(body["routing"] == ["east"] for body in calls))
                    self.assertNotIn("private-response", response.text)
        self.assertEqual(len(self.server.requests("/session")), 4)
        self.assertFalse(self.server.requests("/redirect-target"))
        for secret in (PASSWORD, "private-token-", "private-response"):
            self.assertNotIn(secret, str(logs.output))

    def test_streamed_image_document_video_and_rule_analysis_share_request_preparation(
        self,
    ):
        self.save()
        model = self.model()
        image = "data:image/png;base64,AAAA"
        with self.app.app_context():
            kwargs = dict(
                **request_binding(model),
                **self.app.config["NETWORK"],
                check_name="测试",
                model_name=model["model_name"],
                prompt="检查",
            )
            result = run_image_check(
                **kwargs, image_name="sample", image_position="1", image_data_url=image
            )
            self.assertIn("演示检查通过", result)
            for label in ("文档", "图片", "视频"):
                result = run_multimodal_document_check(
                    **kwargs, document_text=label, image_items=[{"data_url": image}]
                )
                self.assertIn("演示检查通过", result)
            self.assertIn(
                "演示检查通过",
                run_rule_analysis(
                    model=model,
                    network=self.app.config["NETWORK"],
                    instructions="分析",
                    content="规则",
                ),
            )
        self.assertEqual(len(self.server.requests("/chat/east")), 5)
        self.assertEqual(len(self.server.requests("/session")), 1)

    def submit(self, model):
        from app.persistence.check_item_pool import save_profile_check_items

        with self.app.app_context():
            db = get_db()
            check = db.execute(
                "SELECT id FROM check_items WHERE code='compliance'"
            ).fetchone()[0]
            save_profile_check_items("default", [check])
            db.commit()
            set_setting("document_check_rounds", 1)
        response = self.client.post(
            "/",
            data={
                "model_id": model["id"],
                "document": (io.BytesIO(b"example document"), "demo.txt"),
                "checks": str(check),
                "check_rounds": "1",
            },
        )
        self.assertEqual(response.status_code, 302)

    def check_upload(self, route, task_type, check, files):
        model = self.model()
        item = self.query("SELECT id FROM check_items WHERE code=?", (check,))[0]
        previous = len(self.query("SELECT id FROM tasks"))
        sent = len(self.server.requests("/chat/east"))
        response = self.client.post(
            route,
            data={"model_id": model["id"], "checks": str(item["id"]), **files},
        )
        self.assertEqual(response.status_code, 302)
        tasks = self.query("SELECT * FROM tasks ORDER BY id")
        self.assertEqual(len(tasks), previous + 1)
        task = tasks[-1]
        self.assertEqual(task["task_type"], task_type)
        self.assertEqual(task["provider_type"], "demo_account")
        self.assertEqual(task["credential_id"], model["credential_id"])
        self.assertEqual(
            json.loads(task["model_capabilities_json"]), model["capabilities"]
        )
        self.assertIsNone(task["api_key"])
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE tasks SET status='running', claim_token='upload' WHERE id=?",
                (task["id"],),
            )
        TaskRunner(self.app).run(task["id"], "upload")
        report = self.query("SELECT * FROM tasks WHERE id=?", (task["id"],))[0]
        self.assertEqual(report["status"], "completed", report["error"])
        for secret in (PASSWORD, "private-token-", "private-response"):
            self.assertNotIn(secret, str(report))
            self.assertNotIn(secret, self.client.get(f"/tasks/{task['id']}").text)
        calls = self.server.requests("/chat/east")[sent:]
        self.assertTrue(calls)
        for request in calls:
            self.assertEqual(request["routing"], ["east"])
            self.assertEqual(request["model"], model["model_name"])
            self.assertTrue(request["stream"])
            content = request["messages"][-1]["content"]
            if route in ("/images", "/videos"):
                self.assertTrue(any(part["type"] == "image_url" for part in content))
            else:
                self.assertIsInstance(content, str)
        return report

    def test_uploaded_document_comparisons_and_pdf_use_provider_and_complete(self):
        from tests.test_routes import _pdf_with_image_bytes

        self.save(
            models=[
                {"model_name": "vision-a", "capabilities": {"supports_images": True}}
            ]
        )
        self.check_upload(
            "/consistency",
            "consistency_check",
            "consistency-cross-document",
            {
                "master_documents": (io.BytesIO(b"Voltage 9V"), "master.txt"),
                "related_documents": (io.BytesIO(b"Voltage 12V"), "related.txt"),
            },
        )
        self.check_upload(
            "/language-consistency",
            "language_consistency_check",
            "language-consistency-cross-lingual",
            {
                "document_a": (io.BytesIO("安装说明\n电流 10A。".encode()), "zh.txt"),
                "document_b": (io.BytesIO(b"Installation\nCurrent 10A."), "en.txt"),
            },
        )
        self.check_upload(
            "/images",
            "image_check",
            "image-integrity-clarity",
            {"document": (_pdf_with_image_bytes(), "diagram.pdf")},
        )
        self.assertEqual(len(self.server.requests("/session")), 1)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg"
    )
    def test_uploaded_video_extracts_frames_and_streams_via_provider(self):
        self.save()
        path = self.root / "sample.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:size=320x240:rate=5:d=1.2",
                "-c:v",
                "mpeg4",
                "-threads",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-an",
                str(path),
            ],
            check=True,
            timeout=60,
        )
        report = self.check_upload(
            "/videos",
            "video_check",
            "video-installation-sequence",
            {"video": (io.BytesIO(path.read_bytes()), "sample.mp4")},
        )
        self.assertTrue(json.loads(report["document_meta_json"])["frames"])

    def test_text_only_model_cannot_be_forced_into_visual_submissions(self):
        self.save(
            models=[
                {"model_name": "text-only", "capabilities": {"supports_images": False}}
            ]
        )
        for route, field, filename, code in (
            ("/images", "document", "image.pdf", "image-integrity-clarity"),
            ("/videos", "video", "sample.mp4", "video-installation-sequence"),
        ):
            check = self.query("SELECT id FROM check_items WHERE code=?", (code,))[0]
            response = self.client.post(
                route,
                data={
                    "model_id": self.model()["id"],
                    "checks": str(check["id"]),
                    field: (io.BytesIO(b"file"), filename),
                },
                follow_redirects=True,
            )
            self.assertIn("不支持图片", response.text)
        self.assertEqual(self.query("SELECT * FROM tasks"), [])
        self.assertEqual(self.server.calls, [])

    def test_queued_worker_failure_recovery_retry_and_delete(self):
        self.save()
        model = self.model()
        self.submit(model)
        row = self.query("SELECT * FROM tasks")[0]
        self.assertEqual(row["credential_id"], model["credential_id"])
        self.assertEqual(row["provider_type"], "demo_account")
        self.assertIsNone(row["api_key"])
        self.assertNotIn(PASSWORD, str(row))
        self.restart([])
        self.assertIn(
            "扩展未启用", self.app.extensions["model_providers"].reason("demo_account")
        )
        with self.app.app_context():
            self.assertEqual(get_enabled_models(OWNER), [])
            self.assertIsNone(_find_enabled_model(model["id"], OWNER))
        self.submit(model)
        self.assertEqual(len(self.query("SELECT * FROM tasks")), 1)
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE tasks SET status='running', claim_token='first' WHERE id=?",
                (row["id"],),
            )
        TaskRunner(self.app).run(row["id"], "first")
        failed = self.query("SELECT * FROM tasks")[0]
        self.assertIn("扩展", failed["error"])
        with self.app.app_context(), self.assertRaisesRegex(TaskRetryError, "恢复"):
            request_task_retry(row["id"])
        self.restart()
        with self.app.app_context(), get_db() as db:
            self.assertEqual(request_task_retry(row["id"]), 1)
            db.execute(
                "UPDATE tasks SET status='running', claim_token='test' WHERE id=?",
                (row["id"],),
            )
        worker = TaskWorkerProcess(row["id"], "test", root_dir=self.root)
        worker.start()
        try:
            worker.allow_start()
            worker.join(60)
            self.assertEqual(worker.exitcode, 0)
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(5)
            worker.close_start()
        task = self.query("SELECT * FROM tasks")[0]
        self.assertEqual(task["status"], "completed", task["error"])
        self.assertIn("演示检查通过", task["result_json"])
        for secret in (PASSWORD, "private-token-", "private-response"):
            self.assertNotIn(secret, str(task))
            for log in (self.root / "instance" / "logs").glob("*.log"):
                self.assertNotIn(secret, log.read_text(encoding="utf-8"))
        self.restart([])
        response = self.client.post(
            "/models", data={"action": "delete", "provider_id": model["provider_id"]}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.query("SELECT * FROM model_credentials"))
        self.assertEqual(len(self.query("SELECT * FROM tasks")), 1)

    def test_two_task_processes_share_login_and_retry_rejects_a_new_binding(self):
        self.save()
        model = self.model()
        self.submit(model)
        self.submit(model)
        tasks = self.query("SELECT id FROM tasks")
        self.assertEqual(len(tasks), 2)
        with self.app.app_context(), get_db() as db:
            db.execute("UPDATE tasks SET status='running',claim_token='parallel'")
        workers = [
            TaskWorkerProcess(row["id"], "parallel", root_dir=self.root)
            for row in tasks
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.allow_start()
            for worker in workers:
                worker.join(60)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join(5)
                worker.close_start()
        self.assertEqual(len(self.server.requests("/session")), 1)
        self.assertEqual(len(self.server.requests("/chat/east")), 2)
        self.assertTrue(
            all(
                row["status"] == "completed"
                for row in self.query("SELECT status FROM tasks")
            )
        )
        self.save(
            account_data(
                provider_id=model["provider_id"],
                config={"account": "new", "region": "west"},
            )
        )
        with self.app.app_context(), get_db() as db:
            db.execute("UPDATE tasks SET status='failed', result_json=NULL")
        with self.app.app_context(), self.assertRaisesRegex(TaskRetryError, "绑定"):
            request_task_retry(tasks[0]["id"])

    def test_builtin_encryption_old_database_and_explicit_target_changes(self):
        origin = os.environ["DOCUMENTCHECK_DEMO_ORIGIN"]
        with self.app.app_context(), get_db() as db:
            db.execute(
                """INSERT INTO user_model_providers(owner_subject,name,api_base,api_key,created_at,updated_at)
                   VALUES(?, '旧服务', ?, ?, '2026-01-01','2026-01-01')""",
                (OWNER, origin, PASSWORD),
            )
            db.execute(
                "INSERT INTO user_model_configs(provider_id, model_name,created_at,updated_at) VALUES(1,'compatible','2026-01-01','2026-01-01')"
            )
        self.restart([])
        self.restart([])
        model = self.model()
        self.assertIsNone(
            self.query("SELECT api_key FROM user_model_providers")[0]["api_key"]
        )
        self.assertNotIn(PASSWORD, self.client.get("/models").text)
        self.assertEqual(len(self.query("SELECT * FROM model_credentials")), 1)
        row = self.query("SELECT id, revision FROM user_model_providers")[0]
        result = self.client.post(
            "/models/reveal",
            headers={"X-Requested-With": "fetch"},
            json={
                "provider_id": row["id"],
                "revision": row["revision"],
                "field": "api_key",
            },
        )
        self.assertEqual(result.json, {"ok": True, "value": PASSWORD})
        edit = {
            "provider_type": "openai",
            "provider_id": 1,
            "config": {"api_base": origin},
            "secrets": {},
        }
        response = self.client.post("/models/fetch", json=edit)
        self.assertEqual(response.json["fetched_models"], ["compatible"])
        self.assertTrue(
            self.client.post(
                "/models/test", json={**edit, "model_name": "compatible"}
            ).json["ok"]
        )
        self.assertIn("演示检查通过", self.invoke(model))
        with patch("app.web.models.test_model_connection", return_value="ok") as send:
            result = self.client.post(
                "/models/test",
                json={
                    **edit,
                    "config": {"api_base": "https://other.invalid"},
                    "model_name": "compatible",
                },
            )
            self.assertTrue(result.json["ok"])
            self.assertEqual(send.call_args.kwargs["api_key"], "")
        for url in (
            "https://secret@service.invalid",
            "https://service.invalid/?token=leak",
        ):
            result = self.client.post(
                "/models/test",
                json={"api_base": url, "api_key": PASSWORD, "model_name": "x"},
            )
            self.assertEqual(result.status_code, 400, result.json)
            self.assertNotIn(PASSWORD, result.text)
        self.save({**edit, "config": {"api_base": "https://other.invalid"}})
        with self.assertRaises(ProviderError):
            self.invoke(model)

    def test_no_key_existing_builtin_can_change_non_sensitive_settings(self):
        self.app.config["MODEL_CREDENTIAL_KEY"] = ""
        with self.app.app_context(), get_db() as db:
            db.execute(
                """INSERT INTO user_model_providers(owner_subject,name,api_base,api_key,created_at,updated_at)
                   VALUES(?, '服务', 'https://example.test', ?, '2026-01-01','2026-01-01')""",
                (OWNER, PASSWORD),
            )
        self.save({"api_base": "https://example.test", "provider_id": 1, "api_key": ""})
        self.assertEqual(
            self.query("SELECT api_key FROM user_model_providers")[0]["api_key"],
            PASSWORD,
        )
        page = self.client.get("/models").text
        self.assertNotIn(PASSWORD, page)
        self.assertNotIn("API Key 已设置", page)
        self.assertNotIn("暂无认证记录", page)
        self.save(
            {
                "api_base": "https://example.test",
                "provider_id": 1,
                "api_key": "changed",
            },
            ok=False,
        )
        self.assertEqual(
            self.query("SELECT api_key FROM user_model_providers")[0]["api_key"],
            PASSWORD,
        )

    def test_credentials_embedded_in_urls_are_hidden_and_excluded_from_selection(self):
        for endpoint in (
            f"https://alice:{PASSWORD}@example.test/v1",
            f"https://example.test/v1?access_token={PASSWORD}",
            f"https://example.test/v1?api%5Fkey={PASSWORD}",
        ):
            with self.subTest(endpoint=endpoint):
                payload = {"provider_type": "openai", "config": {"api_base": endpoint}}
                self.assertEqual(self.save(payload, ok=False)["code"], "invalid_config")
                self.assertEqual(
                    self.client.post("/models/fetch", json=payload).json["code"],
                    "invalid_config",
                )
                with self.app.app_context(), get_db() as db:
                    with self.assertRaisesRegex(ProviderError, "地址"):
                        check_snapshot(
                            {"provider_type": "openai", "api_base": endpoint},
                            retry=True,
                        )
                    provider = db.execute(
                        """INSERT INTO user_model_providers(owner_subject,name,api_base,created_at,updated_at)
                        VALUES(?, '需要重新配置的服务', ?, '2026-01-01','2026-01-01')""",
                        (OWNER, endpoint),
                    ).lastrowid
                    db.execute(
                        """INSERT INTO user_model_configs(provider_id, model_name,created_at,updated_at)
                        VALUES(?,'model','2026-01-01','2026-01-01')""",
                        (provider,),
                    )
                    self.assertIsNone(_find_enabled_model(f"{provider}:0:model", OWNER))
                    self.assertEqual(get_enabled_models(OWNER), [])
        page = self.client.get("/models").text
        self.assertIn("保密参数", page)
        self.assertNotIn(PASSWORD, page)
        self.assertFalse(self.server.calls)

    def test_edit_preserves_known_capability_limits_until_directory_refresh(self):
        data = account_data()
        row = {
            "model_name": "text-only",
            "capabilities": {
                "supports_images": False,
                "reasoning_efforts": [],
                "disable_thinking": False,
            },
        }
        self.save(data, models=[row])
        model = self.model()
        edit = account_data(provider_id=model["provider_id"], secrets={})
        unsafe = {"model_name": "text-only", "capabilities": {"supports_images": True}}
        self.save(edit, models=[{**unsafe, "reasoning_effort": "high"}], ok=False)
        self.assertEqual(
            self.client.post(
                "/models/test", json={**edit, **unsafe, "force_disable_thinking": True}
            ).json["code"],
            "invalid_config",
        )
        self.save(edit, models=[unsafe])
        self.assertEqual(self.model()["capabilities"], row["capabilities"])
        self.assertFalse(self.server.calls)

    def test_console_shows_sanitized_load_failure_before_any_record_exists(self):
        entry = self.root / "extensions/model_providers/demo_account/provider.py"
        entry.write_text(
            "raise RuntimeError('private-import-diagnostic')\n", encoding="utf-8"
        )
        with self.assertLogs("app.models.providers.registry", "WARNING") as logs:
            self.restart()
        self.assertNotIn("demo_account", self.client.get("/models").text)
        with self.client.session_transaction() as session:
            session["admin_logged_in"] = True
        page = self.client.get(f"{self.app.config['ADMIN_URL']}/models")
        self.assertEqual(page.status_code, 200)
        self.assertIn("demo_account", page.text)
        self.assertIn("扩展初始化失败", page.text)
        self.assertIn("demo_workspace", page.text)
        self.assertNotIn("private-import-diagnostic", page.text + str(logs.output))
        self.assertFalse(self.server.calls)

    def test_unavailable_version_disabled_and_reinstalled_keep_original_config(self):
        self.save()
        model = self.model()
        path = self.root / "extensions" / "model_providers" / "demo_account"
        file = path / "plugin.yaml"
        original = file.read_text(encoding="utf-8")
        for content, reason in (
            (original.replace("config_version: 1", "config_version: 5"), "配置版本"),
            (original.replace("api_version: 1", "api_version: 2"), "宿主接口"),
        ):
            file.write_text(content, encoding="utf-8")
            with patch("app.models.providers.registry.logger.warning"):
                self.restart()
            with self.app.app_context():
                self.assertEqual(get_enabled_models(OWNER), [])
                self.assertIn(
                    reason,
                    self.app.extensions["model_providers"].reason("demo_account", 1),
                )
        file.write_text(original, encoding="utf-8")
        path.rename(path.with_name("held"))
        with self.assertLogs("app.models.providers.registry", "WARNING"):
            self.restart()
        with self.app.app_context():
            self.assertIsNone(_find_enabled_model(model["id"], OWNER))
        path.with_name("held").rename(path)
        self.restart()
        self.assertEqual(self.model(), model)
        self.assertIn("演示检查通过", self.invoke(model))
        with self.app.app_context():
            init_db()
            init_db()
        self.assertEqual(self.model(), model)
