import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.contracts.records import row_value
from app.infrastructure.network import outbound_network_config
from app.models.document_input import validate_model_input
from app.models.prompt_templates import MULTIMODAL_OUTPUT_CONTRACT_MULTI_CHECK
from app.persistence.connection import get_db
from app.tasks.activity import (
    finish_check_activity,
    initialize_activity,
    task_activities,
    update_check_activity,
)
from app.tasks.files import _image_folder
from app.tasks.model_output import ModelOutputRecorder
from app.tasks.runtime.common import (
    STREAM_SNAPSHOT_INTERVAL_SECONDS,
    STREAM_SNAPSHOT_MIN_CHAR_GROWTH,
    _issue_output_limit,
)
from app.tasks.runtime.image_evidence import coverage, image_report, resource_inputs
from app.tasks.runtime.multimodal_common import (
    _check_item_groups,
    _document_text_for_image_batch,
    _format_multimodal_image_check_result,
    _image_batches,
    _image_check_batch_size,
    _multimodal_image_inputs,
    _split_checkable_image_items,
)
from app.tasks.runtime.multimodal_protocol import (
    _format_combined_json_result,
    _run_combined_multimodal_check_with_repair,
    _split_combined_check_output,
    _unresolved_check_codes,
)
from app.tasks.runtime.snapshots import TaskSnapshots
from app.tasks.runtime.state import (
    TaskCanceled,
    _cancel_requested,
    _task_claim_token,
    _task_flag,
)

logger = logging.getLogger(__name__)


IMAGE_PAGE_CHECK_CODES = {
    "image-text-correspondence",
    "image-ui-step-consistency",
    "image-figure-table-title-standard",
    "image-integrity-clarity",
}

IMAGE_RESOURCE_CHECK_CODES = {
    "image-small-language-text",
    "image-device-installation",
    "image-wiring",
    "image-drawing-standard",
}

IMAGE_CHECK_TARGET_LABELS = {
    "page": "页面级检查",
    "resource": "图片资源检查",
}


