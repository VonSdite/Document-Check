"""任务与单项手动重试：保留模型快照、结果和任务并发边界。"""

import json
from contextlib import contextmanager
from dataclasses import dataclass

from app.contracts.records import json_records
from app.contracts.task_types import IMAGE_TASK_TYPE, VIDEO_TASK_TYPE
from app.models.providers.contracts import ProviderError
from app.models.providers.snapshots import check_snapshot
from app.persistence.connection import get_db, now_text
from app.tasks.activity import RETRYABLE_PHASES, load_activity, save_activity
from app.tasks.files import TaskFilesBusy, task_file_guard
from app.tasks.runtime.state import _check_result_failed
from app.tasks.selection import _check_items_from_snapshot, _stored_retry_check_codes


class TaskRetryError(RuntimeError):
    pass


class CheckRetryError(TaskRetryError):
    pass


@dataclass(frozen=True)
class _RetryData:
    checks: list[dict]
    results: dict[str, dict]
    stored_codes: list[str] | None


def _retry_data(task, error_type):
    try:
        checks = _check_items_from_snapshot(
            task.get("checks_snapshot_json"), required=True
        )
        codes = _stored_retry_check_codes(task)
    except RuntimeError as exc:
        raise error_type(str(exc)) from exc
    results = {
        str(item.get("code") or "").strip(): item
        for item in json_records(task.get("result_json"))
    }
    return _RetryData(checks, results, codes)


def retry_check_codes_for_task(task) -> list[str]:
    task = dict(task)
    return _retry_codes(task["status"], _retry_data(task, TaskRetryError))


def _retry_codes(status, data: _RetryData) -> list[str]:
    if status not in {"failed", "partial", "canceled"}:
        raise TaskRetryError("仅失败、部分完成或已取消任务可重试。")
    stored_codes = data.stored_codes
    missing_scope = set(stored_codes) if stored_codes is not None else None
    codes = []
    for item in data.checks:
        code = item["code"]
        previous = data.results.get(code)
        if previous is not None:
            if previous.get("canceled") or _check_result_failed(previous):
                codes.append(code)
        elif status in {"failed", "canceled"} and (
            missing_scope is None or code in missing_scope
        ):
            codes.append(code)
    if not codes:
        raise TaskRetryError("任务没有可重试的未完成检查项。")
    return codes


