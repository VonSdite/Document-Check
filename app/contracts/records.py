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


def record_id(value) -> int | None:
    """接受 SQLite 正整数主键及其十进制表单表示。"""
    if isinstance(value, str):
        if not (1 <= len(value) <= 19 and value.isascii() and value.isdecimal()):
            return None
        value = int(value)
    if type(value) is int and 0 < value < 2**63:
        return value
    return None


def record_ids(values) -> list[int]:
    """校验整批编号，按首次出现的顺序去重。"""
    ordered = {}
    for value in values:
        identifier = record_id(value)
        if identifier is None:
            raise ValueError("编号无效，请刷新页面后重试。")
        ordered[identifier] = None
    return list(ordered)
