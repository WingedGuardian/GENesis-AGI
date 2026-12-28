"""Mark a headless run that shows signs of a later turn (#5948).

Claude Code can run more turns after a headless run's first answer: one per
finished background task, monitor event or wakeup. Genesis keeps one answer
per run, so the answer it kept may not be the session's last word. Launches
prevent later turns by default (``genesis.cc.child_env``, the
``headless_background`` lever); this module records it when a run shows the
signs anyway, in both lever modes. A mark changes nothing else: not the answer,
not the session's outcome, not when the child is ended.

Standard library only at import time: the host Guardian imports it.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The result Genesis took is not the run's first.
LATER_RESULT = "later_result"
#: The stream listed a background task before the result Genesis took.
BACKGROUND_TASK = "background_task"
#: Stands in for the session id of a run inside ``private_execution()``.
PRIVATE_SESSION = "(private)"


def is_later_result(result: Any) -> bool:
    """True when a result is not its run's first: ``result_index`` is an integer above 0.

    A missing index, a boolean, a string or a negative number is not later.
    """
    if not isinstance(result, dict):
        return False
    index = result.get("result_index")
    return isinstance(index, int) and not isinstance(index, bool) and index > 0


def lists_a_task(event: Any) -> bool:
    """True for a ``system/background_tasks_changed`` stream event with a non-empty ``tasks`` list."""
    if not isinstance(event, dict):
        return False
    if event.get("type") != "system" or event.get("subtype") != "background_tasks_changed":
        return False
    tasks = event.get("tasks")
    return isinstance(tasks, list) and bool(tasks)


def mark_for(result: Any, saw_task: bool) -> str:
    """The mark for a run: ``LATER_RESULT``, else ``BACKGROUND_TASK``, else empty."""
    if is_later_result(result):
        return LATER_RESULT
    return BACKGROUND_TASK if saw_task else ""


async def report_later_turn(mark: str, cc_session_id: str) -> None:
    """Log one WARNING and emit one ``cc.later_turn`` event for a marked run.

    The event reaches the bus the way ``cc.bg_truncated`` does (the runtime
    singleton, never constructed here); where there is no bus (the host
    Guardian, a script, tests) the WARNING line is the record. Inside
    ``private_execution()`` (every managed peer session) both still happen, with
    the session id withheld. Never raises.
    """
    if not mark:
        return
    # Inside private_execution() the provider session id stays out of logs and
    # events, as the invoker's identity recorder keeps it out; the mark itself
    # is content-free and still recorded (spec D8 as amended by AM-15).
    from genesis.util.execution_privacy import private_execution_active

    if private_execution_active():
        cc_session_id = PRIVATE_SESSION
    logger.warning(
        "CC run shows a later turn (%s), session %s: the answer kept may not be "
        "the session's last word",
        mark,
        cc_session_id or "(unknown)",
    )
    try:
        from genesis.runtime import GenesisRuntime

        # peek(), never instance(): observability must not construct a blank
        # runtime singleton.
        bus = getattr(GenesisRuntime.peek(), "_event_bus", None)
        if bus is None:
            return
        from genesis.observability.types import Severity, Subsystem

        await bus.emit(
            Subsystem.PROVIDERS,
            Severity.WARNING,
            "cc.later_turn",
            "CC run shows a later turn; the answer kept may not be the session's last word",
            cc_session_id=cc_session_id,
            mark=mark,
        )
    except Exception:
        logger.debug("cc.later_turn event emit failed", exc_info=True)