def _run_image_check_items_concurrently(
    app,
    task,
    check_items: list[dict],
    image_items: list[dict],
    page_image_items: list[dict],
    document_text: str,
    *,
    document_meta: dict | None,
    max_workers: int,
    stream_trace_enabled: bool,
    cancel_event: threading.Event | None = None,
    base_results: list[dict] | None = None,
) -> list[dict]:
    task_id = task["id"]
    output_recorder = ModelOutputRecorder(app, task_id)
    claim_token = _task_claim_token(task)
    total = len(check_items)
    initialize_activity(task_id, claim_token, phase="checking", checks=check_items)
    output_executions = {
        code: state.get("execution", 0)
        for code, state in task_activities([task_id])
        .get(task_id, {})
        .get("checks", {})
        .items()
    }
    groups = _image_check_groups(
        check_items, image_items, page_image_items, document_meta or {}
    )
    if not groups:
        raise RuntimeError("没有可检查的 PDF 页面截图或图片资源")
    total_units = max(1, sum(max(1, len(group["batches"])) for group in groups))
    completed_units = 0
    snapshots = TaskSnapshots(app, task, check_items, base_results)
    incomplete_codes: set[str] = set()
    cancel_event = cancel_event or threading.Event()

    def current_progress() -> int:
        with snapshots.lock:
            units = completed_units
        return 5 + int(units / total_units * 85)

    def mark_unit_completed() -> int:
        nonlocal completed_units
        with snapshots.lock:
            completed_units += 1
            return 5 + int(completed_units / total_units * 85)

    issue_output_limit = _issue_output_limit()

    def run_group(group_index: int, group: dict):
        with app.app_context():
            db = get_db()

            def ensure_active():
                if cancel_event.is_set() or _cancel_requested(db, task_id, claim_token):
                    raise TaskCanceled

            ensure_active()

            items = group["items"]
            batches = group["batches"]
            batch_count = len(batches)
            skipped_images = group["skipped_images"]
            manual_notes = group["manual_notes"]
            target_label = group["label"]
            logger.info(
                "任务图文联合检查组开始 task_id=%s target=%s group=%s/%s checks=%s images=%s skipped_images=%s batches=%s",
                task_id,
                target_label,
                group_index,
                len(groups),
                len(items),
                len(group["checkable_images"]),
                len(skipped_images),
                batch_count,
            )
            batch_results_by_code = {item["code"]: [] for item in items}
            last_stream_write = 0.0
            last_stream_chars = 0

            def save_partial(
                current_batch: dict | None,
                content: str,
                summary: str,
                *,
                force: bool = False,
            ):
                nonlocal last_stream_write, last_stream_chars
                content = content.strip()
                now = time.monotonic()
                if not force and content and last_stream_write:
                    if now - last_stream_write < STREAM_SNAPSHOT_INTERVAL_SECONDS:
                        return
                    if (
                        abs(len(content) - last_stream_chars)
                        < STREAM_SNAPSHOT_MIN_CHAR_GROWTH
                    ):
                        return
                if cancel_event.is_set() or _cancel_requested(db, task_id, claim_token):
                    raise TaskCanceled

                with snapshots.lock:
                    sections = (
                        _split_combined_check_output(content, items, fill_missing=False)
                        if content
                        else {}
                    )
                    for item in items:
                        item_content = sections.get(item["code"], "")
                        result_text = _format_multimodal_image_check_result(
                            batch_results_by_code[item["code"]],
                            current_batch=current_batch if item_content else None,
                            current_content=item_content,
                            skipped_images=skipped_images,
                            manual_notes=manual_notes,
                        )
                        if result_text:
                            snapshots.partial[item["code"]] = {
                                "code": item["code"],
                                "name": item["name"],
                                "result": result_text,
                                "image_coverage": coverage(
                                    group, batch_results_by_code[item["code"]]
                                ),
                            }
                            finished = batch_results_by_code[item["code"]]
                            if finished and not item_content:
                                snapshots.partial[item["code"]]["structured_report"] = (
                                    image_report(finished, manual_notes)
                                )
                        elif not batch_results_by_code[item["code"]]:
                            snapshots.partial.pop(item["code"], None)

                last_stream_write = now
                last_stream_chars = len(content)
                snapshots.save(db, summary, current_progress())

            network = outbound_network_config()
            image_folder = _image_folder(app)
            if not batches:
                progress = mark_unit_completed()
                with snapshots.lock:
                    for item in items:
                        snapshots.completed[item["code"]] = {
                            "code": item["code"],
                            "name": item["name"],
                            "image_coverage": coverage(group, []),
                            "result": _format_multimodal_image_check_result(
                                [],
                                skipped_images=skipped_images,
                                manual_notes=manual_notes,
                            ),
                        }
                        snapshots.partial.pop(item["code"], None)
                    completed_count = len(snapshots.completed)
                snapshots.save(
                    db,
                    f"已完成 {completed_count}/{total} 个图片检查项，继续检查中。",
                    progress,
                )
                logger.info(
                    "任务图文联合检查组跳过 task_id=%s target=%s skipped_images=%s",
                    task_id,
                    target_label,
                    len(skipped_images),
                )
                return

            for batch_index, batch in enumerate(batches, start=1):
                if cancel_event.is_set() or _cancel_requested(db, task_id, claim_token):
                    raise TaskCanceled
                multimodal_images = _multimodal_image_inputs(image_folder, batch)
                batch_document_text = _document_text_for_image_batch(
                    document_text, batch
                )
                validate_model_input(
                    batch_document_text, task["max_input_chars"], "图片检查批次上下文"
                )
                current_batch = {
                    "batch_index": batch_index,
                    "batch_count": batch_count,
                    "images": batch,
                    "target_label": target_label,
                    "target_kind": group["target_kind"],
                }

                sections = _run_combined_multimodal_check_with_repair(
                    app,
                    check_items=items,
                    prompt_builder=lambda selected_items: _combined_image_check_prompt(
                        selected_items,
                        group["target_kind"],
                        target_label,
                    ),
                    check_name=f"{target_label}合并检查",
                    error_label=target_label,
                    preserve_structured=True,
                    run_kwargs={
                        "api_base": task["api_base"],
                        "api_key": task["api_key"],
                        "proxy_mode": network["proxy_mode"],
                        "proxy": network["proxy"],
                        "ssl_verify": network["ssl_verify"],
                        "request_timeout": task["request_timeout"],
                        "model_name": task["model_name"],
                        "reasoning_effort": row_value(task, "reasoning_effort"),
                        "force_disable_thinking": _task_flag(
                            task, "force_disable_thinking"
                        ),
                        "document_text": batch_document_text,
                        "image_items": multimodal_images,
                        "batch_index": batch_index,
                        "batch_count": batch_count,
                        "issue_output_limit": issue_output_limit,
                        "output_contract": MULTIMODAL_OUTPUT_CONTRACT_MULTI_CHECK,
                        "on_content": lambda content, current=current_batch: (
                            save_partial(
                                current,
                                content,
                                f"正在进行{target_label}：批次 {current['batch_index']}/{current['batch_count']}",
                            )
                        ),
                        "task_id": task_id,
                        "stream_trace_enabled": stream_trace_enabled,
                        "on_output": output_recorder.for_checks(
                            [item["code"] for item in items],
                            f"{target_label} · 批次 {batch_index}/{batch_count}",
                            executions=output_executions,
                        ),
                        "on_activity": lambda phase, attempt: update_check_activity(
                            task_id,
                            claim_token,
                            [item["code"] for item in items],
                            phase,
                            attempt,
                        ),
                        "cancel_event": cancel_event,
                        "check_canceled": ensure_active,
                    },
                )
                with snapshots.lock:
                    incomplete_codes.update(_unresolved_check_codes(sections, items))
                for item in items:
                    section = sections[item["code"]]
                    batch_results_by_code[item["code"]].append(
                        {
                            **current_batch,
                            "incomplete": bool(section.get("incomplete")),
                            "report": section,
                            "content": section.get("_legacy")
                            or _format_combined_json_result(item, section),
                        }
                    )
                mark_unit_completed()
                save_partial(
                    None,
                    "",
                    f"已完成 {target_label}：{batch_index}/{batch_count} 个图文批次",
                    force=True,
                )

            with snapshots.lock:
                for item in items:
                    snapshots.completed[item["code"]] = {
                        "code": item["code"],
                        "name": item["name"],
                        "image_coverage": coverage(
                            group, batch_results_by_code[item["code"]]
                        ),
                        "structured_report": image_report(
                            batch_results_by_code[item["code"]], manual_notes
                        ),
                        "result": _format_multimodal_image_check_result(
                            batch_results_by_code[item["code"]],
                            skipped_images=skipped_images,
                            manual_notes=manual_notes,
                        ),
                    }
                    if item["code"] in incomplete_codes:
                        snapshots.completed[item["code"]]["error"] = (
                            "补偿后仍有图片批次缺少此检查项的结果。"
                        )
                    snapshots.partial.pop(item["code"], None)
                completed_count = len(snapshots.completed)
            snapshots.save(
                db,
                f"已完成 {completed_count}/{total} 个图片检查项，继续检查中。",
                current_progress(),
            )
            for item in items:
                finish_check_activity(
                    task_id,
                    claim_token,
                    item["code"],
                    failed=item["code"] in incomplete_codes,
                )
            logger.info(
                "任务图文联合检查组完成 task_id=%s target=%s checks=%s images=%s skipped_images=%s batches=%s",
                task_id,
                target_label,
                len(items),
                len(group["checkable_images"]),
                len(skipped_images),
                batch_count,
            )
            return

    executor = ThreadPoolExecutor(
        max_workers=max(1, min(max_workers, len(groups))),
        thread_name_prefix=f"task-image-check-{task_id}",
    )
    futures = []
    try:
        snapshots.start()
        futures = [
            executor.submit(run_group, index, group)
            for index, group in enumerate(groups, start=1)
        ]
        for future in as_completed(futures):
            future.result()
        ordered = snapshots.ordered()
        if len(ordered) != total:
            raise RuntimeError("部分图文检查项未完成")
        if incomplete_codes:
            raise RuntimeError(
                f"部分图片检查项补偿后仍未返回有效结果：{','.join(sorted(incomplete_codes))}"
            )
        return ordered
    except Exception:
        cancel_event.set()
        for future in futures:
            future.cancel()
        raise
    finally:
        snapshots.close()
        executor.shutdown(wait=True, cancel_futures=True)


