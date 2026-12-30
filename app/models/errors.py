"""模型服务错误、可重试性和取消检查。"""

import threading
from typing import Callable, Optional


class LLMError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        status_code: int | None = None,
        authentication_failed: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.authentication_failed = authentication_failed or status_code in (401, 403)
        self.retryable = retryable and not self.authentication_failed


class LLMRequestCanceled(LLMError):
    pass


class LLMIncompleteResponseError(LLMError):
    def __init__(
        self,
        message: str,
        partial_content: str = "",
        *,
        retryable: bool = True,
        status_code: int | None = None,
        authentication_failed: bool = False,
    ):
        super().__init__(
            message,
            retryable=retryable,
            status_code=status_code,
            authentication_failed=authentication_failed,
        )
        self.partial_content = partial_content


def raise_if_request_canceled(
    cancel_event: threading.Event | None,
    check_canceled: Optional[Callable[[], None]],
    *,
    poll: bool = False,
):
    if poll and check_canceled is not None:
        check_canceled()
    if cancel_event is not None and not cancel_event.is_set():
        return
    if not poll and check_canceled is not None:
        check_canceled()
    if cancel_event is not None and cancel_event.is_set():
        raise LLMRequestCanceled("模型请求已取消")
