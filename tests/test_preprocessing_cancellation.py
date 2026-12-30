"""检查预处理和本地规则能在取消后释放工作线程与进程。"""

import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import fitz

from app.checks import hyperlinks
from app.documents import images, videos
from app.documents.extraction.common import DocumentReadCanceled


class PreprocessingCancellationTest(unittest.TestCase):
    def test_video_process_is_reaped_on_cancel_and_timeout(self):
        real_popen = subprocess.Popen
        command = [sys.executable, "-c", "import time; time.sleep(15)"]
        processes = []
        started = threading.Event()
        cancel = threading.Event()

        def launch(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            started.set()
            return process

        with (
            patch.object(videos.subprocess, "Popen", side_effect=launch),
            ThreadPoolExecutor(max_workers=1) as worker,
        ):
            future = worker.submit(
                videos._run_video_process, command, 5, cancel_event=cancel
            )
            self.assertTrue(started.wait(3))
            cancel.set()
            with self.assertRaises(DocumentReadCanceled):
                future.result(timeout=2)
            with self.assertRaises(subprocess.TimeoutExpired):
                videos._run_video_process(command, 0.1)
        self.assertEqual(len(processes), 2)
        self.assertTrue(all(child.poll() is not None for child in processes))

    def test_video_process_drains_large_error_output_and_keeps_tail(self):
        result = videos._run_video_process(
            [
                sys.executable,
                "-c",
                "import sys; print('ok'); sys.stderr.write('x'*500000+'end')",
            ],
            4,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), b"ok")
        self.assertTrue(result.stderr.endswith(b"end"))
        self.assertLessEqual(len(result.stderr), 4 * videos.PROCESS_MESSAGE_MAX_CHARS)

    def test_video_cancellation_stops_fallback_and_queued_samples(self):
        cancel = threading.Event()

        def stop(*args, **kwargs):
            cancel.set()
            raise videos._VideoFrameCommandError("停止")

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(videos, "VIDEO_FRAME_EXTRACTION_WORKERS", 1),
            patch.object(videos, "_probe_video_duration", return_value=45),
            patch.object(videos, "_extract_frame", side_effect=stop) as command,
        ):
            with self.assertRaises(DocumentReadCanceled):
                videos.extract_video_frames(
                    Path(root) / "v.mp4", Path(root) / "out", cancel_event=cancel
                )
            self.assertEqual(command.call_count, 1)

    def test_canceled_page_renderer_never_starts_next_page(self):
        cancel = threading.Event()
        real_write = images._write_image_record

        def first(*args, **kwargs):
            record = real_write(*args, **kwargs)
            cancel.set()
            return record

        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "test.pdf"
            with fitz.open() as document:
                for _ in range(3):
                    document.new_page(width=80, height=100)
                document.save(source)
            with patch.object(
                images, "_write_image_record", side_effect=first
            ) as write:
                with self.assertRaises(DocumentReadCanceled):
                    images.render_pdf_page_images(
                        source, Path(root) / "out", cancel_event=cancel
                    )
            self.assertEqual(write.call_count, 1)

    def test_canceled_hyperlink_checks_discard_pending_work(self):
        cancel = threading.Event()

        def probe(*_):
            cancel.set()
            return {"state": "valid"}

        with patch.object(hyperlinks, "HYPERLINK_NETWORK_CONCURRENCY", 1):
            tracked = Mock(side_effect=probe)
            with self.assertRaisesRegex(RuntimeError, "已取消"):
                hyperlinks.build_hyperlink_report(
                    [{"target": f"https://example.invalid/{i}"} for i in range(80)],
                    issue_limit=5,
                    probe=tracked,
                    cancel_event=cancel,
                )
            self.assertEqual(tracked.call_count, 1)

    def test_stop_before_http_fallback_or_redirect(self):
        for status in (405, 302):
            with self.subTest(status=status):
                cancel = threading.Event()

                def reply(*_):
                    cancel.set()
                    return Mock(status_code=status, headers={"Location": "/new"})

                with (
                    patch.object(hyperlinks, "_ensure_safe_http_destination"),
                    patch.object(
                        hyperlinks, "_request_link", side_effect=reply
                    ) as request,
                ):
                    with self.assertRaisesRegex(RuntimeError, "已取消"):
                        hyperlinks.probe_http_url(
                            "https://example.invalid", cancel_event=cancel
                        )
                    self.assertEqual(request.call_count, 1)
