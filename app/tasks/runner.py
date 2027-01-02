import json
import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from app.contracts.records import json_records, row_value
from app.contracts.task_types import (
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    VIDEO_TASK_TYPE,
)
from app.documents.extraction.common import DocumentReadError
from app.documents.images import image_items_from_meta
from app.models.errors import LLMError
from app.models.providers.registry import registry_for
from app.models.providers.snapshots import check_snapshot
from app.persistence.connection import get_db, now_text
from app.persistence.settings import get_bool_setting, get_int_setting
from app.tasks.activity import (
    CheckCancelEvent,
    clear_activity,
    initialize_activity,
    take_check_retries,
    task_activities,
)
from app.tasks.runtime.common import _merge_check_results
from app.tasks.runtime.document_inputs import DocumentInputs, document_inputs
from app.tasks.runtime.preprocessing import _prepare_task_inputs
from app.tasks.runtime.snapshots import TaskSnapshots
from app.tasks.runtime.state import (
    TaskCanceled,
    _build_summary,
    _cancel_requested,
    _check_result_failed,
    _failed_check_items_error,
    _failed_check_results,
    _mark_canceled,
    _mark_failed,
    _start_task_cancel_watcher,
    _task_claim_token,
)
from app.tasks.selection import (
    _check_items_for_retry,
    _stored_retry_check_codes,
    _task_check_items,
)

logger = logging.getLogger(__name__)


DEFAULT_CHECK_ITEM_CONCURRENCY = 1


def run_check(**params):
    """预处理完成后按需加载文本推理客户端。"""
    from app.models.client import run_check as send

    return send(**params)


