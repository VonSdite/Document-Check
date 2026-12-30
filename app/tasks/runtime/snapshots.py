"""按检查项记录执行快照并管理任务进度心跳。"""

import threading

from app.persistence.connection import get_db
from app.tasks.runtime.common import _merge_check_results, _ordered_results
from app.tasks.runtime.state import (
    _progress_heartbeat,
    _save_intermediate_results,
    _task_claim_token,
    _update_progress,
)


class TaskSnapshots:
    def __init__(self, app, task, checks, base_results):
        self.task_id = task["id"]
        self.claim_token = _task_claim_token(task)
        self.checks = checks
        self.base = list(base_results or [])
        self.completed = {}
        self.partial = {}
        self.lock = threading.Lock()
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

    def start(self):
        if self.base:
            self.save(get_db(), f"正在重试 {len(self.checks)} 个未完成检查项。", 5)
        else:
            _update_progress(get_db(), self.task_id, 5, self.claim_token)
        self._heartbeat.start()

    def close(self):
        self._stop.set()
        if self._heartbeat.ident is not None:
            self._heartbeat.join(timeout=2)

    def save(self, db, summary: str, progress: int):
        # 先排定写入次序，再读取最新结果。序列化和写库期间允许其他检查更新内存。
        with self._writer:
            with self.lock:
                partial = {
                    code: {**result, "execution_incomplete": True}
                    for code, result in self.partial.items()
                }
                current = _ordered_results(self.checks, self.completed, partial)
                snapshot = _merge_check_results(self.base, current)
                executions = {
                    check["code"]: check.get("execution") for check in self.checks
                }
                for result in snapshot:
                    if execution := executions.get(result.get("code")):
                        result.setdefault("execution", execution)
            _save_intermediate_results(
                db, self.task_id, snapshot, summary, progress, self.claim_token
            )

    def ordered(self):
        with self.lock:
            return _ordered_results(self.checks, self.completed, {})
