import mimetypes
import zipfile
from pathlib import Path
from tempfile import SpooledTemporaryFile

from flask import abort, current_app, flash, redirect, send_file, url_for

from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
    task_document_groups,
)
from app.documents.images import image_path_from_item
from app.tasks.files import (
    _image_folder,
    _safe_filename_part,
    _task_image_items,
    _task_source_files_available,
    _task_upload_path,
)
from app.web.common import _same_origin_referrer_path
from app.web.image_review import attach_image_evidence


def _download_error(task, fallback_endpoint: str, message: str):
    flash(message, "error")
    return redirect(
        _same_origin_referrer_path() or url_for(fallback_endpoint, task_id=task["id"])
    )


def _download_task_document(task, fallback_endpoint: str):
    if task["task_type"] in {CONSISTENCY_TASK_TYPE, LANGUAGE_CONSISTENCY_TASK_TYPE}:
        return _download_task_documents_zip(task, fallback_endpoint)

    if not task.get("source_files_cleaned_at"):
        try:
            return send_file(
                _task_upload_path(task),
                as_attachment=True,
                download_name=task["original_filename"],
            )
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            pass
    return _download_error(task, fallback_endpoint, "原文件已清理或缺失，无法下载。")


def _task_video_stream_url(task, endpoint: str) -> str:
    if (task["task_type"] or DOCUMENT_TASK_TYPE) != VIDEO_TASK_TYPE:
        return ""
    if not _task_source_files_available(task):
        return ""
    return url_for(endpoint, task_id=task["id"])


def _stream_task_video(task):
    if (task["task_type"] or DOCUMENT_TASK_TYPE) != VIDEO_TASK_TYPE:
        abort(404)
    upload_path = _task_upload_path(task)
    if task.get("source_files_cleaned_at") or not upload_path.is_file():
        abort(404)
    mimetype = (
        mimetypes.guess_type(task["original_filename"])[0] or "application/octet-stream"
    )
    try:
        return send_file(
            upload_path,
            mimetype=mimetype,
            as_attachment=False,
            download_name=task["original_filename"],
            conditional=True,
        )
    except (PermissionError, FileNotFoundError):
        abort(404)


def _send_task_media(task, media_id: str):
    normalized_id = str(media_id or "").strip()
    if not normalized_id or task.get("source_files_cleaned_at"):
        abort(404)
    media_item = next(
        (
            item
            for item in _task_image_items(task)
            if normalized_id
            in {
                str(item.get("id") or ""),
                str(item.get("filename") or ""),
                str(item.get("stored_filename") or ""),
            }
        ),
        None,
    )
    if media_item is None:
        abort(404)
    media_path = image_path_from_item(_image_folder(), media_item)
    if media_path is None or not media_path.is_file():
        abort(404)
    try:
        response = send_file(
            media_path,
            mimetype=str(media_item.get("mime_type") or "application/octet-stream"),
            as_attachment=False,
            download_name=str(media_item.get("filename") or media_path.name),
            conditional=True,
        )
    except (PermissionError, FileNotFoundError):
        abort(404)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _attach_report_media_urls(results: list[dict], task, endpoint: str) -> None:
    if task["task_type"] == IMAGE_TASK_TYPE:
        attach_image_evidence(results, task, endpoint)
        return
    available_items = [
        item
        for item in _task_image_items(task)
        if (media_path := image_path_from_item(_image_folder(), item)) is not None
        and media_path.is_file()
    ]
    available_ids = {
        value
        for item in available_items
        for value in (
            str(item.get("id") or "").strip(),
            str(item.get("filename") or "").strip(),
            str(item.get("stored_filename") or "").strip(),
        )
        if value
    }
    if not available_ids:
        return
    for result in results:
        for report_item in list(result.get("report_items") or []) + list(
            result.get("suppressed_report_items") or []
        ):
            for ref in report_item.get("evidence_refs") or []:
                media_id = str(ref.get("id") or ref.get("filename") or "").strip()
                if media_id in available_ids:
                    ref["url"] = url_for(
                        endpoint, task_id=task["id"], media_id=media_id
                    )


def _download_task_documents_zip(task, fallback_endpoint: str):
    groups = task_document_groups(task)
    if not groups:
        return _download_error(task, fallback_endpoint, "文档信息缺失，无法下载。")
    unavailable = "部分或全部原文件已清理或缺失，无法完整下载。"
    if not _task_source_files_available(task, groups=groups):
        return _download_error(task, fallback_endpoint, unavailable)

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    buffer = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            used_names = set()
            for group in groups:
                label = _safe_filename_part(group["label"], "文档")
                for file_info in group["files"]:
                    name = Path(str(file_info["stored_filename"])).name
                    original = Path(
                        str(file_info.get("original_filename") or name).replace(
                            "\\", "/"
                        )
                    ).name
                    filename = _safe_filename_part(original, name)
                    archive_name = _unique_archive_name(
                        used_names, f"{label}/{filename}"
                    )
                    archive.write(upload_folder / name, archive_name)
        size = buffer.tell()
        buffer.seek(0)
        response = send_file(
            buffer,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"{task['task_type'] or 'document-check'}-{task['id']}-documents.zip",
        )
        response.content_length = size
        response.headers["Cache-Control"] = "private, no-store"
        response.call_on_close(buffer.close)
        return response
    except (FileNotFoundError, PermissionError):
        buffer.close()
        return _download_error(task, fallback_endpoint, unavailable)
    except BaseException:
        buffer.close()
        raise


def _unique_archive_name(used_names: set[str], archive_name: str) -> str:
    archive_name = archive_name.strip("/\\") or "document"
    if archive_name.casefold() not in used_names:
        used_names.add(archive_name.casefold())
        return archive_name
    path = Path(archive_name)
    parent = str(path.parent)
    stem = path.stem or "document"
    suffix = path.suffix
    for index in range(2, 1000):
        candidate_name = f"{stem}-{index}{suffix}"
        candidate = (
            f"{parent}/{candidate_name}" if parent and parent != "." else candidate_name
        )
        if candidate.casefold() not in used_names:
            used_names.add(candidate.casefold())
            return candidate
    raise RuntimeError("压缩包内文件名过多，无法生成唯一名称")