class TaskRunner:
    def __init__(self, app):
        self.app = app
        registry_for(app)

    def run(self, task_id: int, claim_token: str | None = None):
        with self.app.app_context():
            db = get_db()
            task = db.execute(
                """
                SELECT *
                FROM tasks
                WHERE id = ?
                  AND (? IS NULL OR (status IN ('running', 'canceling') AND claim_token = ?))
                """,
                (task_id, claim_token, claim_token),
            ).fetchone()
            if task is None:
                return

            claim_token = claim_token or _task_claim_token(task)
            cancel_event = threading.Event()
            check_events = {}
            if task["cancel_requested"] or task["status"] == "canceling":
                cancel_event.set()
            cancel_stop, cancel_thread = _start_task_cancel_watcher(
                self.app,
                task_id,
                claim_token,
                cancel_event,
                check_events,
            )
            results = []
            try:
                initialize_activity(task_id, claim_token)
                logger.info(
                    "任务开始 task_id=%s owner=%s ip=%s file=%s model=%s/%s",
                    task_id,
                    task["owner_subject"]
                    if "owner_subject" in task.keys() and task["owner_subject"]
                    else f"ip:{task['ip']}",
                    task["ip"],
                    task["original_filename"],
                    task["provider_name"],
                    task["model_name"],
                )
                if cancel_event.is_set():
                    _mark_canceled(db, task_id, claim_token)
                    return
                check_snapshot(task)
                task_type = task["task_type"] or DOCUMENT_TASK_TYPE
                retry_check_codes = _stored_retry_check_codes(task)
                original_results = (
                    json_records(row_value(task, "result_json"))
                    if retry_check_codes is not None
                    else []
                )
                previous_by_code = {item.get("code"): item for item in original_results}
                retry_code_set = set(retry_check_codes or [])
                base_results = [
                    result
                    for result in original_results
                    if str(result.get("code") or "").strip() not in retry_code_set
                ]
                if retry_check_codes is not None:
                    logger.info(
                        "任务重试未完成检查项 task_id=%s checks=%s retained=%s",
                        task_id,
                        ",".join(retry_check_codes),
                        len(base_results),
                    )
                max_workers = max(
                    1,
                    get_int_setting(
                        "check_item_concurrency", DEFAULT_CHECK_ITEM_CONCURRENCY
                    ),
                )
                catalog = _task_check_items(db, task, task_type)
                check_items = _check_items_for_retry(catalog, retry_check_codes)
                if retry_check_codes is not None:
                    for item in check_items:
                        item["execution"] = (
                            previous_by_code.get(item["code"], {}).get("execution", 0)
                            + 1
                        )
                initialize_activity(task_id, claim_token, checks=check_items)
                preprocessing_started = time.monotonic()
                logger.info(
                    "任务预处理开始 task_id=%s file_type=%s", task_id, task["file_type"]
                )
                document_text, document_meta = _prepare_task_inputs(
                    self.app,
                    db,
                    task,
                    task_type,
                    claim_token,
                    cancel_event=cancel_event,
                )
                logger.info(
                    "任务预处理完成 task_id=%s duration_seconds=%.3f text_chars=%s",
                    task_id,
                    time.monotonic() - preprocessing_started,
                    len(document_text),
                )
                if cancel_event.is_set() or _cancel_requested(db, task_id, claim_token):
                    raise TaskCanceled
                if task_type == IMAGE_TASK_TYPE:
                    image_items = image_items_from_meta(document_meta)
                    page_image_items = image_items_from_meta(
                        document_meta, "page_images"
                    )
                    if not image_items and not page_image_items:
                        raise RuntimeError(
                            "未能从 PDF 中生成可检查页面截图或提取到可检查图片"
                        )
                    if not check_items:
                        raise RuntimeError("没有可执行的图片检查项")
                    from app.tasks.runtime.image_checks import (
                        _run_image_check_items_concurrently,
                    )

                    retry_results = _run_image_check_items_concurrently(
                        self.app,
                        task,
                        check_items,
                        image_items,
                        page_image_items,
                        document_text,
                        document_meta=document_meta,
                        max_workers=max_workers,
                        stream_trace_enabled=get_bool_setting(
                            "llm_stream_trace_enabled", False
                        ),
                        cancel_event=cancel_event,
                        base_results=base_results,
                    )
                elif task_type == VIDEO_TASK_TYPE:
                    frame_items = image_items_from_meta(document_meta, "frames")
                    if not frame_items:
                        raise RuntimeError("未能从视频中抽取到可检查画面")
                    if not check_items:
                        raise RuntimeError("没有可执行的视频检查项")
                    from app.tasks.runtime.video_checks import run_video_checks

                    retry_results = run_video_checks(
                        self.app,
                        task,
                        check_items,
                        frame_items,
                        document_text,
                        document_meta=document_meta,
                        stream_trace_enabled=get_bool_setting(
                            "llm_stream_trace_enabled", False
                        ),
                        cancel_event=cancel_event,
                        base_results=base_results,
                    )
                else:
                    if not check_items:
                        raise RuntimeError("没有可执行的检查项")
                    inputs = document_inputs(
                        task_type, document_text, document_meta, catalog
                    )
                    inputs.validate(check_items, task["max_input_chars"])
                    retry_results = _run_check_items_concurrently(
                        self.app,
                        task,
                        check_items,
                        document_text,
                        document_meta=document_meta,
                        inputs=inputs,
                        catalog_items=catalog,
                        prior_results=previous_by_code
                        if retry_check_codes is not None
                        else None,
                        max_workers=max_workers,
                        stream_trace_enabled=get_bool_setting(
                            "llm_stream_trace_enabled", False
                        ),
                        cancel_event=cancel_event,
                        check_events=check_events,
                        base_results=base_results,
                    )
                execution_states = (
                    task_activities([task_id]).get(task_id, {}).get("checks", {})
                )
                for result in retry_results:
                    execution = execution_states.get(result.get("code"), {}).get(
                        "execution", 0
                    )
                    if retry_check_codes is not None:
                        previous = previous_by_code.get(result.get("code"), {})
                        execution = max(execution, previous.get("execution", 0) + 1)
                    if execution:
                        result["execution"] = execution
                results = (
                    _merge_check_results(original_results, retry_results)
                    if retry_check_codes is not None
                    else retry_results
                )
                if cancel_event.is_set() or _cancel_requested(db, task_id, claim_token):
                    raise TaskCanceled

                initialize_activity(task_id, claim_token, phase="finalizing")
                canceled_results = [
                    result for result in results if result.get("canceled")
                ]
                failed_results = _failed_check_results(results)
                successful_results = [
                    result for result in results if not _check_result_failed(result)
                ]
                has_successful_rounds = any(
                    result.get("round_summary", {}).get("completed", 0)
                    for result in results
                )
                if (
                    failed_results
                    and not successful_results
                    and not has_successful_rounds
                ):
                    error = _failed_check_items_error(failed_results)
                    logger.warning(
                        "任务全部检查项失败 task_id=%s error=%s", task_id, error
                    )
                    _mark_failed(db, task_id, error, results, claim_token)
                    return

                final_status = (
                    "canceled"
                    if canceled_results and not successful_results
                    else "partial"
                    if failed_results or canceled_results
                    else "completed"
                )
                summary = _build_summary(results)
                error = (
                    _failed_check_items_error(failed_results)
                    if failed_results
                    else None
                )
                completed = db.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        progress = 100,
                        result_json = ?,
                        summary = ?,
                        error = ?,
                        api_key = NULL,
                        retry_check_codes_json = NULL,
                        claim_token = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?,
                        finished_at = ?
                    WHERE id = ? AND status = 'running' AND cancel_requested = 0
                      AND (? IS NULL OR claim_token = ?)
                    """,
                    (
                        final_status,
                        json.dumps(results, ensure_ascii=False),
                        summary,
                        error,
                        now_text(),
                        now_text(),
                        task_id,
                        claim_token,
                        claim_token,
                    ),
                )
                if completed.rowcount == 1:
                    db.execute(
                        "DELETE FROM task_live_results WHERE task_id = ?", (task_id,)
                    )
                db.commit()
                if completed.rowcount == 1:
                    if failed_results:
                        logger.warning(
                            "任务部分完成 task_id=%s succeeded=%s failed=%s",
                            task_id,
                            len(successful_results),
                            len(failed_results),
                        )
                    else:
                        logger.info(
                            "任务检查结束 task_id=%s status=%s checks=%s canceled=%s",
                            task_id,
                            final_status,
                            len(results),
                            len(canceled_results),
                        )
                else:
                    if cancel_event.is_set() or _cancel_requested(
                        db, task_id, claim_token
                    ):
                        _mark_canceled(db, task_id, claim_token)
                    else:
                        logger.warning(
                            "任务执行权已失效，忽略完成结果 task_id=%s", task_id
                        )
            except TaskCanceled:
                logger.info("任务取消 task_id=%s", task_id)
                _mark_canceled(db, task_id, claim_token)
            except (DocumentReadError, LLMError, RuntimeError) as exc:
                if _cancel_requested(db, task_id, claim_token):
                    logger.info("任务取消 task_id=%s", task_id)
                    _mark_canceled(db, task_id, claim_token)
                else:
                    logger.warning("任务失败 task_id=%s error=%s", task_id, exc)
                    _mark_failed(db, task_id, str(exc), results, claim_token)
            except Exception as exc:
                if _cancel_requested(db, task_id, claim_token):
                    logger.info("任务取消 task_id=%s", task_id)
                    _mark_canceled(db, task_id, claim_token)
                else:
                    logger.exception("任务执行异常 task_id=%s", task_id)
                    _mark_failed(
                        db, task_id, f"任务执行异常：{exc}", results, claim_token
                    )
            finally:
                if cancel_stop is not None:
                    cancel_stop.set()
                if cancel_thread is not None:
                    cancel_thread.join(timeout=2)
                clear_activity(task_id, claim_token)


def _run_check_items_concurrently(
    app,
    task,
    check_items: list[dict],
    document_text: str,
    *,
    document_meta: dict | None = None,
    inputs: DocumentInputs | None = None,
    catalog_items: list[dict] | None = None,
    prior_results: dict[str, dict] | None = None,
    max_workers: int,
    stream_trace_enabled: bool,
    cancel_event: threading.Event | None = None,
    base_results: list[dict] | None = None,
    check_events: dict[str, CheckCancelEvent] | None = None,
) -> list[dict]:
    task_id = task["id"]
    claim_token = _task_claim_token(task)
    snapshots = TaskSnapshots(app, task, check_items, base_results)
    previous_by_code = (
        dict(prior_results)
        if prior_results is not None
        else {
            result.get("code"): result
            for result in json_records(row_value(task, "result_json"))
        }
    )
    cancel_event = cancel_event or threading.Event()
    initialize_activity(task_id, claim_token, phase="checking", checks=check_items)
    own_cancel_watcher = check_events is None
    if check_events is None:
        check_events = {}
    initial_states = task_activities([task_id]).get(task_id, {}).get("checks", {})
    check_events.update(
        {
            item["code"]: CheckCancelEvent(
                initial_states.get(item["code"], {}).get("execution", 0)
            )
            for item in check_items
        }
    )
    task_type = row_value(task, "task_type") or DOCUMENT_TASK_TYPE
    if catalog_items is None:
        catalog_items = _task_check_items(get_db(), task, task_type)
    catalog = {item["code"]: item for item in catalog_items}
    catalog.update({item["code"]: item for item in check_items})

    if inputs is None:
        inputs = document_inputs(
            task_type, document_text, document_meta, catalog.values()
        )
    from app.tasks.runtime.document_checks import CheckExecution, DocumentChecks

    checks = DocumentChecks(
        app,
        task,
        inputs,
        document_text,
        document_meta,
        snapshots=snapshots,
        cancel_event=cancel_event,
        stream_trace_enabled=stream_trace_enabled,
        model_request=run_check,
    )
    executor = ThreadPoolExecutor(
        max_workers=max(1, max_workers),
        thread_name_prefix=f"task-check-{task_id}",
    )
    futures = {}

    def submit(index, item):
        code = item["code"]
        execution = CheckExecution(
            checks, item, check_events[code], previous_by_code.get(code)
        )
        futures[executor.submit(execution.run, index)] = execution

    cancel_stop = cancel_thread = None
    try:
        snapshots.start()
        if own_cancel_watcher:
            cancel_stop, cancel_thread = _start_task_cancel_watcher(
                app, task_id, claim_token, cancel_event, check_events
            )
        for index, item in enumerate(check_items, start=1):
            submit(index, item)
        while True:
            states = task_activities([task_id]).get(task_id, {}).get("checks", {})
            for future, execution in list(futures.items()):
                state = states.get(execution.code, {})
                if state.get("phase") == "canceled" and future.cancel():
                    # 队列中的已取消项由调度线程收尾，释放后即可接收该项重试。
                    execution.fail("", canceled=True)
                    del futures[future]
            if futures:
                done, _ = wait(futures, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
                    del futures[future]
            checks.ensure_active()
            retries = take_check_retries(
                task_id, claim_token, {run.code for run in futures.values()}
            )
            if retries is None:
                raise TaskCanceled
            if not futures and not retries:
                break
            for retry in retries:
                code = retry["code"]
                item = catalog[code]
                previous = snapshots.retry(item)
                if previous is not None:
                    previous_by_code[code] = previous
                check_events[code] = CheckCancelEvent(retry["execution"])
                snapshots.save(get_db(), f"等待重新执行：{item['name']}。")
                submit(check_items.index(item) + 1, item)
        ordered = snapshots.ordered()
        if len(ordered) != snapshots.total:
            raise RuntimeError("部分检查项未完成")
        return ordered
    except Exception:
        cancel_event.set()
        for event in check_events.values():
            event.set()
        for future in futures:
            future.cancel()
        raise
    finally:
        if cancel_stop is not None:
            cancel_stop.set()
        if cancel_thread is not None:
            cancel_thread.join(timeout=2)
        snapshots.close()
        executor.shutdown(wait=True, cancel_futures=True)
