import logging
import os
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from app.contracts.task_types import document_groups_from_meta
from app.documents.images import (
    default_image_folder,
    image_items_from_meta,
    image_path_from_item,
)
from app.infrastructure.files import describe_failures, remove_file
from app.infrastructure.files import (
    remove_empty_directory as cleanup_remove_empty_directory,
)
from app.persistence.connection import close_db, get_db, now_text
from app.persistence.settings import get_int_setting
from app.tasks.files import TaskFilesBusy, task_file_guard
from app.tasks.model_output import model_output_path

logger = logging.getLogger(__name__)


DEFAULT_TASK_FILE_RETENTION_DAYS = 0
TASK_FILE_CLEANUP_BATCH_SIZE = 100
TASK_FILE_CACHE_SNAPSHOT_TTL_SECONDS = 15
TASK_FILE_CACHE_WAIT_SECONDS = 5
_TASK_FILE_CACHE_STATE_INIT_LOCK = threading.Lock()


class TaskArtifactCleanupError(RuntimeError):
    pass


def _task_value(task, key: str):
    if hasattr(task, "keys") and key in task.keys():
        return task[key]
    if isinstance(task, dict):
        return task.get(key)
    return None


def _task_image_folder(app) -> Path:
    configured = app.config.get("IMAGE_FOLDER")
    if configured:
        return Path(configured)
    return default_image_folder(app.config["UPLOAD_FOLDER"])


