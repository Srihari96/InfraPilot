"""Process-local mapping between pending rollback approvals and graph threads."""

_thread_by_approval: dict[str, str] = {}
_approval_by_thread: dict[str, str] = {}


def bind_approval_thread(approval_id: str, thread_id: str) -> None:
    _thread_by_approval[approval_id] = thread_id
    _approval_by_thread[thread_id] = approval_id


def thread_for_approval(approval_id: str) -> str | None:
    return _thread_by_approval.get(approval_id)


def approval_for_thread(thread_id: str) -> str | None:
    return _approval_by_thread.get(thread_id)


def forget_approval_thread(approval_id: str) -> None:
    thread_id = _thread_by_approval.pop(approval_id, None)
    if thread_id is not None:
        _approval_by_thread.pop(thread_id, None)


def clear_approval_threads() -> None:
    _thread_by_approval.clear()
    _approval_by_thread.clear()
