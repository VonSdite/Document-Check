import base64
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from app.documents.skill_packages import load_skill_package
from app.models.client import LLMError
from app.models.providers.registry import Registry
from app.models.service import get_enabled_models
from app.persistence.connection import get_db
from app.tasks.rule_analysis import parse_report
from tests import test_routes as fixtures
from tests.fixtures.provider_demo import PASSWORD, account_data, copy_demo, save_form
from tests.fixtures.provider_server import demo_server
from tests.test_skill_packages import upload


class RuleAnalysisTest(unittest.TestCase):
    tearDown = fixtures.AdminSettingsRouteTest.tearDown
    _configure_provider = fixtures.AdminSettingsRouteTest._configure_provider
    _insert_task = fixtures.AdminSettingsRouteTest._insert_task
    _insert_suppression_rules = (
        fixtures.AdminSettingsRouteTest._insert_suppression_rules
    )
    url = "/admin/rules/analysis"

    def setUp(self):
        fixtures.AdminSettingsRouteTest.setUp(self)
        self.model = self._configure_provider()
        self.task = self._insert_task()
        self.ids = self._insert_suppression_rules(2)
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE report_suppression_reviews SET source_task_id=?", (self.task,)
            )
            row = db.execute(
                "SELECT * FROM check_items WHERE code='consistency' AND pool_item_id=id"
            ).fetchone()
            self.check = row["id"]
            db.execute(
                "UPDATE tasks SET checks_snapshot_json=? WHERE id=?",
                (json.dumps([dict(row)]), self.task),
            )

    def preview(self, **extra):
        response = self.client.post(self.url, json={"action": "preview", **extra})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn(b"provider-secret", response.data)
        return response.json

    def start(self, p, **extra):
        return self.client.post(
            self.url,
            json={
                "action": "start",
                "check": p["check"],
                "version": p["selected"],
                "compare": p["compare"],
                "model": self.model,
                "topics": list(p["topics"]),
                "token": p["token"],
                **extra,
            },
        )

    def wait(self, response):
        self.assertEqual(response.status_code, 202, response.data)
        url = self.url + "?id=" + str(response.json["id"])
        for _ in range(80):
            result = self.client.get(url).json
            if result["status"] != "running":
                return result
            time.sleep(0.03)
        self.fail("分析尚未完成")

    def skill(self, snapshot=True):
        skill = load_skill_package(upload())
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE check_items SET check_method='skill',skill_package_json=?,prompt=? WHERE id=?",
                (json.dumps(skill.metadata), skill.prompt, self.check),
            )
            if snapshot:
                item = {
                    "name": "接口检查",
                    "code": "consistency",
                    "prompt": skill.prompt,
                    "check_method": "skill",
                    "skill_package": skill.metadata,
                }
                db.execute(
                    "UPDATE tasks SET checks_snapshot_json=? WHERE id=?",
                    (json.dumps([item]), self.task),
                )
        return skill

    def test_extension_analysis_uses_current_owner_binding_and_safe_history(self):
        root = self.app.config["ROOT_DIR"]
        server = self.enterContext(demo_server(root / "tls"))
        copy_demo(root, "demo_account")
        self.app.extensions["model_providers"] = Registry(root, ["demo_account"])
        self.app.config.update(
            MODEL_CREDENTIAL_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
            ALLOW_IP_CREDENTIALS=True,
            NETWORK={"proxy_mode": "system", "ssl_verify": True},
        )
        response = self.client.post(
            "/admin/models",
            data=save_form(account_data()),
            headers={"Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 200, response.data)
        with self.app.app_context():
            self.model = next(
                option["id"]
                for option in get_enabled_models("ip:127.0.0.1")
                if option["model_name"] == "manual-model"
            )
        report = {"summary": "规则分析完成", "changes": []}
        server.responses["manual-model"] = json.dumps(report)
        detail = self.wait(self.start(self.preview()))
        self.assertEqual(detail["status"], "completed", detail)
        self.assertEqual(detail["report"]["summary"], report["summary"])
        self.assertEqual(len(server.requests("/session")), 1)
        sent = server.requests("/chat/east")[0]
        self.assertEqual(sent["routing"], ["east"])
        self.assertTrue(sent["stream"])
        for secret in (PASSWORD, "private-token-", "private-response"):
            self.assertNotIn(secret, str(detail))

    def test_skill_uses_actual_files_and_only_selected_review_text(self):
        skill = self.skill()
        ids = self.ids[:1]
        preview = self.preview(ids=ids)
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["selected"], skill.metadata["sha256"])
        self.assertEqual(preview["paths"], ["SKILL.md", "references/规则.md"])
        report = {
            "summary": "条件不明确",
            "risk": "漏检",
            "tests": "测试样本",
            "changes": [
                {
                    "path": "references/规则.md",
                    "before": "请求示例必须与字段表一致。",
                    "after": "按场景核实。",
                    "reason": "规则过宽",
                },
                {"path": "SKILL.md", "before": "虚构原文", "after": "补充条件"},
            ],
        }
        with patch(
            "app.models.client._run_payload_with_retries",
            return_value=json.dumps(report),
        ) as call:
            detail = self.wait(self.start(preview, ids=ids))
        self.assertEqual(detail["status"], "completed", detail)
        self.assertEqual(
            [c["status"] for c in detail["report"]["changes"]], ["修改", "原文未核实"]
        )
        self.assertFalse(detail["report"]["changes"][1]["before"])
        content = call.call_args.kwargs["payload"]["messages"][1]["content"]
        self.assertIn("已核实初审意见", content)
        self.assertIn("请求示例必须", content)
        self.assertNotIn("审核用户", content)
        self.assertNotIn("已终审样本.pdf", content)
        self.assertNotIn("问题 002", content)
        self.assertNotIn("provider-secret", str(detail))
        self.assertEqual(
            self.client.get(self.url).json["history"][0]["id"], detail["id"]
        )
        other = self.client.get(
            self.url + "?id=" + str(detail["id"]),
            environ_overrides={"REMOTE_ADDR": "192.0.2.99"},
        )
        self.assertEqual(other.status_code, 404)
        with self.app.app_context():
            self.assertEqual(
                get_db()
                .execute("SELECT SUM(enabled) FROM report_suppression_rules")
                .fetchone()[0],
                0,
            )
            self.assertEqual(
                get_db()
                .execute("SELECT prompt FROM check_items WHERE id=?", (self.check,))
                .fetchone()[0],
                skill.prompt,
            )

    def test_filter_current_historical_and_unknown_are_distinct(self):
        p = self.preview(rule_keyword="问题 002")
        self.assertEqual(p["rules"], self.ids[1:])
        self.assertEqual(p["method"], "提示词")
        self.skill(snapshot=False)
        self.assertEqual(self.preview()["count"], 0)
        history = self.preview(version=p["active"])
        self.assertEqual(history["method"], "提示词")
        compare = self.preview(version=p["active"], compare=True)
        self.assertEqual(compare["method"], "Skill 包")
        with patch(
            "app.web.rule_analysis.run_rule_analysis", return_value='{"summary":"核对"}'
        ) as call:
            self.assertEqual(self.wait(self.start(compare))["status"], "completed")
            payload = json.loads(call.call_args.kwargs["content"])
            self.assertIn("提示词", payload["历史对照"])
            self.assertIn("SKILL.md", payload["优化目标文件"])
        with self.app.app_context(), get_db() as db:
            db.execute("UPDATE tasks SET checks_snapshot_json=NULL")
        self.assertEqual(self.preview(version="unknown")["count"], 2)
        self.assertEqual(self.preview(profile_id="software")["groups"], [])

    def test_stale_missing_and_unverified_rules_are_excluded(self):
        p = self.preview()
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE report_suppression_reviews SET is_current=0 WHERE rule_id=?",
                (self.ids[0],),
            )
        self.assertEqual(self.start(p).status_code, 400)
        self.assertEqual(self.preview()["count"], 1)
        self.assertEqual(self.preview(ids=self.ids[:1])["groups"], [])
        self.assertEqual(
            self.client.post(
                self.url, json={"action": "preview", "ids": []}
            ).status_code,
            400,
        )

    def test_admin_own_models_limits_and_failures(self):
        p = self.preview()
        other = self._configure_provider("ip:192.0.2.88")
        self.assertEqual(self.start(p, model=other).status_code, 400)
        with patch(
            "app.web.rule_analysis.run_rule_analysis",
            side_effect=LLMError("provider-secret"),
        ):
            detail = self.wait(self.start(p))
        self.assertEqual(detail["status"], "failed")
        self.assertNotIn("provider-secret", detail["error"])
        with self.app.app_context(), get_db() as db:
            db.execute("UPDATE user_model_providers SET max_input_chars=10")
        self.assertIn("超过模型上限", self.start(p).json["error"])
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn(self.client.get(self.url).status_code, (302, 403))
        self.assertIn(self.start(p).status_code, (302, 403))

    def test_invalid_model_report_rejected(self):
        for raw in ("[]", "{}", "not json", '{"summary":"结果","changes":42}'):
            with self.assertRaises(ValueError):
                parse_report(raw, {})

    def test_model_http_request_and_streamed_skill_report(self):
        self.skill()
        requests = []

        class Model(BaseHTTPRequestHandler):
            def do_POST(handler):
                payload = json.loads(
                    handler.rfile.read(int(handler.headers["Content-Length"]))
                )
                requests.append((handler.path, payload))
                report = {
                    "summary": "检查字段条件",
                    "changes": [
                        {
                            "path": "SKILL.md",
                            "before": "核对",
                            "after": "先确认生效条件，再核对",
                            "reason": "避免误报",
                        }
                    ],
                }
                frame = {
                    "choices": [
                        {
                            "delta": {
                                "content": json.dumps(report, ensure_ascii=False)
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }
                body = ("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode()
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Model) as server:
            with self.app.app_context(), get_db() as db:
                db.execute(
                    "UPDATE user_model_providers SET api_base=?, api_key=NULL",
                    (f"http://127.0.0.1:{server.server_port}/v1",),
                )
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                detail = self.wait(self.start(self.preview()))
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(detail["status"], "completed", detail)
        self.assertEqual(detail["report"]["changes"][0]["status"], "修改")
        path, payload = requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertTrue(payload["stream"])
        self.assertIn("references/规则.md", payload["messages"][1]["content"])
        self.assertNotIn("已终审样本.pdf", payload["messages"][1]["content"])
