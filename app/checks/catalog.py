from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
)
from app.persistence.check_item_pool import document_check_pool
from app.persistence.connection import get_db, now_text


def _check_item_task_type(value: str | None) -> str:
    if value == CONSISTENCY_TASK_TYPE:
        return CONSISTENCY_TASK_TYPE
    if value == LANGUAGE_CONSISTENCY_TASK_TYPE:
        return LANGUAGE_CONSISTENCY_TASK_TYPE
    if value == IMAGE_TASK_TYPE:
        return IMAGE_TASK_TYPE
    if value == VIDEO_TASK_TYPE:
        return VIDEO_TASK_TYPE
    return DOCUMENT_TASK_TYPE


def _check_item_code_prefix(task_type: str) -> str:
    if task_type == CONSISTENCY_TASK_TYPE:
        return "custom-consistency"
    if task_type == LANGUAGE_CONSISTENCY_TASK_TYPE:
        return "custom-language-consistency"
    if task_type == IMAGE_TASK_TYPE:
        return "custom-image"
    if task_type == VIDEO_TASK_TYPE:
        return "custom-video"
    return "custom"


def _check_items_for_task_type(db, task_type: str, profile_id: str = "default"):
    if task_type == DOCUMENT_TASK_TYPE:
        return document_check_pool(db)
    return db.execute(
        """
        SELECT *
        FROM check_items
        WHERE profile_id = ? AND task_type = ?
        ORDER BY sort_order ASC, id ASC
        """,
        (profile_id, task_type),
    ).fetchall()


def get_enabled_check_items(
    task_type: str = DOCUMENT_TASK_TYPE, profile_id: str = "default"
):
    if task_type == DOCUMENT_TASK_TYPE:
        return (
            get_db()
            .execute(
                """SELECT c.id,c.code,c.name,c.description,1 AS default_selected,1 AS profile_selected FROM check_items c
            JOIN check_profile_items m ON m.check_item_id = c.id
            WHERE m.profile_id = ? AND c.task_type = ? AND c.enabled = 1 AND c.pool_item_id = c.id
            ORDER BY c.sort_order, c.id""",
                (profile_id, task_type),
            )
            .fetchall()
        )
    return (
        get_db()
        .execute(
            """
        SELECT id,code,name,description,default_selected
        FROM check_items
        WHERE profile_id = ? AND task_type = ? AND enabled = 1
        ORDER BY sort_order ASC, id ASC
        """,
            (profile_id, task_type),
        )
        .fetchall()
    )


def _catalog_scope(task_type, profile_id):
    if task_type == DOCUMENT_TASK_TYPE:
        return "task_type = ? AND pool_item_id = id", (task_type,)
    return "task_type = ? AND profile_id = ?", (task_type, profile_id)


def _next_check_item_sort_order(
    db, task_type: str = DOCUMENT_TASK_TYPE, profile_id: str = "default"
) -> int:
    scope, params = _catalog_scope(task_type, profile_id)
    row = db.execute(
        f"SELECT COALESCE(MIN(sort_order),20) FROM check_items WHERE {scope}", params
    ).fetchone()
    return row[0] - 10


def _reorder_check_items(
    db,
    item_ids: list[int],
    task_type: str = DOCUMENT_TASK_TYPE,
    profile_id: str = "default",
    *,
    expected_ids: list[int] | None = None,
) -> list[int]:
    scope, params = _catalog_scope(task_type, profile_id)
    orders = dict(
        db.execute(
            f"SELECT id,sort_order FROM check_items WHERE {scope} ORDER BY sort_order,id",
            params,
        )
    )
    if expected_ids is not None and list(orders) != expected_ids:
        raise RuntimeError("检查项顺序已变化，请刷新页面后重新排序。")
    if not set(item_ids) <= orders.keys():
        raise ValueError("排序包含其他方案或检查方式的检查项。")
    ordered_ids = list(dict.fromkeys([*item_ids, *orders]))
    if ordered_ids == list(orders):
        return ordered_ids
    ranks = list(orders.values())
    if len(set(ranks)) != len(ranks):
        ranks = [i * 10 for i in range(1, len(ranks) + 1)]
    now = now_text()
    db.executemany(
        "UPDATE check_items SET sort_order=?,updated_at=? WHERE id=?",
        (
            (rank, now, item_id)
            for item_id, rank in zip(ordered_ids, ranks)
            if orders[item_id] != rank
        ),
    )
    return ordered_ids
