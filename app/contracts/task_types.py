from pathlib import Path

from app.contracts.records import json_object, row_value

DOCUMENT_TASK_TYPE = "document_check"
CONSISTENCY_TASK_TYPE = "consistency_check"
LANGUAGE_CONSISTENCY_TASK_TYPE = "language_consistency_check"
IMAGE_TASK_TYPE = "image_check"
VIDEO_TASK_TYPE = "video_check"
CONSISTENCY_MAX_MATERIAL_FILES = 5
CONSISTENCY_MAX_DATA_FILES = 3

TASK_TYPE_LABELS = {
    DOCUMENT_TASK_TYPE: "单文档检查",
    CONSISTENCY_TASK_TYPE: "多文档对照",
    LANGUAGE_CONSISTENCY_TASK_TYPE: "跨语种检查",
    IMAGE_TASK_TYPE: "图片检查",
    VIDEO_TASK_TYPE: "视频检查",
}


def task_type_label(task_type: str | None) -> str:
    return TASK_TYPE_LABELS.get(task_type or DOCUMENT_TASK_TYPE, "单文档检查")


def document_groups_from_meta(raw: str | dict | None) -> list[dict]:
    groups = json_object(raw).get("groups")
    if not isinstance(groups, list):
        return []
    normalized = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        files = group.get("files")
        if not isinstance(files, list):
            continue
        normalized_files = [file for file in files if isinstance(file, dict)]
        if not normalized_files:
            continue
        normalized.append(
            {
                "role": str(group.get("role") or ""),
                "label": str(group.get("label") or "文档"),
                "files": normalized_files,
            }
        )
    return normalized


def task_document_groups(task) -> list[dict]:
    return document_groups_from_meta(row_value(task, "document_meta_json"))


def consistency_task_title(task, include_all: bool = False) -> str:
    groups = task_document_groups(task)
    title = consistency_title_from_groups(groups, include_all=include_all)
    if title:
        return title
    return str(
        row_value(task, "original_filename", "多文档对照检查") or "多文档对照检查"
    )


def consistency_title_from_groups(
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
