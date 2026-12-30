"""压测隔离目录和多进程计数的回归验证。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.benchmark_internal import _responding_workers, _started_workers
from scripts.benchmark_workspace import benchmark_workspace


class BenchmarkWorkspaceTest(unittest.TestCase):
    def test_owned_workspace_restores_temp_paths_and_survives_nested_failure(self):
        original = tempfile.tempdir
        keys = ("TMPDIR", "TEMP", "TMP", "SQLITE_TMPDIR")
        previous = {key: os.environ.get(key) for key in keys}
        with benchmark_workspace("outer") as outer:
            self.assertTrue(
                Path(outer).is_relative_to(Path(__file__).resolve().parents[1] / "tmp")
            )
            marker = Path(outer) / "owned.txt"
            marker.write_text("保留", encoding="utf-8", newline="\n")
            with patch.dict(os.environ, {"DOCUMENTCHECK_TEST_DIR": outer}):
                with self.assertRaisesRegex(RuntimeError, "中断"):
                    with benchmark_workspace("inner") as inner:
                        self.assertEqual(Path(inner).parent, Path(outer))
                        self.assertEqual(tempfile.gettempdir(), inner)
                        self.assertTrue(all(os.environ[key] == inner for key in keys))
                        raise RuntimeError("中断")
            self.assertFalse(Path(inner).exists())
            self.assertEqual(tempfile.gettempdir(), outer)
            self.assertEqual(marker.read_text(encoding="utf-8"), "保留")
        self.assertFalse(Path(outer).exists())
        self.assertEqual(tempfile.tempdir, original)
        self.assertEqual({key: os.environ.get(key) for key in keys}, previous)

    def test_workspace_requires_a_project_tmp_child(self):
        with patch.dict(
            os.environ, {"DOCUMENTCHECK_TEST_DIR": str(Path(__file__).resolve().parent)}
        ):
            with self.assertRaises(ValueError), benchmark_workspace("external"):
                self.fail("不应进入项目临时目录之外的工作区")

    def test_worker_counts_cover_rotated_logs_and_only_completed_requests(self):
        with benchmark_workspace("workers") as root:
            root = Path(root)
            logs = root / "instance/logs"
            logs.mkdir(parents=True)
            (logs / "app.log").write_text(
                "Started server process [18]\nStarted server process [20]\nStarted server process [21]\n",
                encoding="utf-8",
                newline="\n",
            )
            (logs / "access.log.1").write_text(
                'pid=18 {"event":"request_end"}\npid=20 {"event":"request_start"}\n',
                encoding="utf-8",
                newline="\n",
            )
            (logs / "access.log").write_text(
                'pid=21 {"event":"request_end"}\npid=21 {"event":"request_end"}\n',
                encoding="utf-8",
                newline="\n",
            )
            self.assertEqual(_started_workers(root), 3)
            self.assertEqual(_responding_workers(root), 2)