@contextmanager
def _retry_transaction(task_id, error_type):
    try:
        with task_file_guard(task_id), get_db() as db:
            task = db.execute(
                "SELECT status, task_type, claim_token, checks_snapshot_json, result_json, "
                "retry_check_codes_json, provider_id, owner_subject, source_files_cleaned_at, "
                "provider_type, config_version, provider_config_json, credential_id, api_base "
                "FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task is None:
                raise error_type("任务已不存在，无法重试。")
            if task["source_files_cleaned_at"]:
                raise error_type("原文件已清理，请重新上传文件创建任务。")
            task = dict(task)
            prepared = _retry_data(task, error_type)
            db.execute("BEGIN IMMEDIATE")
            # 核对解析期间可能被审核、任务执行和队列调度改变的字段。
            current = db.execute(
                """SELECT 1 FROM tasks WHERE id = ? AND status = ?
                   AND claim_token IS ? AND retry_check_codes_json IS ?
                   AND result_json IS ? AND checks_snapshot_json IS ?
                   AND provider_id IS ? AND owner_subject IS ?
                   AND source_files_cleaned_at IS NULL""",
                (
                    task_id,
                    task["status"],
                    task["claim_token"],
                    task["retry_check_codes_json"],
                    task["result_json"],
                    task["checks_snapshot_json"],
                    task["provider_id"],
                    task["owner_subject"],
                ),
            ).fetchone()
            if current is None:
                raise error_type("任务或报告已变化，请刷新后重试。")
            yield db, task, prepared
    except TaskFilesBusy as exc:
        raise error_type(str(exc)) from exc


def _queue_retry(db, task_id, task, codes, summary, error_type):
    if task["provider_id"] is None or not task["owner_subject"]:
        raise error_type("原任务的模型提供商信息不完整，无法重试。")
    try:
        legacy = check_snapshot(task, retry=True)
    except ProviderError as exc:
        raise error_type(str(exc)) from None
    binding = legacy["credential_id"] if legacy else task["credential_id"]
    db.execute(
        "UPDATE tasks SET status='queued', progress=0, cancel_requested=0, "
        "retry_check_codes_json=?, api_key=NULL, credential_id=?, claim_token=NULL, lease_expires_at=NULL, "
        "summary=?, error=NULL, updated_at=?, started_at=NULL, finished_at=NULL WHERE id=?",
        (json.dumps(codes), binding, summary, now_text(), task_id),
    )
    db.execute("DELETE FROM task_live_results WHERE task_id=?", (task_id,))


def request_task_retry(task_id: int) -> int:
    with _retry_transaction(task_id, TaskRetryError) as (db, task, prepared):
        codes = _retry_codes(task["status"], prepared)
        _queue_retry(
            db,
            task_id,
            task,
            codes,
            f"已进入重试队列，等待重跑 {len(codes)} 个未完成检查项。",
            TaskRetryError,
        )
        previous = prepared.results
        code_set = set(codes)
        save_activity(
            db,
            task_id,
            {
                "claim_token": None,
                "phase": "preparing",
                "checks": {
                    item["code"]: {
                        "name": item["name"],
                        "phase": "pending",
                        "execution": previous.get(item["code"], {}).get("execution", 0)
                        + 1,
                    }
                    for item in prepared.checks
                    if item["code"] in code_set
                },
            },
        )
        return len(codes)


def request_check_retry(task_id, code, execution):
    with _retry_transaction(task_id, CheckRetryError) as (db, task, prepared):
        if task["status"] == "canceling":
            raise CheckRetryError("任务当前无法重试，请刷新状态。")
        if task["task_type"] in {IMAGE_TASK_TYPE, VIDEO_TASK_TYPE} and task[
            "status"
        ] in {"queued", "running"}:
            raise CheckRetryError("图片和视频请在任务结束后重试单项。")
        check = next((item for item in prepared.checks if item["code"] == code), None)
        if check is None:
            raise CheckRetryError("任务快照中没有此检查项，无法重试。")
        state = load_activity(db, task_id, task["claim_token"])
        active = task["status"] in {"queued", "running"}
        retry_codes = prepared.stored_codes if active else None
        item = state["checks"].get(code) if active else None
        previous = prepared.results.get(code, {})
        if item is None:
            phase = "completed"
            if (
                previous.get("canceled")
                or task["status"] == "canceled"
                and not previous
            ):
                phase = "canceled"
            elif (
                _check_result_failed(previous)
                or task["status"] == "failed"
                and not previous
            ):
                phase = "failed"
            item = {
                "name": check["name"],
                "phase": phase,
                "execution": previous.get("execution", 0),
            }
            if retry_codes is not None and code in retry_codes:
                item["phase"] = "pending"
        if item.get("execution", 0) != execution:
            raise CheckRetryError("检查项状态已变化，请刷新后重试。")
        if item.get("retry_requested"):
            return {
                "status": "pending",
                "code": code,
                "execution": execution,
                "output_execution": execution + 1,
            }
        if item["phase"] not in RETRYABLE_PHASES:
            raise CheckRetryError("仅已取消或失败的检查项可重试。")
        if retry_codes is not None and code not in retry_codes:
            codes = [*retry_codes, code]
            db.execute(
                "UPDATE tasks SET retry_check_codes_json=? WHERE id=?",
                (json.dumps(codes), task_id),
            )
        if task["status"] == "running":
            if state.get("phase") == "finalizing":
                raise CheckRetryError("任务正在整理结果，请稍后重试。")
            item["retry_requested"] = True
            state["checks"][code] = item
        else:
            if not active:
                _queue_retry(
                    db,
                    task_id,
                    task,
                    [code],
                    f"等待重新执行：{check['name']}。",
                    CheckRetryError,
                )
                state = {"claim_token": None, "phase": "preparing", "checks": {}}
            state["checks"][code] = {
                "name": check["name"],
                "phase": "pending",
                "execution": execution + 1,
            }
        save_activity(db, task_id, state)
        return {
            "status": "pending",
            "code": code,
            "execution": state["checks"][code].get("execution", execution),
            "output_execution": execution + 1,
        }
