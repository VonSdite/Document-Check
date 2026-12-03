import json
import unittest
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from app.contracts.task_types import (
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    TASK_TYPE_LABELS,
)
from app.persistence.connection import get_db
from tests import test_routes as fixtures


class SuppressionManagementTest(unittest.TestCase):
    setUp = fixtures.AdminSettingsRouteTest.setUp
    tearDown = fixtures.AdminSettingsRouteTest.tearDown
    insert_rules = fixtures.AdminSettingsRouteTest._insert_suppression_rules
    insert_task = fixtures.AdminSettingsRouteTest._insert_task

    def section(self, path="/admin/rules", **filters):
        response = self.client.get(path, query_string=filters)
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.data, "html.parser").select_one(
            "[data-report-suppression-rules]"
        )

    def rule_ids(self, section):
        return [
            int(row.select_one('[name="rule_id"]')["value"])
            for row in section.select("[data-report-suppression-row]")
        ]

    def test_rules_without_review_snapshots_link_to_each_function_report(self):
        for task_type, label in TASK_TYPE_LABELS.items():
            with self.subTest(task_type=task_type):
                filename = f'{label} <参数> & "条件".pdf'
                task_id = self.insert_task(
                    task_type=task_type, original_filename=filename
                )
                rule_id = self.insert_rules(1, task_type=task_type)[0]
                with self.app.app_context(), get_db() as db:
                    db.execute(
                        "DELETE FROM report_suppression_reviews WHERE rule_id=?",
                        (rule_id,),
                    )
                    db.execute(
                        "UPDATE report_suppression_rules SET source_task_id=? WHERE id=?",
                        (task_id, rule_id),
                    )
                paths = ["/admin/rules"]
                if task_type != DOCUMENT_TASK_TYPE:
                    paths.append("/admin/settings")
                for path in paths:
                    section = self.section(path, rule_task_type=task_type)
                    source = section.select_one(
                        "td:nth-of-type(2) > [data-report-suppression-source]"
                    )
                    self.assertIn(f"任务 #{task_id}", source.get_text())
                    self.assertEqual(
                        source.select_one(".report-suppression-source-name")["title"],
                        filename,
                    )
                    link = source.select_one("a")
                    self.assertEqual(link.get_text(), "查看来源报告")
                    self.assertEqual(link["href"], f"/admin/tasks/{task_id}")
                    self.assertEqual(link["target"], "_blank")
                    self.assertIn("noopener", link["rel"])
                    self.assertEqual(self.client.get(link["href"]).status_code, 200)

    def test_missing_source_and_deleted_source_do_not_link_to_a_report(self):
        missing, deleted = self.insert_rules(2)
        task_id = self.insert_task()
        with self.app.app_context(), get_db() as db:
            db.execute("DELETE FROM report_suppression_reviews")
            db.execute(
                "UPDATE report_suppression_rules SET source_task_id=? WHERE id=?",
                (task_id, deleted),
            )
            db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        rows = self.section().select("[data-report-suppression-row]")
        for row in rows:
            rule_id = int(row.select_one('[name="rule_id"]')["value"])
            self.assertIn(
                "未记录来源报告" if rule_id == missing else "来源任务已删除",
                row.get_text(),
            )
            self.assertFalse(row.select("[data-report-suppression-source] a"))

    def test_admin_can_list_and_filter_each_function(self):
        ids = {
            task_type: self.insert_rules(2, task_type=task_type)
            for task_type in TASK_TYPE_LABELS
        }
        for selected in ("", *TASK_TYPE_LABELS, "unknown", "' OR 1=1 --"):
            with self.subTest(selected=selected):
                section = self.section(rule_task_type=selected)
                expected = (
                    ids[selected]
                    if selected in ids
                    else [rule_id for values in ids.values() for rule_id in values]
                )
                self.assertCountEqual(self.rule_ids(section), expected)
                options = section.select('[name="rule_task_type"] option')
                self.assertEqual(
                    [option["value"] for option in options], ["", *TASK_TYPE_LABELS]
                )
                self.assertEqual(
                    next(
                        option["value"]
                        for option in options
                        if "selected" in option.attrs
                    ),
                    selected if selected in ids else "",
                )
        settings = self.section("/admin/settings", rule_task_type=IMAGE_TASK_TYPE)
        self.assertCountEqual(self.rule_ids(settings), ids[IMAGE_TASK_TYPE])
        self.assertNotIn(
            DOCUMENT_TASK_TYPE,
            [
                option["value"]
                for option in settings.select('[name="rule_task_type"] option')
            ],
        )

    def test_function_filter_combines_with_keyword_and_review_status(self):
        self.insert_rules(2)
        ids = self.insert_rules(3, task_type=IMAGE_TASK_TYPE)
        with self.app.app_context():
            db = get_db()
            db.execute(
                "UPDATE report_suppression_rules SET enabled=1, item_json=? WHERE id=?",
                (json.dumps({"description": "ＡＢＣ 参数"}), ids[0]),
            )
            db.execute(
                "DELETE FROM report_suppression_reviews WHERE rule_id=?", (ids[2],)
            )
            db.commit()
        for keyword, status, expected in (
            ("abc", "enabled", [ids[0]]),
            ("问题", "candidate", [ids[1]]),
            ("问题", "awaiting_final", [ids[2]]),
            ("abc", "candidate", []),
        ):
            with self.subTest(keyword=keyword, status=status):
                section = self.section(
                    rule_task_type=IMAGE_TASK_TYPE,
                    rule_keyword=keyword,
                    rule_status=status,
                )
                self.assertEqual(self.rule_ids(section), expected)
                if not expected:
                    self.assertNotIn(
                        "hidden",
                        section.select_one("[data-report-suppression-empty]").attrs,
                    )

    def test_function_pagination_preserves_filters_and_profile(self):
        self.insert_rules(3, profile_id="software")
        ids = self.insert_rules(43, task_type=IMAGE_TASK_TYPE)
        filters = {
            "rule_task_type": IMAGE_TASK_TYPE,
            "rule_keyword": "问题",
            "rule_status": "candidate",
            "profile_id": "software",
        }
        section = self.section(page=2, per_page=20, **filters)
        self.assertEqual(self.rule_ids(section), list(reversed(ids))[20:40])
        self.assertIn("共 43 条", section.select_one("nav").get_text())
        for link in section.select("nav a[href]"):
            location = urlparse(link["href"])
            query = parse_qs(location.query)
            self.assertEqual(location.fragment, "report-suppression-rules")
            for key, value in filters.items():
                self.assertEqual(query[key], [value])
        for form in section.select("nav form, tr form"):
            for key, value in filters.items():
                self.assertEqual(form.select_one(f'[name="{key}"]')["value"], value)
        clear = section.select_one("a.report-suppression-clear")
        self.assertEqual(
            parse_qs(urlparse(clear["href"]).query),
            {"profile_id": ["software"], "per_page": ["20"]},
        )

    def test_other_functions_can_be_managed_from_any_selected_profile(self):
        for task_type in TASK_TYPE_LABELS:
            if task_type == DOCUMENT_TASK_TYPE:
                continue
            rule_id = self.insert_rules(1, task_type=task_type)[0]
            for operation in ("enable", "disable", "delete"):
                with self.subTest(task_type=task_type, operation=operation):
                    filters = {
                        "profile_id": "software",
                        "rule_task_type": task_type,
                        "rule_keyword": "问题",
                        "rule_status": "candidate",
                        "page": "2",
                        "per_page": "20",
                    }
                    response = self.client.post(
                        "/admin/rules",
                        data={
                            "action": "report_suppression_rule",
                            "rule_id": rule_id,
                            "operation": operation,
                            **filters,
                        },
                    )
                    self.assertEqual(response.status_code, 302)
                    location = urlparse(response.location)
                    self.assertEqual(location.path, "/admin/rules")
                    self.assertEqual(location.fragment, "report-suppression-rules")
                    self.assertEqual(
                        parse_qs(location.query), {k: [v] for k, v in filters.items()}
                    )
                    with self.app.app_context():
                        rule = (
                            get_db()
                            .execute(
                                "SELECT enabled FROM report_suppression_rules WHERE id=?",
                                (rule_id,),
                            )
                            .fetchone()
                        )
                        if operation == "delete":
                            self.assertIsNone(rule)
                        else:
                            self.assertEqual(
                                rule["enabled"], int(operation == "enable")
                            )

    def test_combined_list_preserves_document_profile_and_other_function_scope(self):
        default = self.insert_rules(1)[0]
        software = self.insert_rules(1, profile_id="software")[0]
        image = self.insert_rules(1, task_type=IMAGE_TASK_TYPE)[0]
        misplaced = self.insert_rules(
            1, task_type=IMAGE_TASK_TYPE, profile_id="software"
        )[0]
        for profile, own, other in (
            ("default", default, software),
            ("software", software, default),
        ):
            with self.subTest(profile=profile):
                self.assertCountEqual(
                    self.rule_ids(self.section(profile_id=profile)), [own, image]
                )
                for rule_id in (other, misplaced):
                    for operation in ("enable", "disable", "delete"):
                        response = self.client.post(
                            "/admin/rules",
                            data={
                                "action": "report_suppression_rule",
                                "rule_id": rule_id,
                                "operation": operation,
                                "profile_id": profile,
                                "rule_task_type": DOCUMENT_TASK_TYPE,
                            },
                        )
                        self.assertEqual(response.status_code, 400)
