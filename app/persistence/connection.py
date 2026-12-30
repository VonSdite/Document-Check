import sqlite3
from contextlib import contextmanager
from datetime import datetime

from flask import current_app, g

MODEL_THINKING_DEFAULT_MIGRATION_KEY = "model_force_disable_thinking_default_v3"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db():
    if "db" not in g:
        db = sqlite3.connect(current_app.config["DATABASE"], timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = NORMAL")
        g.db = db
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@contextmanager
def savepoint(db):
    """原子提交一组语句，已有外层事务时由调用方决定最终提交。"""
    db.execute("SAVEPOINT document_check_write")
    try:
        yield db
    except BaseException:
        db.execute("ROLLBACK TO document_check_write")
        raise
    finally:
        db.execute("RELEASE document_check_write")
