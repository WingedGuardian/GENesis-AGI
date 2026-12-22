"""Taps on a blocked autonomy task's card: ``tunblock:<choice>:<request_id>``.

The card is sent by ``autonomy/task_unblock.py``. The caller has already
checked the allowlist; ``task_unblock.apply_tap`` decides whether the tap acts
(the row must be pending and offer the choice), so a tap on an old copy of a
card, or a second tap, changes nothing and says the card is no longer open.
"""

from __future__ import annotations

import logging

from genesis.autonomy.task_unblock import BUSY_LABEL, CLOSED_LABEL, apply_tap

log = logging.getLogger(__name__)


def _task_executor():
    """The server's task executor, or None (the legacy bridge has none)."""
    try:
        from genesis.runtime import GenesisRuntime

        return GenesisRuntime.instance().task_executor
    except Exception:
        log.debug("No runtime task executor for a card tap", exc_info=True)
        return None


async def _answer(query, text: str | None = None) -> None:
    try:
        if text is None:
            await query.answer()
        else:
            await query.answer(text=text, show_alert=True)
    except Exception:
        # A lost pop-up is the owner's only reply to a busy tap: say so.
        level = logging.DEBUG if text is None else logging.WARNING
        log.log(level, "Failed to answer card tap (stale?)", exc_info=True)


async def handle_task_unblock_tap(ctx, query, user) -> None:
    """Act on an authorized user's tap and add the outcome to the card.

    A busy answer (``BUSY_LABEL``) is shown as a pop-up and leaves the card and
    its buttons as they are, so the owner can tap again.
    """
    parts = (query.data or "").split(":", 2)
    if len(parts) != 3 or ctx.db is None:
        label = CLOSED_LABEL
    else:
        _, choice, request_id = parts
        try:
            label = await apply_tap(
                ctx.db,
                request_id,
                choice,
                user.id,
                executor=_task_executor(),
            )
        except Exception:
            # Leave the card and its buttons as they are, so the owner can tap again.
            log.error("Card tap %s failed; nothing recorded", query.data, exc_info=True)
            await _answer(query)
            return
        log.info("Card tap %s -> %s (user %s)", query.data, label, user.id)
        if label == BUSY_LABEL:
            await _answer(query, BUSY_LABEL)
            return
    await _answer(query)

    try:
        original = query.message.text_html or query.message.text or ""
        await query.edit_message_text(text=f"{original}\n\n<b>{label}</b>", parse_mode="HTML")
    except Exception:
        log.warning("Failed to edit the card after a tap", exc_info=True)
