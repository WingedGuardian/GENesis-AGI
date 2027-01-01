"""The owner card for a BLOCKED autonomy task (#2124).

A blocked task gets one ``task_unblock`` approval row per block, the block
being ``(task_id, blocked_at)`` from the task's blocker JSON, and a Telegram
card whose buttons depend on the blocker's ``kind`` (owner ruling):

- ``question`` (a step reported blocked): Retry + Cancel. Retry re-runs the
  step from its start without an answer.
- ``review_error`` (the verify-phase reviewer errored, or a review fixup
  blocked; a fixup has no step row, so either resume runs the review again):
  Resume + Cancel.
- ``step_failed`` (the step's session reported failed, so it may have done
  part of its work): Cancel only.
- ``gate``, or no kind (a blocker written before kinds existed): Cancel only,
  because a resume would repeat the same check.

Retry and Resume approve the row, only while the task is still BLOCKED; the
dispatcher's Path 1b claims it and resumes the task
(``approval_requests.claim_approved_for_task``). Cancel moves the task
BLOCKED -> CANCELLED first, only while the row is still pending, and then
rejects the row, so an answered card never leaves a BLOCKED task behind and
two taps never both act. A Cancel refused because a run of the task is still
active (the run that blocked it, finishing its card) answers ``BUSY_LABEL``
and leaves the card open.

The card never expires (``timeout_at`` NULL), is re-sent each dispatcher cycle
while undelivered and every ``REASK_HOURS`` once delivered, and stands down
(the row is cancelled) when the task leaves BLOCKED or blocks again. A tap on
any copy resolves the same row with a conditional UPDATE, so at most one tap
acts. The engine sends the card inline when it blocks; the dispatcher's scan
makes any card a crash missed, at boot and every cycle.
"""

from __future__ import annotations

import html
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from genesis.autonomy.task_unblock_config import TASK_UNBLOCK_ACTION_TYPE
from genesis.db.crud import approval_requests as ar_crud
from genesis.db.crud import task_states

logger = logging.getLogger(__name__)

#: Hours between reminders while a delivered card stays unanswered.
REASK_HOURS = 4
#: Outreach ``signal_type`` of a card's first delivery: on the voice allowlist
#: (``outreach/config.py`` ``voice_alert_ids``), so it speaks ``VOICE_TEXT``.
#: A 0 h dedup window (``outreach/governance.py``), like the reminder's.
SIGNAL_TYPE = "task_unblock"
#: ``signal_type`` of every later send (undelivered retries are still firsts).
#: Kept off the voice allowlist, which matches by PREFIX, so it starts with
#: something no entry prefixes: a reminder is never spoken (owner ruling).
REMINDER_SIGNAL_TYPE = "blocked_task_reminder"
#: ``callback_data`` prefix: ``tunblock:<choice>:<request_id>``.
CALLBACK_PREFIX = "tunblock"
CLOSED_LABEL = "This card is no longer open"
#: Answer to a Cancel refused only because a run of the task is still active
#: (usually the run that blocked it, still sending this card): the card stays open.
BUSY_LABEL = "A run of this task is still active; tap Cancel again in a moment"
VOICE_TEXT = "A task is blocked and needs your input."

_CHOICES: dict[str, tuple[str, ...]] = {
    "question": ("retry", "cancel"),
    "review_error": ("resume", "cancel"),
}
_BUTTON_TEXT = {"retry": "🔁 Retry step", "resume": "▶️ Resume", "cancel": "🚫 Cancel task"}
_TAP_LABEL = {
    "retry": "🔁 Retry requested: the step runs again within a few minutes",
    "resume": "▶️ Resume requested: the review runs again within a few minutes",
    "cancel": "🚫 Task cancelled",
}
# Cap on the blocker text shown, applied BEFORE escaping so an entity is never cut.
_DESCRIPTION_CAP = 1500


