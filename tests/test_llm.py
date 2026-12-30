import json
import unittest
from threading import Event, Thread
from unittest.mock import call, patch

import app.models.client as llm
import app.models.streaming as streaming
from app.models.prompt_templates import MULTIMODAL_OUTPUT_CONTRACT_MULTI_CHECK
from tests.fixtures.pdf_tables import normalized_pdf_table


class FakeResponse:
    def __init__(
        self, *, lines=None, data=None, status_code=200, text=None, headers=None
    ):
        self._lines = lines or []
        self._data = data
        self.status_code = status_code
        self.text = (
            text if text is not None else json.dumps(data or {}, ensure_ascii=False)
        )
        self.headers = headers or {"content-type": "text/event-stream"}
        self.closed = False

    def iter_lines(self, decode_unicode=False):
        return iter(self._lines)

    def json(self):
        if self._data is None:
            raise json.JSONDecodeError("empty", self.text, 0)
        return self._data

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.trust_env = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def post(self, endpoint, **kwargs):
        self.calls.append((endpoint, kwargs))
        return self.responses.pop(0)


class LLMResponseParsingTest(unittest.TestCase):
    def setUp(self):
        llm._reset_http_session_pools()

    def tearDown(self):
        llm._reset_http_session_pools()

    def assert_all_thinking_disable_flags(self, payload):
        self.assertIs(payload["enable_thinking"], False)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(
            payload["chat_template_kwargs"],
            {
                "enable_thinking": False,
                "thinking": False,
            },
        )

    def test_long_reasoning_stream_can_reach_content_after_thirty_two_thousand_chunks(
        self,
    ):
        phases = []
        response = FakeResponse(
            lines=['data: {"choices":[{"delta":{"reasoning_content":"分析"}}]}'] * 32001
            + ['data: {"choices":[{"delta":{"content":"检查完成"}}]}', "data: [DONE]"]
        )
        result = streaming._read_stream_response(
            response, None, on_activity=lambda phase, attempt: phases.append(phase)
        )
        self.assertEqual(result, "检查完成")
        self.assertEqual(phases, ["thinking", "output"])

    def test_abnormal_finish_reason_rejects_even_complete_json_and_keeps_content(self):
        content = '{"summary":"检查结束","items":[]}'
        for reason in ("length", "content_filter", "tool_calls", "function_call"):
            with self.subTest(reason=reason):
                response = FakeResponse(
                    lines=[
                        "data: "
                        + json.dumps({"choices": [{"delta": {"content": content}}]}),
                        "data: "
                        + json.dumps(
                            {"choices": [{"delta": {}, "finish_reason": reason}]}
                        ),
                        "data: [DONE]",
                    ]
                )
                with self.assertRaises(llm.LLMIncompleteResponseError) as caught:
                    streaming._read_stream_response(response, None)
                self.assertEqual(caught.exception.partial_content, content)
                self.assertIn(f"finish_reason={reason}", str(caught.exception))

    def test_stream_eof_without_terminal_signal_is_incomplete(self):
        content = '{"summary":"完整 JSON 仍需正常结束信号","items":[]}'
        response = FakeResponse(
            lines=[
                "data: " + json.dumps({"choices": [{"delta": {"content": content}}]})
            ]
        )
        with self.assertRaisesRegex(
            llm.LLMIncompleteResponseError, "未收到正常结束标记"
        ) as caught:
            streaming._read_stream_response(response, None)
        self.assertEqual(caught.exception.partial_content, content)

    def test_stop_finish_reason_accepts_stream_without_done_marker(self):
        response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"content":"检查完成"}}]}',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            ]
        )
        self.assertEqual(streaming._read_stream_response(response, None), "检查完成")

    def test_full_message_with_length_finish_reason_is_incomplete(self):
        response = FakeResponse(
            lines=[
                json.dumps(
                    {
                        "choices": [
                            {
                                "message": {"content": "部分正文"},
                                "finish_reason": "length",
                            }
                        ]
                    }
                )
            ]
        )
        with self.assertRaises(llm.LLMIncompleteResponseError) as caught:
            streaming._read_stream_response(response, None)
        self.assertEqual(caught.exception.partial_content, "部分正文")

    def test_incomplete_stream_retries_then_returns_only_complete_attempt(self):
        session = FakeSession(
            [
                FakeResponse(
                    lines=['data: {"choices":[{"delta":{"content":"部分正文"}}]}']
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完整正文"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )
        snapshots = []
        with (
            patch.object(llm.requests, "Session", return_value=session),
            patch.object(llm, "_wait_before_retry"),
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key=None,
                model_name="test-model",
                check_name="规范",
                prompt="检查",
                document_text="文档",
                on_content=snapshots.append,
            )
        self.assertEqual(result, "完整正文")
        self.assertEqual(snapshots, ["部分正文", "", "完整正文"])
        self.assertEqual(len(session.calls), 2)

    def test_failed_retries_keep_earlier_incomplete_response(self):
        session = FakeSession(
            [
                FakeResponse(
                    lines=['data: {"choices":[{"delta":{"content":"部分正文"}}]}']
                ),
                FakeResponse(lines=['data: {"error":{"message":"temporary"}}']),
                FakeResponse(lines=['data: {"error":{"message":"unavailable"}}']),
            ]
        )
        with (
            patch.object(llm.requests, "Session", return_value=session),
            patch.object(llm, "_wait_before_retry"),
            self.assertRaises(llm.LLMIncompleteResponseError) as caught,
        ):
            llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key=None,
                model_name="test-model",
                check_name="规范",
                prompt="检查",
                document_text="文档",
            )
        self.assertEqual(caught.exception.partial_content, "部分正文")
        self.assertIn("unavailable", str(caught.exception))
        self.assertEqual(len(session.calls), 3)

    def test_glm_53_reasoning_only_retry_disables_thinking_and_reports_activity(self):
        session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"reasoning_content":"分析"}}]}',
                        "data: [DONE]",
                    ]
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"检查完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )
        phases = []
        with (
            patch.object(llm.requests, "Session", return_value=session),
            patch.object(llm.time, "sleep"),
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key=None,
                model_name="glm-5.3-flash",
                check_name="规范",
                prompt="检查",
                document_text="文档",
                on_activity=lambda phase, attempt: phases.append((phase, attempt)),
            )
        self.assertEqual(result, "检查完成")
        self.assert_all_thinking_disable_flags(session.calls[1][1]["json"])
        self.assertEqual(
            phases,
            [
                ("waiting", 1),
                ("thinking", 1),
                ("retrying", 2),
                ("waiting", 2),
                ("output", 2),
            ],
        )

    def test_rejects_invalid_chat_completions_urls_without_retry(self):
        for endpoint in (
            "",
            "example.test/v1/chat/completions",
            "ftp://example.test/v1",
            "https:///v1/chat/completions",
            "http://[::1/v1",
            "http://example.test:invalid/v1",
            "http://example.test:99999/v1",
            "http://example .test/v1",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaisesRegex(llm.LLMError, "http://") as caught:
                    llm._chat_completions_endpoint(endpoint)
                self.assertFalse(caught.exception.retryable)

    def test_completes_api_base_paths_and_preserves_full_endpoints(self):
        for endpoint, expected in (
            ("http://127.0.0.1:31943", "http://127.0.0.1:31943/v1/chat/completions"),
            ("http://[::1]:31943/", "http://[::1]:31943/v1/chat/completions"),
            ("https://example.test/v1", "https://example.test/v1/chat/completions"),
            (
                " https://example.test/v1/// ",
                "https://example.test/v1/chat/completions",
            ),
            (
                "https://example.test/proxy/v1/",
                "https://example.test/proxy/v1/chat/completions",
            ),
            (
                "https://example.test/api/paas/v4",
                "https://example.test/api/paas/v4/chat/completions",
            ),
            ("https://example.test/chat/", "https://example.test/chat/completions"),
            (
                "https://example.test/v1/chat/completions/",
                "https://example.test/v1/chat/completions",
            ),
            (
                "https://example.test/v1/?api-version=2026-01&key=a%2Fb#section",
                "https://example.test/v1/chat/completions?api-version=2026-01&key=a%2Fb#section",
            ),
            (
                "https://example.test/custom/chat/completions?key=value/",
                "https://example.test/custom/chat/completions?key=value/",
            ),
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(llm._chat_completions_endpoint(endpoint), expected)
                self.assertEqual(llm._chat_completions_endpoint(expected), expected)

    def test_model_connection_uses_separate_connection_and_read_timeouts(self):
        for supplied_timeout, expected in (
            (None, (10, 30)),
            (60, (10, 60)),
            (3, (3, 3)),
        ):
            with self.subTest(timeout=supplied_timeout):
                llm._reset_http_session_pools()
                session = FakeSession([FakeResponse(data={"choices": []})])
                timeout_kwargs = (
                    {}
                    if supplied_timeout is None
                    else {"request_timeout": supplied_timeout}
                )
                with patch.object(llm.requests, "Session", return_value=session):
                    result = llm.test_model_connection(
                        api_base="https://example.test/v1/chat/completions",
                        api_key="key",
                        model_name="test-model",
                        **timeout_kwargs,
                    )
                self.assertEqual(result, "模型连通性测试通过。")
                self.assertEqual(session.calls[0][1]["timeout"], expected)

    def test_model_connection_timeout_errors_identify_stage(self):
        session = FakeSession([])
        for error, message in (
            (llm.requests.ConnectTimeout(), "连接超时：10 秒内未建立连接"),
            (llm.requests.ReadTimeout(), "读取超时：连续 30 秒未收到响应数据"),
        ):
            with self.subTest(error=type(error).__name__):
                with (
                    patch.object(llm.requests, "Session", return_value=session),
                    patch.object(session, "post", side_effect=error) as post,
                ):
                    with self.assertRaisesRegex(llm.LLMError, message):
                        llm.test_model_connection(
                            api_base="https://example.test/v1/chat/completions",
                            api_key="key",
                            model_name="test-model",
                        )
                post.assert_called_once()

    def test_model_connection_omits_reasoning_effort_by_default(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    data={"choices": [{"message": {"content": "OK"}}]},
                    headers={"content-type": "application/json"},
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.test_model_connection(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
            )

        self.assertEqual(result, "模型连通性测试通过。")
        self.assertNotIn("reasoning_effort", fake_session.calls[0][1]["json"])

    def test_model_connection_sends_configured_reasoning_effort(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    data={"choices": [{"message": {"content": "OK"}}]},
                    headers={"content-type": "application/json"},
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.test_model_connection(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                reasoning_effort="high",
            )

        self.assertEqual(result, "模型连通性测试通过。")
        self.assertEqual(fake_session.calls[0][1]["json"]["reasoning_effort"], "high")

    def test_reuses_http_session_between_model_requests(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"第一次"}}]}',
                        "data: [DONE]",
                    ]
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"第二次"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(
            llm.requests, "Session", return_value=fake_session
        ) as session_factory:
            first = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档一",
            )
            second = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档二",
            )

        self.assertEqual(first, "第一次")
        self.assertEqual(second, "第二次")
        self.assertEqual(session_factory.call_count, 1)
        self.assertEqual(len(fake_session.calls), 2)
        self.assertNotIn("reasoning_effort", fake_session.calls[0][1]["json"])
        self.assertNotIn("reasoning_effort", fake_session.calls[1][1]["json"])

    def test_document_check_prompt_warns_about_extracted_line_break_spaces(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                reasoning_effort="high",
                check_name="规范性",
                prompt="检查多余空格",
                document_text="第一行\n第二行",
            )

        user_content = fake_session.calls[0][1]["json"]["messages"][1]["content"]
        system_content = fake_session.calls[0][1]["json"]["messages"][0]["content"]
        self.assertIn("解析换行/分页造成的空白", user_content)
        self.assertIn("不要把解析换行/分页造成的空白判为“多余空格”", user_content)
        self.assertIn("不代表原文的全部视觉内容", system_content)
        self.assertIn("不得仅因抽取文本中未出现这些对象", user_content)
        self.assertIn("“见图”“见表”等引用本身不能证明", user_content)
        self.assertIn("data-original-range 记录原始合并范围", user_content)
        self.assertIn("data-inherited-from 表示该位置的值继承自", user_content)
        self.assertIn("合并内容只记录一次", user_content)
        self.assertIn("只有未加引号的 [空单元格]", user_content)
        self.assertIn("置信度为 medium 或 low 时不得报告数据缺失", user_content)
        self.assertEqual(
            fake_session.calls[0][1]["json"]["max_completion_tokens"],
            llm._MAX_COMPLETION_TOKENS,
        )
        self.assertEqual(fake_session.calls[0][1]["json"]["reasoning_effort"], "high")

    def test_multimodal_document_request_compacts_pdf_tables_and_explains_values(self):
        source = "file: table.pdf\n\n[第75页]\n" + normalized_pdf_table()
        with patch.object(
            llm, "_run_payload_with_retries", return_value="检查完成"
        ) as request:
            result = llm.run_multimodal_document_check(
                api_base="http://example.test/v1/chat/completions",
                api_key=None,
                model_name="test-model",
                check_name="表格检查",
                prompt="检查表格",
                document_text=source,
                image_items=[
                    {
                        "name": "page75.png",
                        "position": "第75页",
                        "data_url": "data:image/png;base64,aW1hZ2U=",
                    }
                ],
            )
        self.assertEqual(result, "检查完成")
        content = request.call_args.kwargs["payload"]["messages"][1]["content"]
        text = content[0]["text"]
        document_text = text.split("待检查文档上下文：\n", 1)[1]
        self.assertIn('A1:C1="组合柜"\n', document_text)
        self.assertIn("C2=[空单元格]\n", document_text)
        self.assertNotIn("<table", document_text)
        self.assertIn("覆盖位置共同继承该值", text)
        self.assertIn("JSON 字符串", text)
        self.assertEqual(len(content), 2)
        self.assertEqual(
            content[1]["image_url"]["url"], "data:image/png;base64,aW1hZ2U="
        )

    def test_document_check_can_omit_output_token_limit(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                max_completion_tokens=None,
            )

        payload = fake_session.calls[0][1]["json"]
        self.assertNotIn("max_completion_tokens", payload)
        self.assertNotIn("max_tokens", payload)

    def test_document_check_prompt_clamps_issue_output_limit_to_hard_max(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                issue_output_limit=50,
            )

        user_content = fake_session.calls[0][1]["json"]["messages"][1]["content"]
        self.assertIn("单次回复最多列出 30 条问题", user_content)
        self.assertIn("如果超过 30 条", user_content)
        self.assertIn("只保留最有可能成立的问题", user_content)
        self.assertIn("只输出一个 JSON 对象", user_content)
        self.assertIn('"status":"issue|suggestion"', user_content)
        self.assertNotIn('"status":"issue|suggestion|non_issue"', user_content)
        self.assertIn("统一三级判定规则", user_content)
        self.assertIn("满足明确问题条件则输出", user_content)
        self.assertIn("满足待确认建议条件才输出", user_content)
        self.assertIn('不得输出 "non_issue"', user_content)
        self.assertIn('"severity":"critical|high|medium|low"', user_content)
        self.assertIn('"confidence":"high|medium|low"', user_content)
        self.assertIn("先按 status", user_content)
        self.assertIn("再按 confidence", user_content)
        self.assertIn("输出前合并重复问题", user_content)

    def test_document_check_prompt_restores_hard_limit_for_zero_value(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                issue_output_limit=0,
            )

        user_content = fake_session.calls[0][1]["json"]["messages"][1]["content"]
        self.assertIn("单次回复最多列出 30 条问题", user_content)
        self.assertNotIn("不限制问题条数", user_content)

    def test_deepseek_run_check_requests_json_object_response_format(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"完成\\",\\"items\\":[]}"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://llm.example.test/v1/chat/completions",
                api_key="key",
                model_name="deepseekv4flash",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, '{"summary":"完成","items":[]}')
        payload = fake_session.calls[0][1]["json"]
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_glm_run_check_requests_json_object_response_format(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"完成\\",\\"items\\":[]}"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://llm.example.test/v1/chat/completions",
                api_key="key",
                model_name="GLM-4-Flash",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, '{"summary":"完成","items":[]}')
        payload = fake_session.calls[0][1]["json"]
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_bigmodel_endpoint_requests_json_object_response_format(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"完成\\",\\"items\\":[]}"}}]}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://open.bigmodel.cn/api/paas/v4/chat/completions",
                api_key="key",
                model_name="company-default-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, '{"summary":"完成","items":[]}')
        payload = fake_session.calls[0][1]["json"]
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_json_object_response_format_falls_back_when_provider_rejects_it(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    status_code=400,
                    text='{"error":{"message":"response_format json_object is not supported"}}',
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"降级完成\\",\\"items\\":[]}"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep") as sleep,
        ):
            result = llm.run_check(
                api_base="https://llm.example.test/v1/chat/completions",
                api_key="key",
                model_name="deepseek-v4-flash",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, '{"summary":"降级完成","items":[]}')
        self.assertEqual(len(fake_session.calls), 2)
        self.assertEqual(
            fake_session.calls[0][1]["json"]["response_format"], {"type": "json_object"}
        )
        self.assertNotIn("response_format", fake_session.calls[1][1]["json"])
        sleep.assert_not_called()

    def test_output_token_limit_falls_back_to_max_tokens_when_unsupported(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    status_code=400,
                    text='{"error":{"message":"max_completion_tokens is not supported"}}',
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "完成")
        first_payload = fake_session.calls[0][1]["json"]
        second_payload = fake_session.calls[1][1]["json"]
        self.assertEqual(
            first_payload["max_completion_tokens"], llm._MAX_COMPLETION_TOKENS
        )
        self.assertNotIn("max_completion_tokens", second_payload)
        self.assertEqual(second_payload["max_tokens"], llm._MAX_COMPLETION_TOKENS)

    def test_reads_stream_chat_completion_content(self):
        response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"role":"assistant"}}]}',
                'data: {"choices":[{"delta":{"content":"检查"}}]}',
                'data: {"choices":[{"delta":{"content":"完成"}}]}',
                "data: [DONE]",
            ]
        )

        result = streaming._read_stream_response(response, None)

        self.assertEqual(result, "检查完成")

    def test_keepalive_fields_and_empty_data_are_ignored(self):
        lines = [
            "id: 1",
            "retry: 500",
            ": heartbeat",
            "event: message",
            "data: ",
            'data: {"choices":[{"delta":{"content":"检查完成"}},{"finish_reason":"length"}]}',
            "data: [DONE]",
        ]
        self.assertEqual(streaming._read_stream_lines(lines, None), "检查完成")

    def test_other_choices_cannot_confirm_a_truncated_first_answer(self):
        lines = [
            'data: {"choices":[{"delta":{"content":"部分"}},{"finish_reason":"stop"}]}'
        ]
        with self.assertRaises(llm.LLMIncompleteResponseError):
            streaming._read_stream_lines(lines, None)

    def test_repeated_text_cutoff_matches_window_similarity_threshold(self):
        for size in streaming._REPEAT_WINDOW_SIZES:
            left = "a" * size
            for differences in (0, size // 10, size // 10 + 1, size):
                right = "x" * differences + "a" * (size - differences)
                self.assertEqual(
                    streaming._matches_window(left, right),
                    (size - differences) / size >= 0.9,
                )

    def test_invalid_choice_shape_is_a_protocol_error_with_or_without_recording(self):
        for choices in ({"unexpected": "value"}, [None], "text", True):
            for recording in (None, lambda event: None):
                with self.subTest(choices=choices, record=bool(recording)):
                    response = FakeResponse(
                        lines=["data: " + json.dumps({"choices": choices})]
                    )
                    with self.assertRaisesRegex(llm.LLMError, "choices"):
                        streaming._read_stream_response(
                            response, None, on_output=recording
                        )

    def test_cancel_closes_streaming_response_and_stops_retry(self):
        class BlockingResponse(FakeResponse):
            def __init__(self):
                super().__init__()
                self.started = Event()
                self.closed_event = Event()

            def iter_lines(self, decode_unicode=False):
                self.started.set()
                self.closed_event.wait(3)
                if False:
                    yield ""

            def close(self):
                super().close()
                self.closed_event.set()

        response = BlockingResponse()
        fake_session = FakeSession([response])
        cancel_event = Event()

        def cancel_after_stream_starts():
            response.started.wait(2)
            cancel_event.set()

        cancel_thread = Thread(target=cancel_after_stream_starts, daemon=True)
        cancel_thread.start()
        with patch.object(llm.requests, "Session", return_value=fake_session):
            with self.assertRaises(llm.LLMRequestCanceled):
                llm.run_check(
                    api_base="http://example.test/v1/chat/completions",
                    api_key="key",
                    model_name="test-model",
                    check_name="规范性",
                    prompt="检查",
                    document_text="文档",
                    cancel_event=cancel_event,
                )
        cancel_thread.join(timeout=2)

        self.assertTrue(response.closed)
        self.assertEqual(len(fake_session.calls), 1)

    def test_cancel_prevents_retry_after_request_error(self):
        cancel_event = Event()

        def fail_after_cancel(**kwargs):
            cancel_event.set()
            raise llm.LLMError("模型服务失败")

        with (
            patch.object(
                llm, "_run_check_attempt", side_effect=fail_after_cancel
            ) as attempt,
            patch.object(llm.time, "sleep") as sleep,
            self.assertRaises(llm.LLMRequestCanceled),
        ):
            llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                cancel_event=cancel_event,
            )

        attempt.assert_called_once()
        sleep.assert_not_called()

    def test_does_not_treat_responses_api_events_as_chat_completion_content(self):
        response = FakeResponse(
            lines=[
                'data: {"type":"response.output_text.delta","delta":"检查"}',
                'data: {"type":"response.output_text.delta","delta":"完成"}',
                "data: [DONE]",
            ]
        )

        with self.assertRaisesRegex(llm.LLMError, "OpenAI Chat Completions"):
            streaming._read_stream_response(response, None)

    def test_reports_reasoning_without_content(self):
        response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"reasoning_content":"分析中"}}]}',
                'data: {"choices":[{"finish_reason":"stop","delta":{}}]}',
                "data: [DONE]",
            ]
        )

        with self.assertRaisesRegex(llm.LLMError, "reasoning_content"):
            streaming._read_stream_response(response, None)

    def test_stops_reasoning_only_stream_when_budget_is_exceeded(self):
        consumed = []

        def lines():
            for line in (
                'data: {"choices":[{"delta":{"reasoning":"第一段"}}]}',
                'data: {"choices":[{"delta":{"reasoning":"第二段"}}]}',
                'data: {"choices":[{"delta":{"content":"不应读取"}}]}',
            ):
                consumed.append(line)
                yield line

        response = FakeResponse(lines=lines())
        with (
            patch.object(streaming, "_REASONING_ONLY_CHUNK_LIMIT", 2),
            patch.object(streaming, "_REASONING_ONLY_CHAR_LIMIT", 10_000),
            self.assertRaisesRegex(llm.LLMError, "已提前终止本次流式响应"),
        ):
            streaming._read_stream_response(response, None)

        self.assertEqual(len(consumed), 2)

    def test_reasoning_budget_does_not_stop_stream_after_content_begins(self):
        response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"content":"正文"}}]}',
                'data: {"choices":[{"delta":{"reasoning":"后续分析"}}]}',
                "data: [DONE]",
            ]
        )

        with (
            patch.object(streaming, "_REASONING_ONLY_CHUNK_LIMIT", 1),
            patch.object(streaming, "_REASONING_ONLY_CHAR_LIMIT", 1),
        ):
            result = streaming._read_stream_response(response, None)

        self.assertEqual(result, "正文")

    def test_disabled_thinking_uses_strict_reasoning_budget(self):
        consumed = []

        def lines():
            for line in (
                'data: {"choices":[{"delta":{"reasoning":"第一段"}}]}',
                'data: {"choices":[{"delta":{"reasoning":"第二段"}}]}',
                'data: {"choices":[{"delta":{"content":"不应读取"}}]}',
            ):
                consumed.append(line)
                yield line

        response = FakeResponse(lines=lines())
        with (
            patch.object(streaming, "_DISABLED_THINKING_REASONING_ONLY_CHUNK_LIMIT", 2),
            patch.object(
                streaming, "_DISABLED_THINKING_REASONING_ONLY_CHAR_LIMIT", 10_000
            ),
            self.assertLogs("app.models", level="WARNING") as logs,
            self.assertRaisesRegex(llm.LLMError, "忽略了关闭思考设置"),
        ):
            streaming._read_stream_response(response, None, thinking_disabled=True)

        self.assertEqual(len(consumed), 2)
        joined_logs = "\n".join(logs.output)
        self.assertIn("thinking_disabled=True", joined_logs)
        self.assertIn("limit_chunks=2", joined_logs)

    def test_disabled_thinking_budget_does_not_stop_stream_after_content_begins(self):
        response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"content":"正文"}}]}',
                'data: {"choices":[{"delta":{"reasoning":"后续分析"}}]}',
                "data: [DONE]",
            ]
        )

        with (
            patch.object(streaming, "_DISABLED_THINKING_REASONING_ONLY_CHUNK_LIMIT", 1),
            patch.object(streaming, "_DISABLED_THINKING_REASONING_ONLY_CHAR_LIMIT", 1),
        ):
            result = streaming._read_stream_response(
                response, None, thinking_disabled=True
            )

        self.assertEqual(result, "正文")

    def test_raises_service_error_from_200_json(self):
        response = FakeResponse(
            lines=[
                'data: {"error":{"message":"model not found"}}',
            ]
        )

        with self.assertRaisesRegex(llm.LLMError, "model not found"):
            streaming._read_stream_response(response, None)

    def test_raises_service_error_from_success_false_json(self):
        response = FakeResponse(
            lines=[
                'data: {"code": 401, "success": false, "errorCode": 201001, "data": null, "message": "调用模型服务失败：模型调用超时，请稍后再试"}',
            ]
        )

        with self.assertRaisesRegex(llm.LLMError, "模型调用超时"):
            streaming._read_stream_response(response, None)

    def test_reports_provider_capacity_error_from_http_error_body(self):
        body = {
            "error": {
                "message": (
                    "<503> InternalError.Algo.ModelServingError.ServiceUnavailable: "
                    "Too many requests. Your requests are being throttled due to system capacity limits."
                )
            }
        }
        response = FakeResponse(
            status_code=500, text=json.dumps(body, ensure_ascii=False)
        )

        with self.assertRaises(llm.LLMError) as context:
            streaming._read_stream_response(response, None)
        message = str(context.exception)
        self.assertIn("模型服务繁忙或触发限流", message)
        self.assertIn("降低系统同时执行任务数", message)

    def test_preserves_general_http_error_message(self):
        response = FakeResponse(
            status_code=400, text='{"error":{"message":"invalid model"}}'
        )

        with self.assertRaisesRegex(llm.LLMError, "模型服务返回 400：invalid model"):
            streaming._read_stream_response(response, None)

    def test_retries_stream_when_stream_has_no_content(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"role":"assistant"}}]}',
                        "data: [DONE]",
                    ]
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"流式结果"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )
        chunks = []

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep") as sleep,
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                on_delta=chunks.append,
            )

        self.assertEqual(result, "流式结果")
        self.assertEqual(chunks, ["流式结果"])
        self.assertEqual(len(fake_session.calls), 2)
        self.assertTrue(fake_session.calls[0][1]["json"]["stream"])
        self.assertEqual(
            fake_session.calls[0][1]["json"]["stream_options"], {"include_usage": True}
        )
        self.assertTrue(fake_session.calls[1][1]["json"]["stream"])
        self.assertEqual(
            fake_session.calls[1][1]["json"]["stream_options"], {"include_usage": True}
        )
        self.assertTrue(fake_session.calls[0][1]["stream"])
        self.assertTrue(fake_session.calls[1][1]["stream"])
        self.assertFalse(fake_session.calls[0][1]["verify"])
        self.assertFalse(fake_session.calls[1][1]["verify"])
        sleep.assert_called_once_with(2)

    def test_stops_repeated_stream_without_retry(self):
        repeated = "重复内容" * 20
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        f'data: {{"choices":[{{"delta":{{"content":"{repeated}"}}}}]}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            with self.assertRaisesRegex(llm.LLMError, "疑似重复输出"):
                llm.run_check(
                    api_base="http://example.test/v1/chat/completions",
                    api_key="key",
                    model_name="test-model",
                    check_name="规范性",
                    prompt="检查",
                    document_text="文档",
                )

        self.assertEqual(len(fake_session.calls), 1)

    def test_stops_stream_when_content_character_limit_is_exceeded(self):
        first = "a" * 12
        second = "b" * 12
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        f'data: {{"choices":[{{"delta":{{"content":"{first}"}}}}]}}',
                        f'data: {{"choices":[{{"delta":{{"content":"{second}"}}}}]}}',
                        "data: [DONE]",
                    ]
                )
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(streaming, "_MAX_STREAM_CONTENT_CHARS", 20),
        ):
            with self.assertRaisesRegex(llm.LLMError, "超过字符上限"):
                llm.run_check(
                    api_base="http://example.test/v1/chat/completions",
                    api_key="key",
                    model_name="test-model",
                    check_name="规范性",
                    prompt="检查",
                    document_text="文档",
                )

        self.assertEqual(len(fake_session.calls), 1)

    def test_deepseek_reasoning_only_retry_automatically_disables_thinking(self):
        first_response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}',
                'data: {"choices":[{"delta":{"reasoning":"持续分析"}}]}',
            ]
        )
        fake_session = FakeSession(
            [
                first_response,
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"降级重试成功"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep") as sleep,
            self.assertLogs("app.models", level="WARNING") as logs,
        ):
            result = llm.run_check(
                api_base="https://llm.example.test/v1/chat/completions",
                api_key="key",
                model_name="DeepSeek-V4-Flash-H200",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "降级重试成功")
        self.assertTrue(first_response.closed)
        self.assertEqual(len(fake_session.calls), 2)
        first_payload = fake_session.calls[0][1]["json"]
        second_payload = fake_session.calls[1][1]["json"]
        self.assertNotIn("reasoning_effort", first_payload)
        self.assertNotIn("enable_thinking", first_payload)
        self.assertNotIn("chat_template_kwargs", first_payload)
        self.assertNotIn("thinking", first_payload)
        self.assert_all_thinking_disable_flags(second_payload)
        self.assertIn("下一次重试自动关闭思考", "\n".join(logs.output))
        sleep.assert_called_once_with(2)

    def test_force_disabled_thinking_stops_reasoning_quickly_and_retries(self):
        consumed = []

        def first_lines():
            for line in (
                'data: {"choices":[{"delta":{"reasoning":"第一段"}}]}',
                'data: {"choices":[{"delta":{"reasoning":"第二段"}}]}',
                'data: {"choices":[{"delta":{"content":"不应读取"}}]}',
            ):
                consumed.append(line)
                yield line

        first_response = FakeResponse(lines=first_lines())
        second_response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"content":"重试成功"}}]}',
                "data: [DONE]",
            ]
        )
        fake_session = FakeSession([first_response, second_response])

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(streaming, "_DISABLED_THINKING_REASONING_ONLY_CHUNK_LIMIT", 2),
            patch.object(
                streaming, "_DISABLED_THINKING_REASONING_ONLY_CHAR_LIMIT", 10_000
            ),
            patch.object(llm.time, "sleep") as sleep,
        ):
            result = llm.run_check(
                api_base="https://llm.example.test/v1/chat/completions",
                api_key="key",
                model_name="DeepSeek-V4-Flash-H200",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                force_disable_thinking=True,
            )

        self.assertEqual(result, "重试成功")
        self.assertEqual(len(consumed), 2)
        self.assertTrue(first_response.closed)
        self.assertTrue(second_response.closed)
        self.assertEqual(len(fake_session.calls), 2)
        self.assert_all_thinking_disable_flags(fake_session.calls[0][1]["json"])
        self.assert_all_thinking_disable_flags(fake_session.calls[1][1]["json"])
        sleep.assert_called_once_with(2)

    def test_generic_reasoning_only_retry_does_not_add_deepseek_thinking_flags(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=['data: {"choices":[{"delta":{"reasoning":"分析"}}]}']
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"重试成功"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep"),
        ):
            result = llm.run_check(
                api_base="https://llm.example.test/v1/chat/completions",
                api_key="key",
                model_name="generic-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "重试成功")
        self.assertNotIn("enable_thinking", fake_session.calls[0][1]["json"])
        self.assertNotIn("enable_thinking", fake_session.calls[1][1]["json"])
        self.assertNotIn("chat_template_kwargs", fake_session.calls[0][1]["json"])
        self.assertNotIn("chat_template_kwargs", fake_session.calls[1][1]["json"])
        self.assertNotIn("thinking", fake_session.calls[0][1]["json"])
        self.assertNotIn("thinking", fake_session.calls[1][1]["json"])
        self.assertNotIn("reasoning_effort", fake_session.calls[0][1]["json"])
        self.assertNotIn("reasoning_effort", fake_session.calls[1][1]["json"])

    def test_retries_stream_when_stream_frame_is_malformed(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=['data: {"choices":[{"delta":{"reasoning":"分析中"}']
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"流式结果"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep"),
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "流式结果")
        self.assertEqual(len(fake_session.calls), 2)
        self.assertTrue(fake_session.calls[0][1]["json"]["stream"])
        self.assertTrue(fake_session.calls[1][1]["json"]["stream"])

    def test_reports_glm_reasoning_field_without_content(self):
        response = FakeResponse(
            lines=[
                'data: {"choices":[{"delta":{"reasoning":"分析中"}}]}',
                'data: {"choices":[{"finish_reason":"stop","delta":{}}]}',
                "data: [DONE]",
            ]
        )

        with self.assertRaisesRegex(llm.LLMError, "reasoning"):
            streaming._read_stream_response(response, None)

    def test_reads_plain_stream_chunks_without_data_prefix(self):
        response = FakeResponse(
            lines=(
                '{"object":"chat.completion.chunk","choices":[{"delta":{"content":"检查"}}]}\n'
                '{"object":"chat.completion.chunk","choices":[{"delta":{"content":"完成"}}]}\n'
                "data: [DONE]\n"
            ).splitlines()
        )

        result = streaming._read_stream_response(response, None)

        self.assertEqual(result, "检查完成")

    def test_passes_ssl_verify_flag_to_requests(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"校验开启"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://example.test/v1/chat/completions",
                api_key="key",
                ssl_verify=True,
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "校验开启")
        self.assertEqual(len(fake_session.calls), 1)
        self.assertTrue(fake_session.calls[0][1]["verify"])

    def test_force_disable_thinking_adds_all_fallback_flags_for_unknown_provider(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                reasoning_effort="high",
                force_disable_thinking=True,
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "完成")
        payload = fake_session.calls[0][1]["json"]
        self.assertEqual(
            payload["chat_template_kwargs"],
            {"enable_thinking": False, "thinking": False},
        )
        self.assertIs(payload["enable_thinking"], False)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payload)

    def test_force_disable_thinking_adds_all_payload_flags_for_deepseek(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://api.deepseek.com/v1/chat/completions",
                api_key="key",
                model_name="deepseek-v4-flash",
                force_disable_thinking=True,
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "完成")
        payload = fake_session.calls[0][1]["json"]
        self.assert_all_thinking_disable_flags(payload)

    def test_force_disable_thinking_classifies_models_but_adds_all_payload_flags(self):
        cases = (
            ("DeepSeek-V4-Flash-H200", "deepseek"),
            ("qwen3.5-plus", "qwen"),
            ("glm-4.7", "glm"),
            ("glm-4.5v", "glm"),
            ("kimi-k2.6", "kimi"),
            ("MiniMax-M3", "minimax"),
            ("gpt-5.6-sol", "openai"),
        )

        for model_name, adapter in cases:
            with self.subTest(model_name=model_name):
                api_base = "https://proxy.example.test/v1/chat/completions"
                self.assertEqual(
                    llm._thinking_payload_adapter(api_base, model_name),
                    adapter,
                )
                payload = {}

                llm._disable_thinking_in_payload(
                    payload,
                    api_base=api_base,
                    model_name=model_name,
                )

                self.assert_all_thinking_disable_flags(payload)

    def test_force_disable_thinking_uses_all_fallback_flags_without_confirmed_official_disable(
        self,
    ):
        cases = (
            "deepseek-reasoner",
            "DeepSeek-R1-0528",
            "qwq-plus",
            "qvq-max",
            "qwen3.7-max-preview",
            "glm-4.1v-thinking-flash",
            "kimi-k3",
            "kimi-k2.7-code-highspeed",
            "MiniMax-M2.7",
            "o3",
            "gpt-5.5",
        )

        for model_name in cases:
            with self.subTest(model_name=model_name):
                payload = {}
                llm._disable_thinking_in_payload(
                    payload,
                    api_base="https://proxy.example.test/v1/chat/completions",
                    model_name=model_name,
                )
                self.assertEqual(
                    payload,
                    {
                        "enable_thinking": False,
                        "thinking": {"type": "disabled"},
                        "chat_template_kwargs": {
                            "enable_thinking": False,
                            "thinking": False,
                        },
                    },
                )

    def test_force_disable_thinking_uses_all_fallback_flags_for_other_known_models(
        self,
    ):
        model_names = (
            "deepseek-chat",
            "qwen2.5-72b-instruct",
            "qwen3-235b-a22b-instruct-2507",
            "glm-4-flash",
            "moonshot-v1-128k",
            "MiniMax-Text-01",
            "gpt-4.1",
        )

        for model_name in model_names:
            with self.subTest(model_name=model_name):
                payload = {"keep": True}

                llm._disable_thinking_in_payload(
                    payload,
                    api_base="https://proxy.example.test/v1/chat/completions",
                    model_name=model_name,
                )

                self.assertEqual(
                    payload,
                    {
                        "keep": True,
                        "enable_thinking": False,
                        "thinking": {"type": "disabled"},
                        "chat_template_kwargs": {
                            "enable_thinking": False,
                            "thinking": False,
                        },
                    },
                )

    def test_reasoning_effort_none_counts_as_disabled_thinking(self):
        self.assertTrue(llm._thinking_disabled_in_payload({"reasoning_effort": "none"}))

    def test_force_disable_thinking_adds_all_payload_flags_for_dingpan(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_check(
                api_base="https://dingpan.digitalpower.huawei.com/v1/chat/completions",
                api_key="key",
                model_name="MiniMax-M2.7",
                force_disable_thinking=True,
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "完成")
        payload = fake_session.calls[0][1]["json"]
        self.assert_all_thinking_disable_flags(payload)

    def test_force_disable_thinking_uses_codeagent_adapter_for_snapengine_hosts(self):
        hosts = (
            "snapengine.cida.cce.pro-szv-g.dragon.tools.huawei.com",
            "snapengine.cida.cce.pro-szv-y.dragon.tools.huawei.com",
            "snapengine.codemate.cce.prod-kwe-g.dragon.tools.huawei.com",
            "snapengine.codemate.cce.prod-kwe-y.dragon.tools.huawei.com",
        )

        for host in hosts:
            with self.subTest(host=host):
                self.assertEqual(
                    llm._thinking_payload_adapter(
                        f"https://{host}/v1/chat/completions",
                        "MiniMax-M2.7",
                    ),
                    "codeagent",
                )

                fake_session = FakeSession(
                    [
                        FakeResponse(
                            lines=[
                                'data: {"choices":[{"delta":{"content":"完成"}}]}',
                                "data: [DONE]",
                            ]
                        ),
                    ]
                )

                with patch.object(llm.requests, "Session", return_value=fake_session):
                    result = llm.run_check(
                        api_base=f"https://{host}/v1/chat/completions",
                        api_key="key",
                        model_name="MiniMax-M2.7",
                        force_disable_thinking=True,
                        check_name="规范性",
                        prompt="检查",
                        document_text="文档",
                    )

                self.assertEqual(result, "完成")
                payload = fake_session.calls[0][1]["json"]
                self.assert_all_thinking_disable_flags(payload)

    def test_dingpan_reasoning_only_retry_uses_chat_template_thinking_flag(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=['data: {"choices":[{"delta":{"reasoning":"持续分析"}}]}']
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"降级重试成功"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep"),
        ):
            result = llm.run_check(
                api_base="https://dingpan.digitalpower.huawei.com/v1/chat/completions",
                api_key="key",
                model_name="qwen-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
            )

        self.assertEqual(result, "降级重试成功")
        first_payload = fake_session.calls[0][1]["json"]
        second_payload = fake_session.calls[1][1]["json"]
        self.assertNotIn("chat_template_kwargs", first_payload)
        self.assert_all_thinking_disable_flags(second_payload)

    def test_force_disable_thinking_replaces_existing_chat_template_kwargs(self):
        payload = {"chat_template_kwargs": {"some_option": "keep"}}

        llm._disable_thinking_in_payload(
            payload,
            api_base="https://dingpan.digitalpower.huawei.com/v1/chat/completions",
            model_name="qwen-model",
        )

        self.assert_all_thinking_disable_flags(payload)

    def test_run_image_check_sends_multimodal_chat_content(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"图片检查完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_image_check(
                api_base="https://example.test/v1/chat/completions",
                api_key="key",
                model_name="qwen-vl",
                reasoning_effort="high",
                check_name="图片语种匹配检查",
                prompt="检查图片文字语种是否和文档一致",
                image_name="0001_page001-image001.png",
                image_position="page001-image001",
                image_data_url="data:image/png;base64,AAAA",
                issue_output_limit=12,
            )

        self.assertEqual(result, "图片检查完成")
        payload = fake_session.calls[0][1]["json"]
        content = payload["messages"][1]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("图片语种匹配检查", content[0]["text"])
        self.assertIn("单张图片回复最多列出 12 条问题", content[0]["text"])
        self.assertIn("统一三级判定规则", content[0]["text"])
        self.assertIn('"status":"issue|suggestion"', content[0]["text"])
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertEqual(
            content[1],
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        )

    def test_run_multimodal_document_check_sends_text_and_multiple_images(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"图文检查完成"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with patch.object(llm.requests, "Session", return_value=fake_session):
            result = llm.run_multimodal_document_check(
                api_base="https://example.test/v1/chat/completions",
                api_key="key",
                model_name="qwen-vl",
                reasoning_effort="high",
                check_name="图文对应检查",
                prompt="检查图文对应",
                document_text="file: 图纸.pdf\n\n正文提到图 1 是电源接线图",
                image_items=[
                    {
                        "index": 1,
                        "name": "0001_page001-image001.png",
                        "position": "page001-image001",
                        "mime_type": "image/png",
                        "data_url": "data:image/png;base64,AAAA",
                    },
                    {
                        "index": 2,
                        "name": "0002_page002-image001.jpg",
                        "position": "page002-image001",
                        "mime_type": "image/jpeg",
                        "data_url": "data:image/jpeg;base64,BBBB",
                    },
                ],
                batch_index=1,
                batch_count=2,
                issue_output_limit=33,
                output_contract=MULTIMODAL_OUTPUT_CONTRACT_MULTI_CHECK,
            )

        self.assertEqual(result, "图文检查完成")
        payload = fake_session.calls[0][1]["json"]
        content = payload["messages"][1]["content"]
        self.assertEqual(
            [item["type"] for item in content], ["text", "image_url", "image_url"]
        )
        self.assertIn("图文对应检查", content[0]["text"])
        self.assertIn("当前图片批次：1/2", content[0]["text"])
        self.assertIn("单次回复最多列出 30 条问题", content[0]["text"])
        self.assertIn("只输出一个 JSON 对象", content[0]["text"])
        self.assertIn('"results"', content[0]["text"])
        self.assertIn("统一三级判定规则", content[0]["text"])
        self.assertIn('"status":"issue|suggestion"', content[0]["text"])
        self.assertIn("results 必须覆盖用户要求的每个检查项 code", content[0]["text"])
        self.assertNotIn('JSON 对象格式必须为：{"summary"', content[0]["text"])
        self.assertIn("正文提到图 1 是电源接线图", content[0]["text"])
        self.assertIn("0001_page001-image001.png", content[0]["text"])
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64,AAAA")
        self.assertEqual(content[2]["image_url"]["url"], "data:image/jpeg;base64,BBBB")

    def test_retries_llm_errors_twice_before_success(self):
        fake_session = FakeSession(
            [
                FakeResponse(lines=['data: {"error":{"message":"temporary"}}']),
                FakeResponse(lines=['data: {"error":{"message":"temporary again"}}']),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"重试成功"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )
        chunks = []

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep") as sleep,
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                on_delta=chunks.append,
            )

        self.assertEqual(result, "重试成功")
        self.assertEqual(chunks, ["重试成功"])
        self.assertEqual(len(fake_session.calls), 3)
        self.assertEqual(sleep.call_args_list, [call(2), call(4)])

    def test_stream_trace_logs_request_and_chunks(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"object":"chat.completion.chunk","choices":[{"delta":{"role":"assistant","content":""}}]}',
                        'data: {"object":"chat.completion.chunk","choices":[{"delta":{"reasoning":"分析"}}]}',
                        'data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":"结果"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            self.assertLogs("app.models", level="INFO") as logs,
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                stream_trace_enabled=True,
            )

        joined_logs = "\n".join(logs.output)
        self.assertEqual(result, "结果")
        self.assertIn("LLM 流式定位请求发送", joined_logs)
        self.assertIn("LLM 流式定位响应建立", joined_logs)
        self.assertIn("LLM 流式定位开始读取", joined_logs)
        self.assertIn("LLM 流式定位收到响应chunk", joined_logs)
        self.assertIn("reasoning_delta_chars=2", joined_logs)
        self.assertIn("content_delta_chars=2", joined_logs)
        self.assertIn("LLM 流式定位收到结束标记", joined_logs)

    def test_reports_stream_content_snapshots_and_clears_failed_attempt(self):
        fake_session = FakeSession(
            [
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"失败前片段"}}]}',
                        'data: {"error":{"message":"temporary"}}',
                    ]
                ),
                FakeResponse(
                    lines=[
                        'data: {"choices":[{"delta":{"content":"重试"}}]}',
                        'data: {"choices":[{"delta":{"content":"成功"}}]}',
                        "data: [DONE]",
                    ]
                ),
            ]
        )
        snapshots = []

        with (
            patch.object(llm.requests, "Session", return_value=fake_session),
            patch.object(llm.time, "sleep") as sleep,
        ):
            result = llm.run_check(
                api_base="http://example.test/v1/chat/completions",
                api_key="key",
                model_name="test-model",
                check_name="规范性",
                prompt="检查",
                document_text="文档",
                on_content=snapshots.append,
            )

        self.assertEqual(result, "重试成功")
        self.assertEqual(snapshots, ["失败前片段", "", "重试", "重试成功"])
        self.assertEqual(len(fake_session.calls), 2)
        sleep.assert_called_once_with(2)


if __name__ == "__main__":
    unittest.main()
