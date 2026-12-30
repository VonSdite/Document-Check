"""报告匹配、合并和异常模型输出处理。"""

import json
import random
import unittest
from difflib import SequenceMatcher
from unittest.mock import patch

from app.models.errors import LLMIncompleteResponseError
from app.reporting import matching, structured_json
from app.reporting.suppression import _apply_report_suppression
from app.tasks.runtime.report_validation import parse_check_report


class ReportMatchingTest(unittest.TestCase):
    def test_merge_preserves_distinct_numbered_locations_and_exact_repeated_entries(
        self,
    ):
        fields = matching._merge_report_field_values
        self.assertEqual(fields("表10", "表1"), "表10；表1")
        self.assertEqual(fields("图3.12；第21页", "图3.1"), "图3.12；第21页；图3.1")
        self.assertEqual(fields("表10；表1；条款2", "表1"), "表10；表1；条款2")
        self.assertEqual(fields("表10；表1", "表10；表1"), "表10；表1")

    def test_clean_json_skips_repair_and_retains_control_char_fallback(self):
        sample = {"summary": "测试", "items": [{"description": "图1\\n图2"}]}
        with patch.object(
            structured_json,
            "_escape_json_string_control_chars",
            side_effect=AssertionError("有效 JSON 进入修复"),
        ):
            self.assertEqual(
                structured_json._parse_structured_report_json(json.dumps(sample)),
                sample,
            )
        report = structured_json._parse_structured_report_json(
            '{"summary":"图1\n图2","items":[]}'
        )
        self.assertEqual(report["summary"], "图1\n图2")

    def test_excessive_nesting_or_integer_invalidity_is_treated_as_incomplete(self):
        for error in (ValueError("超长整数"), RecursionError("嵌套过深")):
            with (
                self.subTest(error=type(error)),
                patch.object(structured_json.json, "loads", side_effect=error),
            ):
                self.assertIsNone(
                    structured_json._parse_structured_report_json('{"items":[]}')
                )
                with self.assertRaises(LLMIncompleteResponseError):
                    parse_check_report('{"items":[]}')
        with self.assertRaises(LLMIncompleteResponseError):
            parse_check_report('{"items":[{"status":[],"description":"无效"}]}')

    def test_similarity_optimizations_preserve_exact_scores(self):
        def reference(a, b):
            a, b = map(matching._normalize_report_description, (a, b))
            if not a or not b:
                return 0.0
            if a == b:
                return 1.0
            lo, hi = sorted((a, b), key=len)
            if len(lo) >= 6 and lo in hi:
                return 0.95
            if len(lo) < 4:
                return 0.0
            return max(
                SequenceMatcher(None, a, b).ratio(),
                matching._report_description_dice(set(a), set(b)) * 0.9,
                matching._report_description_dice(
                    matching._report_description_ngrams(a, 2),
                    matching._report_description_ngrams(b, 2),
                ),
            )

        rng = random.Random(20261230)
        alphabet = "相似描述说明书用字比例章节数据 A、0123456789"
        for _ in range(250):
            a, b = (
                "".join(rng.choices(alphabet, k=rng.randint(1, 75))) for _ in range(2)
            )
            self.assertEqual(
                matching._report_description_similarity(a, b), reference(a, b)
            )

    def test_exact_suppression_retains_first_rule_and_skips_fuzzy_comparisons(self):
        rules = [
            {"id": n, "reason": "规则", "description": description}
            for n, description in enumerate(
                ("相近但不同的描述", "相同的描述内容", "相同的描述内容"), 1
            )
        ]
        with patch.object(
            matching,
            "SequenceMatcher",
            side_effect=AssertionError("精确匹配调用模糊判断"),
        ):
            visible, hidden = _apply_report_suppression(
                [{"description": "相同的描述内容。"}], rules
            )
        self.assertFalse(visible)
        self.assertEqual(hidden[0]["suppression_rule_id"], 2)
        self.assertEqual(hidden[0]["suppression_similarity"], 1)

    def test_shared_characters_and_different_parameters_cannot_hide_distinct_findings(
        self,
    ):
        pairs = (
            ("存在配置异常需要删除", "删除要需常异置配在存"),
            ("电源电压从12V改为48V", "电源电压从48V改为12V"),
            ("电流参数应设置为 10 mA", "电流参数应设置为 10 MA"),
            ("温度下限应设置为 -15℃", "温度下限应设置为 15℃"),
            ("响应时间应小于等于 ≤10ms", "响应时间应小于等于 ≥10ms"),
            (
                "文档中出现常见错误或不推荐用法“术语甲”，共 2 处。",
                "文档中出现常见错误或不推荐用法“术语乙”，共 2 处。",
            ),
        )
        for source, description in pairs:
            with self.subTest(description=description):
                visible, hidden = _apply_report_suppression(
                    [{"description": description}],
                    [{"description": source, "id": 1, "reason": "测试"}],
                )
                self.assertEqual(hidden, [])
                self.assertEqual(len(visible), 1)

    def test_compatible_rule_can_still_match_after_different_parameter_and_different_count(
        self,
    ):
        rules = [
            {"id": 1, "reason": "测试", "description": "温度下限应设置为 -15℃"},
            {"id": 2, "reason": "测试", "description": "温度下限应设置为 15℃"},
            {
                "id": 3,
                "reason": "测试",
                "description": "文档中出现常见错误或不推荐用法“术语甲”，共 2 处。",
            },
        ]
        visible, hidden = _apply_report_suppression(
            [
                {"description": "温度下限应设置为 15℃。"},
                {"description": "文档中出现常见错误或不推荐用法“术语甲”，共 12 处。"},
            ],
            rules,
        )
        self.assertEqual(visible, [])
        self.assertEqual([item["suppression_rule_id"] for item in hidden], [2, 3])
