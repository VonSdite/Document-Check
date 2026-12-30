"""管理误报规则、终审依据、匹配、版本与命中记录。"""

import hashlib
import json
import re
import unicodedata
from contextlib import contextmanager

from app.contracts.records import json_object
from app.contracts.task_types import DOCUMENT_TASK_TYPE
from app.persistence.check_item_pool import task_check_code_aliases
from app.persistence.connection import get_db, now_text, savepoint
from app.reporting.constants import (
    REPORT_REJECTION_REASONS,
    REPORT_STATS_PREPARATION_VERSION,
    REPORT_SUPPRESSION_DESCRIPTION_SIMILARITY_THRESHOLD,
    REPORT_SUPPRESSION_FIELDS,
)
from app.reporting.items import _normalize_report_item_type, _result_report_items
from app.reporting.matching import (
    ReportDescription,
    _normalize_suppression_text,
)
from app.reporting.review_state import REVIEW_TASK_COLUMNS, review_context

REVIEW_MIGRATION_KEY = "report_suppression_final_review_v1"


VERIFIED_RULE_SQL = """EXISTS (
    SELECT 1 FROM report_suppression_reviews evidence
    WHERE evidence.rule_id = r.id AND evidence.is_current = 1
      AND evidence.needs_validation = 0
)"""


@contextmanager
def _write_scope():
    with savepoint(get_db()) as db:
        db.execute(
            "UPDATE report_suppression_reviews SET is_current = is_current WHERE 0"
        )
        yield db


def _report_suppression_versions(task_types: set[str]) -> dict[str, str]:
    versions = {
        task_type: _empty_report_suppression_version() for task_type in task_types
    }
    if not task_types:
        return versions
    refresh_suppression_reviews()
    placeholders = ",".join("?" for _ in task_types)
    rows = (
        get_db()
        .execute(
            f"""
        SELECT task_type, GROUP_CONCAT(id || '@' || updated_at, ',') AS membership
        FROM (
            SELECT task_type,id,updated_at
            FROM report_suppression_rules r
            WHERE enabled = 1 AND task_type IN ({placeholders}) AND {VERIFIED_RULE_SQL}
            ORDER BY task_type, updated_at, id
        )
        GROUP BY task_type
        """,
            tuple(sorted(task_types)),
        )
        .fetchall()
    )
    for row in rows:
        signature = hashlib.sha256(row["membership"].encode("utf-8")).hexdigest()
        versions[str(row["task_type"])] = (
            f"{REPORT_STATS_PREPARATION_VERSION}|ordered:{signature}"
        )
    return versions


def _empty_report_suppression_version() -> str:
    return f"{REPORT_STATS_PREPARATION_VERSION}|0:0:"


def _enabled_report_suppression_rules(
    task_type: str | None, profile_id: str = "default"
) -> dict[str, list[dict]]:
    if not task_type:
        return {}
    refresh_suppression_reviews()
    rows = (
        get_db()
        .execute(
            f"""
        SELECT id, check_code, reason, item_json
        FROM report_suppression_rules r
        WHERE task_type = ? AND profile_id = ? AND enabled = 1 AND {VERIFIED_RULE_SQL}
        ORDER BY id
        """,
            (task_type, profile_id),
        )
        .fetchall()
    )
    rules = {}
    for row in rows:
        snapshot = json_object(row["item_json"])
        description = _report_suppression_description(snapshot)
        if not description:
            continue
        rules.setdefault(row["check_code"], []).append(
            {
                "id": row["id"],
                "reason": row["reason"] or "",
                "description": description,
            }
        )
    return rules


_UNIT = r"(?:°[CF]|[a-zA-ZµμΩ%]+)(?:/[a-zA-Z]+)?"
_MEASUREMENT = re.compile(
    rf"(?<![.\da-zA-Z])(?:"
    rf"(?:[<>]=?|[=≤≥≠±+-])\s*\d+(?:\.\d+)?(?:\s*{_UNIT})?"
    rf"|\d+(?:\.\d+)?\s*{_UNIT})"
)
_QUOTED = re.compile(r'[“"‘\x60]([^”"’\x60\r\n]{1,100})[”"’\x60]')


