"""Owner corrections become steering-rule proposals the owner approves (#2862, P3c).

A correction the owner makes is turned (by its source) into one short rule and
handed to :func:`propose`, which sends it to the owner as an ego proposal with
approve and reject on Telegram. Nothing is written to steering until the owner
approves; :func:`handle_steering_rule_resolution` then appends the rule through
``IdentityLoader.add_steering_rule``, the same locked, private, deduplicating
writer captured rules use. Undo is deleting the rule in the dashboard identity
editor.

:func:`propose` never raises into its caller and proposes nothing when:
- the lever is ``off`` or the source is not one this module knows;
- the rule is empty, longer than the digest shows, carries a credential, is
  refused by the writer, or is already in force;
- a proposal of the same rule, or from the same words, is pending, approved,
  executed or rejected (an unanswered proposal that was tabled may come back);
- the daily cap is reached (the extra ones are logged, never queued);
- the runtime has no proposal workflow.

Each source gates its own input to the owner's own words before calling here.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

ACTION_TYPE = "steering_rule"
#: Its own source, not an ego's: an ego cycle neither revises nor retires these.
_EGO_SOURCE = "steering_candidates"
_PREFIX = "Add a steering rule: "
#: The digest shows the first 400 characters of a proposal's content and 300 of
#: its rationale, so a rule and the owner's words must fit inside them whole.
_RULE_MAX = 400 - len(_PREFIX)
_WORDS_MAX = 250
_SOURCES = {"claude_code": "a Claude Code session", "genesis_chat": "a Genesis chat"}
#: A proposal in one of these statuses stops the same rule (or the same words)
#: being proposed again. Tabled, failed, withdrawn and expired do not: an
#: unanswered proposal may come back the next time the owner says it.
_BLOCKING = ("pending", "approved", "executed", "rejected")
_LOCK = asyncio.Lock()


def _norm(text: str) -> str:
    """The writer's own rule key (NFC, whitespace collapsed, case kept): two
    rules that differ only in case can name different files or flags."""
    from genesis.identity.loader import _rule_key

    return _rule_key(text)


def _loader():
    """The runtime's IdentityLoader, or a fresh one on the same directory."""
    try:
        from genesis.runtime._core import GenesisRuntime

        loader = getattr(GenesisRuntime.instance(), "_identity_loader", None)
        if loader is not None:
            return loader
    except Exception:
        logger.debug("no runtime identity loader; using a fresh one", exc_info=True)
    from genesis.identity.loader import IdentityLoader

    return IdentityLoader()


def _workflow():
    try:
        from genesis.runtime._core import GenesisRuntime

        return getattr(GenesisRuntime.instance(), "_ego_proposal_workflow", None)
    except Exception:
        logger.debug("no runtime proposal workflow", exc_info=True)
        return None


def _spec(proposal: dict) -> dict[str, Any]:
    raw = proposal.get("expected_outputs")
    if isinstance(raw, dict):
        return raw
    try:
        spec = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return spec if isinstance(spec, dict) else {}


async def propose(
    db,
    *,
    rule: str,
    original_words: str,
    source: str,
    session_id: str | None = None,
    workflow=None,
    loader=None,
) -> str | None:
    """Send *rule* to the owner as a steering-rule proposal. Returns its id, or None."""
    try:
        return await _propose(
            db,
            rule=rule,
            original_words=original_words,
            source=source,
            session_id=session_id,
            workflow=workflow,
            loader=loader,
        )
    except Exception:
        logger.warning("steering proposal failed (source %s)", source, exc_info=True)
        return None