def choices_for(kind: str | None) -> tuple[str, ...]:
    """The card's choices for a blocker kind; unknown or missing -> Cancel only."""
    return _CHOICES.get(kind or "", ("cancel",))


def parse_blocker(task_row: dict) -> dict | None:
    """The task's blocker JSON when it names its block (``blocked_at``), else None."""
    try:
        blocker = json.loads(task_row.get("blockers") or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(blocker, dict) or not blocker.get("blocked_at"):
        return None
    return blocker


def _context(row: dict) -> dict:
    try:
        ctx = json.loads(row.get("context") or "")
    except (ValueError, TypeError):
        return {}
    return ctx if isinstance(ctx, dict) else {}


async def cancel_blocked_task(
    db: Any,
    task_id: str,
    *,
    executor: Any = None,
    while_pending: str | None = None,
    blocked_at: str | None = None,
) -> bool:
    """Cancel a BLOCKED task through the executor when there is one.

    ``executor.cancel_blocked`` refuses while a run of the task is in flight
    and emits ``task.phase_changed``. Without an executor (the legacy bridge)
    no run can be in flight in this process, so the guarded write alone is safe.
    ``while_pending`` (a card's request id) and ``blocked_at`` (its block)
    also require that card to be still pending and the task still blocked on
    that block, in the same write.
    """
    if executor is not None:
        return await executor.cancel_blocked(
            task_id, while_pending=while_pending, blocked_at=blocked_at
        )
    return await task_states.cancel_if_blocked(
        db,
        task_id,
        datetime.now(UTC).isoformat(),
        while_pending=while_pending,
        blocked_at=blocked_at,
    )


async def ensure_card(db: Any, pipeline: Any, task_row: dict, *, executor: Any = None) -> str:
    """Make sure this block has its card. Idempotent; safe to call every cycle.

    Returns what it did: ``skipped`` (the task is not BLOCKED, or has no
    readable block), ``created``,
    ``resent``, ``waiting`` (delivered, reminder not due), ``approved`` (an
    unclaimed Retry/Resume that Path 1b will take) or ``cancelled`` (a Cancel
    whose phase write had not happened, now finished).
    """
    task_id = task_row["task_id"]
    if task_row.get("current_phase") != "blocked":
        # A refused BLOCKED transition still leaves its blocker JSON behind;
        # the card follows the phase, never the blocker alone.
        return "skipped"
    blocker = parse_blocker(task_row)
    if blocker is None:
        logger.warning(
            "Blocked task %s has no readable blocked_at in its blocker; no card made",
            task_id,
        )
        return "skipped"
    blocked_at = str(blocker["blocked_at"])

    rows = await ar_crud.list_for_task(db, task_id=task_id, action_type=TASK_UNBLOCK_ACTION_TYPE)
    now_iso = datetime.now(UTC).isoformat()
    # A pending card for an earlier block answers a question nobody asks now.
    for row in rows:
        if row["status"] == "pending" and _context(row).get("blocked_at") != blocked_at:
            await ar_crud.resolve(
                db,
                row["id"],
                status="cancelled",
                resolved_at=now_iso,
                resolved_by="system:task-unblock-reblocked",
            )

    newest = next((r for r in rows if _context(r).get("blocked_at") == blocked_at), None)
    if newest is not None:
        status = newest["status"]
        if status == "pending":
            return await _maybe_resend(db, pipeline, newest, task_row)
        if status == "approved" and newest.get("consumed_at") is None:
            return "approved"
        if status == "rejected":
            await cancel_blocked_task(db, task_id, executor=executor)
            return "cancelled"
        # Otherwise a spent claim whose resume left the task BLOCKED (the
        # re-ask contract of dispatcher._resume_claimed) or a row the system
        # cancelled: this block needs a fresh card.

    kind = blocker.get("kind")
    context = {
        "task_id": task_id,
        "blocked_at": blocked_at,
        "kind": kind,
        "description": str(blocker.get("description") or ""),
        "choices": list(choices_for(kind)),
    }
    request_id = str(uuid.uuid4())
    created = await ar_crud.create_chained_unless_pending_block(
        db,
        id=request_id,
        action_type=TASK_UNBLOCK_ACTION_TYPE,
        action_class="reversible",
        description=f"Blocked task {task_id[:8]}: {context['description'][:200]}",
        context=json.dumps(context),
        task_id=task_id,
        blocked_at=blocked_at,
        created_at=now_iso,
    )
    if not created:
        return "waiting"  # another producer made this block's row first
    row = await ar_crud.get_by_id(db, request_id)
    await _send(db, pipeline, row, task_row)
    return "created"


async def _maybe_resend(db: Any, pipeline: Any, row: dict, task_row: dict) -> str:
    ctx = _context(row)
    if ctx.get("delivery_id") is not None:
        try:
            last = datetime.fromisoformat(str(ctx.get("last_sent_at")))
        except (TypeError, ValueError):
            last = None
        if last is not None and datetime.now(UTC) - last < timedelta(hours=REASK_HOURS):
            return "waiting"
    await _send(db, pipeline, row, task_row)
    return "resent"


def format_card(task_row: dict, ctx: dict) -> str:
    title = html.escape(str(task_row.get("description") or task_row["task_id"])[:200])
    description = html.escape(str(ctx.get("description") or "")[:_DESCRIPTION_CAP])
    lines = ["<b>Task blocked</b>", "", f"<b>{title}</b>", description, ""]
    kind = ctx.get("kind")
    if kind == "question":
        lines.append(
            "Retry runs this step again from its start without an answer; "
            "anything it already did may happen again."
        )
    elif kind == "review_error":
        lines.append("Resume runs the review again.")
    elif kind == "step_failed":
        lines.append(
            "The step reported that it failed, possibly after doing part of its "
            "work, so the only choice here is to cancel."
        )
    else:
        lines.append("A resume would repeat the same check, so the only choice here is to cancel.")
    return "\n".join(lines)


def _keyboard(request_id: str, choices: list[str]) -> object | None:
    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        logger.warning("python-telegram-bot not installed; card %s has no buttons", request_id)
        return None
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    _BUTTON_TEXT.get(c, c),
                    callback_data=f"{CALLBACK_PREFIX}:{c}:{request_id}",
                )
                for c in choices
            ]
        ]
    )


