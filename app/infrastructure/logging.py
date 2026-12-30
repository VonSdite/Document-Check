import logging
import os
import threading
import time
from pathlib import Path

import portalocker
from concurrent_log_handler import ConcurrentRotatingFileHandler

from app.infrastructure.config import DEFAULT_CONSOLE_LOG_LEVEL

logger = logging.getLogger(__name__)
_CONFIGURATION_LOCK = threading.Lock()
LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] pid=%(process)d %(message)s"
LOG_LOCK_TIMEOUT_SECONDS = 5.0


class _WindowsRotatingFileHandler(ConcurrentRotatingFileHandler):
    """Windows 进程间短间隔争用日志锁，持锁范围覆盖本条写入和轮转。"""

    _lock_depth = 0
    _waiting_since = None

    def _do_lock(self):
        # 基类 emit 在 finally 中配对调用 _do_unlock，含超时和写入失败。
        self._thread_lock.acquire()
        self._lock_depth += 1
        if self._lock_depth > 1:
            return
        if self.stream_lock is None or self.stream_lock.closed:
            self._open_lockfile()
        while True:
            try:
                portalocker.lock(
                    self.stream_lock, portalocker.LOCK_EX | portalocker.LOCK_NB
                )
                self._waiting_since = None
                self.is_locked = True
                return
            except portalocker.exceptions.AlreadyLocked:
                # 同一处理器的持续争用共用期限，排队线程逐条尝试，成功后重置。
                now = time.monotonic()
                if self._waiting_since is None:
                    self._waiting_since = now
                if now - self._waiting_since >= LOG_LOCK_TIMEOUT_SECONDS:
                    raise TimeoutError("等待日志文件锁超时") from None
                time.sleep(0.001)

    def _do_unlock(self):
        self._lock_depth -= 1
        if self._lock_depth or not self.is_locked:
            self._thread_lock.release()
            return
        super()._do_unlock()


def _configure_logging(app):
    configure_process_logging(
        {
            "app.log": app.config["LOG_FILE"],
            "task.log": app.config["TASK_LOG_FILE"],
            "llm.log": app.config["LLM_LOG_FILE"],
        },
        console_level=app.config.get("CONSOLE_LOG_LEVEL", DEFAULT_CONSOLE_LOG_LEVEL),
    )
    logger.info(
        "本地日志已启用 app=%s task=%s llm=%s",
        app.config["LOG_FILE"],
        app.config["TASK_LOG_FILE"],
        app.config["LLM_LOG_FILE"],
    )


def configure_process_logging(log_files, *, console_level=DEFAULT_CONSOLE_LOG_LEVEL):
    for names, filename in (
        (("app", "werkzeug", "uvicorn"), "app.log"),
        (("app.tasks",), "task.log"),
        (("app.models",), "llm.log"),
    ):
        configure_loggers(names, log_files[filename], console_level=console_level)

    # Uvicorn 的运行事件统一交给父 logger，访问日志由 Web 层记录。
    for name in ("uvicorn.error", "uvicorn.asgi"):
        target_logger = logging.getLogger(name)
        target_logger.handlers.clear()
        target_logger.setLevel(logging.INFO)
        target_logger.propagate = True


def configure_loggers(
    names,
    log_file,
    *,
    console_level,
    log_format=LOG_FORMAT,
    max_bytes=5 * 1024 * 1024,
    backups=2,
):
    """同一组日志通道共享一个轮转文件处理器，重复初始化时复用。"""
    log_file = Path(log_file).resolve()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    targets = [logging.getLogger(name) for name in names]
    with _CONFIGURATION_LOCK:
        file_handler = next(
            (
                handler
                for target in targets
                for handler in target.handlers
                if isinstance(handler, ConcurrentRotatingFileHandler)
                and Path(handler.baseFilename) == log_file
            ),
            None,
        )
        if file_handler is None:
            handler_type = (
                _WindowsRotatingFileHandler
                if os.name == "nt"
                else ConcurrentRotatingFileHandler
            )
            file_handler = handler_type(
                log_file, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
            )
            file_handler.setLevel(logging.INFO)
            file_handler.setFormatter(logging.Formatter(log_format))
        for target in targets:
            target.setLevel(logging.INFO)
            target.addHandler(file_handler)
            _ensure_console_handler(target, level=console_level, log_format=log_format)
            target.propagate = False


class ConsoleLogFilter(logging.Filter):
    def __init__(self, level):
        super().__init__()
        self.level = logging.getLevelNamesMapping()[level]

    def filter(self, record):
        return record.levelno >= self.level or bool(
            getattr(record, "console_notice", False)
        )


def _ensure_console_handler(
    target_logger, *, level=DEFAULT_CONSOLE_LOG_LEVEL, log_format=LOG_FORMAT
):
    console_handler = None
    for handler in target_logger.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        ):
            console_handler = handler
            break
    if console_handler is None:
        console_handler = logging.StreamHandler()
        target_logger.addHandler(console_handler)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter(log_format))
    for existing in console_handler.filters[:]:
        if isinstance(existing, ConsoleLogFilter):
            console_handler.removeFilter(existing)
    console_handler.addFilter(ConsoleLogFilter(level))