class _RuleDescription(ReportDescription):
    def __init__(self, value):
        super().__init__(value)
        raw = unicodedata.normalize("NFKC", str(value or "")).replace("−", "-")
        self.parameters = tuple(
            re.sub(r"\s+", "", match[0]) for match in _MEASUREMENT.finditer(raw)
        )
        self.terms = tuple(quoted.strip() for quoted in _QUOTED.findall(raw))
        self.key = (self.text, self.parameters, self.terms)

    def compatible(self, other):
        # 参数保留符号、单位大小写和先后顺序，带引号的术语逐项核对。
        return (
            not self.parameters
            or not other.parameters
            or self.parameters == other.parameters
        ) and (not self.terms or not other.terms or self.terms == other.terms)


def _apply_report_suppression(
    report_items: list[dict], rules: list[dict]
) -> tuple[list[dict], list[dict]]:
    if not rules or not report_items:
        return report_items, []

    # 每批规则只构造一次索引，同分时保留排在前面的规则。
    by_description = {}
    for rule in rules:
        description = _RuleDescription(rule.get("description"))
        if description.text:
            by_description.setdefault(description.key, (rule, description))

    visible_items = []
    suppressed_items = []
    for item in report_items:
        rule, similarity = _matching_report_suppression_rule(item, by_description)
        if rule is None:
            visible_items.append(item)
            continue
        suppressed = dict(item)
        suppressed["suppression_rule_id"] = rule["id"]
        suppressed["suppression_reason"] = rule["reason"]
        suppressed["suppression_similarity"] = similarity
        suppressed_items.append(suppressed)
    return visible_items, suppressed_items


def _matching_report_suppression_rule(
    item: dict, by_description: dict[tuple, tuple[dict, _RuleDescription]]
) -> tuple[dict | None, float]:
    description = _RuleDescription(_report_suppression_description(item))
    if not description.text:
        return None, 0.0
    exact = by_description.get(description.key)
    if exact is not None:
        return exact[0], 1.0
    best_rule = None
    best_similarity = 0.0
    for rule, candidate in by_description.values():
        if not description.compatible(candidate):
            continue
        similarity = description.similarity(
            candidate, minimum=best_similarity, ordered_only=True
        )
        if similarity > best_similarity:
            best_rule = rule
            best_similarity = similarity
    if best_similarity < REPORT_SUPPRESSION_DESCRIPTION_SIMILARITY_THRESHOLD:
        return None, best_similarity
    return best_rule, best_similarity


def _record_report_suppression_hits(task_id, results):
    """同一任务的新增命中一次提交，重复查看只读取已记录的标识。"""
    hits = {
        (item["suppression_rule_id"], str(result.get("code") or ""), item["id"]): item
        for result in results
        for item in result["suppressed_report_items"]
    }
    if not hits:
        return
    db = get_db()
    rule_ids = list({key[0] for key in hits})
    for key in db.execute(
        "SELECT rule_id, result_code, item_id FROM report_suppression_hits "
        "WHERE task_id=? AND rule_id IN (SELECT value FROM json_each(?))",
        (task_id, json.dumps(rule_ids)),
    ):
        hits.pop(tuple(key), None)
    if not hits:
        return

    now = now_text()
    pending = [
        (
            rule_id,
            code,
            item_id,
            json.dumps(_report_suppression_item_snapshot(item), ensure_ascii=False),
        )
        for (rule_id, code, item_id), item in hits.items()
    ]
    with savepoint(db):
        counts = {}
        for rule_id, code, item_id, payload in pending:
            inserted = db.execute(
                """
                INSERT INTO report_suppression_hits(rule_id, task_id, result_code, item_id, item_json, created_at)
                SELECT r.id, t.id, ?, ?, ?, ? FROM report_suppression_rules r, tasks t
                WHERE r.id=? AND r.enabled=1 AND t.id=?
                ON CONFLICT(rule_id, task_id, result_code, item_id) DO NOTHING
                """,
                (code, item_id, payload, now, rule_id, task_id),
            )
            if inserted.rowcount:
                counts[rule_id] = counts.get(rule_id, 0) + 1
        db.executemany(
            "UPDATE report_suppression_rules SET hit_count = hit_count + ?, last_hit_at = ? WHERE id = ?",
            [(count, now, rule_id) for rule_id, count in counts.items()],
        )