async def _send(db: Any, pipeline: Any, row: dict, task_row: dict) -> None:
    """Send (or re-send) the card; record the delivery on the row.

    ``defer_retry=False``: the dispatcher's next cycle owns the retry of an
    undelivered card, so the deferred-work queue must not retry it too.
    """
    from genesis.outreach.types import OutreachCategory, OutreachRequest, OutreachStatus

    ctx = _context(row)
    request_id = row["id"]
    text = format_card(task_row, ctx)
    delivery_id: str | None = None
    # Spoken once per card: its first delivery. A reminder goes out under a
    # signal type off the voice allowlist, because ``voice_text=None`` alone
    # makes the pipeline speak the full card text.
    first = not ctx.get("last_sent_at")
    try:
        result = await pipeline.submit_raw(
            text,
            OutreachRequest(
                category=OutreachCategory.APPROVAL,
                topic=f"Task unblock: {task_row['task_id'][:8]}",
                context=text,
                salience_score=1.0,
                signal_type=SIGNAL_TYPE if first else REMINDER_SIGNAL_TYPE,
                source_id=f"task-unblock:{request_id}",
                verbatim=True,
                voice_text=VOICE_TEXT if first else None,
                defer_retry=False,
            ),
            reply_markup=_keyboard(request_id, list(ctx.get("choices") or ["cancel"])),
        )
        if result.status == OutreachStatus.DELIVERED and result.delivery_id:
            delivery_id = str(result.delivery_id)
        else:
            logger.error(
                "Blocked-task card %s for task %s not delivered (status=%s, error=%s); "
                "retrying next cycle",
                request_id,
                task_row["task_id"],
                result.status,
                result.error,
            )
    except Exception:
        logger.error(
            "Failed to send blocked-task card %s for task %s; retrying next cycle",
            request_id,
            task_row["task_id"],
            exc_info=True,
        )
    ctx["delivery_id"] = delivery_id
    if delivery_id is not None:
        ctx["last_sent_at"] = datetime.now(UTC).isoformat()
    await ar_crud.update_context(db, request_id, context=json.dumps(ctx))


