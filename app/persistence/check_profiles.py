"""检查方案初始化、版本与管理。"""

import sqlite3
import uuid

from app.contracts.check_profiles import DEFAULT_CHECK_PROFILE
from app.contracts.task_types import DOCUMENT_TASK_TYPE
from app.persistence.check_item_pool import initialize_check_item_pool_schema
from app.persistence.connection import get_db, now_text


def initialize_check_profiles(db):
    db.execute("""CREATE TABLE IF NOT EXISTS check_profiles (
        id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL DEFAULT '',
        template_id TEXT NOT NULL DEFAULT 'default',
        enabled INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(check_profiles)")}
    if "template_id" not in columns:
        db.execute(
            "ALTER TABLE check_profiles ADD COLUMN template_id TEXT NOT NULL DEFAULT 'default'"
        )
    now = now_text()
    for profile_id, name, description in (
        ("default", "现有文档方案", "现有技术文档检查项与规则。"),
        (
            "software",
            "软件文档方案",
            "面向软件操作、配置、部署和接口资料，按文档用途检查。",
        ),
    ):
        db.execute(
            "INSERT OR IGNORE INTO check_profiles(id, name, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (profile_id, name, description, now, now),
        )
    db.execute(
        "UPDATE check_profiles SET template_id = 'software' WHERE id = 'software'"
    )
    columns = {row["name"] for row in db.execute("PRAGMA table_info(check_items)")}
    if "profile_id" not in columns:
        sequence = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'check_items'"
        ).fetchone()
        db.execute("""CREATE TABLE check_items_scoped (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id TEXT NOT NULL DEFAULT 'default',
            task_type TEXT NOT NULL DEFAULT 'document_check', code TEXT NOT NULL,
            name TEXT NOT NULL, description TEXT, prompt TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, default_selected INTEGER NOT NULL DEFAULT 1,
            sort_order INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(profile_id, code)
        )""")
        fields = "id, task_type, code, name, description, prompt, enabled, sort_order, created_at, updated_at"
        db.execute(
            f"INSERT INTO check_items_scoped({fields}) SELECT {fields} FROM check_items"
        )
        db.execute("DROP TABLE check_items")
        db.execute("ALTER TABLE check_items_scoped RENAME TO check_items")
        if sequence:
            cursor = db.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'check_items'",
                (sequence[0],),
            )
            if not cursor.rowcount:
                db.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES ('check_items', ?)",
                    (sequence[0],),
                )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_check_items_profile_type ON check_items(profile_id, task_type, enabled, sort_order)"
    )
    initialize_check_item_pool_schema(db)
    for operation, record in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
        trigger = f"trg_check_profile_{operation.lower()}"
        timing = "BEFORE" if operation == "DELETE" else "AFTER"
        sql = f"""CREATE TRIGGER {trigger}
            {timing} {operation} ON check_items
            WHEN {record}.task_type = '{DOCUMENT_TASK_TYPE}' BEGIN
                UPDATE check_profiles SET revision = revision + 1, updated_at = {record}.updated_at
                WHERE id IN (SELECT profile_id FROM check_profile_items WHERE check_item_id = {record}.id);
            END"""
        existing = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
            (trigger,),
        ).fetchone()
        if existing is None or existing["sql"] != sql:
            db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            db.execute(sql)


def check_profiles(*, enabled_only=False):
    return [
        dict(row)
        for row in get_db().execute(
            "SELECT * FROM check_profiles "
            + ("WHERE enabled = 1 " if enabled_only else "")
            + "ORDER BY CASE id WHEN 'default' THEN 0 WHEN 'software' THEN 1 ELSE 2 END, created_at, id"
        )
    ]


def save_check_profile(
    profile_id, name, description, enabled, *, advance_revision=True
):
    name = " ".join(str(name).split())
    if not name or len(name) > 60 or len(description) > 500:
        raise ValueError("方案名称需为 1～60 个字符，说明最多 500 个字符。")
    db = get_db()
    try:
        updated = db.execute(
            """UPDATE check_profiles
            SET name=?, description=?, enabled=?, revision=revision+?, updated_at=?
            WHERE id=? AND (name IS NOT ? OR description IS NOT ? OR enabled IS NOT ?)""",
            (
                name,
                description,
                int(enabled),
                int(advance_revision),
                now_text(),
                profile_id,
                name,
                description,
                int(enabled),
            ),
        )
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            raise
        raise ValueError("方案名称已存在。") from exc
    if (
        not updated.rowcount
        and not db.execute(
            "SELECT 1 FROM check_profiles WHERE id = ?", (profile_id,)
        ).fetchone()
    ):
        raise ValueError("检查方案不存在。")


def copy_check_profile(source_id, name):
    db = get_db()
    profile_id = uuid.uuid4().hex
    now = now_text()
    name = " ".join(str(name).split())
    if not name or len(name) > 60:
        raise ValueError("方案名称需为 1～60 个字符。")
    inserted = db.execute(
        """INSERT INTO check_profiles(id, name, description, template_id, created_at, updated_at)
        SELECT ?, ?, description, template_id, ?, ? FROM check_profiles WHERE id=?
        ON CONFLICT(name) DO NOTHING""",
        (profile_id, name, now, now, source_id),
    )
    if not inserted.rowcount:
        if not db.execute(
            "SELECT 1 FROM check_profiles WHERE id=?", (source_id,)
        ).fetchone():
            raise ValueError("源方案不存在。")
        raise ValueError("方案名称已存在。")
    db.execute(
        """INSERT INTO check_profile_items(profile_id, check_item_id)
        SELECT ?, check_item_id FROM check_profile_items WHERE profile_id = ?""",
        (profile_id, source_id),
    )
    return profile_id


def available_check_profiles(task_type):
    if task_type != DOCUMENT_TASK_TYPE:
        return []
    db = get_db()
    profiles = check_profiles(enabled_only=True)
    by_profile = {profile["id"]: [] for profile in profiles}
    for row in db.execute(
        """SELECT c.id, m.profile_id, c.name, c.description, 1 AS default_selected
        FROM check_items c JOIN check_profile_items m ON m.check_item_id = c.id
        JOIN check_profiles p ON p.id = m.profile_id AND p.enabled = 1
        WHERE c.task_type = ? AND c.enabled = 1 AND c.pool_item_id = c.id ORDER BY c.sort_order, c.id""",
        (task_type,),
    ):
        if row["profile_id"] in by_profile:
            by_profile[row["profile_id"]].append(dict(row))
    return [
        {**profile, "checks": by_profile[profile["id"]]}
        for profile in profiles
        if by_profile[profile["id"]]
    ]


def check_profile_snapshot(checks):
    return checks[0].get("profile", {"id": DEFAULT_CHECK_PROFILE})
