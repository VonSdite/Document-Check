import io
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import portalocker
from flask import Flask

from app.infrastructure.logging import _configure_logging, _WindowsRotatingFileHandler
from app.infrastructure.subprocesses import PROJECT_ROOT
from app.web.observability import configure_access_logging


class LoggingTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.logs_dir = Path(temp_dir.name) / "logs"
        self.console = io.StringIO()
        for name in (
            "app",
            "werkzeug",
            "app.tasks",
            "app.models",
            "uvicorn",
            "uvicorn.error",
            "uvicorn.asgi",
        ):
            target = logging.getLogger(name)
            previous = (target.handlers[:], target.level, target.propagate)
            target.handlers = []
            self.addCleanup(self._restore_logger, target, previous)

        self.app = Flask("app", root_path=temp_dir.name)
        self.app.config.update(
            LOG_FILE=str(self.logs_dir / "app.log"),
            TASK_LOG_FILE=str(self.logs_dir / "task.log"),
            LLM_LOG_FILE=str(self.logs_dir / "llm.log"),
            ACCESS_LOG_FILE=str(self.logs_dir / "access.log"),
        )
        with redirect_stderr(self.console):
            _configure_logging(self.app)
            configure_access_logging(self.app)
        self.access_logger = self.app.extensions["access_logger"]
        self.addCleanup(
            self._restore_logger,
            self.access_logger,
            ([], logging.NOTSET, True),
        )

    @staticmethod
    def _restore_logger(target, previous):
        for handler in target.handlers[:]:
            target.removeHandler(handler)
            handler.close()
        target.handlers, target.level, target.propagate = previous

    def _read_log(self, filename):
        path = self.logs_dir / filename
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_info_events_are_written_once_to_files_and_console_stays_quiet(self):
        cases = (
            ("app", "app.log"),
            ("app.web.auth", "app.log"),
            ("app.reporting.excel", "app.log"),
            ("werkzeug", "app.log"),
            ("uvicorn.error", "app.log"),
            ("uvicorn.asgi", "app.log"),
            ("app.tasks.submission", "task.log"),
            ("app.tasks.supervisor", "task.log"),
            ("app.tasks.runner", "task.log"),
            ("app.tasks.runtime.image_checks", "task.log"),
            ("app.tasks.runtime.video_checks", "task.log"),
            ("app.tasks.runtime.artifacts", "task.log"),
            ("app.models.client", "llm.log"),
            (self.access_logger.name, "access.log"),
        )
        for index, (name, expected_file) in enumerate(cases):
            with self.subTest(logger=name):
                marker = f"日志分流验证-{index:02d}-结束"
                logging.getLogger(name).info(
                    "%s task_id=42 request_id=trace-42", marker
                )
                for filename in ("app.log", "task.log", "llm.log", "access.log"):
                    content = self._read_log(filename)
                    self.assertEqual(
                        content.count(marker), int(filename == expected_file)
                    )
                content = self._read_log(expected_file)
                label = "access" if name == self.access_logger.name else name
                self.assertIn(f"[{label}] pid={os.getpid()}", content)
                self.assertIn("task_id=42 request_id=trace-42", content)
                self.assertNotIn(marker, self.console.getvalue())

    def test_console_level_changes_preserve_file_detail_and_startup_notices(self):
        for level in ("INFO", "ERROR", "WARNING", "CRITICAL"):
            with self.subTest(level=level):
                self.app.config["CONSOLE_LOG_LEVEL"] = level
                _configure_logging(self.app)
                configure_access_logging(self.app)
                for name, filename in (
                    ("app.tasks.runner", "task.log"),
                    ("uvicorn.error", "app.log"),
                    (self.access_logger.name, "access.log"),
                ):
                    for event_level in (
                        logging.INFO,
                        logging.WARNING,
                        logging.ERROR,
                        logging.CRITICAL,
                    ):
                        marker = f"级别验证-{level}-{name}-{event_level}"
                        logging.getLogger(name).log(event_level, marker)
                        self.assertEqual(self._read_log(filename).count(marker), 1)
                        self.assertEqual(
                            self.console.getvalue().count(marker),
                            int(event_level >= logging.getLevelNamesMapping()[level]),
                        )
                notice = f"服务地址验证-{level}"
                logging.getLogger("app.run").info(
                    notice, extra={"console_notice": True}
                )
                self.assertEqual(self.console.getvalue().count(notice), 1)
                self.assertEqual(self._read_log("app.log").count(notice), 1)

    def test_uvicorn_exception_is_written_once_with_traceback(self):
        try:
            raise RuntimeError("ASGI 异常验证")
        except RuntimeError:
            logging.getLogger("uvicorn.error").exception("Web 请求执行失败")
        for output in (self._read_log("app.log"), self.console.getvalue()):
            self.assertEqual(output.count("Web 请求执行失败"), 1)
            self.assertIn("RuntimeError: ASGI 异常验证", output)
            self.assertIn("Traceback (most recent call last)", output)

    def test_task_exception_keeps_traceback_in_task_log(self):
        try:
            raise ValueError("任务异常验证")
        except ValueError:
            logging.getLogger("app.tasks.runner").exception("执行失败 task_id=42")

        task_log = self._read_log("task.log")
        self.assertIn("执行失败 task_id=42", task_log)
        self.assertIn("Traceback (most recent call last)", task_log)
        self.assertIn("ValueError: 任务异常验证", task_log)
        self.assertNotIn("任务异常验证", self._read_log("app.log"))
        self.assertNotIn("任务异常验证", self._read_log("llm.log"))

    def test_equivalent_paths_share_one_file_handler(self):
        for key in ("LOG_FILE", "TASK_LOG_FILE", "LLM_LOG_FILE", "ACCESS_LOG_FILE"):
            path = Path(self.app.config[key])
            self.app.config[key] = str(path.parent / ".." / "logs" / path.name)
        _configure_logging(self.app)
        configure_access_logging(self.app)
        for name, filename in (
            ("app.web.auth", "app.log"),
            ("uvicorn.error", "app.log"),
            (self.access_logger.name, "access.log"),
        ):
            marker = f"文件路径复用-{name}"
            logging.getLogger(name).info(marker)
            self.assertEqual(self._read_log(filename).count(marker), 1)

    def test_repeated_configuration_does_not_duplicate_events(self):
        with redirect_stderr(self.console):
            _configure_logging(self.app)
            configure_access_logging(self.app)
        for name, filename in (
            ("app.web.auth", "app.log"),
            ("app.tasks.runner", "task.log"),
            ("app.models.client", "llm.log"),
            (self.access_logger.name, "access.log"),
        ):
            marker = f"重复配置验证-{filename}"
            logging.getLogger(name).warning(marker)
            self.assertEqual(self._read_log(filename).count(marker), 1)
            self.assertEqual(self.console.getvalue().count(marker), 1)

    def test_windows_log_file_lock_retries_without_blocking_and_recovers_after_timeout(
        self,
    ):
        handler = _WindowsRotatingFileHandler(
            self.logs_dir / "probe.log", encoding="utf-8"
        )
        self.addCleanup(handler.close)
        record = logging.makeLogRecord({"msg": "日志锁恢复"})
        handler.handle(record)
        with Path(handler.lockFilename).open("a+b") as other:
            portalocker.lock(other, portalocker.LOCK_EX | portalocker.LOCK_NB)
            with (
                patch("app.infrastructure.logging.LOG_LOCK_TIMEOUT_SECONDS", 0),
                patch.object(handler, "handleError") as failed,
            ):
                handler.handle(record)
            failed.assert_called_once_with(record)
            self.assertIsNotNone(handler._waiting_since)
            self.assertFalse(handler.is_locked)
            with patch(
                "app.infrastructure.logging.time.sleep",
                side_effect=lambda _: portalocker.unlock(other),
            ) as pause:
                handler.handle(record)
            pause.assert_called_once()
            self.assertIsNone(handler._waiting_since)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(handler.handle, record).result(timeout=2)
        self.assertEqual(self._read_log("probe.log").count("日志锁恢复"), 3)

    def test_concurrent_processes_preserve_each_event_across_rotation(self):
        script = """
import logging, sys
from app.infrastructure.logging import configure_loggers
configure_loggers(("test.rotating",),sys.argv[1],console_level="ERROR",max_bytes=2048,backups=48)
for i in range(100):
    logging.getLogger("test.rotating").info("轮转记录 %s-%s", sys.argv[2], i)
"""

        def write(index):
            subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-c",
                    script,
                    str(self.logs_dir / "shared.log"),
                    str(index),
                ],
                cwd=PROJECT_ROOT,
                check=True,
                timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(write, range(4)))
        files = list(self.logs_dir.glob("shared.log*"))
        self.assertGreater(len(files), 1)
        messages = [
            line.split("轮转记录 ")[-1]
            for path in files
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertCountEqual(
            messages, [f"{p}-{i}" for p in range(4) for i in range(100)]
        )

    def test_debug_messages_are_filtered(self):
        for name in ("app.web.auth", "app.tasks.runner", "app.models.client"):
            logging.getLogger(name).debug("调试过滤验证")
        for filename in ("app.log", "task.log", "llm.log"):
            self.assertNotIn("调试过滤验证", self._read_log(filename))
        self.assertNotIn("调试过滤验证", self.console.getvalue())

    def test_model_log_rotates_independently_of_task_log(self):
        logging.getLogger("app.tasks.runner").info("保留的任务记录 task_id=42")
        task_log = self._read_log("task.log")
        app_log = self._read_log("app.log")
        for handler in logging.getLogger("app.models").handlers:
            if isinstance(handler, logging.FileHandler):
                handler.maxBytes = 512
        for index in range(30):
            logging.getLogger("app.models.client").info(
                "流式定位轮转验证 frame=%s raw=%s", index, "x" * 200
            )

        self.assertIn("frame=29", self._read_log("llm.log"))
        self.assertTrue((self.logs_dir / "llm.log.1").exists())
        self.assertTrue((self.logs_dir / "llm.log.2").exists())
        self.assertFalse((self.logs_dir / "llm.log.3").exists())
        self.assertEqual(self._read_log("task.log"), task_log)
        self.assertEqual(self._read_log("app.log"), app_log)


if __name__ == "__main__":
    unittest.main()
