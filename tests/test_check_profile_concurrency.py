"""检查方案和检查项的过期保存、并发提交及列表读取。"""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from bs4 import BeautifulSoup

from app.persistence.check_item_pool import profile_check_ids
from app.persistence.connection import close_db, get_db
from tests import test_routes as fixtures


class ProfileConcurrencyTest(unittest.TestCase):
    def setUp(self):
        case = fixtures.AdminSettingsRouteTest()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.app = case.app
        self.app.teardown_appcontext(close_db)
        self.client = case.client

    def read_profile(self):
        with self.app.app_context():
            row = (
                get_db()
                .execute("SELECT name,revision FROM check_profiles WHERE id='default'")
                .fetchone()
            )
            return row["name"], row["revision"], profile_check_ids("default")

    def submit_together(self, payloads):
        sync = Barrier(2)

        def send(data):
            with self.app.test_client() as client:
                with client.session_transaction() as session:
                    session["admin_logged_in"] = True
                sync.wait(timeout=3)
                response = client.post("/admin/rules", data=data, follow_redirects=True)
                self.assertEqual(response.status_code, 200)
                return response.text

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(send, payloads))

    def test_two_saves_of_one_version_only_publish_one_complete_choice(self):
        _, revision, ids = self.read_profile()
        soup = BeautifulSoup(self.client.get("/admin/rules").text, "html.parser")
        token = soup.select_one("[data-profile-composition] [name=profile_revision]")[
            "value"
        ]
        self.assertEqual(int(token), revision)
        choices = {
            f"更改{index}": item_id for index, item_id in enumerate(sorted(ids)[:2])
        }
        payloads = [
            dict(
                action="save_profile",
                profile_id="default",
                enabled="on",
                name=name,
                profile_revision=token,
                save_checks="1",
                profile_checks=[item],
            )
            for name, item in choices.items()
        ]
        messages = self.submit_together(payloads)
        self.assertEqual(sum("已被更新" in text for text in messages), 1)
        self.assertEqual(sum("检查方案已保存" in text for text in messages), 1)
        name, current, members = self.read_profile()
        self.assertEqual(current, revision + 1)
        self.assertEqual(members, {choices[name]})
        matching = next(item for item in payloads if item["name"] == name)
        self.client.post("/admin/rules", data=dict(matching, profile_revision=current))
        self.assertEqual(self.read_profile(), (name, current, members))

    def test_two_simultaneous_copies_with_same_name_create_one_complete_profile(self):
        payload = dict(action="copy_profile", profile_id="default", name="同名方案")
        messages = self.submit_together([payload, payload])
        self.assertEqual(sum("方案名称已存在" in text for text in messages), 1)
        with self.app.app_context():
            ids = (
                get_db()
                .execute("SELECT id FROM check_profiles WHERE name='同名方案'")
                .fetchall()
            )
            self.assertEqual(len(ids), 1)
            self.assertEqual(profile_check_ids(ids[0][0]), profile_check_ids("default"))

    def test_reorder_keeps_unchanged_ranks_and_rejects_stale_sequence(self):
        def order():
            with self.app.app_context():
                return [
                    row[0]
                    for row in get_db().execute(
                        "SELECT id FROM check_items WHERE pool_item_id=id AND task_type='document_check' ORDER BY sort_order,id"
                    )
                ]

        before = order()
        original = self.read_profile()
        payload = {
            "action": "reorder_check_items",
            "profile_id": "default",
            "task_type": "document_check",
            "item_ids": before,
            "previous_ids": before,
        }
        headers = {"X-Requested-With": "fetch"}

        def submit(values):
            return self.client.post("/admin/rules", data=values, headers=headers)

        self.assertEqual(submit(payload).status_code, 204)
        self.assertEqual(self.read_profile(), original)
        changed = list(reversed(before))
        self.assertEqual(submit(dict(payload, item_ids=changed)).status_code, 204)
        self.assertEqual(order(), changed)
        self.assertEqual(submit(payload).status_code, 409)
        self.assertEqual(order(), changed)

    def test_profile_selection_skips_prompts_and_skill_payloads(self):
        with self.app.app_context():
            sql = []
            db = get_db()
            db.set_trace_callback(sql.append)
            try:
                self.assertEqual(self.client.get("/admin/rules").status_code, 200)
            finally:
                db.set_trace_callback(None)
        selects = [
            query.lower() for query in sql if "from check_items" in query.lower()
        ]
        self.assertTrue(selects)
        for query in selects:
            self.assertNotIn("prompt", query)
            self.assertNotIn("skill_package_json", query)
            self.assertNotIn("select *", query)

    def test_check_item_edit_and_reset_detect_same_second_changes(self):
        page = self.client.get("/admin/rules?tab=items")
        soup = BeautifulSoup(page.text, "html.parser")
        form = soup.select_one("[data-check-item-detail] form")
        number = form.select_one("[name=item_id]")["value"]
        version = form.select_one("[name=item_version]")["value"]
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE check_items SET prompt='另一页面更新' WHERE id=?", (number,)
            )
        for reset in ("0", "1"):
            response = self.client.post(
                "/admin/rules?tab=items",
                data={
                    "action": "prompt",
                    "profile_id": "default",
                    "item_id": number,
                    "item_version": version,
                    "reset_prompt": reset,
                    "name": "旧页面",
                    "prompt": "旧内容",
                    "enabled": "on",
                },
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(response.status_code, 409)
            self.assertIn("已被更新", response.get_json()["error"])
        with self.app.app_context():
            latest = (
                get_db()
                .execute("SELECT prompt FROM check_items WHERE id=?", (number,))
                .fetchone()
            )
            self.assertEqual(latest[0], "另一页面更新")

    def test_pool_tab_skips_suppression_and_profile_composition_reads(self):
        with (
            patch(
                "app.web.settings.suppression_context",
                side_effect=AssertionError("加载误报"),
            ),
            patch(
                "app.web.settings.profile_pool_choices",
                side_effect=AssertionError("加载方案勾选"),
            ),
        ):
            response = self.client.get("/admin/rules?tab=items")
        self.assertEqual(response.status_code, 200)
        self.assertIn("data-check-item-table", response.text)