def _image_check_groups(
    check_items: list[dict],
    image_items: list[dict],
    page_image_items: list[dict],
    document_meta: dict,
) -> list[dict]:
    items_by_target = {"page": [], "resource": []}
    for item in check_items:
        items_by_target[_image_check_target(item)].append(item)

    groups = []
    for target_kind in ("page", "resource"):
        items = items_by_target[target_kind]
        if not items:
            continue
        if target_kind == "resource":
            checkable_images, skipped_images, fallback_used, details = resource_inputs(
                image_items, page_image_items
            )
        else:
            fallback_used = not page_image_items and bool(image_items)
            checkable_images, skipped_images = _split_checkable_image_items(
                page_image_items or image_items
            )
            details = {}
        details["skipped_ids"] = [i["id"] for i in skipped_images]
        manual_notes = _image_check_manual_notes(
            target_kind, document_meta, fallback_used
        )
        for item_group in _check_item_groups(items):
            groups.append(
                {
                    "target_kind": target_kind,
                    "details": details,
                    "label": IMAGE_CHECK_TARGET_LABELS[target_kind],
                    "items": item_group,
                    "checkable_images": checkable_images,
                    "skipped_images": skipped_images,
                    "manual_notes": manual_notes,
                    "batches": _image_batches(
                        checkable_images, _image_check_batch_size()
                    ),
                }
            )
    return groups