async def _propose(db, *, rule, original_words, source, session_id, workflow, loader):
    from genesis.db.crud import ego as ego_crud
    from genesis.learning.steering_candidates_config import max_per_day, mode
    from genesis.security.output_scanner import redact_credentials

    if mode() == "off":
        return None
    if source not in _SOURCES:
        logger.warning("steering proposal refused: unknown source %r", source)
        return None
    rule = " ".join((rule or "").split())
    words = " ".join((original_words or "").split())
    if not rule or not words or len(rule) > _RULE_MAX or len(words) > _WORDS_MAX:
        logger.info(
            "steering proposal dropped: rule %d chars, words %d chars (limits %d, %d)",
            len(rule),
            len(words),
            _RULE_MAX,
            _WORDS_MAX,
        )
        return None
    if redact_credentials(rule)[0] != rule:
        logger.warning(
            "steering proposal dropped: the rule carries a credential (source %s)", source
        )
        return None
    words = redact_credentials(words)[0]
    loader = loader or _loader()
    verdict = await asyncio.to_thread(loader.steering_rule_verdict, rule)
    if verdict != "ok":
        logger.info("steering proposal dropped: %s", verdict)
        return None

    # The history read and the insert under one lock: two proposes in this
    # process cannot both pass the dedup and the daily cap. propose() runs only
    # in the server process, so no other process inserts these rows.
    async with _LOCK:
        history = await ego_crud.list_proposals_by_action_type(db, ACTION_TYPE)
        seen_rules: set[str] = set()
        seen_words: set[str] = set()
        for p in history:
            if p.get("status") in _BLOCKING:
                spec = _spec(p)
                seen_rules.add(_norm(spec.get("rule") or ""))
                seen_words.add(_norm(spec.get("original_words") or ""))
        if _norm(rule) in seen_rules or _norm(words) in seen_words:
            logger.info("steering proposal dropped: already proposed (source %s)", source)
            return None
        since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        cap = max_per_day()
        if sum(1 for p in history if (p.get("created_at") or "") >= since) >= cap:
            logger.info("steering proposal dropped: %d already proposed in 24 hours", cap)
            return None

        workflow = workflow or _workflow()
        if workflow is None:
            logger.info("steering proposal dropped: no proposal workflow in this process")
            return None
        proposal = {
            "action_type": ACTION_TYPE,
            "action_category": "steering",
            "content": f"{_PREFIX}{rule}",
            "rationale": f'From your words in {_SOURCES[source]}: "{words}"',
            "confidence": 0.8,
            "urgency": "low",
            "expected_outputs": {
                "rule": rule,
                "original_words": words,
                "source": source,
                "session_id": session_id,
            },
        }
        batch_id, ids, _ = await workflow.create_batch([proposal], ego_source=_EGO_SOURCE)
        if not ids:
            return None
    if await workflow.send_digest(batch_id, ego_source=_EGO_SOURCE) is None:
        # No later digest re-sends it. The row stays pending on the dashboard
        # proposals list, which resolves it through the same handler, until
        # auto-tabling retires it (at most 14 days); a tabled row may be
        # proposed again.
        logger.warning(
            "steering rule proposed (%s) but its Telegram digest was not delivered; "
            "it is on the dashboard proposals list",
            ids[0],
        )
    else:
        logger.info("steering rule proposed (%s, source %s)", ids[0], source)
    return ids[0]


async def handle_steering_rule_resolution(db, proposal: dict, status: object) -> bool:
    """On approval, append the proposal's rule to steering. Returns whether it acted.

    Marks the proposal ``executed`` when the rule was written or was already in
    force, and ``failed`` (with the reason) when the writer refuses it or errors.
    A reject writes nothing.
    """
    if proposal.get("action_type") != ACTION_TYPE:
        return False
    if getattr(status, "value", status) != "approved":
        return False
    from genesis.db.crud import ego as ego_crud

    # Claim the row (approved -> executed) before anything is written. A cancel
    # only revokes an approved row, so once claimed it cannot land mid-write;
    # if the cancel came first, the claim fails and nothing is written.
    if not await ego_crud.claim_proposal_for_dispatch(db, proposal["id"]):
        logger.info("steering rule %s not written: no longer approved", proposal.get("id"))
        return True
    rule = _spec(proposal).get("rule") or ""
    if proposal.get("content") != f"{_PREFIX}{rule}":
        # The owner approved the text shown; write only if it is this rule.
        await ego_crud.finish_claimed_proposal(
            db,
            proposal["id"],
            status="failed",
            user_response="not written: text changed after proposal",
        )
        return True
    loader = _loader()
    try:
        wrote = await asyncio.to_thread(loader.add_steering_rule, rule)
        if wrote:
            outcome, note = "executed", "written to STEERING.local.md"
        else:
            verdict = await asyncio.to_thread(loader.steering_rule_verdict, rule)
            if verdict == "in_force":
                outcome, note = "executed", "already in force; nothing written"
            else:
                outcome, note = "failed", f"not written: {verdict}"
    except Exception as exc:
        logger.warning("steering rule write failed for %s", proposal.get("id"), exc_info=True)
        outcome, note = "failed", f"not written: {type(exc).__name__}"
    # A crash between the claim and this line leaves the row executed and
    # "dispatching"; the window is the length of one append.
    await ego_crud.finish_claimed_proposal(db, proposal["id"], status=outcome, user_response=note)
    return True
