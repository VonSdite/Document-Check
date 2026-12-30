import io
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup
from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from app.contracts.task_types import DOCUMENT_TASK_TYPE, TASK_TYPE_LABELS
from app.identity.permissions import ASSIGNABLE_PERMISSIONS, normalize_permissions
from app.infrastructure.config import _normalize_auth
from app.persistence.connection import close_db, get_db
from app.persistence.permissions import (
    register_subject,
    replace_subject_permissions,
    subject_permissions,
)
from app.persistence.schema import init_db
from app.persistence.settings import get_setting, set_ip_username, sync_identity_profile
from app.web import register_routes
from tests import test_routes


class UserPermissionTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_routes.AdminSettingsRouteTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.app = self.fixture.app
        self.root = self.fixture.client
        self.client = self.app.test_client()
        self.subject = "ip:127.0.0.1"
        self.app.config.update(ADMIN_USERNAME="root", ADMIN_PASSWORD="test-root")

    def grant(self, *permissions, subject=None):
        subject = subject or self.subject
        with self.app.app_context():
            register_subject(subject)
            replace_subject_permissions(
                subject, normalize_permissions(set(permissions))
            )

    def test_console_credentials_support_unicode_and_reject_wrong_password(self):
        self.app.config.update(ADMIN_USERNAME="文档管理员", ADMIN_PASSWORD="本地测试🔑")
        for password, status in [("输错密码", 200), ("本地测试🔑", 302)]:
            response = self.client.post(
                "/admin/login", data={"username": "文档管理员", "password": password}
            )
            self.assertEqual(response.status_code, status)
            with self.client.session_transaction() as session:
                self.assertEqual(bool(session.get("admin_logged_in")), status == 302)

    def test_origin_check_is_shared_by_models_console_and_task_writes(self):
        for path in (
            "/models",
            "/models/fetch",
            "/models/test",
            "/admin/settings",
            "/admin/logout",
            "/admin/login",
        ):
            with self.subTest(path=path):
                response = self.root.post(
                    path, headers={"Sec-Fetch-Site": "cross-site"}
                )
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.root.get("/admin/settings").status_code, 200)

    def test_view_all_without_statistics_skips_report_aggregation(self):
        self.grant("tasks.view_all")
        task = self.fixture._insert_task(ip="192.0.2.12", status="running")
        with patch(
            "app.web.overview._admin_report_item_totals_for_where",
            side_effect=AssertionError("unneeded global aggregation"),
        ):
            for path in ("/", "/?_partial=1"):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('data-refresh-active="1"', response.text)
                self.assertNotIn("data-admin-report-count", response.text)
            payload = self.client.get(f"/task-statuses?ids={task}").get_json()
            self.assertTrue(payload["active"])
            self.assertEqual(payload["counts"], {})

    def test_retrying_report_is_excluded_from_review_filters(self):
        task = self.fixture._insert_report_task(status="partial")
        self.root.get("/admin/tasks")
        with self.app.app_context(), get_db() as db:
            db.execute(
                "UPDATE tasks SET owner_subject=?, status='queued' WHERE id=?",
                (self.subject, task),
            )
        for path in ("/", "/admin/tasks"):
            page = BeautifulSoup(self.root.get(path).text, "html.parser")
            self.assertEqual(
                page.select_one(f'[data-task-id="{task}"]')[
                    "data-task-review-key"
                ].split(":")[0],
                "unavailable",
            )
            for status in ("pending", "in_progress", "completed", "empty"):
                response = self.root.get(
                    path, query_string={"review_status": status, "_partial": 1}
                )
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(f'data-task-id="{task}"', response.text)

    def test_delete_and_cancel_return_to_the_current_task_page(self):
        for prefix in ("", "/admin"):
            destination = f"{prefix}/images?keyword=abc&page=2"
            task = self.fixture._insert_task(task_type="image_check", status="queued")
            cancel = self.root.post(f"{prefix}/tasks/{task}/cancel")
            self.assertEqual(cancel.location, f"{prefix}/images")
            page = self.root.get(f"{prefix}/images?status=canceled")
            form = BeautifulSoup(page.text, "html.parser").select_one(
                f'form[action="{prefix}/tasks/{task}/delete"]'
            )
            self.assertEqual(
                form.select_one('[name="next"]')["value"],
                f"{prefix}/images?status=canceled",
            )
            delete = self.root.post(form["action"], data={"next": destination})
            self.assertEqual(delete.location, destination)

    def save(self, subject, permissions, *, headers=None, **extra):
        page = self.root.get("/admin/permissions")
        self.assertEqual(page.status_code, 200)
        with self.root.session_transaction() as session:
            token = session["permission_csrf_token"]
        return self.root.post(
            "/admin/permissions",
            data={
                "subject": subject,
                "permissions": permissions,
                "csrf_token": token,
                **extra,
            },
            headers=headers,
        )

    def cookie_mode(self, *, rollout=False):
        self.app.config["AUTH"] = _normalize_auth(
            {
                "mode": "ip" if rollout else "cookie_session",
                "cookie_session": {
                    "userinfo_url": "https://userinfo.example.test/user",
                    "field_mapping": {"user_id": "uuid"},
                    "login_url": "https://login.example.test/login",
                    "enabled_ips": ["127.0.0.1"] if rollout else [],
                },
            }
        )
        self.client.set_cookie("enterprise-ticket", "a")
        resolver = patch(
            "app.identity.service.resolve_userinfo",
            return_value=(
                {
                    "user_id": "a",
                    "username": "张三",
                    "employee_number": "123",
                    "_profile_version": 1,
                },
                None,
            ),
        )
        self.resolve = resolver.start()
        self.addCleanup(resolver.stop)
        self.subject = "cookie_session:a"

    def report_task(self, *, subject=None, status="partial"):
        task_id = self.fixture._insert_report_task(status=status)
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET owner_subject = ?, owner_source = ? WHERE id = ?",
                (
                    subject or "ip:10.0.0.9",
                    "cookie_session"
                    if (subject or "").startswith("cookie_session:")
                    else "ip",
                    task_id,
                ),
            )
            get_db().commit()
        return task_id

    def test_defaults_register_users_and_preserve_private_business_pages(self):
        own = self.fixture._insert_task()
        other = self.fixture._insert_task(ip="10.0.0.9")
        page = self.client.get("/")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(
            {int(row["data-task-id"]) for row in soup.select("[data-task-id]")}, {own}
        )
        self.assertIsNone(soup.select_one("[data-management-entry]"))
        self.assertEqual(self.client.get(f"/tasks/{other}").status_code, 404)
        self.assertEqual(self.client.get("/models").status_code, 200)
        with self.app.app_context():
            self.assertEqual(subject_permissions(self.subject), frozenset())
            self.assertIsNotNone(
                get_db()
                .execute(
                    "SELECT subject FROM user_identities WHERE subject = ?",
                    (self.subject,),
                )
                .fetchone()
            )
        self.assertEqual(self.client.post(f"/tasks/{own}/delete").status_code, 302)

    def test_console_entry_remains_accessible_after_user_grants(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            for grants in (
                (),
                *((permission,) for permission in ASSIGNABLE_PERMISSIONS),
                tuple(ASSIGNABLE_PERMISSIONS),
            ):
                with self.subTest(cookie_mode=cookie_mode, grants=grants):
                    self.grant(*grants)
                    response = self.client.get("/admin")
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.location, "/admin/login")
                    self.assertEqual(self.client.get("/admin/login").status_code, 200)
            self.grant("tasks.manage_all")
            response = self.client.post(
                "/admin/login", data={"username": "root", "password": "test-root"}
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, "/admin")
            self.assertEqual(self.client.get("/admin").status_code, 200)
            self.assertEqual(self.client.get("/admin/settings").status_code, 200)
            self.assertEqual(self.client.get("/admin/permissions").status_code, 200)
            with self.app.app_context():
                self.assertEqual(
                    subject_permissions(self.subject),
                    {"tasks.view_all", "tasks.manage_all"},
                )
            self.client.post("/admin/logout")

    def test_console_login_is_independent_of_cookie_identity_validity(self):
        self.cookie_mode()
        self.grant("stats.view_all")
        self.resolve.return_value = (None, None)
        self.assertEqual(self.client.get("/admin").location, "/admin/login")
        self.assertEqual(self.client.get("/admin/login").status_code, 200)
        response = self.client.post(
            "/admin/login", data={"username": "root", "password": "test-root"}
        )
        self.assertEqual(response.location, "/admin")
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.assertEqual(self.client.get("/admin/settings").status_code, 200)

    def test_console_login_keeps_same_browser_user_navigation_on_user_paths(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant("tasks.view_all", "stats.view_all", "rules.manage")
            response = self.client.post(
                "/admin/login", data={"username": "root", "password": "test-root"}
            )
            self.assertEqual(response.location, "/admin")
            for path in (
                "/",
                "/models",
                "/consistency",
                "/language-consistency",
                "/images",
                "/videos",
                "/overview",
                "/rules",
            ):
                with self.subTest(cookie_mode=cookie_mode, user_path=path):
                    page = self.client.get(path)
                    self.assertEqual(page.status_code, 200)
                    soup = BeautifulSoup(page.text, "html.parser")
                    links = [link["href"] for link in soup.select(".topbar a[href]")]
                    self.assertFalse(any(href.startswith("/admin") for href in links))
                    self.assertIn("/", links)
                    self.assertIn("/overview", links)
                    self.assertIn("/rules", links)
                    self.assertIsNone(soup.select_one(".admin-tag"))
                    self.assertIsNone(soup.select_one(".logout-form"))
            page = self.client.get("/admin/tasks")
            self.assertEqual(page.status_code, 200)
            soup = BeautifulSoup(page.text, "html.parser")
            self.assertIsNotNone(soup.select_one('nav.nav a[href="/admin/tasks"]'))
            self.assertIsNotNone(
                soup.select_one('nav.nav a[href="/admin/permissions"]')
            )
            self.assertIsNotNone(soup.select_one(".admin-tag"))
            self.client.post("/admin/logout")

    def test_console_session_preserves_actual_user_grants_and_revocation(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant("tasks.view_all")
            task = self.report_task(subject="ip:10.0.0.9")
            self.client.post(
                "/admin/login", data={"username": "root", "password": "test-root"}
            )
            for path in ("/overview", "/rules"):
                with self.subTest(cookie_mode=cookie_mode, path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.location, "/")
            page = self.client.get(f"/tasks/{task}")
            self.assertEqual(page.status_code, 200)
            soup = BeautifulSoup(page.text, "html.parser")
            self.assertIsNone(soup.select_one("[data-report-acceptance-status]"))
            self.assertFalse(
                self.client.get(f"/tasks/{task}?_poll=1").json["can_manage"]
            )
            self.assertFalse(
                self.client.get(f"/tasks/{task}/model-output?state_only=1").json[
                    "can_manage"
                ]
            )
            self.assertEqual(self.client.post(f"/tasks/{task}/delete").status_code, 403)
            self.grant()
            self.assertEqual(self.client.get("/").status_code, 200)
            self.assertEqual(self.client.get(f"/tasks/{task}").status_code, 404)
            for path in ("/overview", "/rules"):
                with self.subTest(cookie_mode=cookie_mode, revoked_path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.location, "/")
            soup = BeautifulSoup(self.client.get("/").text, "html.parser")
            self.assertIsNotNone(soup.select_one('nav.nav a[href="/"]'))
            self.assertIsNone(soup.select_one('nav.nav a[href="/all/tasks"]'))
            self.assertIsNone(soup.select_one('nav.nav a[href="/overview"]'))
            self.assertIsNone(soup.select_one('nav.nav a[href="/rules"]'))
            self.assertTrue(
                self.client.get(f"/admin/tasks/{task}?_poll=1").json["can_manage"]
            )
            self.assertEqual(self.client.get("/admin/permissions").status_code, 200)
            self.client.post("/admin/logout")

    def test_guide_sections_and_fragments_follow_workspace_permissions(self):
        def topics(client, path):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            soup = BeautifulSoup(response.data, "html.parser")
            return [item.get_text(strip=True) for item in soup.select(".guide-index a")]

        ordinary = topics(self.root, "/guide")
        self.assertIn("快速上手", ordinary)
        self.assertNotIn("维护检查规则", ordinary)
        self.assertNotIn("报告终审", ordinary)
        for topic in ("admin", "rules", "review", "../auth", "unknown"):
            for fragment in ("0", "1"):
                response = self.client.get(
                    "/guide", query_string={"topic": topic, "fragment": fragment}
                )
                self.assertEqual(response.status_code, 404)
        self.grant("rules.manage", "reports.final_review")
        granted = topics(self.client, "/guide")
        self.assertIn("维护检查规则", granted)
        self.assertIn("报告终审", granted)
        self.assertNotIn("系统设置与用户授权", granted)
        self.assertEqual(
            self.client.get("/guide?topic=admin&fragment=1").status_code, 404
        )
        self.assertIn("系统设置与用户授权", topics(self.root, "/admin/guide"))
        for path, client in (("/guide", self.client), ("/admin/guide", self.root)):
            soup = BeautifulSoup(client.get(path).data, "html.parser")
            for link in soup.select(".guide-index a"):
                with self.subTest(topic=link["href"]):
                    chapter = client.get(link["href"])
                    self.assertEqual(chapter.status_code, 200)
                    content = BeautifulSoup(chapter.data, "html.parser")
                    self.assertEqual(content.select_one("article h2").text, link.text)
                    action = content.select_one(".guide-actions .primary-button")
                    if action:
                        self.assertEqual(
                            action["href"].startswith("/admin/"),
                            path.startswith("/admin/"),
                        )
                    image = content.select_one("article img")
                    if image:
                        with client.get(image["src"]) as picture:
                            self.assertEqual(picture.mimetype, "image/png")

    def test_guide_preserves_prefix_and_distinguishes_empty_and_filtered_lists(self):
        prefix = {"SCRIPT_NAME": "/infoCheck"}
        response = self.client.get("/", environ_overrides=prefix)
        soup = BeautifulSoup(response.data, "html.parser")
        self.assertEqual(soup.select_one(".empty-state a")["href"], "/infoCheck/guide")
        self.assertEqual(
            soup.select_one("[data-guide-root]")["data-guide-url"],
            "/infoCheck/guide?topic=document_check",
        )
        filtered = self.client.get("/?_partial=1&keyword=missing")
        self.assertNotIn("查看快速上手指南", filtered.text)
        self.assertNotIn("data-guide-root", filtered.text)
        response = self.client.get(
            "/guide?topic=document_check&fragment=1", environ_overrides=prefix
        )
        soup = BeautifulSoup(response.data, "html.parser")
        self.assertIsNone(soup.select_one("#app-navigation"))
        self.assertTrue(
            soup.select_one("[data-guide-article] img")["src"].startswith(
                "/infoCheck/static/guide/"
            )
        )

    def test_all_console_routes_require_superadmin_even_with_all_user_grants(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant(*ASSIGNABLE_PERMISSIONS)
            for rule in self.app.url_map.iter_rules():
                if not rule.endpoint.startswith("admin_") or rule.endpoint in {
                    "admin_login",
                    "admin_dashboard",
                }:
                    continue
                path = (
                    rule.rule.replace("<int:task_id>", "1")
                    .replace("<int:page_number>", "1")
                    .replace("<media_id>", "missing")
                )
                for method in sorted(rule.methods):
                    with self.subTest(
                        cookie_mode=cookie_mode, path=path, method=method
                    ):
                        response = self.client.open(path, method=method)
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
            for path in (
                "/admin/tasks",
                "/admin/rules",
                "/admin/settings",
                "/admin/models",
            ):
                with self.subTest(cookie_mode=cookie_mode, superadmin_path=path):
                    self.assertEqual(self.root.get(path).status_code, 200)

    def test_denied_user_pages_redirect_to_authorized_pages_without_console_links(self):
        cases = (
            ((), "/", ("/overview", "/rules")),
            (("stats.view_all",), "/overview", ("/rules",)),
            (("tasks.view_all",), "/", ("/overview", "/rules")),
            (("rules.manage",), "/rules", ("/overview",)),
        )
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            for console_logged_in in (False, True):
                if console_logged_in:
                    self.client.post(
                        "/admin/login",
                        data={"username": "root", "password": "test-root"},
                    )
                for grants, destination, paths in cases:
                    self.grant(*grants)
                    for path in paths:
                        with self.subTest(
                            cookie_mode=cookie_mode,
                            console_logged_in=console_logged_in,
                            grants=grants,
                            path=path,
                        ):
                            page = self.client.get(path, follow_redirects=True)
                            self.assertEqual(len(page.history), 1)
                            self.assertEqual(page.history[0].status_code, 302)
                            self.assertEqual(page.history[0].location, destination)
                            self.assertEqual(page.status_code, 200)
                            self.assertEqual(page.request.path, destination)
                            soup = BeautifulSoup(page.text, "html.parser")
                            self.assertFalse(
                                any(
                                    link["href"].startswith("/admin")
                                    for link in soup.select(".topbar a[href]")
                                )
                            )
                if console_logged_in:
                    self.client.post("/admin/logout")

    def test_denied_interfaces_and_partial_requests_return_403_without_redirects(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant()
            for path in ("/overview", "/rules"):
                for headers, query in (
                    ({"X-Requested-With": "fetch"}, {}),
                    ({"Accept": "application/json"}, {}),
                    ({"Content-Type": "application/json"}, {}),
                    ({}, {"_partial": "1"}),
                    ({}, {"_poll": "1"}),
                ):
                    with self.subTest(cookie_mode=cookie_mode, path=path, query=query):
                        response = self.client.get(
                            path, headers=headers, query_string=query
                        )
                        self.assertEqual(response.status_code, 403)
                        self.assertNotIn("Location", response.headers)
            for path in (
                "/tasks/9999/model-output",
                "/tasks/9999/export",
                "/tasks/9999/export.xlsx",
                "/tasks/9999/document",
                "/tasks/9999/media/missing",
                "/tasks/9999/video",
            ):
                with self.subTest(cookie_mode=cookie_mode, interface=path):
                    self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.post("/tasks/9999/delete").status_code, 404)
            for path in ("/rules",):
                with self.subTest(cookie_mode=cookie_mode, mutation=path):
                    self.assertEqual(self.client.post(path).status_code, 403)

    def test_custom_console_prefix_is_superadmin_only_and_user_paths_stay_independent(
        self,
    ):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant(*ASSIGNABLE_PERMISSIONS)
            app = Flask(
                __name__,
                template_folder=self.app.template_folder,
                static_folder=self.app.static_folder,
            )
            app.config.update(self.app.config, ADMIN_URL="/private/ops")
            app.teardown_appcontext(close_db)
            app.add_template_filter(self.app.jinja_env.filters["markdown"], "markdown")
            register_routes(app)
            client = app.test_client()
            client.set_cookie("enterprise-ticket", "a")
            for path in ("/", "/rules", "/overview"):
                with self.subTest(cookie_mode=cookie_mode, user_path=path):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("/private/ops", response.text)
            self.assertEqual(client.get("/private/ops").location, "/private/ops/login")
            self.assertEqual(client.get("/private/ops/tasks").status_code, 403)
            self.assertEqual(client.get("/private/ops-extra").status_code, 404)
            response = client.post(
                "/private/ops/login", data={"username": "root", "password": "test-root"}
            )
            self.assertEqual(response.location, "/private/ops")
            page = client.get("/private/ops/tasks")
            self.assertEqual(page.status_code, 200)
            soup = BeautifulSoup(page.text, "html.parser")
            self.assertIsNotNone(
                soup.select_one('nav.nav a[href="/private/ops/tasks"]')
            )
            self.assertIsNone(soup.select_one('nav.nav a[href="/"]'))

    def test_ip_permissions_ignore_unconfigured_headers_and_use_configured_proxy_identity(
        self,
    ):
        self.grant("rules.manage", subject="ip:10.0.0.8")
        for name in ("X-Real-IP", "X-Forwarded-For"):
            self.assertEqual(
                self.client.get(
                    "/rules",
                    headers={name: "10.0.0.8", "X-Requested-With": "fetch"},
                ).status_code,
                403,
            )
        self.app.config["REAL_IP_HEADER"] = "X-Verified-IP"
        self.assertEqual(
            self.client.get(
                "/rules",
                headers={"X-Verified-IP": "10.0.0.8", "X-Real-IP": "10.0.0.9"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                "/rules",
                headers={
                    "X-Verified-IP": "invalid",
                    "X-Forwarded-For": "10.0.0.8",
                    "X-Requested-With": "fetch",
                },
            ).status_code,
            403,
        )
        self.app.config["REAL_IP_HEADER"] = ""
        self.app.wsgi_app = ProxyFix(self.app.wsgi_app, x_for=1)
        self.assertEqual(
            self.client.get(
                "/rules", headers={"X-Forwarded-For": "10.0.0.8"}
            ).status_code,
            200,
        )

    def test_root_page_lists_only_assignable_permissions_and_filters_known_users(self):
        self.client.get("/")
        with self.app.app_context():
            register_subject("cookie_session:stable-b")
            sync_identity_profile(
                "cookie_session:stable-b",
                {
                    "display_name": "李四",
                    "employee_number": "888",
                    "avatar": "",
                    "label": "李四（888）",
                    "version": 1,
                },
            )
            set_ip_username("10.0.0.8", "办公室")
        page = self.root.get("/admin/permissions")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        self.assertEqual(
            {
                checkbox["value"]
                for checkbox in soup.select('input[name="permissions"]')
            },
            set(ASSIGNABLE_PERMISSIONS),
        )
        self.assertIsNotNone(soup.select_one('nav a[href="/admin/permissions"]'))
        self.assertIsNone(soup.select_one("[data-permission-form] button"))
        self.assertIsNone(soup.select_one("[data-permission-status]"))
        self.assertEqual(
            len(soup.select(".permission-table th")), 3 + len(ASSIGNABLE_PERMISSIONS)
        )
        self.assertIsNone(soup.select_one('[name="source"]'))
        self.assertEqual(
            soup.select_one('[data-permission-user="ip:10.0.0.8"] .subline').text,
            "ip:10.0.0.8",
        )
        self.assertIsNone(
            soup.select_one('[data-permission-user="cookie_session:stable-b"] .subline')
        )
        self.assertIsNone(soup.select_one(".page-title p"))
        self.assertEqual(
            soup.select_one('input[name="keyword"]')["placeholder"], "搜索用户"
        )
        query_button = soup.select_one('.filter-bar button[type="submit"]')
        self.assertEqual(query_button.get_text(strip=True), "查询")
        self.assertIn("primary-button", query_button["class"])
        self.assertEqual(
            soup.select_one(
                '[data-permission-user="cookie_session:stable-b"] strong'
            ).text,
            "李四（888）",
        )
        tips = soup.select(".permission-table th .help-tip")
        self.assertEqual(len(tips), len(ASSIGNABLE_PERMISSIONS))
        for tip, permission in zip(tips, ASSIGNABLE_PERMISSIONS.values()):
            self.assertEqual(tip.text, "?")
            self.assertEqual(tip["data-tip"], permission["description"])
            self.assertEqual(tip["aria-label"], permission["label"] + "说明")
            self.assertEqual(tip["type"], "button")
        self.assertIsNone(soup.select_one('input[name="permissions"][disabled]'))
        self.assertIsNone(soup.select_one(".topbar-account a"))
        for row in soup.select("[data-permission-user]"):
            form_id = row.select_one("[data-permission-form]")["id"]
            self.assertTrue(
                all(
                    checkbox["form"] == form_id
                    for checkbox in row.select('input[name="permissions"]')
                )
            )
        page = self.root.get("/admin/permissions?keyword=888")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertEqual(
            [
                row["data-permission-user"]
                for row in soup.select("[data-permission-user]")
            ],
            ["cookie_session:stable-b"],
        )
        for keyword in ("办公室", "ip:10.0.0.8", "10.0.0.8"):
            with self.subTest(keyword=keyword):
                page = self.root.get(
                    "/admin/permissions", query_string={"keyword": keyword}
                )
                soup = BeautifulSoup(page.text, "html.parser")
                self.assertEqual(
                    [
                        row["data-permission-user"]
                        for row in soup.select("[data-permission-user]")
                    ],
                    ["ip:10.0.0.8"],
                )
                row = soup.select_one('[data-permission-user="ip:10.0.0.8"]')
                self.assertEqual(row.select_one("strong").text, "办公室")
                self.assertEqual(row.select_one(".subline").text, "ip:10.0.0.8")

    def test_user_pagination_preserves_filters_and_uses_shared_page_controls(self):
        with self.app.app_context():
            for index in range(61):
                register_subject(f"cookie_session:permission-user-{index:03d}")
            register_subject("cookie_session:unrelated-user")
            register_subject("ip:10.0.0.8")
        for per_page, page, expected_page, pages, rows in (
            (20, 2, 2, 4, 20),
            (50, 2, 2, 2, 11),
            (100, 2, 1, 1, 61),
            (20, 999, 4, 4, 1),
            (999, 2, 2, 4, 20),
        ):
            with self.subTest(per_page=per_page, page=page):
                response = self.root.get(
                    "/admin/permissions",
                    query_string={
                        "keyword": "permission-user-",
                        "per_page": per_page,
                        "page": page,
                    },
                )
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.text, "html.parser")
                self.assertEqual(len(soup.select("[data-permission-user]")), rows)
                size = per_page if per_page in (20, 50, 100) else 20
                filters = {
                    "keyword": "permission-user-",
                }
                size_form = soup.select_one(".pagination .page-size-form")
                jump_form = soup.select_one(".pagination .page-jump-form")
                for form in (size_form, jump_form):
                    self.assertEqual(form["action"], "/admin/permissions")
                    for name, value in filters.items():
                        self.assertEqual(
                            form.select_one(f'input[name="{name}"]')["value"], value
                        )
                self.assertEqual(
                    size_form.select_one('input[name="page"]')["value"], "1"
                )
                select = size_form.select_one("[data-page-size-select]")
                self.assertEqual(
                    [option["value"] for option in select.select("option")],
                    ["20", "50", "100"],
                )
                self.assertEqual(
                    select.select_one("option[selected]")["value"], str(size)
                )
                page_input = jump_form.select_one('input[name="page"]')
                self.assertEqual(page_input["value"], str(expected_page))
                self.assertEqual(page_input["max"], str(pages))
                self.assertEqual(
                    jump_form.select_one('input[name="per_page"]')["value"], str(size)
                )
                self.assertIsNone(
                    soup.select_one('.filter-bar select[name="per_page"]')
                )
                self.assertEqual(
                    soup.select_one('.filter-bar input[name="per_page"]')["value"],
                    str(size),
                )
                self.assertEqual(
                    soup.select_one(".pagination-summary > span").text, "共 61 条"
                )
                links = soup.select(".pagination-controls a")
                for link, destination in zip(
                    links, (max(1, expected_page - 1), min(pages, expected_page + 1))
                ):
                    self.assertEqual(
                        parse_qs(urlparse(link["href"]).query),
                        {
                            "keyword": [filters["keyword"]],
                            "per_page": [str(size)],
                            "page": [str(destination)],
                        },
                    )
        response = self.root.get("/admin/permissions?keyword=missing-user&page=999")
        soup = BeautifulSoup(response.text, "html.parser")
        self.assertEqual(soup.select_one(".pagination-summary > span").text, "共 0 条")
        self.assertEqual(
            soup.select_one('.page-jump-form input[name="page"]')["max"], "1"
        )
        self.assertTrue(
            all(
                "disabled" in link["class"]
                for link in soup.select(".pagination-controls a")
            )
        )

    def test_root_can_grant_replace_and_revoke_without_losing_its_session(self):
        self.client.get("/")
        self.assertEqual(
            self.save(self.subject, ["tasks.manage_all", "rules.manage"]).status_code,
            302,
        )
        with self.app.app_context():
            self.assertEqual(
                subject_permissions(self.subject),
                {"tasks.view_all", "tasks.manage_all", "rules.manage"},
            )
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.save(self.subject, ["stats.view_all"]).status_code, 302)
        self.assertEqual(self.client.get("/overview").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.save(self.subject, []).status_code, 302)
        self.assertEqual(
            self.client.get(
                "/overview", headers={"X-Requested-With": "fetch"}
            ).status_code,
            403,
        )
        self.assertEqual(self.root.get("/admin/settings").status_code, 200)
        self.assertEqual(self.root.get("/admin/permissions").status_code, 200)

    def test_invalid_csrf_unknown_subject_and_nonassignable_permissions_are_rejected(
        self,
    ):
        self.grant("stats.view_all")
        for token in ("", "wrong-token", "无效令牌"):
            with self.subTest(token=token):
                self.assertEqual(
                    self.save(
                        self.subject, ["tasks.manage_all"], csrf_token=token
                    ).status_code,
                    400,
                )
        for permission in (
            "system.manage",
            "permissions.manage",
            "superadmin",
            "unknown",
        ):
            with self.subTest(permission=permission):
                self.assertEqual(self.save(self.subject, [permission]).status_code, 400)
        self.assertEqual(
            self.save("cookie_session:unknown", ["tasks.view_all"]).status_code, 404
        )
        with self.app.app_context():
            self.assertEqual(subject_permissions(self.subject), {"stats.view_all"})

    def test_auto_save_returns_confirmed_permissions_and_supports_full_revocation(self):
        headers = {"X-Requested-With": "fetch", "Accept": "application/json"}
        for subject in (self.subject, "cookie_session:stable-b"):
            with self.subTest(subject=subject):
                self.grant(subject=subject)
                for choices, expected in (
                    (["tasks.manage_all"], ["tasks.manage_all", "tasks.view_all"]),
                    (
                        ["stats.view_all", "rules.manage"],
                        ["rules.manage", "stats.view_all"],
                    ),
                    ([], []),
                ):
                    response = self.save(subject, choices, headers=headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(
                        response.get_json(),
                        {"subject": subject, "permissions": expected},
                    )
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    with self.app.app_context():
                        self.assertEqual(subject_permissions(subject), set(expected))
        with self.root.session_transaction() as session:
            self.assertFalse(session.get("_flashes"))

    def test_auto_save_preserves_authorization_and_page_token_validation(self):
        self.grant("stats.view_all")
        headers = {"X-Requested-With": "fetch"}
        for subject, permissions, extra, status in (
            (self.subject, [], {"csrf_token": "wrong-token"}, 400),
            (self.subject, ["permissions.manage"], {}, 400),
            ("cookie_session:unknown", ["tasks.view_all"], {}, 404),
        ):
            response = self.save(subject, permissions, headers=headers, **extra)
            self.assertEqual(response.status_code, status)
        self.assertEqual(
            self.client.post(
                "/admin/permissions",
                data={"subject": self.subject, "permissions": "tasks.manage_all"},
                headers=headers,
            ).status_code,
            403,
        )
        with self.app.app_context():
            self.assertEqual(subject_permissions(self.subject), {"stats.view_all"})

    def test_navigation_uses_grants_directly_on_user_and_management_pages(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            with self.subTest(cookie_mode=cookie_mode):
                self.grant("tasks.view_all", "stats.view_all", "rules.manage")
                for route in ("/", "/models", "/rules"):
                    soup = BeautifulSoup(self.client.get(route).text, "html.parser")
                    for href in (
                        "/overview",
                        "/",
                        "/consistency",
                        "/language-consistency",
                        "/images",
                        "/videos",
                        "/rules",
                        "/models",
                    ):
                        self.assertIsNotNone(
                            soup.select_one(f'nav.nav a[href="{href}"]')
                        )
                    self.assertIsNone(soup.select_one(".topbar-account a"))
                    self.assertIsNone(
                        soup.select_one('nav.nav a[href="/admin/permissions"]')
                    )
                self.grant("rules.manage")
                soup = BeautifulSoup(self.client.get("/rules").text, "html.parser")
                self.assertIsNotNone(soup.select_one('nav.nav a[href="/"]'))
                self.assertIsNone(soup.select_one('nav.nav a[href="/all/tasks"]'))
                self.assertIsNone(soup.select_one('nav.nav a[href="/overview"]'))

    def test_view_permission_reads_all_task_types_but_preserves_own_default_actions(
        self,
    ):
        self.grant("tasks.view_all")
        routes = (
            ("document_check", "/"),
            ("consistency_check", "/consistency"),
            ("language_consistency_check", "/language-consistency"),
            ("image_check", "/images"),
            ("video_check", "/videos"),
        )
        for task_type, route in routes:
            with self.subTest(task_type=task_type):
                own = self.fixture._insert_task(task_type=task_type)
                other = self.fixture._insert_task(task_type=task_type, ip="10.0.0.9")
                page = self.client.get(route)
                soup = BeautifulSoup(page.text, "html.parser")
                self.assertEqual(page.status_code, 200)
                self.assertIsNone(soup.select_one(".admin-metric-group"))
                self.assertIsNotNone(
                    soup.select_one(f'[data-task-id="{own}"] [data-bulk-task]')
                )
                self.assertIsNone(
                    soup.select_one(f'[data-task-id="{other}"] [data-bulk-task]')
                )
                self.assertIsNone(soup.select_one(f'[data-task-id="{other}"] form'))
                self.assertIsNone(
                    soup.select_one(f'[data-task-id="{other}"] .task-more')
                )
                self.assertIsNotNone(
                    soup.select_one(f'[data-task-id="{other}"] .task-view-action')
                )
                self.assertEqual(self.client.get(f"/tasks/{other}").status_code, 200)
        own = self.fixture._insert_task()
        self.assertEqual(self.client.post(f"/tasks/{own}/delete").status_code, 302)
        self.assertEqual(self.client.get("/overview").location, "/")

    def test_refreshing_same_task_paths_applies_grants_and_revocation(self):
        routes = (
            ("document_check", "/"),
            ("consistency_check", "/consistency"),
            ("language_consistency_check", "/language-consistency"),
            ("image_check", "/images"),
            ("video_check", "/videos"),
        )
        cases = (
            ((), False),
            (("tasks.view_all",), True),
            (("tasks.manage_all",), True),
            (("stats.view_all", "rules.manage"), False),
            (tuple(ASSIGNABLE_PERMISSIONS), True),
            ((), False),
        )
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            keyword = "scope-cookie" if cookie_mode else "scope-ip"
            tasks = {}
            for task_type, route in routes:
                own = self.fixture._insert_task(
                    task_type=task_type,
                    owner_subject=self.subject,
                    owner_source="cookie_session" if cookie_mode else "ip",
                    original_filename=f"{keyword}-own.txt",
                )
                other = self.fixture._insert_task(
                    task_type=task_type,
                    ip="10.0.0.9",
                    original_filename=f"{keyword}-other.txt",
                )
                tasks[task_type] = (own, other)
            for console_logged_in in (False, True):
                if console_logged_in:
                    self.client.post(
                        "/admin/login",
                        data={"username": "root", "password": "test-root"},
                    )
                for grants, all_tasks in cases:
                    self.grant(*grants)
                    for task_type, route in routes:
                        with self.subTest(
                            cookie_mode=cookie_mode,
                            console_logged_in=console_logged_in,
                            grants=grants,
                            route=route,
                        ):
                            own, other = tasks[task_type]
                            expected = {own, other} if all_tasks else {own}
                            for partial in (False, True):
                                page = self.client.get(
                                    route,
                                    query_string={
                                        "keyword": keyword,
                                        "_partial": "1" if partial else "0",
                                    },
                                )
                                self.assertEqual(page.status_code, 200)
                                self.assertEqual(page.request.path, route)
                                self.assertNotIn("Location", page.headers)
                                self.assertEqual(
                                    page.headers["Cache-Control"], "no-store"
                                )
                                soup = BeautifulSoup(page.text, "html.parser")
                                self.assertEqual(
                                    {
                                        int(row["data-task-id"])
                                        for row in soup.select("[data-task-id]")
                                    },
                                    expected,
                                )
                                self.assertFalse(
                                    any(
                                        link["href"].startswith(("/all/", "/admin"))
                                        for link in soup.select("a[href]")
                                    )
                                )
                                if not partial:
                                    self.assertEqual(
                                        soup.select_one(f'nav.nav a[href="{route}"]')[
                                            "href"
                                        ],
                                        route,
                                    )
                            status = self.client.get(
                                "/task-statuses",
                                query_string={
                                    "task_type": task_type,
                                    "ids": f"{own},{other}",
                                },
                            ).get_json()
                            self.assertEqual(
                                {row["id"] for row in status["tasks"]}, expected
                            )
                            self.assertEqual(
                                status["permission_signature"],
                                soup.select_one('[data-refresh-region="stats"]')[
                                    "data-permission-signature"
                                ],
                            )
                            self.assertEqual(
                                self.client.get(f"/tasks/{own}").status_code, 200
                            )
                            self.assertEqual(
                                self.client.get(f"/tasks/{other}").status_code,
                                200 if all_tasks else 404,
                            )
                if console_logged_in:
                    self.client.post("/admin/logout")

    def test_all_task_pages_and_refreshes_keep_user_links_in_both_identity_modes(self):
        Path(self.app.config["UPLOAD_FOLDER"], "stored.txt").write_text(
            "原始文件", encoding="utf-8"
        )
        routes = (
            ("document_check", "/"),
            ("consistency_check", "/consistency"),
            ("language_consistency_check", "/language-consistency"),
            ("image_check", "/images"),
            ("video_check", "/videos"),
        )
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant(*ASSIGNABLE_PERMISSIONS)
            for task_type, route in routes:
                task = self.fixture._insert_task(task_type=task_type, status="partial")
                for path in (route, f"{route}?_partial=1", f"/tasks/{task}"):
                    with self.subTest(cookie_mode=cookie_mode, path=path):
                        page = self.client.get(path)
                        self.assertEqual(page.status_code, 200)
                        self.assertEqual(page.headers["Cache-Control"], "no-store")
                        self.assertNotIn("/admin", page.text)
                        soup = BeautifulSoup(page.text, "html.parser")
                        if urlparse(path).path == route:
                            self.assertIsNotNone(
                                soup.select_one(f'a[href="/tasks/{task}"]')
                            )
                            refresh = soup.select_one("[data-refresh-url]")
                            self.assertEqual(
                                urlparse(refresh["data-refresh-url"]).path,
                                "/task-statuses",
                            )
                            for link in soup.select(".pagination-controls a"):
                                self.assertEqual(urlparse(link["href"]).path, route)
                        else:
                            self.assertEqual(
                                soup.select_one(".report-back-button")["href"], route
                            )
                refreshed = self.client.get(f"/tasks/{task}?_poll=1").json
                self.assertNotIn("/admin", refreshed["html"])
                self.assertIn(f"/tasks/{task}/export", refreshed["html"])

    def test_all_task_submissions_and_action_redirects_keep_user_paths(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            self.grant("tasks.manage_all")
            for path, destination in (
                ("/", "/"),
                ("/tasks/new", "/"),
                ("/consistency", "/consistency"),
                ("/language-consistency", "/language-consistency"),
                ("/images", "/images"),
                ("/videos", "/videos"),
                ("/tasks/bulk-delete", "/"),
            ):
                with self.subTest(cookie_mode=cookie_mode, path=path):
                    response = self.client.post(path)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.location, destination)
            task = self.fixture._insert_task(task_type="image_check")
            response = self.client.get(f"/tasks/{task}/document")
            self.assertEqual(response.location, f"/tasks/{task}")
            response = self.client.post(f"/tasks/{task}/import.xlsx")
            self.assertEqual(response.location, f"/tasks/{task}")
            response = self.client.post(f"/tasks/{task}/delete")
            self.assertEqual(response.location, "/images")
            model_id = self.fixture._configure_provider(self.subject)
            with self.app.app_context():
                check_id = (
                    get_db()
                    .execute(
                        "SELECT id FROM check_items WHERE task_type = 'document_check' AND enabled = 1 LIMIT 1"
                    )
                    .fetchone()["id"]
                )
            response = self.client.post(
                "/",
                data={
                    "document": (io.BytesIO("待检查文档".encode("utf-8")), "检查.txt"),
                    "checks": self.fixture._configure_document_scheme(check_id),
                    "model_id": model_id,
                },
            )
            self.assertEqual(response.location, "/")
            with self.app.app_context():
                task = (
                    get_db()
                    .execute(
                        "SELECT owner_subject, status FROM tasks ORDER BY id DESC LIMIT 1"
                    )
                    .fetchone()
                )
                self.assertEqual(tuple(task), (self.subject, "queued"))

    def test_all_task_upload_limit_redirects_to_same_user_page(self):
        self.grant("tasks.view_all")
        self.app.config["MAX_CONTENT_LENGTH"] = 1
        response = self.client.post(
            "/videos", data={"video": (io.BytesIO(b"video"), "test.mp4")}
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/videos")

    def test_view_only_report_has_readonly_reviews_and_covers_download_export_and_polling(
        self,
    ):
        self.grant("tasks.view_all")
        task = self.report_task()
        Path(self.app.config["UPLOAD_FOLDER"], "stored.txt").write_text(
            "原始文件", encoding="utf-8"
        )
        page = self.client.get(f"/tasks/{task}")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        self.assertTrue(soup.select("[data-report-item]"))
        self.assertIsNone(soup.select_one("[data-report-acceptance-status]"))
        self.assertIsNone(soup.select_one("[data-report-import-trigger]"))
        self.assertIsNone(soup.select_one("[data-retry-check]"))
        for suffix in (
            "/export",
            "/export.xlsx",
            "/document",
            "/model-output?state_only=1",
        ):
            with self.subTest(suffix=suffix):
                response = self.client.get(f"/tasks/{task}{suffix}")
                self.assertEqual(response.status_code, 200)
                response.close()
        progress = self.client.get(f"/tasks/{task}?_poll=1").get_json()
        self.assertFalse(progress["can_manage"])
        states = self.client.get(f"/tasks/{task}/model-output?state_only=1").get_json()
        self.assertFalse(states["can_manage"])
        statuses = self.client.get(f"/task-statuses?ids={task}").get_json()
        self.assertEqual(statuses["counts"], {})
        self.assertEqual([row["id"] for row in statuses["tasks"]], [task])

    def test_view_permission_cannot_modify_others_via_any_mutation_or_mixed_bulk_request(
        self,
    ):
        self.grant("tasks.view_all")
        own = self.fixture._insert_task()
        other = self.fixture._insert_task(ip="10.0.0.9")
        for suffix in (
            "/cancel",
            "/retry",
            "/delete",
            "/cancel-check",
            "/retry-check",
            "/report-items",
            "/import.xlsx",
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    self.client.post(f"/tasks/{other}{suffix}").status_code, 403
                )
        response = self.client.post(
            "/tasks/bulk-delete", data={"task_ids": [str(own), str(other)]}
        )
        self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.assertEqual(
                get_db()
                .execute("SELECT COUNT(*) FROM tasks WHERE id IN (?, ?)", (own, other))
                .fetchone()[0],
                2,
            )

    def test_manage_permission_changes_ui_and_allows_foreign_report_review_and_task_actions(
        self,
    ):
        self.grant("tasks.manage_all")
        task = self.report_task()
        page = self.client.get(f"/tasks/{task}")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertIsNotNone(soup.select_one("[data-report-acceptance-status]"))
        self.assertIsNotNone(soup.select_one("[data-report-import-trigger]"))
        item = soup.select_one("[data-report-item]")
        response = self.client.post(
            f"/tasks/{task}/report-items",
            json={
                "result_code": item["data-result-code"],
                "item_id": item["data-item-id"],
                "acceptance_status": "accepted",
            },
        )
        self.assertEqual(response.status_code, 200)
        queued = self.fixture._insert_task(ip="10.0.0.9", status="queued")
        self.assertEqual(self.client.post(f"/tasks/{queued}/cancel").status_code, 302)
        self.assertEqual(
            self.client.post(
                "/tasks/bulk-delete", data={"task_ids": [str(task), str(queued)]}
            ).status_code,
            302,
        )
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0
            )

    def test_revoking_management_updates_detail_revision_and_output_flags(self):
        self.grant("tasks.manage_all")
        task = self.report_task()
        before = self.client.get(f"/tasks/{task}?_poll=1").get_json()
        self.assertTrue(before["can_manage"])
        self.grant("tasks.view_all")
        after = self.client.get(
            f"/tasks/{task}?_poll=1&revision={before['revision']}"
        ).get_json()
        self.assertFalse(after["can_manage"])
        self.assertIn("html", after)
        self.assertNotIn("data-report-acceptance-status", after["html"])
        self.assertEqual(self.client.post(f"/tasks/{task}/delete").status_code, 403)
        self.grant()
        for suffix in (
            "",
            "?_poll=1",
            "/export",
            "/document",
            "/model-output?state_only=1",
        ):
            self.assertEqual(
                self.client.get(
                    f"/tasks/{task}{suffix}",
                    headers={"X-Requested-With": "fetch"},
                ).status_code,
                404,
            )

    def test_stats_permission_has_separate_navigation_and_no_task_access(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            with self.subTest(cookie_mode=cookie_mode):
                self.grant("stats.view_all")
                soup = BeautifulSoup(self.client.get("/").text, "html.parser")
                self.assertIsNotNone(soup.select_one('nav.nav a[href="/overview"]'))
                self.assertIsNone(soup.select_one(".topbar-account a"))
                page = self.client.get("/overview")
                soup = BeautifulSoup(page.text, "html.parser")
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.headers["Cache-Control"], "no-store")
                self.assertIsNotNone(
                    soup.select_one('nav.nav a.active[href="/overview"]')
                )
                self.assertIsNone(soup.select_one('nav a[href="/all/tasks"]'))
                self.assertIsNotNone(soup.select_one('nav.nav a[href="/"]'))
                self.assertIsNone(soup.select_one('nav a[href="/admin/permissions"]'))
                self.assertIsNone(soup.select_one('form[action="/admin/logout"]'))
                self.assertEqual(self.client.get("/").status_code, 200)
                self.assertEqual(self.client.get("/admin/overview").status_code, 403)
                self.assertEqual(
                    soup.select_one(".overview-filter")["action"], "/overview"
                )
                today = date.today()
                for period, days in (("today", 1), ("7-days", 7), ("30-days", 30)):
                    href = soup.select_one(f'[data-range="{period}"]')["href"]
                    self.assertEqual(urlparse(href).path, "/overview")
                    dates = {
                        "start_date": [(today - timedelta(days=days - 1)).isoformat()],
                        "end_date": [today.isoformat()],
                    }
                    self.assertEqual(parse_qs(urlparse(href).query), dates)
                    filtered = self.client.get(href)
                    self.assertEqual(filtered.status_code, 200)
                    filtered_soup = BeautifulSoup(filtered.text, "html.parser")
                    self.assertIsNotNone(
                        filtered_soup.select_one(f'[data-range="{period}"].active')
                    )
                    for name, value in dates.items():
                        self.assertEqual(
                            filtered_soup.select_one(f'input[name="{name}"]')["value"],
                            value[0],
                        )

    def test_user_overview_requires_stats_permission_after_revocation(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
            for grants, destination in (
                ((), "/"),
                (("tasks.manage_all",), "/"),
                (("rules.manage",), "/rules"),
            ):
                with self.subTest(cookie_mode=cookie_mode, grants=grants):
                    self.grant(*grants)
                    self.assertEqual(self.client.get("/overview").location, destination)
                    self.grant(*grants, "stats.view_all")
                    self.assertEqual(self.client.get("/overview").status_code, 200)
                    self.grant(*grants)
                    for headers in ({}, {"X-Requested-With": "fetch"}):
                        response = self.client.get("/overview", headers=headers)
                        self.assertEqual(response.status_code, 403 if headers else 302)
                        if not headers:
                            self.assertEqual(response.location, destination)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_superadmin_overview_links_keep_console_path(self):
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
                self.resolve.return_value = (None, None)
            for route in ("/admin", "/admin/overview"):
                with self.subTest(cookie_mode=cookie_mode, route=route):
                    response = self.root.get(route)
                    self.assertEqual(response.status_code, 200)
                    soup = BeautifulSoup(response.text, "html.parser")
                    self.assertIsNotNone(
                        soup.select_one('nav.nav a.active[href="/admin"]')
                    )
                    self.assertEqual(
                        soup.select_one(".overview-filter")["action"], route
                    )
                    for link in soup.select(".overview-quick-filters a"):
                        self.assertEqual(urlparse(link["href"]).path, route)
                        self.assertEqual(self.root.get(link["href"]).status_code, 200)

    def test_rules_permission_uses_separate_page_and_rejects_runtime_setting_actions(
        self,
    ):
        self.grant("rules.manage")
        page = self.client.get("/rules")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertEqual(page.status_code, 200)
        self.assertIsNotNone(soup.select_one("[data-profile-composition]"))
        pool = BeautifulSoup(self.client.get("/rules?tab=items").text, "html.parser")
        self.assertIsNotNone(pool.select_one("[data-prompt-tabs]"))
        self.assertIsNotNone(soup.select_one("[data-report-suppression-rules]"))
        for action in ("concurrency", "network", "diagnostics", "ip_username"):
            self.assertIsNone(
                soup.select_one(f'input[name="action"][value="{action}"]')
            )
            self.assertEqual(
                self.client.post("/rules", data={"action": action}).status_code,
                403,
            )
        response = self.client.post(
            "/rules",
            data={
                "action": "create_check_item",
                "task_type": "document_check",
                "name": "授权规则",
                "prompt": "检查文档中的事实。",
                "enabled": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/rules?profile_id=default")
        with self.app.app_context():
            self.assertIsNotNone(
                get_db()
                .execute("SELECT id FROM check_items WHERE name = '授权规则'")
                .fetchone()
            )
            self.assertEqual(get_setting("global_concurrency"), 3)

    def test_rule_source_links_follow_task_view_permissions(self):
        own_rule, other_rule = self.fixture._insert_suppression_rules(2)
        own = self.fixture._insert_task(original_filename="本人的文档.pdf")
        other = self.fixture._insert_task(
            ip="10.0.0.9", original_filename="其他用户的文档.pdf"
        )
        with self.app.app_context(), get_db() as db:
            for rule_id, task_id in ((own_rule, own), (other_rule, other)):
                db.execute(
                    "UPDATE report_suppression_rules SET source_task_id=? WHERE id=?",
                    (task_id, rule_id),
                )
                db.execute(
                    "UPDATE report_suppression_reviews SET source_task_id=? WHERE rule_id=?",
                    (task_id, rule_id),
                )
        for cookie_mode in (False, True):
            if cookie_mode:
                self.cookie_mode()
                with self.app.app_context(), get_db() as db:
                    db.execute(
                        "UPDATE tasks SET owner_subject=? WHERE id=?",
                        (self.subject, own),
                    )
            for view_all in (False, True):
                with self.subTest(cookie_mode=cookie_mode, view_all=view_all):
                    self.grant(
                        "rules.manage", *(["tasks.view_all"] if view_all else [])
                    )
                    page = self.client.get("/rules")
                    self.assertEqual(page.status_code, 200)
                    soup = BeautifulSoup(page.data, "html.parser")
                    links = soup.select("[data-report-suppression-source] a")
                    self.assertCountEqual(
                        [link["href"] for link in links],
                        [f"/tasks/{own}", f"/tasks/{other}"]
                        if view_all
                        else [f"/tasks/{own}"],
                    )
                    for link in links:
                        self.assertEqual(self.client.get(link["href"]).status_code, 200)
                    audit_links = soup.select(".report-suppression-evidence a")
                    self.assertEqual(len(audit_links), 2 if view_all else 1)
                    for link in audit_links:
                        self.assertEqual(self.client.get(link["href"]).status_code, 200)
                    if not view_all:
                        self.assertIn("无权查看来源报告", soup.get_text())
                        self.assertNotIn("其他用户的文档.pdf", soup.get_text())
                        self.assertEqual(
                            self.client.get(f"/tasks/{other}").status_code, 404
                        )

    def test_rules_permission_keeps_other_function_suppression_admin_only(self):
        self.grant("rules.manage")
        document_id = self.fixture._insert_suppression_rules(1)[0]
        other_ids = {
            task_type: self.fixture._insert_suppression_rules(1, task_type=task_type)[0]
            for task_type in TASK_TYPE_LABELS
            if task_type != DOCUMENT_TASK_TYPE
        }
        for client in (self.client, self.root):
            for task_type, rule_id in other_ids.items():
                with self.subTest(
                    task_type=task_type, admin_session=client is self.root
                ):
                    response = client.get(
                        "/rules", query_string={"rule_task_type": task_type}
                    )
                    self.assertEqual(response.status_code, 200)
                    section = BeautifulSoup(response.data, "html.parser").select_one(
                        "[data-report-suppression-rules]"
                    )
                    self.assertEqual(
                        [
                            option["value"]
                            for option in section.select(
                                '[name="rule_task_type"] option'
                            )
                        ],
                        ["", DOCUMENT_TASK_TYPE],
                    )
                    rows = section.select("[data-report-suppression-row]")
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(
                        rows[0].select_one('[name="rule_id"]')["value"],
                        str(document_id),
                    )
                    for operation in ("enable", "disable", "delete"):
                        denied = client.post(
                            "/rules",
                            data={
                                "action": "report_suppression_rule",
                                "rule_id": rule_id,
                                "operation": operation,
                                "rule_task_type": DOCUMENT_TASK_TYPE,
                            },
                        )
                        self.assertEqual(denied.status_code, 400)

    def test_even_all_grants_cannot_access_or_modify_superadmin_functions(self):
        self.grant(*ASSIGNABLE_PERMISSIONS)
        for route in (
            "/admin/settings",
            "/admin/settings?tab=ip_users",
            "/admin/settings/task-cache",
            "/admin/permissions",
        ):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 403)
        for route in (
            "/admin/settings",
            "/admin/settings/task-cache/cleanup",
            "/admin/permissions",
        ):
            self.assertEqual(
                self.client.post(route, json={"task_ids": [1]}).status_code, 403
            )
        page = self.client.get("/")
        soup = BeautifulSoup(page.text, "html.parser")
        self.assertIsNone(soup.select_one('nav a[href="/admin/permissions"]'))
        self.assertIsNone(soup.select_one('nav a[href="/admin/settings"]'))
        self.assertIsNotNone(soup.select_one('nav a[href="/rules"]'))

    def test_management_mutations_reject_cross_site_browser_requests(self):
        self.grant("tasks.manage_all", "rules.manage")
        task = self.fixture._insert_task(ip="10.0.0.9", status="queued")
        for headers in (
            {"Origin": "https://other.example.test"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "null"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(
                    self.client.post(
                        f"/tasks/{task}/cancel", headers=headers
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(
                        "/rules",
                        headers=headers,
                        data={
                            "action": "create_check_item",
                            "name": "外部表单",
                            "prompt": "内容",
                        },
                    ).status_code,
                    403,
                )
        with self.app.app_context():
            self.assertEqual(
                get_db()
                .execute("SELECT status FROM tasks WHERE id = ?", (task,))
                .fetchone()[0],
                "queued",
            )
            self.assertIsNone(
                get_db()
                .execute("SELECT id FROM check_items WHERE name = '外部表单'")
                .fetchone()
            )
        self.assertEqual(
            self.client.post(
                f"/tasks/{task}/cancel", headers={"Origin": "http://localhost"}
            ).status_code,
            302,
        )

    def test_same_origin_metadata_allows_task_submission_through_http_proxy(self):
        self.app.config["APPLICATION_ROOT"] = "/infoCheck"
        self.app.wsgi_app = ProxyFix(
            self.app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
        )
        model_id = self.fixture._configure_provider(self.subject)
        with self.app.app_context():
            check_id = (
                get_db()
                .execute("SELECT id FROM check_items WHERE code = 'compliance'")
                .fetchone()[0]
            )

        for route, upstream in (
            ("/", "http://example.test"),
            ("/tasks/new", "http://127.0.0.1:31945"),
        ):
            with self.subTest(route=route, upstream=upstream):
                response = self.client.post(
                    route,
                    base_url=upstream,
                    environ_overrides={"SCRIPT_NAME": "/infoCheck"},
                    headers={
                        "Origin": "https://example.test",
                        "Sec-Fetch-Site": "same-origin",
                    },
                    data={
                        "document": (io.BytesIO(b"document"), "proxy.txt"),
                        "checks": self.fixture._configure_document_scheme(check_id),
                        "model_id": model_id,
                    },
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.location, "/infoCheck/")

        with self.app.app_context():
            tasks = get_db().execute("SELECT * FROM tasks ORDER BY id").fetchall()
            self.assertEqual(len(tasks), 2)
            for task in tasks:
                self.assertEqual(task["owner_subject"], self.subject)
                self.assertEqual(task["status"], "queued")
                self.assertEqual(task["original_filename"], "proxy.txt")

    def test_write_origin_metadata_and_origin_fallback_protect_mutations(self):
        self.grant("tasks.manage_all")
        for origin, fetch_site, expected in (
            ("https://example.test", "same-origin", 302),
            (None, "same-origin", 302),
            ("null", "same-origin", 403),
            ("https://other.example.test", "same-site", 403),
            ("http://127.0.0.1:31945", "same-site", 403),
            ("http://127.0.0.1:31945", "cross-site", 403),
            (None, "cross-site", 403),
            (None, "same-site", 403),
            ("https://example.test", None, 403),
            ("https://127.0.0.1:31945", None, 403),
            ("http://127.0.0.1:31946", None, 403),
            ("null", None, 403),
            ("http://127.0.0.1:31945", None, 302),
            (None, None, 302),
            ("https://example.test", "none", 403),
            ("https://example.test", "invalid", 403),
        ):
            with self.subTest(origin=origin, fetch_site=fetch_site):
                task = self.fixture._insert_task(ip="10.0.0.9", status="queued")
                headers = {}
                if origin is not None:
                    headers["Origin"] = origin
                if fetch_site is not None:
                    headers["Sec-Fetch-Site"] = fetch_site
                response = self.client.post(
                    f"/tasks/{task}/cancel",
                    base_url="http://127.0.0.1:31945",
                    headers=headers,
                )
                self.assertEqual(response.status_code, expected)
                with self.app.app_context():
                    self.assertEqual(
                        get_db()
                        .execute("SELECT status FROM tasks WHERE id = ?", (task,))
                        .fetchone()[0],
                        "canceled" if expected == 302 else "queued",
                    )

    def test_stats_grant_changes_list_metrics_and_polling_permissions(self):
        self.grant("tasks.view_all")
        task = self.fixture._insert_task(ip="10.0.0.9")
        before = self.client.get(f"/task-statuses?ids={task}").get_json()
        self.assertEqual(before["permission_signature"], "1:0:0:0:0")
        self.grant("tasks.view_all", "stats.view_all")
        soup = BeautifulSoup(self.client.get("/").text, "html.parser")
        self.assertTrue(soup.select(".admin-metric-group"))
        after = self.client.get(f"/task-statuses?ids={task}").get_json()
        self.assertEqual(after["counts"]["tasks"], 1)
        self.assertEqual(after["permission_signature"], "1:0:1:0:0")

    def test_cookie_users_at_the_same_ip_have_independent_grants_and_grants_follow_stable_id(
        self,
    ):
        self.cookie_mode()
        self.grant("tasks.view_all")
        task = self.fixture._insert_task(
            owner_subject="cookie_session:b", owner_source="cookie_session"
        )
        other = self.fixture._insert_task(
            owner_subject="cookie_session:c", owner_source="cookie_session"
        )
        self.assertEqual(self.client.get(f"/tasks/{task}").status_code, 200)
        self.assertEqual(self.client.get(f"/tasks/{other}").status_code, 200)
        self.resolve.return_value = (
            {"user_id": "b", "username": "同 IP 用户", "_profile_version": 2},
            None,
        )
        self.client.set_cookie("enterprise-ticket", "b")
        self.assertEqual(
            self.client.get(
                f"/tasks/{task}", headers={"X-Requested-With": "fetch"}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/tasks/{other}").status_code, 404)
        soup = BeautifulSoup(self.client.get("/").text, "html.parser")
        self.assertEqual(
            {int(row["data-task-id"]) for row in soup.select("[data-task-id]")},
            {task},
        )
        self.resolve.return_value = (
            {
                "user_id": "a",
                "username": "新姓名",
                "employee_number": "999",
                "_profile_version": 3,
            },
            None,
        )
        self.client.set_cookie("enterprise-ticket", "new-ticket")
        self.assertEqual(
            self.client.get(
                f"/tasks/{task}", environ_overrides={"REMOTE_ADDR": "10.0.0.8"}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.post(f"/tasks/{task}/delete").status_code, 403)

    def test_cookie_auth_failure_never_uses_ip_grants_and_root_can_still_manage_permissions(
        self,
    ):
        self.cookie_mode()
        self.grant(*ASSIGNABLE_PERMISSIONS, subject="ip:127.0.0.1")
        self.grant("rules.manage")
        self.resolve.return_value = (None, None)
        for route in ("/rules", "/", "/overview"):
            self.assertEqual(
                self.client.get(
                    route, headers={"X-Requested-With": "fetch"}
                ).status_code,
                401,
            )
        response = self.client.get(
            "/overview?start_date=2026-05-01&end_date=2026-05-07"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response.location).netloc, "login.example.test")
        self.assertEqual(
            parse_qs(urlparse(response.location).query)["redirect"],
            ["/overview?start_date=2026-05-01&end_date=2026-05-07"],
        )
        self.assertEqual(self.root.get("/admin/permissions").status_code, 200)
        self.assertEqual(self.root.get("/admin/settings").status_code, 200)

    def test_data_migration_and_cookie_rollout_keep_ip_and_cookie_grants_separate(self):
        self.grant("tasks.manage_all", subject="ip:127.0.0.1")
        task = self.fixture._insert_task()
        self.cookie_mode(rollout=True)
        self.assertEqual(self.client.get("/").status_code, 200)
        with self.app.app_context():
            self.assertEqual(
                get_db()
                .execute("SELECT owner_subject FROM tasks WHERE id = ?", (task,))
                .fetchone()[0],
                self.subject,
            )
            self.assertEqual(subject_permissions(self.subject), frozenset())
            self.assertEqual(
                subject_permissions("ip:127.0.0.1"),
                {"tasks.view_all", "tasks.manage_all"},
            )
        self.assertEqual(
            self.client.get("/", headers={"X-Requested-With": "fetch"}).status_code,
            200,
        )
        page = self.client.get(
            "/",
            environ_overrides={"REMOTE_ADDR": "10.0.0.8"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(page.status_code, 200)
        self.assertFalse(
            BeautifulSoup(page.text, "html.parser").select("[data-task-id]")
        )
        self.grant("rules.manage", subject="ip:10.0.0.8")
        self.assertEqual(
            self.client.get(
                "/rules", environ_overrides={"REMOTE_ADDR": "10.0.0.8"}
            ).status_code,
            200,
        )

    def test_existing_data_initialization_registers_users_without_assigning_permissions(
        self,
    ):
        task = self.fixture._insert_task(ip="10.0.0.9")
        self.fixture._configure_provider("cookie_session:provider-owner")
        with self.app.app_context():
            sync_identity_profile(
                "cookie_session:profile-owner",
                {
                    "display_name": "资料用户",
                    "employee_number": "",
                    "avatar": "",
                    "label": "资料用户",
                    "version": 1,
                },
            )
            db = get_db()
            db.execute("DROP TABLE user_permissions")
            db.execute("DROP TABLE user_identities")
            db.commit()
            init_db()
            subjects = {
                row[0] for row in db.execute("SELECT subject FROM user_identities")
            }
            self.assertTrue(
                {
                    "ip:10.0.0.9",
                    "cookie_session:provider-owner",
                    "cookie_session:profile-owner",
                }
                <= subjects
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM user_permissions").fetchone()[0], 0
            )
            self.assertIsNotNone(
                db.execute("SELECT id FROM tasks WHERE id = ?", (task,)).fetchone()
            )
            register_subject("ip:10.0.0.9")
            replace_subject_permissions("ip:10.0.0.9", {"rules.manage"})
            init_db()
            self.assertEqual(subject_permissions("ip:10.0.0.9"), {"rules.manage"})


if __name__ == "__main__":
    unittest.main()