async def stand_down(db: Any) -> int:
    """Cancel pending cards whose task left BLOCKED or blocked again since.

    Returns how many were cancelled. The message itself is not edited; a tap
    on it answers ``CLOSED_LABEL``.
    """
    count = 0
    now_iso = datetime.now(UTC).isoformat()
    for row in await ar_crud.list_pending(db):
        if row.get("action_type") != TASK_UNBLOCK_ACTION_TYPE:
            continue
        ctx = _context(row)
        task = await task_states.get_by_id(db, str(ctx.get("task_id") or ""))
        if task is not None and task.get("current_phase") == "blocked":
            blocker = parse_blocker(task)
            if blocker is None or str(blocker["blocked_at"]) == ctx.get("blocked_at"):
                continue
        # A CANCELLED task with a pending card is usually a Cancel tap whose
        # row write never happened (Cancel writes the phase first): say the
        # task was cancelled rather than that nobody answered.
        resolved_by = "system:task-unblock-standdown"
        if task is not None and task.get("current_phase") == "cancelled":
            resolved_by += ":task-cancelled"
        if await ar_crud.resolve(
            db,
            row["id"],
            status="cancelled",
            resolved_at=now_iso,
            resolved_by=resolved_by,
        ):
            count += 1
    return count


async def apply_tap(
    db: Any,
    request_id: str,
    choice: str,
    user_id: int,
    *,
    executor: Any = None,
) -> str:
    """Act on one tap; returns the label to show on the card.

    The row must be a pending ``task_unblock`` offering *choice*. Every write
    is conditional, so a second tap on any copy of the card does nothing.
    """
    row = await ar_crud.get_by_id(db, request_id)
    if row is None or row.get("action_type") != TASK_UNBLOCK_ACTION_TYPE:
        return CLOSED_LABEL
    ctx = _context(row)
    if row.get("status") != "pending" or choice not in (ctx.get("choices") or []):
        return CLOSED_LABEL
    resolved_by = f"telegram:button:{user_id}"
    now_iso = datetime.now(UTC).isoformat()
    task_id = str(ctx.get("task_id") or "")
    blocked_at = str(ctx.get("blocked_at") or "")
    if choice in ("retry", "resume"):
        # Only while the task is still BLOCKED, so a concurrent Cancel that
        # won never leaves an approved request for a cancelled task.
        ok = await ar_crud.approve_if_task_blocked(
            db,
            request_id,
            task_id=task_id,
            blocked_at=blocked_at,
            resolved_at=now_iso,
            resolved_by=resolved_by,
        )
        return _TAP_LABEL[choice] if ok else CLOSED_LABEL
    # Cancel: the phase first (only while this card is still pending, so a
    # concurrent Retry that won is never undone), then the row, so an answered
    # card never leaves the task BLOCKED.
    if not await cancel_blocked_task(
        db, task_id, executor=executor, while_pending=request_id, blocked_at=blocked_at
    ):
        if executor is not None and executor.has_run(task_id):
            return BUSY_LABEL
        return CLOSED_LABEL
    await ar_crud.resolve(
        db, request_id, status="rejected", resolved_at=now_iso, resolved_by=resolved_by
    )
    logger.info("Blocked task %s cancelled from its card (user %s)", task_id, user_id)
    return _TAP_LABEL["cancel"]
