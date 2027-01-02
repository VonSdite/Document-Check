import base64
import os
import sqlite3
import unittest
from unittest.mock import patch

from app.models.service import (
    _find_enabled_model,
    _save_user_model_provider,
    get_enabled_models,
)
from app.persistence.connection import close_db, get_db
from tests import test_routes as fixtures


class ModelProviderTest(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.AdminSettingsRouteTest()
        self.case.setUp()
        self.case.app.config.update(
            MODEL_CREDENTIAL_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
            ALLOW_IP_CREDENTIALS=True,
        )
        self.addCleanup(self.case.tearDown)
        self.case.app.teardown_appcontext(close_db)
        self.owner = "ip:127.0.0.1"
        self.model_id = self.case._configure_provider(owner_subject=self.owner)
        self.provider_id = self.model_id.split(":", 1)[0]
        self.context = self.case.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        self.value = {
            "name": "示例模型服务",
            "api_base": "https://example.invalid/v1/chat/completions",
            "api_key": "fixture",
            "request_timeout": 120,
            "max_input_chars": 5000,
            "models": [{"model_name": "new:model", "force_disable_thinking": False}],
        }

    def test_saved_models_are_available_regardless_of_legacy_active_flag(self):
        with get_db() as db:
            db.execute(
                "UPDATE user_model_providers SET is_active=0 WHERE id=?",
                (self.provider_id,),
            )
        self.assertIsNotNone(_find_enabled_model(self.model_id, self.owner))
        self.assertTrue(get_enabled_models(self.owner))
        self.assertTrue(
            _save_user_model_provider(
                self.owner, self.provider_id, {**self.value, "is_active": "0"}
            )
        )
        options = get_enabled_models(self.owner)
        self.assertEqual([option["model_name"] for option in options], ["new:model"])
        self.assertIsNotNone(_find_enabled_model(options[0]["id"], self.owner))

    def test_missing_or_different_owner_never_replaces_provider_models(self):
        original = _find_enabled_model(self.model_id, self.owner)
        self.assertIsNotNone(original)
        self.assertFalse(
            _save_user_model_provider("ip:192.0.2.4", self.provider_id, self.value)
        )
        self.assertFalse(_save_user_model_provider(self.owner, "9999999", self.value))
        self.assertEqual(_find_enabled_model(self.model_id, self.owner), original)
        self.assertFalse(get_db().in_transaction)

    def test_failure_rolls_back_provider_and_all_models(self):
        original = _find_enabled_model(self.model_id, self.owner)
        with patch(
            "app.models.service._replace_user_model_configs",
            side_effect=sqlite3.IntegrityError("test"),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                _save_user_model_provider(self.owner, self.provider_id, self.value)
        self.assertFalse(get_db().in_transaction)
        self.assertEqual(_find_enabled_model(self.model_id, self.owner), original)

    def test_choices_omit_credentials_and_match_one_snapshot_query(self):
        self.assertTrue(
            _save_user_model_provider(self.owner, self.provider_id, self.value)
        )
        sql = []
        get_db().set_trace_callback(sql.append)
        try:
            options = get_enabled_models(self.owner)
            self.assertEqual(len(options), 1)
            self.assertNotIn("api_key", options[0])
            self.assertNotIn("api_base", options[0])
            self.assertEqual(len(sql), 1)
            sql.clear()
            selected = _find_enabled_model(options[0]["id"], self.owner)
            self.assertEqual(len(sql), 1)
        finally:
            get_db().set_trace_callback(None)
        self.assertEqual(selected["model_name"], "new:model")
        self.assertNotIn("api_key", selected)
        self.assertTrue(selected["credential_id"])
        self.assertIsNone(_find_enabled_model(options[0]["id"], "ip:192.0.2.4"))
