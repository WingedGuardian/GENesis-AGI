"""Validator writers own separate admitted handles, never the health transaction."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime

import aiosqlite
from fastmcp.exceptions import ToolError
from pydantic import StrictInt

from genesis.db.connection import connect_aiosqlite_rw
from genesis.db.crud import follow_ups
from genesis.mcp.health import mcp
from genesis.session_awareness.pr_recording import (
    assess_recording,
    check_merge_commit,
    gh_pr_metadata,
)
from genesis.util.tasks import tracked_task

logger = logging.getLogger(__name__)


async def finish_connection(db):
    """Finish this same close under repeated cancellation, then propagate it."""
    cleanup = tracked_task(db.close(), name="validator-writer-close")
    interrupted = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            interrupted = True
    cleanup.result()
    if interrupted:
        raise asyncio.CancelledError


async def owned_call(shared, operation):
    """A returned operation result survives a later close/reporting failure."""
    if shared is None or not getattr(shared, "_db_path", None):
        raise ToolError("Service database path is unavailable")
    db = await connect_aiosqlite_rw(shared._db_path, existing_only=True, timeout=10)
    result = None
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA busy_timeout=5000")
        result = await operation(db)
    except BaseException:
        logger.warning("Validator operation outcome unconfirmed; re-read before retrying")
        raise
    finally:
        try:
            await finish_connection(db)
        except Exception as exc:
            if result is None:
                raise
            logger.warning("Validator operation completed; cleanup failed (%s)", type(exc).__name__)
            result = result | {
                "warning": "Operation completed; cleanup failed. Read state before retrying."
            }
    return result


async def private_create(shared, **fields):
    async def write(db):
        fid = await follow_ups.create_private(db, **fields)
        try:
            row = await follow_ups.get_by_id(db, fid)
            return {"id": fid, "status": row["status"], "item": row}
        except Exception as exc:
            logger.warning("Private create/replay completed; readback failed (%s)", type(exc).__name__)
            return {
                "id": fid,
                "warning": "Create or replay completed; readback unavailable. Re-read current state.",
            }

    return await owned_call(shared, write)


async def private_update(shared, follow_up_id, **fields):
    async def write(db):
        matches, outcome = await follow_ups.resolve_id(db, follow_up_id)
        if len(matches) != 1:
            raise ToolError("Private follow-up id is " + outcome)
        changed = await follow_ups.update_private(db, matches[0], **fields)
        return {"id": matches[0], "updated": changed}

    return await owned_call(shared, write)


async def private_list(db, *, status_filter, limit, include_tabled):
    if db is None:
        raise ToolError("Service database is unavailable")
    if status_filter and status_filter not in follow_ups._PRIVATE_STATUSES:
        raise ToolError("Invalid private follow-up status filter")
    limit = max(1, min(limit, 200))
    where = follow_ups.PRIVATE_FOLLOW_UP_SQL
    params = []
    if status_filter:
        where += " AND status = ?"
        params.append(status_filter)
    if not include_tabled:
        where += " AND kind = 'follow_up'"
    async with db.execute(
        f"SELECT * FROM follow_ups WHERE {where} ORDER BY created_at DESC, id LIMIT ?",  # noqa: S608
        (*params, limit),
    ) as cursor:
        rows = [dict(row) for row in await cursor.fetchall()]
    async with db.execute(
        f"SELECT status, COUNT(*) FROM follow_ups WHERE {where} GROUP BY status",  # noqa: S608 -- closed predicate, values bound
        params,
    ) as cursor:
        counts = dict(await cursor.fetchall())
    return {
        "items": rows,
        "counts": counts,
        "limit": limit,
        "returned": len(rows),
        "limit_hit": len(rows) == limit,
        "counts_scope": "same eligibility and filters; separate read",
    }


def _claude_cmdline(pid: int) -> bytes | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read()
    except OSError:
        return None


def _is_headless(cmdline: bytes | None) -> bool:
    """True only on positive proof of a ``claude -p``/``--print`` run.

    Unreadable reads as interactive, the direction that records no session.
    ``--print=`` is matched by prefix, as ``register_cc_session`` does.
    """
    if cmdline is None:
        return False
    return any(a in (b"-p", b"--print") or a.startswith(b"--print=") for a in cmdline.split(b"\x00"))


#: A claimed session id shorter than the per-turn tag's 8 characters is too
#: ambiguous to match against a row id prefix.
_MIN_CLAIM = 8


async def _latest_terminal_row(db, pid: int) -> str | None:
    """The most recently active terminal conversation registered under ``pid``."""
    async with db.execute(
        "SELECT id FROM cc_sessions WHERE pid = ? AND id = cc_session_id "
        "AND COALESCE(channel, '') = '' AND COALESCE(source_tag, '') != 'voice' "
        "ORDER BY last_activity_at DESC LIMIT 1",
        (pid,),
    ) as cursor:
        found = await cursor.fetchone()
    return found[0] if found else None


async def _record_session(db, kind: str, claimed: str | None = None) -> str | None:
    """The session to stamp beside ``kind`` on an MCP-path record (#4909).

    This server's environment is a snapshot from its spawn, so after a resume or
    a /clear its transcript id names the conversation before. The session-start
    hook registers each conversation as a terminal ``cc_sessions`` row under the
    claude process's pid, and the prompt hook refreshes ``last_activity_at``, so
    the live conversation is that pid's most recently active row (the reading
    ``memory/open_loops.py`` uses, #4015).

    A Claude Code caller states its own id (``claimed``, the per-turn session
    tag). It is stamped, in full, only when it names that row, and a claim that
    does not records nobody: a live conversation whose registration failed has
    no row, and the row before it must not stand in. With no claim, the snapshot
    is kept only when IT is that row, and else the record names nobody; that
    path keeps a residual, since a failed registration leaves the snapshot
    newest. So does a conversation resumed in another process whose own
    registration failed: its row keeps this pid while the other process's
    prompts keep touching it (the touch is keyed by id), so it can read as this
    process's newest. Both need a failed registration; healing the row's pid at
    the touch closes them. Never a row nobody claimed: the newest row can belong to a
    background agent of the same process (``memory/core.py``).
    No claude ancestor (a shared service) and a headless ``claude -p`` keep the
    snapshot: a headless process runs one conversation and never switches it
    mid-process, so its spawn-time id stays right, and it registers no row.
    """
    from genesis.caller_context import record_session_id

    snapshot = record_session_id(kind)
    claim = (claimed or "").strip()
    if kind != "claude" or (snapshot is None and not claim):
        return snapshot
    try:
        import os

        from genesis.util import proc_io

        pid = proc_io.claude_ancestor(os.getpid())
        if pid is None or _is_headless(_claude_cmdline(pid)):
            return snapshot
        live = await _latest_terminal_row(db, pid)
    except Exception:
        logger.warning("Live session lookup failed; recording no session", exc_info=True)
        return None
    if claim:
        # The caller said who it is; a row that is not that conversation never
        # stands in for it (its own row may have failed to register).
        return live if live and len(claim) >= _MIN_CLAIM and live.startswith(claim) else None
    return snapshot if live is not None and live == snapshot else None


def _today():
    """The UTC date a close is judged on; the backlog's "Rechecks due" read uses the same."""
    return datetime.now(UTC).date()


async def record_verification(
    evidence_json: str,
    pr: StrictInt,
    park: bool = False,
    note: str | None = None,
    verdict: str | None = None,
    dry_run: bool = False,
    *,
    session_id: str | None = None,
    pr_metadata_of=None,
) -> dict:
    """Derive a verification result; server calibration policy can force preview.

    Preview never changes the obligation. After an uncertain real response,
    re-read evidence/attempt_count before retrying: attempts are not idempotent.
    """
    from genesis.caller_context import client_kind
    from genesis.db.crud import pr_verifications as crud
    from genesis.mcp.external_profiles import current_external_profile
    from genesis.mcp.health.follow_up_tools import _get_db
    from genesis.session_awareness.codex_validator_config import dry_run_only
    from genesis.session_awareness.pr_evidence import (
        MAX_EVIDENCE_BYTES,
        Refusal,
        completeness_prompts,
        decide,
        parse_evidence,
        reason_for,
        rechecks_for,
        stored_evidence_json,
    )
    from genesis.session_awareness.pr_recording import _no_duplicates, attempt_note, resolve_repo

    # Read at the tool's entry, where the external-client profile is in force.
    profile = current_external_profile.get()
    kind = client_kind(profile.value if profile is not None else None)

    if len(evidence_json.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise ToolError("Evidence exceeds the byte cap; refused rather than truncated")
    doc = parse_evidence(json.loads(evidence_json, object_pairs_hook=_no_duplicates))
    if type(pr) is not int or pr != doc.pr:
        raise ToolError("Independent pr must match the evidence document")
    decision = decide(doc, park=park, asserted=verdict, note=note)
    if isinstance(decision, Refusal):
        raise ToolError(decision.message)
    prompts = completeness_prompts(doc)
    payload = stored_evidence_json(doc)
    if len(payload.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise ToolError("Canonical evidence exceeds the byte cap")
    forced = dry_run_only()
    preview = dry_run or forced
    shared = _get_db()
    if shared is None:
        raise ToolError("Service database is unavailable")

    async def record(db):
        if not await crud.tables_available(db) or not await crud._verdict_columns_available(db):
            raise ToolError("Verification schema is unavailable")
        target = resolve_repo(await crud.open_repos_for_pr(db, pr_number=pr), pr, doc.repo)
        try:
            actual = await asyncio.to_thread(pr_metadata_of or gh_pr_metadata, target, pr)
        except LookupError as exc:
            raise ToolError("Cannot check merge_commit: " + str(exc)) from None
        mismatch = check_merge_commit(doc.merge_commit, actual.merge_commit)
        if mismatch:
            raise ToolError(mismatch)
        tracking, refusal = await assess_recording(
            doc, decision, db=db, merge_commit=actual.merge_commit, today=_today
        )
        if refusal:
            if preview:
                raise ToolError(f"Derived verdict: {decision.verdict} (close refused)\n{refusal.message}")
            raise ToolError(refusal.message)
        closing = decision.closing and tracking.complete
        rechecks = rechecks_for(doc) if closing else []
        if rechecks and not await crud._rechecks_column_available(db):
            raise ToolError("Rechecks are owed but their column is unavailable; run the migration first")
        stamp = {"recorded_by": kind, "recorded_session": await _record_session(db, kind, session_id)}
        result = {
            **stamp,
            "repo": target,
            "pr": pr,
            "verdict": decision.verdict,
            "would_close": closing,
            "measurement_would_close": decision.closing,
            "tracking_complete": tracking.complete,
            "tracking": tracking.as_dict(),
            "completeness": "verified" if closing else (
                "tracking_pending" if decision.closing else "not_required"
            ),
            "dry_run": preview,
            "server_dry_run_only": forced,
            "recorded": False,
            "rechecks": rechecks,
            # The document's own declaration. On a recorded not-yet-done whose
            # tracking is complete, the picker waits the re-attempt window after it.
            "no_progress": doc.no_progress,
            # Questions to answer before a close; never stored, never a verdict.
            "prompts": prompts,
        }
        if preview:
            return result
        now = datetime.now(UTC).isoformat()
        if closing:
            changed = await crud.close_verification(
                db,
                repo=target,
                pr_number=pr,
                verdict=decision.verdict,
                reason=reason_for(doc, decision),
                evidence=payload,
                now=now,
                **stamp,
            )
        else:
            changed = (
                await crud.record_attempt(
                    db,
                    repo=target,
                    pr_number=pr,
                    verdict=decision.verdict,
                    note=(attempt_note(decision, note) if tracking.complete
                          else tracking.note(attempt_note(decision, note))),
                    evidence=payload,
                    now=now,
                    tracking_pending=not tracking.complete,
                    **stamp,
                )
                == "recorded"
            )
        if not changed:
            raise ToolError("Obligation changed; re-read before deciding whether to retry")
        return result | {"recorded": True}

    return await record(shared) if preview else await owned_call(shared, record)


@mcp.tool(task=False)
async def pr_verification_close(
    evidence_json: str,
    pr: StrictInt,
    park: bool = False,
    note: str | None = None,
    verdict: str | None = None,
    dry_run: bool = False,
    session_id: str | None = None,
) -> dict:
    """Derive a verification result; server calibration policy can force preview.

    Preview never changes the obligation. After an uncertain real response,
    re-read evidence/attempt_count before retrying: attempts are not idempotent.
    A Claude Code caller passes $CLAUDE_CODE_SESSION_ID, read from a Bash call
    (at least 8 characters of it), as session_id; without it, a record made after
    a resume or /clear names no session.
    """
    return await record_verification(
        evidence_json, pr, park, note, verdict, dry_run, session_id=session_id
    )
