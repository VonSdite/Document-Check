"""在隔离应用内复制演示包，生成测试用的连接和保存表单。"""

import json
import shutil
from pathlib import Path

FIXTURES = Path(__file__).parent / "model_providers"
PASSWORD = "secret-fixture-password"
TYPES = ["demo_account", "demo_workspace"]


def copy_demo(root, name):
    folder = root / "extensions" / "model_providers" / name
    shutil.copytree(
        FIXTURES / name, folder, ignore=shutil.ignore_patterns("__pycache__")
    )
    return folder


def account_data(**changes):
    return {
        "provider_type": "demo_account",
        "config": {"account": "alice", "region": "east"},
        "secrets": {"password": PASSWORD},
        "request_timeout": 30,
        **changes,
    }


def save_form(payload, models=None):
    form = {
        k: json.dumps(v) if isinstance(v, dict) else str(v) for k, v in payload.items()
    }
    return {
        **form,
        "is_active": "on",
        "name": "示例提供商",
        "model_configs": json.dumps(models or [{"model_name": "manual-model"}]),
    }
