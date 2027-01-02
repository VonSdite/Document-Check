import json
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from unittest.mock import patch

from flask import Flask
from openpyxl import load_workbook

from app.checks.common_terms import COMMON_TERMS_CHECK_CODE
from app.checks.hyperlinks import HYPERLINK_CHECK_CODE
from app.checks.sensitive_terms import SENSITIVE_TERMS_CHECK_CODE
from app.models import client as llm
from app.models.client import LLMError
from app.persistence.connection import get_db, now_text
from app.persistence.schema import init_db
from app.persistence.settings import set_setting
from app.reporting.excel import build_report_workbook
from app.reporting.rounds import build_round_result
from app.reporting.service import _prepare_task_results
from app.tasks.activity import request_check_cancellation
from app.tasks.runner import TaskRunner
from tests.test_llm import FakeResponse, FakeSession


def finding(description="电压单位不一致", **overrides):
    return {
        "status": "issue",
        "severity": "medium",
        "confidence": "high",
        "category": "单位",
        "location": "第 2 节",
        "excerpt": "输入电压 5mV",
        "description": description,
        "impact": "影响操作准确性。",
        "suggestion": "核对并统一单位。",
        **overrides,
    }


def report(*items):
    return json.dumps(
        {"summary": "检查完成。", "items": list(items)}, ensure_ascii=False
    )


def completed(number, *items):
    return {
        "round": number,
        "status": "completed",
        "result": report(*items),
        "report": json.loads(report(*items)),
    }