def _maybe_create_report_suppression_candidate(
    db,
    *,
    task,
    result_code: str,
    result: dict,
    item_id: str,
    acceptance_status: str | None,
    rejection_reason: str,
    rejection_note: str,
) -> int | None:
    if acceptance_status != "rejected":
        return None

    report_item = next(
        (item for item in _result_report_items(result) if item.get("id") == item_id),
        None,
    )
    if report_item is None:
        return None

    task_type = task["task_type"] or DOCUMENT_TASK_TYPE
    canonical_code = task_check_code_aliases(task).get(result_code, result_code)
    fingerprint = _report_item_suppression_fingerprint(
        task_type,
        canonical_code,
        report_item,
        dict(task).get("check_profile_id") or "default",
    )
    now = now_text()
    reason = REPORT_REJECTION_REASONS.get(rejection_reason, "") or rejection_note
    snapshot = _report_suppression_item_snapshot(report_item)
    profile_id = dict(task).get("check_profile_id") or "default"
    legacy_codes = (
        [
            row[0]
            for row in db.execute(
                "SELECT code FROM check_item_aliases WHERE profile_id = ? AND canonical_code = ? AND code != canonical_code",
                (profile_id, canonical_code),
            )
        ]
        if task_type == DOCUMENT_TASK_TYPE
        else []
    )
    fingerprints = [
        fingerprint,
        *(
            _report_item_suppression_fingerprint(
                task_type, code, report_item, profile_id
            )
            for code in legacy_codes
        ),
    ]
    existing = db.execute(
        f"SELECT id FROM report_suppression_rules WHERE task_type = ? AND profile_id = ? AND check_code = ? AND fingerprint IN ({','.join('?' for _ in fingerprints)})",
        (task_type, profile_id, canonical_code, *fingerprints),
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE report_suppression_rules SET item_json = ?, reason = ?, updated_at = ? WHERE id = ?",
            (json.dumps(snapshot, ensure_ascii=False), reason, now, existing["id"]),
        )
        return existing["id"]
    db.execute(
        """
        INSERT INTO report_suppression_rules(
            task_type, check_code, fingerprint, item_json, reason, profile_id, enabled,
            source_task_id, source_result_code, source_item_id,
            hit_count, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 0, ?, ?)
        ON CONFLICT(task_type, check_code, fingerprint) DO UPDATE SET
            item_json = excluded.item_json,
            reason = excluded.reason,
            updated_at = excluded.updated_at
        """,
        (
            task_type,
            canonical_code,
            fingerprint,
            json.dumps(snapshot, ensure_ascii=False),
            reason,
            dict(task).get("check_profile_id") or "default",
            task["id"],
            result_code,
            item_id,
            now,
            now,
        ),
    )
    return db.execute(
        "SELECT id FROM report_suppression_rules WHERE task_type = ? AND check_code = ? AND fingerprint = ?",
        (task_type, canonical_code, fingerprint),
    ).fetchone()[0]


def _report_item_suppression_fingerprint(
    task_type: str, result_code: str, item: dict, profile_id: str = "default"
) -> str:
    source = {
        "task_type": str(task_type or ""),
        "check_code": str(result_code or ""),
        "description": _report_suppression_description(item),
    }
    if profile_id != "default":
        source["profile_id"] = profile_id
    raw = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _report_suppression_description(item: dict) -> str:
    return _normalize_suppression_text(item.get("description") or item.get("text"))


def _report_suppression_item_snapshot(item: dict) -> dict:
    fields = _report_suppression_item_fields(item)
    return {
        **fields,
        "text": _normalize_suppression_text(item.get("text")),
        "type": _normalize_report_item_type(item.get("type")) or "issue",
    }


def _report_suppression_item_fields(item: dict) -> dict:
    return {
        field: _normalize_suppression_text(item.get(field))
        for field in REPORT_SUPPRESSION_FIELDS
    }


def record_confirmed_suppression(task, result, item, state):
    """将当前终审确认的不认可条目及两级审核快照一并入库。"""

    initial, final = state["initial"], state["final"]
    if state["status"] != "confirmed" or not initial or not final:
        return False
    acceptance = initial["acceptance"]
    if acceptance["acceptance_status"] != "rejected":
        return False
    db = get_db()
    if db.execute(
        "SELECT 1 FROM report_suppression_reviews WHERE final_review_id = ?",
        (final["id"],),
    ).fetchone():
        return False
    rule_id = _maybe_create_report_suppression_candidate(
        db,
        task=task,
        result_code=str(result.get("code") or ""),
        result=result,
        item_id=item["id"],
        acceptance_status=acceptance["acceptance_status"],
        rejection_reason=acceptance["rejection_reason"],
        rejection_note=acceptance["rejection_note"],
    )
    if not rule_id:
        return False

    def snapshot(event):
        return {
            key: event[key]
            for key in (
                "id",
                "actor_subject",
                "actor_name",
                "actor_source",
                "created_at",
                "channel",
                "decision",
                "note",
                "item_hash",
                "item",
                "acceptance",
            )
        }

    evidence = {
        "filename": task["original_filename"],
        "check_name": result.get("name") or result.get("code"),
        "model_name": task["model_name"],
        "initial": snapshot(initial),
        "final": snapshot(final),
    }
    db.execute(
        "INSERT INTO report_suppression_reviews "
        "(final_review_id, rule_id, source_task_id, source_result_code, source_item_id, evidence_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            final["id"],
            rule_id,
            task["id"],
            str(result.get("code") or ""),
            item["id"],
            json.dumps(evidence, ensure_ascii=False),
        ),
    )
    return True


