from flask import abort, flash, redirect, request, url_for

from app.contracts.records import record_ids
from app.contracts.task_types import (
    CONSISTENCY_TASK_TYPE,
    DOCUMENT_TASK_TYPE,
    IMAGE_TASK_TYPE,
    LANGUAGE_CONSISTENCY_TASK_TYPE,
    VIDEO_TASK_TYPE,
)
from app.identity.models import UserIdentity
from app.tasks.submission import (
    TaskSubmission,
    submit_consistency_task,
    submit_document_task,
    submit_image_task,
    submit_language_consistency_task,
    submit_video_task,
)
from app.web.common import _task_endpoint


def _submission_input() -> TaskSubmission:
    try:
        check_ids = record_ids(request.form.getlist("checks"))
    except ValueError:
        abort(400, description="检查项编号无效，请刷新页面后再提交。")
    return TaskSubmission(
        files={name: request.files.getlist(name) for name in request.files},
        check_ids=check_ids,
        model_id=request.form.get("model_id", ""),
        profile_id=request.form.get("profile_id", "default"),
        submission_token=request.form.get("submission_token", ""),
        check_rounds=request.form.get("check_rounds"),
    )


TASK_PAGES = {
    DOCUMENT_TASK_TYPE: ("tasks", submit_document_task),
    CONSISTENCY_TASK_TYPE: ("consistency", submit_consistency_task),
    LANGUAGE_CONSISTENCY_TASK_TYPE: (
        "language_consistency",
        submit_language_consistency_task,
    ),
    IMAGE_TASK_TYPE: ("images", submit_image_task),
    VIDEO_TASK_TYPE: ("videos", submit_video_task),
}


def _task_list_endpoint(task_type: str | None = DOCUMENT_TASK_TYPE) -> str:
    name, _ = TASK_PAGES.get(task_type, TASK_PAGES[DOCUMENT_TASK_TYPE])
    return _task_endpoint(name)


def submit_task(identity: UserIdentity, task_type: str):
    _, submit = TASK_PAGES[task_type]
    result = submit(identity, _submission_input())
    for message, category in result.messages:
        flash(message, category)
    return redirect(url_for(_task_list_endpoint(result.task_type)))