def cleanup_expired_task_files(app) -> int:
    retention_days = _task_file_retention_days()
    if retention_days <= 0 or retention_days >= datetime.now().toordinal():
        return 0

    cutoff = (datetime.now() - timedelta(days=retention_days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    db = get_db()
    ids = [
        row["id"]
        for row in db.execute(
            """
            SELECT id
            FROM tasks
            WHERE status IN ('completed', 'partial', 'failed', 'canceled')
              AND source_files_cleaned_at IS NULL
              AND COALESCE(finished_at, updated_at, created_at) < ?
            ORDER BY COALESCE(finished_at, updated_at, created_at) ASC, id ASC
            LIMIT ?
            """,
            (cutoff, TASK_FILE_CLEANUP_BATCH_SIZE),
        )
    ]
    return len(_cleanup_tasks(app, ids, cutoff=cutoff)["cleaned_ids"])


@dataclass
class _SnapshotCache:
    lock: threading.Lock = field(default_factory=threading.Lock)
    snapshot: dict | None = None
    cached_at: float = 0.0
    generation: int = 0
    building: Future | None = None


def _task_file_cache_state(app) -> _SnapshotCache:
    with _TASK_FILE_CACHE_STATE_INIT_LOCK:
        state = app.extensions.get("task_file_cache_snapshot")
        if state is None:
            state = app.extensions["task_file_cache_snapshot"] = _SnapshotCache()
        return state


def _invalidate_task_file_cache_snapshot(app) -> None:
    state = _task_file_cache_state(app)
    with state.lock:
        state.snapshot = None
        state.generation += 1


def _copy_snapshot(snapshot: dict) -> dict:
    return {**snapshot, "items": [dict(row) for row in snapshot["items"]]}


def task_file_cache_snapshot(app, *, force: bool = False) -> dict:
    """同步调用加入同一轮后台统计，等待超时时交给页面轮询。"""
    deadline = time.monotonic() + TASK_FILE_CACHE_WAIT_SECONDS
    while True:
        snapshot, pending = _snapshot_or_refresh(app, force=force)
        if snapshot is None:
            snapshot = pending.result(timeout=max(0.0, deadline - time.monotonic()))
        if snapshot is not None:
            return _copy_snapshot(snapshot)
        if time.monotonic() >= deadline:
            raise TimeoutError("文件统计正在刷新")
        force = False


def task_file_cache_snapshot_async(app) -> tuple[dict, bool]:
    """后台查询只读取已发布的快照。"""
    snapshot, _ = _snapshot_or_refresh(app)
    if snapshot is None:
        return _empty_task_file_cache_snapshot(), False
    return _copy_snapshot(snapshot), True


def _snapshot_or_refresh(app, *, force=False):
    state = _task_file_cache_state(app)
    with state.lock:
        if (
            not force
            and state.snapshot is not None
            and time.monotonic() - state.cached_at
            < TASK_FILE_CACHE_SNAPSHOT_TTL_SECONDS
        ):
            return state.snapshot, None
        if state.building is not None:
            return None, state.building
        generation = state.generation
        pending = state.building = Future()

    def refresh():
        try:
            with app.app_context():
                try:
                    snapshot = _build_task_file_cache_snapshot(app)
                finally:
                    close_db()
        except Exception as exc:
            with state.lock:
                state.building = None
            pending.set_exception(exc)
            logger.exception("后台生成任务文件缓存快照失败")
            return
        with state.lock:
            state.building = None
            if state.generation == generation:
                state.snapshot = snapshot
                state.cached_at = time.monotonic()
            else:
                snapshot = None
        pending.set_result(snapshot)

    try:
        threading.Thread(
            target=refresh, daemon=True, name="task-file-cache-snapshot"
        ).start()
    except Exception as exc:
        with state.lock:
            state.building = None
        pending.set_exception(exc)
        raise
    return None, pending


def _empty_task_file_cache_snapshot() -> dict:
    return {
        "generated_at": now_text(),
        "total_size_bytes": 0,
        "upload_size_bytes": 0,
        "generated_size_bytes": 0,
        "cleanable_size_bytes": 0,
        "cleanable_count": 0,
        "items": [],
    }


def _build_task_file_cache_snapshot(app) -> dict:
    db = get_db()
    file_index, upload_size_bytes, generated_size_bytes = _task_file_cache_file_index(
        app
    )
    tasks = db.execute(
        """
        SELECT id, task_type, original_filename, stored_filename, document_meta_json,
               created_at, updated_at, finished_at
        FROM tasks
        WHERE status IN ('completed', 'partial', 'failed', 'canceled')
          AND source_files_cleaned_at IS NULL
        """
    )
    items = []
    for task in tasks:
        size_bytes, file_count = _task_artifact_usage(app, task, file_index=file_index)
        if file_count <= 0:
            continue
        finished_at = task["finished_at"] or task["updated_at"] or task["created_at"]
        items.append(
            {
                "id": int(task["id"]),
                "task_type": task["task_type"],
                "original_filename": task["original_filename"],
                "document_meta_json": task["document_meta_json"],
                "finished_at": finished_at,
                "size_bytes": size_bytes,
                "file_count": file_count,
            }
        )
    items.sort(key=lambda item: (item["finished_at"], item["size_bytes"], item["id"]))

    return {
        "generated_at": now_text(),
        "total_size_bytes": upload_size_bytes + generated_size_bytes,
        "upload_size_bytes": upload_size_bytes,
        "generated_size_bytes": generated_size_bytes,
        "cleanable_size_bytes": sum(item["size_bytes"] for item in items),
        "cleanable_count": len(items),
        "items": items,
    }


def _task_file_cache_file_index(app) -> tuple[dict[str, int], int, int]:
    index: dict[str, int] = {}
    totals = []
    for root in (Path(app.config["UPLOAD_FOLDER"]), _task_image_folder(app)):
        total = 0
        for path, size_bytes in _iter_regular_files(root):
            index[_artifact_path_key(path)] = size_bytes
            total += size_bytes
        totals.append(total)
    return index, totals[0], totals[1]


def _iter_regular_files(root: Path):
    """递归遍历常规文件，避免 Path.rglob 对大量文件反复创建对象。"""

    if not root.is_dir():
        return
    pending = [os.fspath(root)]
    while pending:
        current = pending.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_file(follow_symlinks=False):
                        yield (
                            Path(entry.path),
                            int(entry.stat(follow_symlinks=False).st_size),
                        )
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                except OSError:
                    continue


def _artifact_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def cleanup_task_file_cache(app, task_ids: list[int]) -> dict:
    normalized_ids = []
    for value in task_ids:
        try:
            task_id = int(value)
        except (TypeError, ValueError):
            continue
        if task_id > 0 and task_id not in normalized_ids:
            normalized_ids.append(task_id)

    return _cleanup_tasks(app, normalized_ids)


def _cleanup_tasks(app, task_ids, *, cutoff=None):
    result = {"cleaned_ids": [], "freed_size_bytes": 0, "failed": [], "skipped_ids": []}
    for task_id in task_ids:
        try:
            with task_file_guard(task_id):
                size = _clean_finished_task(app, task_id, cutoff)
        except TaskFilesBusy:
            result["skipped_ids"].append(task_id)
        except TaskArtifactCleanupError as exc:
            logger.warning("任务文件清理跳过 task_id=%s error=%s", task_id, exc)
            result["failed"].append({"id": task_id, "error": str(exc)})
        except Exception:
            logger.exception("任务文件清理失败 task_id=%s", task_id)
            result["failed"].append({"id": task_id, "error": "清理失败，请稍后重试。"})
        else:
            if size is None:
                result["skipped_ids"].append(task_id)
            else:
                result["cleaned_ids"].append(task_id)
                result["freed_size_bytes"] += size
    if result["cleaned_ids"]:
        _invalidate_task_file_cache_snapshot(app)
        logger.info(
            "任务文件清理完成 cleaned=%s cutoff=%s", len(result["cleaned_ids"]), cutoff
        )
    return result


def _clean_finished_task(app, task_id, cutoff):
    """持有任务文件锁时核对最新状态，文件操作完成后短事务更新记录。"""
    db = get_db()
    task = db.execute(
        """
        SELECT id, stored_filename, document_meta_json FROM tasks
        WHERE id = ? AND status IN ('completed', 'partial', 'failed', 'canceled')
          AND source_files_cleaned_at IS NULL
          AND (? IS NULL OR COALESCE(finished_at, updated_at, created_at) < ?)
        """,
        (task_id, cutoff, cutoff),
    ).fetchone()
    if task is None:
        return None
    size = _task_artifact_usage(app, task)[0] if cutoff is None else 0
    _remove_task_artifacts(app, task)
    with db:
        db.execute(
            "UPDATE tasks SET document_text = NULL, source_files_cleaned_at = ? WHERE id = ?",
            (now_text(), task_id),
        )
    return size


def _task_file_retention_days() -> int:
    return max(
        0, get_int_setting("task_file_retention_days", DEFAULT_TASK_FILE_RETENTION_DAYS)
    )


def _remove_task_artifacts(app, task):
    upload_root = Path(app.config["UPLOAD_FOLDER"])
    image_root = _task_image_folder(app)
    paths = _task_artifact_paths(app, task)
    image_dirs = {
        path.parent
        for path in paths
        if path.parent.resolve() != image_root.resolve()
        and _path_is_relative_to(path.parent, image_root)
    }
    failures = []
    for path in paths:
        if not (
            _path_is_relative_to(path, upload_root)
            or _path_is_relative_to(path, image_root)
        ):
            logger.warning(
                "跳过不在运行目录内的任务文件 task_id=%s path=%s", task["id"], path
            )
            continue
        if path.exists() and path.is_file():
            ok, error = remove_file(path)
            if not ok:
                failures.append((path, error))
    for image_dir in sorted(
        image_dirs, key=lambda value: len(value.parts), reverse=True
    ):
        _remove_empty_directory(image_dir)
    if failures:
        raise TaskArtifactCleanupError(
            f"任务文件正被其他程序使用，暂时无法清理：{describe_failures(failures)}。"
            "请关闭正在下载、预览或扫描该文件的程序后稍后重试。"
        )


def _task_artifact_paths(app, task) -> list[Path]:
    upload_root = Path(app.config["UPLOAD_FOLDER"])
    image_root = _task_image_folder(app)
    raw_meta = _task_value(task, "document_meta_json")
    paths = [model_output_path(app, task["id"])]
    groups = document_groups_from_meta(raw_meta)
    if groups:
        for group in groups:
            for file_info in group["files"]:
                stored_filename = Path(str(file_info.get("stored_filename") or "")).name
                if stored_filename:
                    paths.append(upload_root / stored_filename)
    else:
        stored_filename = Path(str(_task_value(task, "stored_filename") or "")).name
        if stored_filename:
            paths.append(upload_root / stored_filename)

    for image in image_items_from_meta(raw_meta):
        image_path = image_path_from_item(image_root, image)
        if image_path is not None:
            paths.append(image_path)
    for image in image_items_from_meta(raw_meta, "page_images"):
        image_path = image_path_from_item(image_root, image)
        if image_path is not None:
            paths.append(image_path)
    for image in image_items_from_meta(raw_meta, "frames"):
        image_path = image_path_from_item(image_root, image)
        if image_path is not None:
            paths.append(image_path)
    return _dedupe_paths(paths)


def _task_artifact_usage(
    app, task, *, file_index: dict[str, int] | None = None
) -> tuple[int, int]:
    upload_root = Path(app.config["UPLOAD_FOLDER"])
    image_root = _task_image_folder(app)
    size_bytes = 0
    file_count = 0
    for path in _task_artifact_paths(app, task):
        if not (
            _path_is_relative_to(path, upload_root)
            or _path_is_relative_to(path, image_root)
        ):
            continue
        if file_index is not None:
            artifact_size = file_index.get(_artifact_path_key(path))
            if artifact_size is None:
                continue
            size_bytes += artifact_size
            file_count += 1
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            size_bytes += path.stat().st_size
            file_count += 1
        except OSError:
            continue
    return size_bytes, file_count


def _directory_file_size(root: Path) -> int:
    return sum(size_bytes for _, size_bytes in _iter_regular_files(Path(root)))


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    result = []
    seen = set()
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def _path_is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _remove_empty_directory(path: Path):
    return cleanup_remove_empty_directory(path)
