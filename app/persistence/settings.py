import json

from app.contracts.limits import (
    DEFAULT_DOCUMENT_CHECK_ROUNDS,
    MAX_DOCUMENT_CHECK_ROUNDS,
    normalize_check_rounds,
)
from app.persistence.connection import get_db, now_text, savepoint
from app.persistence.permissions import register_subject


def delete_task_record(db, task_id: int):
    db.execute("DELETE FROM settings WHERE key = ?", (f"task_activity:{task_id}",))
    db.execute("DELETE FROM report_suppression_hits WHERE task_id = ?", (task_id,))
    return db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


def set_settings(values: dict):
    """一次提交相关设置，读取者始终看到完整的一组值。"""
    now = now_text()
    rows = [
        (key, json.dumps(value, ensure_ascii=False), now)
        for key, value in values.items()
    ]
    with savepoint(get_db()) as db:
        db.executemany(
            """
            INSERT INTO settings(key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            rows,
        )


def set_setting(key: str, value):
    set_settings({key: value})


def get_settings(defaults: dict):
    values = defaults.copy()
    if defaults:
        placeholders = ",".join("?" for _ in defaults)
        for row in get_db().execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            tuple(defaults),
        ):
            try:
                values[row["key"]] = json.loads(row["value"])
            except (TypeError, json.JSONDecodeError):
                continue
    return values


def get_setting(key: str, default=None):
    return get_settings({key: default})[key]


def get_int_setting(key: str, default: int) -> int:
    try:
        return int(get_setting(key, default))
    except (TypeError, ValueError, OverflowError):
        return default


def get_bool_setting(key: str, default: bool = False) -> bool:
    value = get_setting(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off", ""}:
            return False
    return default


def document_check_round_settings(values=None) -> dict[str, int]:
    if values is None:
        values = get_settings(
            {
                "document_check_max_rounds": MAX_DOCUMENT_CHECK_ROUNDS,
                "document_check_rounds": DEFAULT_DOCUMENT_CHECK_ROUNDS,
            }
        )
    maximum = normalize_check_rounds(
        values["document_check_max_rounds"],
        default=MAX_DOCUMENT_CHECK_ROUNDS,
        maximum=MAX_DOCUMENT_CHECK_ROUNDS,
    )
    return {
        "maximum": maximum,
        "default": normalize_check_rounds(
            values["document_check_rounds"],
            default=min(DEFAULT_DOCUMENT_CHECK_ROUNDS, maximum),
            maximum=maximum,
        ),
    }


def sync_identity_profile(subject: str, profile: dict) -> dict:
    """按上游查询开始时间保存最新资料，旧缓存读取同一份资料。"""
    key = f"identity_profile:{subject}"
    current = get_setting(key)
    if current is not None and current["version"] >= profile["version"]:
        return current
    db = get_db()
    db.execute(
        """
        INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        WHERE json_extract(excluded.value, '$.version') > json_extract(settings.value, '$.version')
        """,
        (key, json.dumps(profile, ensure_ascii=False), now_text()),
    )
    db.commit()
    return get_setting(key)


def owner_subject_from_ip(ip: str) -> str:
    return f"ip:{str(ip or '0.0.0.0').strip() or '0.0.0.0'}"


def migrate_ip_owner_to_subject(
    ip: str, new_subject: str, source: str = "cookie_session"
) -> bool:
    """把某 IP 下 ip:<IP> 归属的任务和模型配置迁移到新的稳定 owner_subject。

    用于 cookie_session 模式登录时懒迁移：把当前 IP 的历史 ip:<IP> 数据
    归属到当前登录用户的稳定 subject（cookie_session:<稳定标识>）。
    无历史数据时为空操作，返回是否执行了迁移。
    """
    ip = str(ip or "").strip()
    new_subject = str(new_subject or "").strip()
    if not ip or not new_subject:
        return False
    ip_subject = owner_subject_from_ip(ip)
    db = get_db()
    pending = db.execute(
        "SELECT 1 FROM tasks WHERE owner_subject = ? UNION ALL "
        "SELECT 1 FROM user_model_providers WHERE owner_subject = ? LIMIT 1",
        (ip_subject, ip_subject),
    ).fetchone()
    if pending is None:
        return False
    db.execute(
        "UPDATE tasks SET owner_subject = ?, owner_source = ? WHERE owner_subject = ?",
        (new_subject, source, ip_subject),
    )
    db.execute(
        "UPDATE model_provider_drafts SET fingerprint='', verified=NULL WHERE owner_subject = ?",
        (ip_subject,),
    )
    db.execute(
        "UPDATE user_model_providers SET owner_subject = ? WHERE owner_subject = ?",
        (new_subject, ip_subject),
    )
    db.execute(
        """UPDATE model_credentials SET owner_subject = ?, cache = NULL,
           auth_generation = NULL, auth_expires_at = NULL,
           auth_status = NULL, auth_updated_at = NULL WHERE owner_subject = ?""",
        (new_subject, ip_subject),
    )
    db.commit()
    return True


def get_ip_username(ip: str) -> str:
    ip = str(ip or "").strip()
    if not ip:
        return ""
    row = (
        get_db()
        .execute("SELECT username FROM ip_usernames WHERE ip = ?", (ip,))
        .fetchone()
    )
    return row["username"] if row is not None else ""


def set_ip_username(ip: str, username: str):
    ip = str(ip or "").strip()
    username = str(username or "").strip()
    if not ip:
        return
    if username:
        register_subject(owner_subject_from_ip(ip))
    db = get_db()
    if not username:
        db.execute("DELETE FROM ip_usernames WHERE ip = ?", (ip,))
        db.commit()
        return
    now = now_text()
    db.execute(
        """
        INSERT INTO ip_usernames(ip, username, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(ip) DO UPDATE SET username = excluded.username, updated_at = excluded.updated_at
        """,
        (ip, username, now, now),
    )
    db.commit()