def _image_check_target(item: dict) -> str:
    code = str(item.get("code") or "")
    if code in IMAGE_RESOURCE_CHECK_CODES:
        return "resource"
    if code in IMAGE_PAGE_CHECK_CODES:
        return "page"
    return "page"


def _image_check_manual_notes(
    target_kind: str, document_meta: dict, fallback_used: bool
) -> list[str]:
    notes = []
    if target_kind == "page":
        selection = (
            document_meta.get("page_selection")
            if isinstance(document_meta, dict)
            else None
        )
        if isinstance(selection, dict) and int(selection.get("omitted_pages") or 0) > 0:
            notes.append(
                "PDF 共 {total} 页，本次页面级检查按长文档策略选取 {selected} 页，未覆盖 {omitted} 页；"
                "未覆盖页需要人工抽查或调高 image_page_check_max_pages 后重跑。".format(
                    total=selection.get("total_pages", "-"),
                    selected=len(selection.get("selected_pages") or []),
                    omitted=selection.get("omitted_pages", "-"),
                )
            )
    if target_kind == "resource":
        image_error = (
            str(document_meta.get("image_extraction_error") or "").strip()
            if isinstance(document_meta, dict)
            else ""
        )
        if image_error:
            notes.append(
                f"PDF 内嵌图片提取异常，图片资源类检查可能未覆盖全部原始图片：{image_error}"
            )
    if fallback_used:
        notes.append(
            "当前检查对象缺少首选图片源，已回退使用另一类 PDF 图像；细节判断需要人工确认。"
        )
    return notes


def _combined_image_check_prompt(
    check_items: list[dict], target_kind: str, target_label: str
) -> str:
    target_instruction = (
        "本组检查对象是 PDF 整页截图。请重点观察页面中的正文、图、表、标题、页眉页脚、遮挡、裁切、版式和上下文对应关系。"
        if target_kind == "page"
        else "本组检查对象是 PDF 内嵌图片资源和补充的整页截图。请重点观察图中的文字、接线、矢量图形、标注和可读性。"
    )
    item_blocks = []
    for item in check_items:
        item_blocks.append(
            f"- code: {item['code']}\n"
            f"  name: {item['name']}\n"
            f"  专项要求: {str(item.get('prompt') or '').strip()}"
        )
    return (
        f"本次执行{target_label}，一次请求中合并 {len(check_items)} 个检查项。请对每个检查项独立判断，"
        "不要把其他检查项的结论混入当前检查项。\n\n"
        f"{target_instruction}\n\n"
        "定位要求：location 填写 PDF 页码和本批图片的实际位置标识，例如第12页（page012-image002 或 page012-screenshot），请逐图定位。\n"
        "汇总约束：status=issue 只放已确认异常；证据不足放 status=suggestion；正常、未发现、符合、一致、清晰、完整等结论不得标记为 issue。\n"
        "证据约束：只能依据本次提供的 PDF 页面/图片和文档上下文；看不清、证据不足、跨页缺上下文时放入“需人工确认”，不要编造不可见内容。\n\n"
        "完整性要求：results 必须包含下列每个 code，且每个 code 只出现一次。\n\n"
        "检查项定义：\n"
        f"{chr(10).join(item_blocks)}"
    )