def refresh_suppression_reviews():
    """补齐当前有效的终审依据，按变更来源校验样本并停用失效规则。"""

    db = get_db()
    migrated = db.execute(
        "SELECT 1 FROM settings WHERE key = ?", (REVIEW_MIGRATION_KEY,)
    ).fetchone()
    dirty = db.execute(
        "SELECT 1 FROM report_suppression_reviews WHERE needs_validation = 1 LIMIT 1"
    ).fetchone()
    if migrated and not dirty:
        return
    with _write_scope():
        if not db.execute(
            "SELECT 1 FROM settings WHERE key = ?", (REVIEW_MIGRATION_KEY,)
        ).fetchone():
            confirmed = "FROM report_review_events WHERE stage = 'final' AND decision = 'confirmed'"
            if db.execute(f"SELECT 1 {confirmed} LIMIT 1").fetchone():
                for task in db.execute(
                    f"SELECT {REVIEW_TASK_COLUMNS} FROM tasks WHERE id IN (SELECT task_id {confirmed})"
                ):
                    for result in review_context(task)["results"]:
                        for item in result["report_items"]:
                            record_confirmed_suppression(
                                task, result, item, item["review"]
                            )
            db.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, 'true', ?)",
                (REVIEW_MIGRATION_KEY, now_text()),
            )
        task_ids = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT source_task_id FROM report_suppression_reviews WHERE needs_validation = 1"
            )
        ]
        for task_id in task_ids:
            task = db.execute(
                "SELECT id, task_type, status, result_json FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            current_ids = set()
            if task is not None:
                for result in review_context(task)["results"]:
                    for item in result["report_items"]:
                        state = item["review"]
                        if state["status"] == "confirmed":
                            current_ids.add(state["final"]["id"])
            for evidence in db.execute(
                "SELECT final_review_id FROM report_suppression_reviews "
                "WHERE source_task_id = ? AND needs_validation = 1",
                (task_id,),
            ).fetchall():
                event_id = evidence["final_review_id"]
                db.execute(
                    "UPDATE report_suppression_reviews SET is_current = ?, needs_validation = 0 "
                    "WHERE final_review_id = ?",
                    (int(event_id in current_ids), event_id),
                )
        db.execute(
            f"UPDATE report_suppression_rules AS r SET enabled = 0, updated_at = ? "
            f"WHERE enabled = 1 AND NOT {VERIFIED_RULE_SQL}",
            (now_text(),),
        )


def enable_suppression_rule(rule_id):
    with _write_scope() as db:
        refresh_suppression_reviews()
        return (
            db.execute(
                f"UPDATE report_suppression_rules AS r SET enabled = 1, updated_at = ? "
                f"WHERE id = ? AND {VERIFIED_RULE_SQL}",
                (now_text(), rule_id),
            ).rowcount
            > 0
        )


def suppression_evidence(rule_ids):
    """按规则批量读取可追溯的审核快照，保留失效依据供查看。"""
    if not rule_ids:
        return {}
    placeholders = ",".join("?" for _ in rule_ids)
    rows = get_db().execute(
        f"SELECT e.*, t.id AS existing_task_id FROM report_suppression_reviews e "
        f"LEFT JOIN tasks t ON t.id = e.source_task_id WHERE rule_id IN ({placeholders}) "
        "ORDER BY is_current DESC, final_review_id DESC",
        rule_ids,
    )
    result = {}
    for row in rows:
        result.setdefault(row["rule_id"], []).append(
            {
                **json.loads(row["evidence_json"]),
                "task_id": row["existing_task_id"],
                "source_task_id": row["source_task_id"],
                "result_code": row["source_result_code"],
                "item_id": row["source_item_id"],
                "is_current": bool(row["is_current"] and not row["needs_validation"]),
            }
        )
    return result
