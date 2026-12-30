"""按检查项记录执行快照并管理任务进度心跳。"""

import threading
import time

from app.persistence.connection import get_db
from app.tasks.runtime.common import _merge_check_results, _ordered_results
from app.tasks.runtime.state import (
    _progress_heartbeat,
    _save_intermediate_results,
    _task_claim_token,
    _update_progress,
)

STREAM_SNAPSHOT_INTERVAL_SECONDS = 5.0
STREAM_SNAPSHOT_MIN_CHAR_GROWTH = 256


class StreamSnapshotPolicy:
    """每个独立的模型输出流按时间和内容变化控制写入频率。"""

    def __init__(self):
        self.last_write = None
        self.last_chars = 0

    def should_save(self, content, *, force=False):
        now = time.monotonic()
        if not force and content and self.last_write is not None:
            if now - self.last_write < STREAM_SNAPSHOT_INTERVAL_SECONDS:
                return False
            if abs(len(content) - self.last_chars) < STREAM_SNAPSHOT_MIN_CHAR_GROWTH:
                return False
        self.last_write = now
        self.last_chars = len(content)
        return True


class TaskSnapshots:
    def __init__(self, app, task, checks, base_results, *, batch_count=None):
        self.task_id = task["id"]
        self.claim_token = _task_claim_token(task)
        self._checks = checks
        self._base = list(base_results or [])
        self._completed = {}
        self._partial = {}
        self._batch_count = batch_count
        self._completed_batches = 0
        self._lock = threading.Lock()
        self._writer = threading.Lock()
        self._stop = threading.Event()
        self._heartbeat = threading.Thread(
            target=_progress_heartbeat,
            args=(
                app,
                self.task_id,
                self._stop,
                5,
                89,
                task["request_timeout"],
                self.claim_token,
            ),
            daemon=True,
            name=f"task-heartbeat-{self.task_id}",
        )

    @property
    def total(self):
        with self._lock:
            return len(self._checks)

    def start(self):
        if self._base:
            self.save(get_db(), f"正在重试 {len(self._checks)} 个未完成检查项。")
        else:
            _update_progress(get_db(), self.task_id, 5, self.claim_token)
        self._heartbeat.start()

    def close(self):
        self._stop.set()
        if self._heartbeat.ident is not None:
            self._heartbeat.join(timeout=2)

    def update_partial(self, updates, *, batch_done=False):
        with self._lock:
            changed = False
            for code, result in updates.items():
                if result is not None:
                    self._partial[code] = result
                    changed = True
                elif self._partial.pop(code, None) is not None:
                    changed = True
            if batch_done:
                self._completed_batches += 1
            return changed

    def partial_result(self, code):
        with self._lock:
            return self._partial.get(code)

    def complete(self, results, *, batch_done=False):
        with self._lock:
            for result in results:
                code = result["code"]
                self._completed[code] = result
                self._partial.pop(code, None)
            if batch_done:
                self._completed_batches += 1
            return len(self._completed)

    def retry(self, item):
        code = item["code"]
        with self._lock:
            self._partial.pop(code, None)
            self._base = [result for result in self._base if result.get("code") != code]
            if not any(check["code"] == code for check in self._checks):
                self._checks.append(item)
            return self._completed.pop(code, None)

    def _progress(self):
        # 在读取本次结果的同一临界区内计数，已完成项和它的中间轮次只占一个名额。
        if self._batch_count is not None:
            units, total = self._completed_batches, self._batch_count
        else:
            total = len(self._checks)
            units = len(self._completed) + sum(
                len(result["round_results"]) / result["round_summary"]["planned"]
                for code, result in self._partial.items()
                if code not in self._completed
                and result.get("round_summary", {}).get("planned")
            )
        return 5 + int(min(1, units / max(1, total)) * 85)

    def save(self, db, summary: str):
        # 先排定写入次序，再读取最新结果。序列化和写库期间允许其他检查更新内存。
        with self._writer:
            with self._lock:
                progress = self._progress()
                partial = {
                    code: {**result, "execution_incomplete": True}
                    for code, result in self._partial.items()
                }
                current = _ordered_results(self._checks, self._completed, partial)
                snapshot = _merge_check_results(self._base, current)
                executions = {
                    check["code"]: check.get("execution") for check in self._checks
                }
                for result in snapshot:
                    if execution := executions.get(result.get("code")):
                        result.setdefault("execution", execution)
            _save_intermediate_results(
                db, self.task_id, snapshot, summary, progress, self.claim_token
            )

    def ordered(self):
        with self._lock:
            return _ordered_results(self._checks, self._completed, {})
