import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.contracts.task_types import (
    CONSISTENCY_MAX_DATA_FILES,
    CONSISTENCY_MAX_MATERIAL_FILES,
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
    document_groups_from_meta,
)
from app.documents.extraction import allowed_file, extension_of
from app.documents.skill_packages import skill_metadata
from app.documents.videos import allowed_video_file
from app.identity.models import UserIdentity
from app.models.service import _find_enabled_model
from app.persistence.check_item_pool import LOCAL_CHECK_CODES
from app.persistence.check_profiles import check_profile_snapshot
from app.persistence.connection import get_db, now_text
from app.persistence.settings import document_check_round_settings
from app.tasks.files import (
    _clean_upload_filename,
    _remove_uploaded_files,
    _save_uploaded_file,
    _upload_destination,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskSubmission:
    """任务提交所需的文件、检查项和模型快照选择参数。"""

    files: dict[str, list]
    check_ids: list[int]
    model_id: str
    submission_token: str = ""
    check_rounds: str | int | None = None
    profile_id: str = "default"

    def first_file(self, name: str):
        values = self.files.get(name, [])
        return values[0] if values else None

    def uploads(self, name: str) -> list:
        return [
            upload for upload in self.files.get(name, []) if upload and upload.filename
        ]


@dataclass(frozen=True)
class SubmissionResult:
    task_type: str
    messages: list[tuple[str, str]]


SUBMISSION_TOKEN_RE = re.compile(r"[0-9a-f]{32}")


def _row_value(row, key: str, default=None):
    if row is None:
        return default
    if hasattr(row, "keys") and key in row.keys():
        return row[key]
    if isinstance(row, dict):
        return row.get(key, default)
    return default


def _consistency_task_title(task, include_all: bool = False) -> str:
    groups = document_groups_from_meta(_row_value(task, "document_meta_json"))
    title = _consistency_title_from_groups(groups, include_all=include_all)
    if title:
        return title
    return str(
        _row_value(task, "original_filename", "多文档对照检查") or "多文档对照检查"
    )


def _consistency_title_from_groups(
    groups: list[dict], *, include_all: bool = False
) -> str:
    parts = []
    for group in groups:
        names = [
            Path(str(file_info.get("original_filename") or "")).name.strip()
            for file_info in group.get("files", [])
        ]
        names = [name for name in names if name]
        if not names:
            continue
        label = str(group.get("label") or "文档").strip() or "文档"
        if include_all or len(names) <= 2:
            summary = "、".join(names)
        else:
            summary = f"{'、'.join(names[:2])} 等{len(names)}个"
        parts.append(f"{label}：{summary}")
    return " / ".join(parts)


def _enabled_check_item_snapshots(
    db, check_ids: list[int] | None, task_type: str, profile_id: str = "default"
) -> list[dict]:
    unique_ids = list(dict.fromkeys(check_ids or []))
    if not unique_ids and (check_ids is not None or task_type != DOCUMENT_TASK_TYPE):
        return []
    if task_type != DOCUMENT_TASK_TYPE:
        if profile_id != "default":
            return []
        return [
            dict(row)
            for row in db.execute(
                """SELECT id, code, name, prompt FROM check_items
                WHERE id IN (SELECT value FROM json_each(?)) AND task_type = ? AND profile_id = 'default' AND enabled = 1
                ORDER BY sort_order ASC, id ASC""",
                (json.dumps(unique_ids), task_type),
            )
        ]
    rows = db.execute(
        """
        SELECT c.id, c.code, c.template_code, c.name, c.prompt, c.check_method, c.skill_package_json,
            p.id AS profile_id, p.name AS profile_name, p.revision
        FROM check_items c JOIN check_profile_items m ON m.check_item_id = c.id
        JOIN check_profiles p ON p.id = m.profile_id
        WHERE c.task_type = ? AND p.id = ? AND c.enabled = 1 AND p.enabled = 1 AND c.pool_item_id = c.id
        ORDER BY c.sort_order ASC, c.id ASC
        """,
        (task_type, profile_id),
    ).fetchall()
    selected = set(unique_ids) if check_ids is not None else None
    return [
        {
            "profile": {
                "id": row["profile_id"],
                "name": row["profile_name"],
                "revision": row["revision"],
                "checks_format": 2,
            },
            "id": row["id"],
            "code": row["code"],
            "template_code": row["template_code"],
            "name": row["name"],
            "prompt": row["prompt"],
            **(
                {
                    "check_method": "skill",
                    "skill_package": skill_metadata(row["skill_package_json"]),
                }
                if row["check_method"] == "skill"
                else {}
            ),
            **(
                {"executor_code": row["template_code"]}
                if row["template_code"] in LOCAL_CHECK_CODES
                and row["code"] != row["template_code"]
                else {}
            ),
        }
        for row in rows
        if selected is None or row["id"] in selected
    ]


def _check_snapshot_json(checks):
    return json.dumps(
        [
            {key: value for key, value in item.items() if key != "profile"}
            for item in checks
        ],
        ensure_ascii=False,
    )


_TASK_INSERT = """
    INSERT INTO tasks(
        task_type, ip, username_snapshot, owner_subject, owner_name_snapshot, owner_source,
        submission_token, original_filename, stored_filename, file_type, file_size,
        document_meta_json, checks_json, checks_snapshot_json, check_profile_id,
        check_profile_snapshot_json, provider_id, provider_name, model_name, api_base,
        api_key, request_timeout, max_input_chars, force_disable_thinking, reasoning_effort,
        status, progress, created_at, updated_at
    ) VALUES (
        :task_type, :ip, :owner_name, :owner_subject, :owner_name, :owner_source,
        :submission_token, :original_filename, :stored_filename, :file_type, :file_size,
        :document_meta_json, :checks_json, :checks_snapshot_json, :check_profile_id,
        :check_profile_snapshot_json, :provider_id, :provider_name, :model_name, :api_base,
        :api_key, :request_timeout, :max_input_chars, :force_disable_thinking, :reasoning_effort,
        'queued', 0, :created_at, :created_at
    )
"""


def _submission_snapshot(identity, submission, task_type, label, messages):
    """在保存文件前确定本批次的检查项、方案和模型配置。"""
    ids = list(dict.fromkeys(submission.check_ids))
    if not ids:
        messages.append((f"请至少选择一个{label}。", "error"))
        return None
    checks = _enabled_check_item_snapshots(
        get_db(),
        None if task_type == DOCUMENT_TASK_TYPE else ids,
        task_type,
        submission.profile_id,
    )
    if {item["id"] for item in checks} != set(ids):
        message = (
            "方案检查项已调整，请刷新页面后按方案提交。"
            if task_type == DOCUMENT_TASK_TYPE
            else f"请选择当前可用的{label}。"
        )
        messages.append((message, "error"))
        return None
    model = _find_enabled_model(submission.model_id, identity.subject)
    if model is None:
        messages.append(("请选择可用模型。", "error"))
        return None
    profile = check_profile_snapshot(checks)
    return {
        "task_type": task_type,
        "ip": identity.ip,
        "owner_name": identity.display_name or None,
        "owner_subject": identity.subject,
        "owner_source": identity.source,
        "submission_token": None,
        "checks_json": json.dumps(ids),
        "checks_snapshot_json": _check_snapshot_json(checks),
        "check_profile_id": profile["id"],
        "check_profile_snapshot_json": json.dumps(profile, ensure_ascii=False),
        "provider_id": model["provider_id"],
        "provider_name": model["provider_name"],
        "model_name": model["model_name"],
        "api_base": model["api_base"],
        "api_key": model["api_key"],
        "request_timeout": model["request_timeout"],
        "max_input_chars": model["max_input_chars"],
        "force_disable_thinking": int(model["force_disable_thinking"]),
        "reasoning_effort": model["reasoning_effort"] or None,
    }


def _save_source(upload, snapshot, created_at, saved_paths):
    file_type = extension_of(upload.filename)
    original = _clean_upload_filename(upload.filename, file_type)
    stored, path = _upload_destination(
        original, snapshot["owner_subject"], created_at, file_type
    )
    size = _save_uploaded_file(upload, path)
    saved_paths.append(path)
    return {
        "original_filename": original,
        "stored_filename": stored,
        "file_type": file_type,
        "file_size": size,
    }


def _task_row(snapshot, source, created_at, **metadata):
    return {
        **snapshot,
        **source,
        "created_at": created_at,
        "document_meta_json": json.dumps(
            {"preprocessing": {"status": "pending"}, **metadata}, ensure_ascii=False
        ),
    }


def _enqueue(rows):
    with get_db() as db:
        db.executemany(_TASK_INSERT, rows)


def submit_document_task(
    identity: UserIdentity, submission: TaskSubmission
) -> SubmissionResult:
    messages = []
    round_settings = document_check_round_settings()
    rounds_value = submission.check_rounds
    if rounds_value is None or rounds_value == "":
        check_rounds = round_settings["default"]
    elif (
        isinstance(rounds_value, bool)
        or not str(rounds_value).isascii()
        or not str(rounds_value).isdigit()
        or len(str(rounds_value)) > 2
        or not 1 <= int(rounds_value) <= round_settings["maximum"]
    ):
        messages.append(
            (f"检查轮数必须为 1 到 {round_settings['maximum']} 之间的整数。", "error")
        )
        return SubmissionResult(DOCUMENT_TASK_TYPE, messages)
    else:
        check_rounds = int(rounds_value)
    uploads = submission.uploads("document")
    if not uploads:
        messages.append(("请选择要上传的文档。", "error"))
        return SubmissionResult(DOCUMENT_TASK_TYPE, messages)
    for upload in uploads:
        if not allowed_file(upload.filename):
            messages.append(
                (
                    f"“{upload.filename}”不是支持的文件类型，仅支持 docx、pdf、txt、md、html、xlsx、xlsm、xls 文件。",
                    "error",
                )
            )
            return SubmissionResult(DOCUMENT_TASK_TYPE, messages)

    snapshot = _submission_snapshot(
        identity, submission, DOCUMENT_TASK_TYPE, "检查项", messages
    )
    if snapshot is None:
        return SubmissionResult(DOCUMENT_TASK_TYPE, messages)
    saved_paths = []
    try:
        created_at = now_text()
        rows = [
            _task_row(
                snapshot,
                _save_source(upload, snapshot, created_at, saved_paths),
                created_at,
                check_rounds=check_rounds,
            )
            for upload in uploads
        ]
    except Exception as exc:
        _remove_uploaded_files(saved_paths)
        logger.exception("准备单文档检查任务失败")
        messages.append((_unexpected_upload_preparation_message(exc), "error"))
        return SubmissionResult(DOCUMENT_TASK_TYPE, messages)
    try:
        _enqueue(rows)
    except Exception:
        _remove_uploaded_files(saved_paths)
        logger.exception("创建单文档检查任务失败")
        messages.append(("创建任务失败，请稍后再试。", "error"))
    return SubmissionResult(DOCUMENT_TASK_TYPE, messages)


def _unexpected_upload_preparation_message(error: Exception) -> str:
    detail = _compact_user_error(error)
    if detail:
        return f"文档上传或读取失败：{detail}。如持续出现请联系管理员查看日志。"
    return "文档上传或读取失败，请稍后重试；如持续出现请联系管理员查看日志。"


def _compact_user_error(error: Exception, limit: int = 180) -> str:
    text = re.sub(r"\s+", " ", str(error or "").strip())
    if not text:
        return ""
    text = re.sub(r"[A-Za-z]:[\\/][^，。；;]*", "[本地路径]", text)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def submit_image_task(
    identity: UserIdentity, submission: TaskSubmission
) -> SubmissionResult:
    messages = []
    upload = submission.first_file("document")
    if upload is None or not upload.filename:
        messages.append(("请选择要提取图片的文档。", "error"))
        return SubmissionResult(IMAGE_TASK_TYPE, messages)
    if not allowed_file(upload.filename) or extension_of(upload.filename) != "pdf":
        messages.append(("图片检查仅支持 PDF 文件。", "error"))
        return SubmissionResult(IMAGE_TASK_TYPE, messages)
    snapshot = _submission_snapshot(
        identity, submission, IMAGE_TASK_TYPE, "图片检查项", messages
    )
    if snapshot is None:
        return SubmissionResult(IMAGE_TASK_TYPE, messages)
    saved_paths = []
    try:
        created_at = now_text()
        source = _save_source(upload, snapshot, created_at, saved_paths)
        _enqueue([_task_row(snapshot, source, created_at, source_document=source)])
    except Exception:
        logger.exception("创建图片检查任务失败")
        message = (
            "创建图片检查任务失败，请稍后再试。"
            if saved_paths
            else "PDF 上传失败，请稍后再试。"
        )
        _remove_uploaded_files(saved_paths)
        messages.append((message, "error"))
    return SubmissionResult(IMAGE_TASK_TYPE, messages)


def submit_video_task(
    identity: UserIdentity, submission: TaskSubmission
) -> SubmissionResult:
    messages = []
    uploads = submission.uploads("video")
    if not uploads:
        messages.append(("请至少选择一个要质检的视频。", "error"))
        return SubmissionResult(VIDEO_TASK_TYPE, messages)

    snapshot = _submission_snapshot(
        identity, submission, VIDEO_TASK_TYPE, "视频检查项", messages
    )
    if snapshot is None:
        return SubmissionResult(VIDEO_TASK_TYPE, messages)
    created_count = 0
    failures = []
    for upload in uploads:
        filename = (
            Path(str(upload.filename or "").replace("\\", "/")).name or "未命名视频"
        )
        error = _create_video_task_from_upload(upload, filename, snapshot)
        if error:
            failures.append((filename, error))
        else:
            created_count += 1

    if created_count:
        messages.append((f"已创建 {created_count} 个视频检查任务。", "success"))
    if failures:
        messages.append((_video_task_failure_summary(failures), "error"))
    return SubmissionResult(VIDEO_TASK_TYPE, messages)


def _create_video_task_from_upload(upload, filename, snapshot) -> str | None:
    if not allowed_video_file(filename):
        return "不是支持的视频类型，仅支持 mp4、mov、mkv、webm、avi、m4v 文件。"
    saved_paths = []
    try:
        created_at = now_text()
        source = _save_source(upload, snapshot, created_at, saved_paths)
        _enqueue([_task_row(snapshot, source, created_at, source_video=source)])
    except Exception:
        logger.exception("创建视频检查任务失败 file=%s", filename)
        _remove_uploaded_files(saved_paths)
        return (
            "创建视频检查任务失败，请稍后再试。"
            if saved_paths
            else "视频上传失败，请稍后再试。"
        )
    return None


def _video_task_failure_summary(
    failures: list[tuple[str, str]], max_items: int = 5
) -> str:
    details = []
    for filename, error in failures[:max_items]:
        compact_error = _compact_user_error(error, limit=240) or "处理失败"
        details.append(f"“{filename}”：{compact_error}")
    omitted_count = len(failures) - len(details)
    suffix = f"；另有 {omitted_count} 个失败视频未展开" if omitted_count > 0 else ""
    return f"{len(failures)} 个视频未创建：" + "；".join(details) + suffix


def submit_consistency_task(
    identity: UserIdentity, submission: TaskSubmission
) -> SubmissionResult:
    messages = []
    master_uploads = submission.uploads("master_documents")
    related_uploads = submission.uploads("related_documents")
    if not _validate_consistency_uploads(
        master_uploads, "素材文档", CONSISTENCY_MAX_MATERIAL_FILES, messages
    ):
        return SubmissionResult(CONSISTENCY_TASK_TYPE, messages)
    if not _validate_consistency_uploads(
        related_uploads, "资料", CONSISTENCY_MAX_DATA_FILES, messages
    ):
        return SubmissionResult(CONSISTENCY_TASK_TYPE, messages)

    return _submit_grouped_task(
        identity,
        submission,
        CONSISTENCY_TASK_TYPE,
        "多文档对照",
        [("master", "素材文档", master_uploads), ("related", "资料", related_uploads)],
    )


def submit_language_consistency_task(
    identity: UserIdentity, submission: TaskSubmission
) -> SubmissionResult:
    messages = []
    db = get_db()
    submission_token = _submission_token(submission.submission_token)
    if _language_consistency_submission_exists(db, identity.subject, submission_token):
        messages.append(("该跨语种检查任务已提交，无需重复提交。", "success"))
        return SubmissionResult(LANGUAGE_CONSISTENCY_TASK_TYPE, messages)

    document_a = submission.first_file("document_a")
    document_b = submission.first_file("document_b")
    if not _validate_language_consistency_upload(document_a, "文档A", messages):
        return SubmissionResult(LANGUAGE_CONSISTENCY_TASK_TYPE, messages)
    if not _validate_language_consistency_upload(document_b, "文档B", messages):
        return SubmissionResult(LANGUAGE_CONSISTENCY_TASK_TYPE, messages)

    return _submit_grouped_task(
        identity,
        submission,
        LANGUAGE_CONSISTENCY_TASK_TYPE,
        "跨语种检查",
        [("document_a", "文档A", [document_a]), ("document_b", "文档B", [document_b])],
        submission_token=submission_token,
    )


def _submit_grouped_task(
    identity, submission, task_type, label, groups, *, submission_token=None
):
    messages = []
    snapshot = _submission_snapshot(
        identity, submission, task_type, label + "项", messages
    )
    if snapshot is None:
        return SubmissionResult(task_type, messages)
    snapshot["submission_token"] = submission_token
    created_at = now_text()
    saved_paths = []
    try:
        documents = [
            {
                "role": role,
                "label": group_name,
                "files": [
                    _save_source(upload, snapshot, created_at, saved_paths)
                    for upload in uploads
                ],
            }
            for role, group_name, uploads in groups
        ]
        files = [file for group in documents for file in group["files"]]
        is_pair = task_type == LANGUAGE_CONSISTENCY_TASK_TYPE
        title = (
            f"跨语种检查：{files[0]['original_filename']} / {files[1]['original_filename']}"
            if is_pair
            else _consistency_title_from_groups(documents)
        )
        source = {
            "original_filename": title,
            "stored_filename": files[0]["stored_filename"],
            "file_type": "双文档" if is_pair else "多文档",
            "file_size": sum(file["file_size"] for file in files),
        }
        row = _task_row(snapshot, source, created_at, groups=documents)
    except Exception:
        _remove_uploaded_files(saved_paths)
        logger.exception("准备%s任务失败", label)
        return SubmissionResult(task_type, [("文档上传失败，请稍后再试。", "error")])
    try:
        _enqueue([row])
    except Exception as exc:
        _remove_uploaded_files(saved_paths)
        if (
            submission_token
            and isinstance(exc, sqlite3.IntegrityError)
            and _language_consistency_submission_exists(
                get_db(), identity.subject, submission_token
            )
        ):
            messages.append(("该跨语种检查任务已提交，无需重复提交。", "success"))
        else:
            logger.exception("创建%s任务失败", label)
            messages.append((f"创建{label}任务失败，请稍后再试。", "error"))
    return SubmissionResult(task_type, messages)


def _submission_token(raw_value: str) -> str:
    value = str(raw_value or "").strip().lower()
    return value if SUBMISSION_TOKEN_RE.fullmatch(value) else uuid.uuid4().hex


def _language_consistency_submission_exists(
    db, owner_subject: str, submission_token: str
) -> bool:
    return (
        db.execute(
            """
            SELECT 1
            FROM tasks
            WHERE task_type = ? AND owner_subject = ? AND submission_token = ?
            LIMIT 1
            """,
            (LANGUAGE_CONSISTENCY_TASK_TYPE, owner_subject, submission_token),
        ).fetchone()
        is not None
    )


def _validate_consistency_uploads(
    uploads: list, label: str, max_files: int, messages: list[tuple[str, str]]
) -> bool:
    if not uploads:
        messages.append((f"请至少选择 1 个{label}。", "error"))
        return False
    if len(uploads) > max_files:
        messages.append((f"{label}最多上传 {max_files} 个。", "error"))
        return False
    for upload in uploads:
        if not allowed_file(upload.filename):
            messages.append(
                (
                    f"{label}仅支持 docx、pdf、txt、md、html、xlsx、xlsm、xls 文件。",
                    "error",
                )
            )
            return False
    return True


def _validate_language_consistency_upload(
    upload, label: str, messages: list[tuple[str, str]]
) -> bool:
    if upload is None or not upload.filename:
        messages.append((f"请选择{label}。", "error"))
        return False
    if not allowed_file(upload.filename):
        messages.append(
            (f"{label}仅支持 docx、pdf、txt、md、html、xlsx、xlsm、xls 文件。", "error")
        )
        return False
    return True