class RoundAggregationTest(unittest.TestCase):
    def test_failed_rounds_show_causes_and_group_identical_errors(self):
        result = build_round_result(
            "check",
            5,
            [
                completed(1, finding()),
                *[
                    {
                        "round": number,
                        "status": "failed",
                        "error": "模型读取超时",
                    }
                    for number in (2, 3)
                ],
                {"round": 4, "status": "failed", "error": "模型返回无效 JSON"},
            ],
        )
        self.assertIn("3/5 轮检查失败，已保留 1 轮成功结果", result["error"])
        self.assertIn("第 2、3 轮：模型读取超时", result["error"])
        self.assertEqual(result["error"].count("模型读取超时"), 1)
        self.assertIn("第 4 轮：模型返回无效 JSON", result["error"])
        self.assertIn("可重试未完成轮次", result["error"])
        self.assertNotIn("API Key", result["error"])
        self.assertEqual(len(result["structured_report"]["items"]), 1)

    def test_failed_round_without_error_text_has_explicit_fallback(self):
        result = build_round_result(
            "check", 3, [{"round": 1, "status": "failed", "error": "  "}]
        )
        self.assertIn("第 1 轮：本轮未返回具体错误原因", result["error"])

    def test_reworded_typo_across_categories_and_locations_merges(self):
        excerpt = "将输入端子均匀的分布在各通道上。"
        sources = [
            finding(
                "“均匀的分布”中“的”应作状语标志“地”，属同音字误用。",
                category="错别字",
                location="第5章 > 5.5 连接输入线 > 端子选择原则",
                excerpt=excerpt,
                suggestion="改为“均匀地分布在各通道上”。",
            ),
            finding(
                "“均匀的分布”中“的”应使用“地”。“均匀”作状语修饰动词“分布”时，应使用助词“地”。",
                category="用字不规范",
                location="5 电气连接 > 5.5 连接输入线 > 端子选择原则",
                excerpt=excerpt,
                suggestion="改为“将输入端子均匀地分布在各通道上”。",
            ),
            finding(
                "“均匀的分布”中“的”应作状语标记“地”，属于“的/地”误用。",
                category="错别字",
                location="第5章 > 5.5节 > 连接输入线",
                excerpt=excerpt,
                suggestion="改为“均匀地分布”。",
            ),
        ]
        rounds = [completed(number, item) for number, item in enumerate(sources, 1)]
        result = build_round_result("check", 3, rounds)
        items = result["structured_report"]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["source_rounds"], [1, 2, 3])
        self.assertEqual(
            items[0]["source_items"],
            [{"round": number, "item": 1} for number in (1, 2, 3)],
        )
        self.assertEqual(result["round_results"], rounds)
        for source in sources:
            self.assertIn(source["location"], items[0]["location"])
            self.assertIn(source["description"], items[0]["description"])

    def test_evidence_format_and_quote_length_variations_merge(self):
        variants = [
            {"excerpt": "“输入电压 5mV”。"},
            {"excerpt": "设备参数：输入电压 5mV，额定功率见下表。"},
            {"category": "单位规范"},
            {
                "description": "文中电压单位不一致",
                "location": "第2节（输入参数）",
            },
            {"description": "电压单位的标注不一致"},
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                result = build_round_result(
                    "check",
                    2,
                    [completed(1, finding()), completed(2, finding(**variant))],
                )
                items = result["structured_report"]["items"]
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["source_rounds"], [1, 2])
                self.assertIn(
                    variant.get("excerpt", "输入电压 5mV"), items[0]["excerpt"]
                )

    def test_matching_original_sources_survives_merged_locations_and_excerpts(self):
        rounds = [
            completed(1, finding(location="第2节")),
            completed(2, finding(location="第3节", excerpt="设备参数：输入电压 5mV。")),
            completed(3, finding("文中电压单位不一致", location="第3节")),
        ]
        partial = build_round_result("check", 3, rounds[:2])
        result = build_round_result(
            "check", 3, rounds, previous_items=partial["structured_report"]["items"]
        )
        items = result["structured_report"]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["source_rounds"], [1, 2, 3])
        self.assertEqual(items[0]["id"], partial["structured_report"]["items"][0]["id"])

    def test_similar_wording_with_different_claims_stays_separate(self):
        descriptions = [
            ("输入电压应为5V", "输入电压应为12V"),
            ("输入电压应为1.2V", "输入电压应为12V"),
            ("输入电压应为-5V", "输入电压应为5V"),
            ("输入电压设置过高", "输入电压设置过低"),
            ("输入电压单位标注错误", "输入电流单位标注错误"),
            ("输入电压单位标注错误", "输出电流单位标注错误"),
            ("输入电压单位标注错误", "文中输入电流单位标注错误"),
            ("输入电压应从5V改为12V", "输入电压应从12V改为5V"),
            ("输入电压应为5mV", "输入电压应为5MV"),
            ("输入电压应>5V", "输入电压应<5V"),
            ("单位应为mV", "单位应为MV"),
        ]
        for left, right in descriptions:
            with self.subTest(left=left, right=right):
                result = build_round_result(
                    "check",
                    2,
                    [completed(1, finding(left)), completed(2, finding(right))],
                )
                self.assertEqual(len(result["structured_report"]["items"]), 2)

    def test_similar_descriptions_require_shared_evidence(self):
        for excerpt in (
            "",
            "输出电流 5mA",
            "输入电压 12mV",
            "输入电压 5mA",
            "输入电压 5MV",
        ):
            with self.subTest(excerpt=excerpt):
                result = build_round_result(
                    "check",
                    2,
                    [completed(1, finding()), completed(2, finding(excerpt=excerpt))],
                )
                self.assertEqual(len(result["structured_report"]["items"]), 2)

    def test_context_numbers_can_be_added_without_changing_the_claim(self):
        result = build_round_result(
            "check",
            2,
            [
                completed(1, finding("电压单位“KV”应为“kV”", excerpt="高压161KV")),
                completed(
                    2,
                    finding(
                        "电压单位“KV”应为“kV”，同表其他行写为1500V、1600V。",
                        excerpt="参数列表：高压161KV",
                    ),
                ),
            ],
        )
        self.assertEqual(len(result["structured_report"]["items"]), 1)

    def test_merge_paraphrases_keep_single_round_findings_and_count_distinct_rounds(
        self,
    ):
        result = build_round_result(
            "check",
            3,
            [
                completed(1, finding(), finding()),
                completed(2, finding("文中电压单位不一致")),
                completed(
                    3,
                    finding(
                        "操作步骤缺少退出说明",
                        category="步骤",
                        excerpt="完成配置后退出",
                        location="第 3 节",
                    ),
                ),
            ],
        )
        items = result["structured_report"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["source_rounds"], [1, 2])
        self.assertEqual(items[1]["source_rounds"], [3])
        self.assertEqual(items[0]["confidence"], "high")
        self.assertEqual(len({item["id"] for item in items}), 2)

    def test_same_quote_with_different_issues_and_numbers_stays_separate(self):
        result = build_round_result(
            "check",
            2,
            [
                completed(1, finding("电压应为5V"), finding("参数标点格式错误")),
                completed(2, finding("电压应为12V")),
            ],
        )
        self.assertEqual(len(result["structured_report"]["items"]), 3)

    def test_conflicting_judgments_require_confirmation(self):
        result = build_round_result(
            "check",
            2,
            [
                completed(1, finding()),
                completed(2, finding(status="suggestion")),
            ],
        )
        item = result["structured_report"]["items"][0]
        self.assertTrue(item["round_conflict"])
        self.assertEqual(item["status"], "suggestion")
        self.assertEqual(item["confidence"], "low")

    def test_conflicting_numeric_fixes_require_confirmation(self):
        for left, right in (
            ("5V", "12V"),
            ("1.2V", "12V"),
            ("-5V", "5V"),
            ("5mV", "5MV"),
        ):
            with self.subTest(left=left, right=right):
                result = build_round_result(
                    "check",
                    2,
                    [
                        completed(1, finding(suggestion=f"将电压改为{left}。")),
                        completed(
                            2,
                            finding(suggestion=f"将电压改为{right}。", severity="high"),
                        ),
                    ],
                )
                items = result["structured_report"]["items"]
                self.assertEqual(len(items), 1)
                self.assertTrue(items[0]["round_conflict"])
                self.assertEqual(items[0]["status"], "suggestion")
                self.assertEqual(items[0]["severity"], "high")
                self.assertIn(left, items[0]["suggestion"])
                self.assertIn(right, items[0]["suggestion"])

    def test_merged_report_preserves_more_than_thirty_findings_and_sources(self):
        result = build_round_result(
            "check",
            2,
            [
                completed(
                    number,
                    *[
                        finding(
                            f"问题 {number}-{index}", excerpt=f"原文 {number}-{index}"
                        )
                        for index in range(25)
                    ],
                )
                for number in (1, 2)
            ],
        )
        prepared = _prepare_task_results(
            [{"code": "check", "name": "检查", "issue_output_limit": 30, **result}],
            suppression_rules={},
        )[0]
        self.assertEqual(len(prepared["report_items"]), 50)
        self.assertIsNone(prepared["report_limit"])
        self.assertEqual(prepared["report_items"][0]["source_rounds"], [1])


class DocumentRoundExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.app = Flask(__name__, instance_path=str(root / "instance"))
        self.app.config.update(
            DATABASE=str(root / "test.sqlite3"),
            UPLOAD_FOLDER=str(root / "uploads"),
            IMAGE_FOLDER=str(root / "images"),
            NETWORK={"proxy_mode": "direct", "proxy": "", "ssl_verify": False},
        )
        (root / "uploads").mkdir()
        self.context = self.app.app_context()
        self.context.push()
        init_db()

    def tearDown(self):
        self.context.pop()
        self.temp_dir.cleanup()

    def create_task(self, codes=("compliance",), rounds=5):
        checks = [
            {"id": index, "code": code, "name": code, "prompt": "检查全文"}
            for index, code in enumerate(codes, 1)
        ]
        cursor = get_db().execute(
            "INSERT INTO tasks(ip, owner_subject, original_filename, stored_filename, "
            "file_type, file_size, document_text, document_meta_json, checks_json, "
            "checks_snapshot_json, model_name, api_base, api_key, status, created_at, updated_at) "
            "VALUES ('127.0.0.1', 'ip:127.0.0.1', 'doc.txt', 'doc.txt', 'txt', 10, ?, ?, ?, ?, "
            "'test-model', 'https://example.test', 'secret', 'running', ?, ?)",
            (
                "输入电压 5mV\n完整文档正文",
                json.dumps({"check_rounds": rounds}),
                json.dumps([item["id"] for item in checks]),
                json.dumps(checks),
                now_text(),
                now_text(),
            ),
        )
        get_db().commit()
        return cursor.lastrowid

    def task(self, task_id):
        return dict(
            get_db().execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        )

    def retry(self, task_id):
        get_db().execute(
            "UPDATE tasks SET status='running', cancel_requested=0, api_key='secret', "
            "retry_check_codes_json='[\"compliance\"]' WHERE id=?",
            (task_id,),
        )
        get_db().commit()

    def test_single_round_truncated_json_keeps_findings_and_can_retry(self):
        from app.tasks.retries import retry_check_codes_for_task

        task_id = self.create_task(rounds=1)
        content = report(finding())[:-2] + ',{"status":"issue","description":"未完成'
        with patch("app.tasks.runner.run_check", return_value=content):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        result = json.loads(task["result_json"])[0]
        self.assertTrue(result["output_incomplete"])
        self.assertEqual(result["result"], content)
        self.assertIn("模型输出不完整", result["error"])
        prepared = _prepare_task_results([result], suppression_rules={})[0]
        self.assertEqual(len(prepared["report_items"]), 1)
        self.assertEqual(prepared["report_items"][0]["description"], "电压单位不一致")
        self.assertEqual(retry_check_codes_for_task(task), ["compliance"])

        self.retry(task_id)
        with patch("app.tasks.runner.run_check", return_value=report(finding())):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "completed")
        result = json.loads(task["result_json"])[0]
        self.assertNotIn("error", result)
        self.assertNotIn("output_incomplete", result)

    def test_single_round_rejects_incomplete_or_invalid_report_structure(self):
        for content in (
            '{"summary":"缺少问题列表"}',
            '{"items":{}}',
            '{"items":[null]}',
            '{"items":[{"status":"issue"}]}',
            '{"items":[{"status":"other","description":"问题"}]}',
            '```json\n{"items":[]}',
            '以下为报告：\n{"items":[{"description":"截断',
            '以下为报告：\n```json\n{"items":[{"description":"截断',
            "",
        ):
            with self.subTest(content=content):
                task_id = self.create_task(rounds=1)
                with patch("app.tasks.runner.run_check", return_value=content):
                    TaskRunner(self.app).run(task_id)
                task = self.task(task_id)
                self.assertEqual(task["status"], "failed")
                result = json.loads(task["result_json"])[0]
                self.assertTrue(result["output_incomplete"])
                self.assertIn("模型输出不完整", result["error"])

    def test_single_round_accepts_complete_empty_and_fenced_reports(self):
        for content in (report(), f"```json\n{report()}\n```", report(finding())):
            with self.subTest(content=content):
                task_id = self.create_task(rounds=1)
                with patch("app.tasks.runner.run_check", return_value=content):
                    TaskRunner(self.app).run(task_id)
                self.assertEqual(self.task(task_id)["status"], "completed")

    def test_single_round_length_stop_restores_partial_after_automatic_retries(self):
        task_id = self.create_task(rounds=1)
        get_db().execute(
            "UPDATE tasks SET api_base='https://example.test/v1/chat/completions' WHERE id=?",
            (task_id,),
        )
        get_db().commit()
        content = report(finding())
        responses = [
            FakeResponse(
                lines=[
                    "data: "
                    + json.dumps({"choices": [{"delta": {"content": content}}]}),
                    'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
                    "data: [DONE]",
                ]
            )
            for _ in range(3)
        ]
        session = FakeSession(responses)
        llm._reset_http_session_pools()
        self.addCleanup(llm._reset_http_session_pools)
        with (
            patch.object(llm.requests, "Session", return_value=session),
            patch.object(llm, "_wait_before_retry"),
        ):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        result = json.loads(task["result_json"])[0]
        self.assertEqual(result["result"], content)
        self.assertTrue(result["output_incomplete"])
        self.assertIn("finish_reason=length", result["error"])
        self.assertEqual(len(session.calls), 3)
        self.assertTrue(all(response.closed for response in responses))

    def test_single_round_incomplete_output_keeps_other_check_success(self):
        task_id = self.create_task(codes=("compliance", "clarity"), rounds=1)
        with patch("app.tasks.runner.run_check", side_effect=['{"items":[', report()]):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "partial")
        results = json.loads(task["result_json"])
        self.assertTrue(results[0]["output_incomplete"])
        self.assertNotIn("error", results[1])

    def test_permanent_model_error_fails_task_without_repeating_rounds(self):
        for planned in (1, 5):
            with self.subTest(planned=planned):
                task_id = self.create_task(rounds=planned)
                get_db().execute(
                    "UPDATE tasks SET api_base=? WHERE id=?",
                    ("https://example.test/v1/chat/completions", task_id),
                )
                get_db().commit()
                response = FakeResponse(
                    status_code=401, text='{"error":{"message":"invalid API key"}}'
                )
                session = FakeSession([response])
                llm._reset_http_session_pools()
                self.addCleanup(llm._reset_http_session_pools)
                with (
                    patch.object(llm.requests, "Session", return_value=session),
                    patch.object(llm, "_wait_before_retry") as wait,
                ):
                    TaskRunner(self.app).run(task_id)
                task = self.task(task_id)
                self.assertEqual(task["status"], "failed")
                self.assertEqual(len(session.calls), 1)
                self.assertTrue(response.closed)
                wait.assert_not_called()
                result = json.loads(task["result_json"])[0]
                self.assertIn("401", result["error"])
                self.assertNotIn("invalid API key", result["error"])
                self.assertIn("凭据", result["error"])
                self.assertIn("401", task["error"])
                self.assertNotIn("invalid API key", task["error"])
                self.assertIn("凭据", task["error"])
                if planned > 1:
                    self.assertEqual(
                        result["round_summary"],
                        {"planned": 5, "completed": 0, "failed": 1},
                    )
                    self.assertIn("401", result["round_results"][0]["error"])
                    self.assertTrue(result["round_results"][0]["authentication_failed"])
                    self.assertIn("模型鉴权失败", result["error"])
                    self.assertIn("更新凭据或检查访问权限", result["error"])

    def test_authentication_error_without_http_status_shows_action_and_cause(self):
        task_id = self.create_task()
        with patch(
            "app.tasks.runner.run_check",
            side_effect=LLMError("API KEY已过期", authentication_failed=True),
        ) as model:
            TaskRunner(self.app).run(task_id)
        model.assert_called_once()
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        result = json.loads(task["result_json"])[0]
        self.assertIn("模型鉴权失败", result["error"])
        self.assertIn("更新凭据或检查访问权限", result["error"])
        self.assertIn("第 1 轮：API KEY已过期", result["error"])
        self.assertIn("API KEY已过期", task["error"])

    def test_permanent_round_failure_keeps_success_and_manual_retry_resumes(self):
        task_id = self.create_task()
        with patch(
            "app.tasks.runner.run_check",
            side_effect=[report(finding()), LLMError("API KEY已过期", status_code=401)],
        ) as model:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 2)
        task = self.task(task_id)
        self.assertEqual(task["status"], "partial")
        result = json.loads(task["result_json"])[0]
        self.assertEqual(
            result["round_summary"], {"planned": 5, "completed": 1, "failed": 1}
        )
        item_id = result["structured_report"]["items"][0]["id"]
        self.assertEqual(result["round_results"][1]["error"], "API KEY已过期")
        self.assertIn("已保留 1 轮成功结果", result["error"])
        self.assertIn("第 2 轮：API KEY已过期", result["error"])
        self.assertIn("更新凭据或检查访问权限", result["error"])
        self.assertIn("API KEY已过期", task["error"])

        self.retry(task_id)
        with patch("app.tasks.runner.run_check", return_value=report()) as model:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 4)
        task = self.task(task_id)
        self.assertEqual(task["status"], "completed")
        result = json.loads(task["result_json"])[0]
        self.assertEqual(result["round_summary"]["completed"], 5)
        self.assertEqual(result["structured_report"]["items"][0]["id"], item_id)
        self.assertNotIn("error", result)
        self.assertFalse(task["error"])

    def test_auth_failure_stops_other_text_checks(self):
        from app.contracts.task_types import (
            CONSISTENCY_TASK_TYPE,
            DOCUMENT_TASK_TYPE,
            LANGUAGE_CONSISTENCY_TASK_TYPE,
        )

        for task_type in (
            DOCUMENT_TASK_TYPE,
            CONSISTENCY_TASK_TYPE,
            LANGUAGE_CONSISTENCY_TASK_TYPE,
        ):
            with self.subTest(task_type=task_type):
                task_id = self.create_task(codes=("first", "second", "third"))
                get_db().execute(
                    "UPDATE tasks SET task_type=?, api_base=? WHERE id=?",
                    (task_type, "https://example.test/v1/chat/completions", task_id),
                )
                get_db().commit()
                session = FakeSession(
                    [
                        FakeResponse(status_code=401, text="API KEY已过期")
                        for _ in range(3)
                    ]
                )
                llm._reset_http_session_pools()
                self.addCleanup(llm._reset_http_session_pools)
                with (
                    patch.object(llm.requests, "Session", return_value=session),
                    patch.object(llm, "_wait_before_retry") as wait,
                ):
                    TaskRunner(self.app).run(task_id)
                self.assertEqual(len(session.calls), 1)
                wait.assert_not_called()
                task = self.task(task_id)
                self.assertEqual(task["status"], "failed")
                results = json.loads(task["result_json"])
                self.assertEqual(len(results), 3)
                self.assertTrue(all(result.get("error") for result in results))
                self.assertTrue(all(not result.get("canceled") for result in results))
                self.assertIn(
                    "已停止后续模型请求", json.dumps(results, ensure_ascii=False)
                )

    def test_auth_failure_preserves_finished_checks_and_runs_local_rules(self):
        task_id = self.create_task(
            codes=("finished", "expired", "pending", SENSITIVE_TERMS_CHECK_CODE),
            rounds=1,
        )
        empty = {"summary": "检查完成", "items": []}
        with (
            patch(
                "app.tasks.runner.run_check",
                side_effect=[
                    report(finding()),
                    LLMError("API KEY已过期", status_code=401),
                ],
            ) as model,
            patch(
                "app.tasks.runtime.document_checks._run_sensitive_terms_check",
                return_value=empty,
            ) as local,
        ):
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 2)
        local.assert_called_once()
        task = self.task(task_id)
        self.assertEqual(task["status"], "partial")
        results = {result["code"]: result for result in json.loads(task["result_json"])}
        self.assertNotIn("error", results["finished"])
        self.assertEqual(len(json.loads(results["finished"]["result"])["items"]), 1)
        self.assertIn("error", results["expired"])
        self.assertIn("error", results["pending"])
        self.assertNotIn("error", results[SENSITIVE_TERMS_CHECK_CODE])

    def test_auth_failure_closes_other_stream_and_stops_pending_checks(self):
        task_id = self.create_task(codes=("waiting", "expired", "pending"))
        get_db().execute(
            "UPDATE tasks SET api_base=? WHERE id=?",
            ("https://example.test/v1/chat/completions", task_id),
        )
        get_db().commit()
        set_setting("check_item_concurrency", 2)
        started, closed = Event(), Event()

        class WaitingResponse(FakeResponse):
            def iter_lines(self, decode_unicode=False):
                started.set()
                if not closed.wait(3):
                    raise AssertionError("鉴权失败后并发流仍在等待")
                raise llm.requests.ConnectionError("response closed")

            def close(self):
                super().close()
                closed.set()

        waiting = WaitingResponse()
        session = FakeSession([])

        def post(endpoint, **kwargs):
            prompt = kwargs["json"]["messages"][1]["content"]
            if "检查项：waiting" in prompt:
                return waiting
            self.assertIn("检查项：expired", prompt)
            self.assertTrue(started.wait(3))
            return FakeResponse(status_code=401, text="API KEY已过期")

        llm._reset_http_session_pools()
        self.addCleanup(llm._reset_http_session_pools)
        with (
            patch.object(llm.requests, "Session", return_value=session),
            patch.object(session, "post", side_effect=post) as request,
            patch.object(llm, "_wait_before_retry") as wait,
        ):
            TaskRunner(self.app).run(task_id)
        self.assertEqual(request.call_count, 2)
        self.assertTrue(waiting.closed)
        wait.assert_not_called()
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        results = json.loads(task["result_json"])
        self.assertEqual(len(results), 3)
        self.assertTrue(all(result.get("error") for result in results))
        self.assertTrue(all(not result.get("canceled") for result in results))

    def test_non_auth_failure_allows_other_checks(self):
        task_id = self.create_task(codes=("first", "second"), rounds=1)
        with patch(
            "app.tasks.runner.run_check",
            side_effect=[LLMError("上下文超限", retryable=False), report()],
        ) as model:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 2)
        task = self.task(task_id)
        self.assertEqual(task["status"], "partial")
        self.assertNotIn("error", json.loads(task["result_json"])[1])

    def test_auth_failure_wakes_other_check_retry_wait(self):
        task_id = self.create_task(codes=("waiting", "expired", "pending"))
        set_setting("check_item_concurrency", 2)
        started = Event()

        def model(**kwargs):
            if kwargs["check_name"] == "expired":
                self.assertTrue(started.wait(3))
                raise LLMError("API KEY已过期", status_code=401)
            self.assertEqual(kwargs["check_name"], "waiting")
            started.set()
            self.assertTrue(kwargs["cancel_event"].wait(3))
            kwargs["check_canceled"]()
            self.fail("鉴权失败后继续发起请求")

        with patch("app.tasks.runner.run_check", side_effect=model) as request:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(request.call_count, 2)
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        results = json.loads(task["result_json"])
        self.assertEqual(len(results), 3)
        self.assertTrue(all(result.get("error") for result in results))
        self.assertTrue(all(not result.get("canceled") for result in results))

    def test_auth_failure_interrupts_stalled_http_read(self):
        task_id = self.create_task(codes=("waiting", "expired", "pending"))
        set_setting("check_item_concurrency", 2)
        stream_started, release_stream, task_done = Event(), Event(), Event()
        calls, failures = [], []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                prompt = payload["messages"][1]["content"]
                calls.append(prompt)
                if "检查项：waiting" in prompt:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    frame = b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'
                    self.wfile.write(f"{len(frame):x}\r\n".encode() + frame + b"\r\n")
                    self.wfile.flush()
                    stream_started.set()
                    release_stream.wait(8)
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                else:
                    stream_started.wait(3)
                    body = b'{"error":{"message":"API key expired"}}'
                    self.send_response(401)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                self.close_connection = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        get_db().execute(
            "UPDATE tasks SET api_base=?, api_key=NULL, request_timeout=6 WHERE id=?",
            (f"http://127.0.0.1:{server.server_port}/v1/chat/completions", task_id),
        )
        get_db().commit()

        def run():
            try:
                TaskRunner(self.app).run(task_id)
            except BaseException as exc:
                failures.append(exc)
            finally:
                task_done.set()

        llm._reset_http_session_pools()
        self.addCleanup(llm._reset_http_session_pools)
        worker = Thread(target=run, daemon=True)
        try:
            worker.start()
            self.assertTrue(task_done.wait(3), "已建立的并发请求仍在等待响应或超时")
        finally:
            release_stream.set()
            worker.join(8)
            server.shutdown()
            server.server_close()
            server_thread.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(len(calls), 2)
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        results = json.loads(task["result_json"])
        self.assertEqual(len(results), 3)
        self.assertTrue(all(result.get("error") for result in results))
        self.assertTrue(all(not result.get("canceled") for result in results))

    def test_comparison_and_cross_language_checks_validate_single_report(self):
        from app.contracts.task_types import (
            CONSISTENCY_TASK_TYPE,
            LANGUAGE_CONSISTENCY_TASK_TYPE,
        )

        for task_type in (CONSISTENCY_TASK_TYPE, LANGUAGE_CONSISTENCY_TASK_TYPE):
            with self.subTest(task_type=task_type):
                task_id = self.create_task(rounds=1)
                get_db().execute(
                    "UPDATE tasks SET task_type=? WHERE id=?", (task_type, task_id)
                )
                get_db().commit()
                with patch("app.tasks.runner.run_check", return_value='{"items":['):
                    TaskRunner(self.app).run(task_id)
                task = self.task(task_id)
                self.assertEqual(task["status"], "failed")
                result = json.loads(task["result_json"])[0]
                self.assertTrue(result["output_incomplete"])

    def test_five_independent_requests_reuse_text_and_keep_each_raw_reply(self):
        task_id = self.create_task()
        with patch(
            "app.tasks.runner.run_check", return_value=report(finding())
        ) as model:
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "completed")
        self.assertIsNone(task["api_key"])
        self.assertEqual(model.call_count, 5)
        for call in model.call_args_list:
            self.assertEqual(call.kwargs["document_text"], task["document_text"])
            self.assertEqual(call.kwargs["prompt"], "检查全文")
        result = json.loads(task["result_json"])[0]
        self.assertEqual(
            result["round_summary"], {"planned": 5, "completed": 5, "failed": 0}
        )
        self.assertEqual(len(result["round_results"]), 5)
        self.assertEqual(
            result["structured_report"]["items"][0]["source_rounds"], [1, 2, 3, 4, 5]
        )

    def test_partial_failure_retry_runs_only_missing_round_and_keeps_review_ids(self):
        task_id = self.create_task()
        with patch(
            "app.tasks.runner.run_check",
            side_effect=[
                report(finding()),
                LLMError("暂时不可用"),
                report(),
                report(),
                report(),
            ],
        ):
            TaskRunner(self.app).run(task_id)
        first = self.task(task_id)
        self.assertEqual(first["status"], "partial")
        result = json.loads(first["result_json"])[0]
        item_id = result["structured_report"]["items"][0]["id"]
        result["item_acceptances"] = {item_id: {"status": "accepted"}}
        get_db().execute(
            "UPDATE tasks SET result_json=? WHERE id=?", (json.dumps([result]), task_id)
        )
        get_db().commit()
        self.retry(task_id)
        set_setting("document_check_rounds", 1)
        with patch(
            "app.tasks.runner.run_check",
            return_value=report(
                finding(
                    "文中电压单位不一致",
                    category="单位规范",
                    location="第2节（输入参数）",
                    excerpt="设备参数：输入电压 5mV。",
                )
            ),
        ) as model:
            TaskRunner(self.app).run(task_id)
        final = self.task(task_id)
        self.assertEqual(final["status"], "completed")
        model.assert_called_once()
        result = json.loads(final["result_json"])[0]
        self.assertEqual(result["round_summary"]["completed"], 5)
        self.assertEqual(len(result["structured_report"]["items"]), 1)
        self.assertEqual(result["structured_report"]["items"][0]["id"], item_id)
        self.assertIn(item_id, result["item_acceptances"])
        self.assertEqual(
            result["structured_report"]["items"][0]["source_rounds"], [1, 2]
        )
        prepared = _prepare_task_results([result], suppression_rules={})[0]
        self.assertEqual(len(prepared["report_items"]), 1)
        self.assertEqual(prepared["report_items"][0]["acceptance_status"], "accepted")
        workbook = load_workbook(build_report_workbook(final))
        self.addCleanup(workbook.close)
        sheet = workbook["报告条目"]
        headers = [cell.value for cell in sheet[1]]
        self.assertEqual(sheet.max_row, 2)
        self.assertEqual(sheet.cell(2, headers.index("发现轮次") + 1).value, "1、2")

    def test_invalid_or_truncated_round_is_failure_and_other_rounds_continue(self):
        task_id = self.create_task(rounds=3)
        with patch(
            "app.tasks.runner.run_check",
            side_effect=[
                '{"items":[{"description":"未完成"}',
                '{"summary":"空报告"}',
                report(),
            ],
        ):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "partial")
        self.assertEqual(
            json.loads(task["result_json"])[0]["round_summary"],
            {"planned": 3, "completed": 1, "failed": 2},
        )

    def test_incomplete_stream_round_keeps_raw_reply_and_other_round_success(self):
        task_id = self.create_task(rounds=2)
        content = report(finding())
        with patch(
            "app.tasks.runner.run_check",
            side_effect=[
                llm.LLMIncompleteResponseError("模型输出不完整：长度截断", content),
                report(),
            ],
        ):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "partial")
        result = json.loads(task["result_json"])[0]
        self.assertEqual(result["round_results"][0]["result"], content)
        self.assertEqual(result["round_results"][0]["status"], "failed")
        self.assertEqual(result["round_results"][1]["status"], "completed")
        self.assertEqual(result["structured_report"]["items"], [])

    def test_retrying_first_round_keeps_ids_from_later_successful_rounds(self):
        task_id = self.create_task(rounds=2)
        with patch(
            "app.tasks.runner.run_check",
            side_effect=[LLMError("失败"), report(finding())],
        ):
            TaskRunner(self.app).run(task_id)
        original = json.loads(self.task(task_id)["result_json"])[0]
        original_id = original["structured_report"]["items"][0]["id"]
        self.retry(task_id)
        with patch(
            "app.tasks.runner.run_check",
            return_value=report(finding("文中电压单位不一致")),
        ):
            TaskRunner(self.app).run(task_id)
        final = json.loads(self.task(task_id)["result_json"])[0]
        self.assertEqual(len(final["structured_report"]["items"]), 1)
        self.assertEqual(final["structured_report"]["items"][0]["id"], original_id)

    def test_whole_task_cancellation_keeps_completed_rounds_available_for_retry(self):
        from app.tasks.retries import retry_check_codes_for_task

        task_id = self.create_task(rounds=3)
        calls = 0

        def model(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                get_db().execute(
                    "UPDATE tasks SET cancel_requested=1, status='canceling' WHERE id=?",
                    (task_id,),
                )
                get_db().commit()
                kwargs["check_canceled"]()
            return report(finding())

        with patch("app.tasks.runner.run_check", side_effect=model):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "canceled")
        result = json.loads(task["result_json"])[0]
        self.assertEqual(result["round_summary"]["completed"], 1)
        self.assertEqual(retry_check_codes_for_task(task), ["compliance"])
        self.retry(task_id)
        with patch("app.tasks.runner.run_check", return_value=report()) as model:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(self.task(task_id)["status"], "completed")

    def test_all_failed_rounds_mark_task_failed(self):
        task_id = self.create_task(rounds=2)
        with patch("app.tasks.runner.run_check", side_effect=LLMError("失败")):
            TaskRunner(self.app).run(task_id)
        self.assertEqual(self.task(task_id)["status"], "failed")

    def test_cancel_preserves_successful_round_and_retry_fills_remaining_rounds(self):
        task_id = self.create_task(rounds=3)
        calls = 0

        def model(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                request_check_cancellation(task_id, None, "compliance")
                kwargs["cancel_event"].set()
                kwargs["check_canceled"]()
            return report(finding())

        with patch("app.tasks.runner.run_check", side_effect=model):
            TaskRunner(self.app).run(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "canceled")
        self.assertEqual(calls, 2)
        self.assertEqual(
            json.loads(task["result_json"])[0]["round_summary"]["completed"], 1
        )
        self.retry(task_id)
        with patch("app.tasks.runner.run_check", return_value=report()) as model:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(self.task(task_id)["status"], "completed")

    def test_rounds_share_existing_check_concurrency_limit(self):
        task_id = self.create_task(codes=("first", "second"), rounds=3)
        set_setting("check_item_concurrency", 2)
        barrier, lock = Barrier(2), Lock()
        active = maximum = 0

        def model(**kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            barrier.wait(timeout=5)
            with lock:
                active -= 1
            return report()

        with patch("app.tasks.runner.run_check", side_effect=model) as mocked:
            TaskRunner(self.app).run(task_id)
        self.assertEqual(mocked.call_count, 6)
        self.assertEqual(maximum, 2)
        self.assertEqual(self.task(task_id)["status"], "completed")

    def test_local_rules_run_once_while_ai_checks_repeat(self):
        task_id = self.create_task(
            codes=(
                "compliance",
                SENSITIVE_TERMS_CHECK_CODE,
                COMMON_TERMS_CHECK_CODE,
                HYPERLINK_CHECK_CODE,
            )
        )
        empty = {"summary": "检查完成", "items": []}
        with (
            patch("app.tasks.runner.run_check", return_value=report()) as model,
            patch(
                "app.tasks.runtime.document_checks._run_sensitive_terms_check",
                return_value=empty,
            ) as sensitive,
            patch(
                "app.tasks.runtime.document_checks._run_common_terms_check",
                return_value=empty,
            ) as common,
            patch(
                "app.tasks.runtime.document_checks.build_hyperlink_report",
                return_value=empty,
            ) as links,
        ):
            TaskRunner(self.app).run(task_id)
        self.assertEqual(model.call_count, 5)
        sensitive.assert_called_once()
        common.assert_called_once()
        links.assert_called_once()
        self.assertEqual(self.task(task_id)["status"], "completed")

    def test_excel_exports_all_findings_sources_and_round_results(self):
        task_id = self.create_task(rounds=2)
        outputs = [
            report(
                *[
                    finding(f"问题 {number}-{i}", excerpt=f"证据 {number}-{i}")
                    for i in range(20)
                ]
            )
            for number in (1, 2)
        ]
        with patch("app.tasks.runner.run_check", side_effect=outputs):
            TaskRunner(self.app).run(task_id)
        workbook = load_workbook(build_report_workbook(self.task(task_id)))
        self.addCleanup(workbook.close)
        sheet = workbook["报告条目"]
        self.assertEqual(sheet.max_row, 41)
        headers = [cell.value for cell in sheet[1]]
        self.assertIn("检查轮次", headers)
        self.assertIn("发现轮次", headers)
        self.assertEqual(sheet.cell(2, headers.index("发现轮次") + 1).value, "1")
        self.assertEqual(workbook["检查轮次"].max_row, 3)


if __name__ == "__main__":
    unittest.main()
