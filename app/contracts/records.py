"""任务记录、报告快照和元数据的通用读取约定。"""

import json


def row_value(row, key: str, default=None):
    """同时读取字典及 SQLite 行，字段缺失时返回默认值。"""
    if row is None:
        return default
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _decode_json(raw):
    if not isinstance(raw, (str, bytes, bytearray)):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def json_object(raw) -> dict:
    value = _decode_json(raw)
    return value if isinstance(value, dict) else {}


def json_records(raw) -> list[dict]:
    value = _decode_json(raw)
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )
