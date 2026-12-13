"""Detached repo-pulse worker (session-manager PR-4a) — the run loop.

Spawned by the SessionStart hook (fire-and-forget; zero impact on the
hook's 5s budget — one gh round-trip alone exceeds it). Enumerates PRs
merged since the GLOBAL cursor, reconciles prior proposals against the
current ledger, matches new PRs against OPEN ledger rows across ALL
sessions (exact marker tier + fuzzy Haiku tier), and records annotations.
The ONLY live-ledger write is the exact tier's marker-triggered absorb in
``live`` mode — an UPDATE through ``session_charters.ledger_update`` with
PR evidence, reversible via ``session_ledger_update``. Fuzzy results are
proposals in every mode.

Discipline (ledger_worker lineage):

- Own short-lived DB connections; the server's SerializedConnection is
  never touched. All failures are recorded, never raised — nothing is
  attached to read a detached process's exit status.
- Worker-owned GLOBAL cursor (``~/.genesis/repo_pulse/cursor.json``):
  ``last_merged_at`` advances ONLY after an ok run's rows commit
  (monotonic max under the flock), so failed/timeout/pre-migration runs
  self-heal by re-covering their window — the annotation unique index and
  the per-pair re-absorb guard absorb the re-coverage. ``last_run_ts``
  updates on every RECORDED outcome and drives the debounce.
- Global flock (``pulse.lock``): the loser records ``lock_busy`` and
  exits, cursor-safe. Debounce is checked under the lock; a debounced
  worker exits silently with NO run row (debounced rows would swamp the
  run-table denominator).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.db.crud import follow_ups as followups_crud
from genesis.db.crud import pending_issue_posts as pip_crud
from genesis.db.crud import pr_verifications as verif_crud
from genesis.db.crud import repo_pulse as pulse_crud
from genesis.db.crud.session_charters import ledger_all, ledger_update
from genesis.env import genesis_db_path, genesis_home
from genesis.session_awareness.doc_paths import is_doc_path
from genesis.session_awareness.headless import run_headless_json
from genesis.session_awareness.repo_pulse import (
    PROMPT_VERSION,
    PULSE_MODEL,
    PULSE_TIMEOUT_S,
    build_fuzzy_prompt,
    match_closed_issues,
    match_exact,
    match_followup,
    match_issue_state_closures,
    open_prs_cache_path,
    parse_matches,
    referenced_issue_numbers,
)
from genesis.session_awareness.repo_pulse_config import (
    effective_mode,
    knob_bool,
    knob_int,
    load_config,
)
from genesis.session_awareness.repo_pulse_gh import (
    list_issue_states,
    list_merged_prs,
    list_open_prs,
    list_pr_files,
    resolve_default_branch,
)

CURSOR_FILENAME = "cursor.json"
LOCK_FILENAME = "pulse.lock"

OPEN_STATUSES = ("open", "in_progress")
# A proposal still unresolved after this long is noise, not signal — the
# reconcile sweep retires it so precision math stays about decisions made.
STALE_PROPOSAL_DAYS = 30


def _pulse_root() -> Path:
    # genesis_home() (honors GENESIS_HOME), NOT a bare Path.home(), so a relocated
    # install persists the lock/cursor + the open-PR cache/seen sidecars together —
    # and the reader hook (repo_pulse._pulse_home) resolves the SAME directory.
    return genesis_home() / "repo_pulse"


def _now_dt() -> datetime:
    return datetime.now(UTC)


def _now() -> str:
    return _now_dt().isoformat()


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        os.write(fd, json.dumps(data).encode())
    finally:
        os.close(fd)
    os.replace(tmp, str(path))


def _read_cursor(root: Path) -> dict:
    try:
        data = json.loads((root / CURSOR_FILENAME).read_text())
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {
        "last_merged_at": None,
        "last_run_ts": None,
        "runs": 0,
        "verification_through": None,
        "verification_repo": None,
    }


def _write_cursor(
    root: Path,
    prior: dict,
    *,
    merged_at: str | None,
    verification_through: str | None = None,
    verification_repo: str | None = None,
    verification_reset: bool = False,
) -> None:
    """Update the cursor after a RECORDED run.

    ``last_merged_at`` holds gh's own mergedAt strings (one consistent
    format, so lexicographic max == chronological max — never mix a
    locally-formatted timestamp in). It advances monotonically and only
    when ``merged_at`` is passed (ok runs); failed/no_new_prs runs update
    only ``last_run_ts`` (the debounce basis) + the run counter. ``prior``
    was read under the flock, so max() against it is race-free.

    ``verification_through`` is the PR-verification lane's OWN watermark, and
    it exists because that lane can be switched off independently while the
    shared cursor keeps advancing (Codex P2, PR #1836). With one cursor, every
    PR merged during a `verification_enabled: false` window fell permanently
    behind it: the lane never saw those PRs again, so the one-row-per-merged-PR
    invariant broke for good — silently, since nothing reports a row that was
    never opened. It advances ONLY on a tick where the lane actually ran to
    completion, so a disabled (or failed) lane leaves it standing while
    ``last_merged_at`` moves on.
    """
    last = prior.get("last_merged_at")
    if merged_at is not None:
        last = max(str(last), merged_at) if last else merged_at
    verif = prior.get("verification_through")
    if verification_reset:
        # The repository changed under this cursor. CLEAR the watermark rather
        # than advancing or preserving it: a foreign timestamp is not
        # information about this repository, and the next tick then derives its
        # window from the plain lookback and re-covers correctly.
        _atomic_write_json(
            root / CURSOR_FILENAME,
            {
                "last_merged_at": (
                    max(str(last), merged_at) if (last and merged_at) else (merged_at or last)
                ),
                "last_run_ts": _now(),
                "runs": int(prior.get("runs") or 0) + 1,
                "verification_through": None,
                "verification_repo": verification_repo,
            },
        )
        return
    if verification_through is not None:
        # The monotonic max is only valid WITHIN one repository. Across a
        # change of repo it carries the FOREIGN watermark forward whenever the
        # old one is newer — which is the very thing the reset on the read side
        # exists to prevent, defeated by the write side (CodeRabbit Major,
        # PR #1836). Both halves of a stored pair have to agree about identity:
        # I had fixed the reader and left the writer monotonic.
        prior_repo = prior.get("verification_repo")
        same_repo = not verification_repo or not prior_repo or prior_repo == verification_repo
        if verif and same_repo:
            verif = max(str(verif), verification_through)
        else:
            verif = verification_through
    _atomic_write_json(
        root / CURSOR_FILENAME,
        {
            "last_merged_at": last,
            "last_run_ts": _now(),
            "runs": int(prior.get("runs") or 0) + 1,
            "verification_through": verif,
            # Stored WITH the watermark: a timestamp from another repository is
            # not information about this one, and the reader discards it rather
            # than applying it (see `verification_repo` at the run's head).
            "verification_repo": (
                verification_repo
                if verification_through is not None
                else prior.get("verification_repo")
            ),
        },
    )


def _parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except Exception:
        return None


def _within_minutes(ts: str | None, minutes: int) -> bool:
    if not ts:
        return False
    dt = _parse_iso(ts)
    return dt is not None and (_now_dt() - dt) < timedelta(minutes=minutes)


def _since_date(cursor_merged_at: str | None, lookback_days: int) -> str:
    """gh search date (YYYY-MM-DD, date-granular). With a cursor: its date —
    re-covering up to a day behind is by design (the exact ISO filter runs
    client-side). Without: lookback_days back, never all history."""
    if cursor_merged_at:
        dt = _parse_iso(cursor_merged_at)
        if dt is not None:
            return dt.date().isoformat()
    return (_now_dt() - timedelta(days=lookback_days)).date().isoformat()


def _evidence_names_pr(evidence: str | None, pr_number: int) -> bool:
    """Attribution guard: 'confirmed' requires the absorbing evidence to name
    the SAME PR — an item absorbed for a different PR must not inflate the
    fuzzy tier's precision."""
    return bool(evidence) and re.search(rf"#\s*{int(pr_number)}\b", evidence) is not None


def _connect_rw(db_path: Path | str):
    """Return a writable connection only while the DB is not quarantined."""
    from genesis.db.connection import connect_aiosqlite_rw

    return connect_aiosqlite_rw(db_path, timeout=10)


async def _record_telemetry(
    db_path: Path | str, status: str, detail: str, model: str | None = None
) -> bool:
    """Best-effort call_site_last_run row for the neural monitor."""
    try:
        from genesis.observability.call_site_recorder import record_last_run_detached

        return await record_last_run_detached(
            str(db_path),
            "repo_pulse",
            provider="cc",
            model_id=model or PULSE_MODEL,
            response_text=f"status={status}|{detail}"[:200],
            success=status in ("ok", "no_new_prs"),
        )
    except Exception:
        return False


async def _record_run(db_path: Path | str, **kwargs) -> bool:
    """One short-lived RW connection: run row + annotations, single commit.

    Returns False when the write demonstrably did not land (pre-migration
    tables, locked DB) — the caller must then leave the cursor alone.
    """

    try:
        async with _connect_rw(db_path) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            return await pulse_crud.record_run(db, **kwargs)
    except Exception:
        return False


async def _load_open_items(db_path: Path | str) -> list[dict] | None:
    """Open/in_progress ledger rows across ALL sessions, newest first.

    Returns None on ANY read failure — a failed snapshot is NOT an empty
    one. Proceeding with [] would record an ok run and advance the cursor
    past PRs whose matches were never computed, skipping those closures
    forever; the caller must fail the run and keep the cursor instead
    (Codex P2 on #1081). ledger_all is COMPLETE (keyset-paginated, raising
    tripwire) so truncation can't silently hide newer open rows either —
    its tripwire raise lands in the except below, which fails the run."""
    import aiosqlite

    try:
        async with aiosqlite.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
            db.row_factory = aiosqlite.Row
            rows = await ledger_all(db)
    except Exception:
        return None
    open_rows = [r for r in rows if r.get("status") in OPEN_STATUSES]
    open_rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return open_rows


async def _load_open_followups(db_path: Path | str) -> list[dict] | None:
    """Open HOT follow_up rows (kind='follow_up', pending/in_progress), newest first.

    The follow-up analogue of _load_open_items. Fail-closed on a genuine read
    failure (None → keep the cursor, re-cover next run). But a MISSING follow_ups
    table is a pre-migration/bootstrap state, NOT a read failure — there are no
    follow-ups to reconcile, so it returns [] (skip the lane) rather than failing
    an otherwise-good run (mirrors the pulse-store pre-migration guard). Excludes
    the cold 'tabled' lane and terminal rows; pinned rows ARE loaded (a marker
    hit on a pinned row is a proposal, never an auto-absorb — the caller
    enforces that). Union of pending + in_progress matches ``absorb_followup``'s
    WHERE clause.
    """
    import aiosqlite

    try:
        async with aiosqlite.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='follow_ups'"
            )
            if not await cur.fetchone():
                return []  # pre-migration / bare DB — nothing to reconcile, skip
            rows = await followups_crud.get_open_followups(db)  # ONE consistent snapshot
    except Exception:
        return None
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows


async def _load_posted_index(db_path: Path | str, repo: str) -> dict[int, str] | None:
    """POSTED, follow_up-sourced issues in *repo* as ``issue_number → follow_up id``
    (the WS-A close-loop join). Mirrors ``_load_open_followups``'s fail posture: a
    MISSING ``pending_issue_posts`` table is a pre-#1341 install (nothing posted to
    reconcile) → ``{}`` (skip the lane); a genuine read failure → ``None`` (fail the
    run, keep the cursor, re-cover next run).
    """
    import aiosqlite

    try:
        async with aiosqlite.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='pending_issue_posts'"
            )
            if not await cur.fetchone():
                return {}  # pre-#1341 / bare DB — nothing posted to reconcile, skip
            return await pip_crud.posted_index_for_repo(db, repo)
    except Exception:
        return None


async def _reconcile(db_path: Path | str, now_iso: str) -> dict[str, int]:
    """Sweep 'proposed' annotations against the current ledger state.

    Resolutions ARE the fuzzy tier's precision measurement:
    absorbed-with-same-PR-evidence → confirmed; absorbed otherwise →
    superseded (attribution guard); dropped → rejected; done → superseded
    (shipped, not attributed); still-open past STALE_PROPOSAL_DAYS →
    superseded (stale). Best-effort — a failed sweep never blocks the run.
    """
    import aiosqlite

    from genesis.db.integrity import assert_not_quarantined

    assert_not_quarantined(db_path)
    counts: dict[str, int] = {}
    try:
        async with _connect_rw(db_path) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            proposed = await pulse_crud.list_annotations(db, status="proposed")
            if not proposed:
                return counts
            ledger = {r["id"]: r for r in await ledger_all(db)}
            for ann in proposed:
                # Dispatch by store: a follow_up-target proposal must be
                # resolved against follow_up state, NOT the ledger dict (else it
                # is 'item_missing' → superseded every run — the architect
                # BLOCKER). This IS the per-store filter for the ledger read too.
                if (ann.get("target_kind") or "ledger") == "follow_up":
                    fu = await followups_crud.get_by_id(db, ann["item_id"])
                    resolution = _followup_resolution_for(ann, fu, now_iso)
                else:
                    resolution = _resolution_for(ann, ledger.get(ann["item_id"]), now_iso)
                if resolution is None:
                    continue
                status, ref = resolution
                if await pulse_crud.resolve_annotation(
                    db, ann["id"], status=status, resolved_at=now_iso, resolution_ref=ref
                ):
                    counts[status] = counts.get(status, 0) + 1
    except Exception:
        return counts
    return counts


def _resolution_for(ann: dict, item: dict | None, now_iso: str) -> tuple[str, str] | None:
    if item is None:
        return "superseded", "item_missing"
    status = item.get("status")
    if status == "absorbed":
        if _evidence_names_pr(item.get("evidence"), ann["pr_number"]):
            return "confirmed", f"absorbed with PR #{ann['pr_number']} evidence"
        return "superseded", "absorbed_via_other_evidence"
    if status == "dropped":
        return "rejected", "item_dropped"
    if status == "done":
        return "superseded", "done_not_attributed"
    # open / in_progress — leave live proposals alone until they go stale
    observed = _parse_iso(ann.get("observed_at") or "")
    now_dt = _parse_iso(now_iso)
    if observed and now_dt and (now_dt - observed) > timedelta(days=STALE_PROPOSAL_DAYS):
        return "superseded", f"stale_{STALE_PROPOSAL_DAYS}d"
    return None


def _followup_resolution_for(ann: dict, item: dict | None, now_iso: str) -> tuple[str, str] | None:
    """Resolution mapping for a follow_up-target proposal — the follow-up
    analogue of _resolution_for, reading follow_up state (NOT ledger). Without
    this, the reconcile sweep looks a follow_up id up in the ledger dict, finds
    nothing, and supersedes the proposal every run (the architect BLOCKER).

    completed-with-this-PR-evidence → confirmed; completed otherwise →
    superseded (shipped, not attributed); failed → rejected; deleted → superseded
    (missing); still-open past STALE_PROPOSAL_DAYS → superseded (stale).
    """
    if item is None:
        return "superseded", "followup_missing"
    status = item.get("status")
    if status == "completed":
        if _evidence_names_pr(item.get("resolution_notes"), ann["pr_number"]):
            return "confirmed", f"completed with PR #{ann['pr_number']} evidence"
        return "superseded", "completed_via_other_evidence"
    if status == "failed":
        return "rejected", "followup_failed"
    # pending / in_progress / blocked / scheduled — leave live proposals until stale
    observed = _parse_iso(ann.get("observed_at") or "")
    now_dt = _parse_iso(now_iso)
    if observed and now_dt and (now_dt - observed) > timedelta(days=STALE_PROPOSAL_DAYS):
        return "superseded", f"stale_{STALE_PROPOSAL_DAYS}d"
    return None


def _annotation(tier: str, status: str, item: dict, pr: dict, **over) -> dict:
    ann = {
        "id": uuid.uuid4().hex,
        "observed_at": _now(),
        "tier": tier,
        "item_id": item["id"],
        "item_session_id": item.get("session_id"),
        "item_text": str(item.get("text") or "")[:300],
        "pr_number": pr["number"],
        "pr_title": str(pr.get("title") or "")[:200],
        "pr_merged_at": pr.get("mergedAt"),
        "confidence": None,
        "rationale": None,
        "status": status,
    }
    ann.update(over)
    return ann


def _followup_annotation(status: str, item: dict, pr: dict, **over) -> dict:
    """Build a follow_up-target annotation. Reuses _annotation for the common
    fields, then stamps target_kind and overrides the item-shape-divergent
    columns: follow_ups carry ``content``/``source_session``, not
    ``text``/``session_id``. Follow-up lane is exact-only, so tier is 'exact'."""
    ann = _annotation("exact", status, item, pr, **over)
    ann["target_kind"] = "follow_up"
    ann["item_text"] = str(item.get("content") or "")[:300]
    ann["item_session_id"] = item.get("source_session")
    return ann


def _issue_pseudo_pr(issue: dict) -> dict:
    """Annotation-shaped stand-in for a closed issue.

    ``repo_pulse_annotations`` has no issue-number column (its key is
    ``pr_number``), so a state-only match rides the issue number there: issues
    and PRs share ONE number sequence in a repository, so the value is
    unambiguous within the repo and gives the lane its natural per-issue dedup
    key. The title is prefixed so a human reading the annotation can tell it was
    not a PR. ``mergedAt`` carries the issue's ``closedAt``: that is the
    closure EVENT's identity (a reopen + reclose yields a new ``closedAt``),
    stored in the annotation's ``pr_merged_at`` column so replays of the same
    closure can be told from distinct later closures.
    """
    number = issue["number"]
    title = str(issue.get("title") or "").strip()
    return {
        "number": number,
        "title": f"issue #{number}: {title}"[:200] if title else f"issue #{number}",
        "mergedAt": issue.get("closed_at"),
    }


def _closure_reason_from_rationale(rationale: str | None) -> str | None:
    """State reason an issue-state/issue-close rationale encodes, or None."""
    text = str(rationale or "")
    if "not planned" in text:
        return "NOT_PLANNED"
    if "closed as completed" in text or text.startswith("issue-close"):
        return "COMPLETED"
    return None


def _prior_repo_pulse_closure_times(notes: str | None, issue_number: int) -> list[str]:
    """Closed-at timestamps of prior repo-pulse completions OF THIS ISSUE.

    Read from the follow_up's own ``resolution_notes`` — the durable record
    ``absorb_followup`` appends to and a reopen does not clear. Unlike the
    annotation store this survives retention pruning, and unlike the
    annotation key it names the ISSUE (the issue-close lane records its
    evidence with the issue it handled), so a PR-mediated completion counts
    here even though its annotation sits under the PR number.
    """
    if not notes:
        return []
    pattern = re.compile(
        rf"issue #{int(issue_number)}\b[^\n]*?\(closed\s+([0-9][^)\s]*)\)[^\n]*\[repo-pulse"
    )
    return pattern.findall(str(notes))


def _ts_after_all(ts: str, times: list[str]) -> bool:
    """True iff *ts* is strictly later than every timestamp in *times*."""
    parsed = _parse_iso(ts)
    for other in times:
        other_parsed = _parse_iso(other)
        if parsed is not None and other_parsed is not None:
            if not parsed > other_parsed:
                return False
        elif not str(ts) > str(other):
            return False
    return True


def _ts_within_seconds(a: str | None, b: str | None, seconds: int) -> bool:
    pa, pb = _parse_iso(str(a or "")), _parse_iso(str(b or ""))
    return pa is not None and pb is not None and abs((pa - pb).total_seconds()) <= seconds


def _is_same_closure_event(
    prior: dict, *, closed_at: str | None, reason: str | None, notes_show_newer: bool
) -> bool:
    """Whether an existing issue-number annotation IS the closure being observed.

    Same ``closedAt`` -> same event (replay: skip). A different ``closedAt``
    is a distinct closure (reopen + reclose: the prior observation is
    superseded). Legacy rows carry no ``closedAt`` (NULL ``pr_merged_at``):
    an 'applied' legacy row cannot be distinguished from a replay, so it
    blocks — unless the follow_up's own notes prove a strictly newer closure
    (``notes_show_newer``); a legacy proposal blocks only when its recorded
    reason matches the observed one.

    The comparison is tolerant of small clock skew (≤120 s) between
    ``closedAt`` and ``pr_merged_at`` so that a closure recorded a second
    after merge does not create a spurious new event.
    """
    if notes_show_newer:
        return False
    prior_closed = prior.get("pr_merged_at")
    if closed_at and prior_closed:
        pa, pb = _parse_iso(str(closed_at)), _parse_iso(str(prior_closed))
        if pa is not None and pb is not None:
            return _ts_within_seconds(closed_at, prior_closed, 120)
        return str(closed_at) == str(prior_closed)
    if prior.get("status") == "applied":
        return True
    return _closure_reason_from_rationale(prior.get("rationale")) == reason


async def _issue_state_lane(
    db_path: Path | str,
    *,
    repo: str | None,
    prs: list[dict],
    mode: str,
    run_id: str,
    detail_notes: list[str],
) -> tuple[list[dict], int]:
    """Observe issue closure DIRECTLY for the issues Genesis filed (issue #1779).

    The PR lanes only see a close a merged PR mediates (``Closes #N`` on a
    default-branch PR). A maintainer closing by hand, a not-planned/duplicate
    close, a direct push, or a PR without the keyword all close the issue and
    leave the follow-up pending forever. This lane reads the issues' own state
    for the BOUNDED set Genesis created (``posted_index`` intersected with
    still-open follow-ups), so every one of those closes is observed.

    Outcomes are deliberately split by GitHub's state reason:

    - CLOSED as COMPLETED -> absorb in ``live`` mode, like the PR-close lane
      (pinned rows and ``propose_only`` get a proposal instead).
    - CLOSED as NOT_PLANNED (or with no reason reported) -> PROPOSAL ONLY,
      never an auto-write: an abandoned issue is not evidence the follow-up's
      work is done, and follow_ups has no 'dropped' status to move it to. The
      proposal (surfaced by ``follow_up_list``) is the stale signal the issue
      asks for, and a human decides.
    - a ``pinned`` row is never auto-resolved (proposal only), as in every lane.

    Non-fatal by design: the read is stateless and re-runs every tick, so a
    failure only delays the observation. Unlike the cursor-driven PR lanes there
    is no window that a failed read could permanently skip.

    Dedup is by closure EVENT (issue + ``closedAt``), not by issue alone: a
    replay of the closure already handled — including one handled by the
    PR-close lane or since pruned from the annotation store — never
    re-completes a reopened follow_up, while a reopen + reclose (new
    ``closedAt``) supersedes the earlier observation and takes effect.

    Returns ``(annotations, n_matches)``.
    """
    if not repo:
        return [], 0
    posted_index = await _load_posted_index(db_path, repo)
    if posted_index is None:
        detail_notes.append("issue_state posted_index_read_failed")
        return [], 0
    if not posted_index:
        return [], 0
    followup_items = await _load_open_followups(db_path)
    if followup_items is None:
        detail_notes.append("issue_state followup_read_failed")
        return [], 0
    followup_index = {str(f["id"]): f for f in followup_items if f.get("id")}
    candidates = sorted(
        number
        for number, followup_id in posted_index.items()
        if str(followup_id) in followup_index
    )
    if not candidates:
        return [], 0
    # Attribution priority: an issue a merged PR in THIS window closes is the PR
    # lane's match below; the weaker state-only evidence must not preempt it.
    pr_linked = referenced_issue_numbers(prs, run_repo=repo)
    candidates = [n for n in candidates if n not in pr_linked]
    if not candidates:
        return [], 0
    listing = await list_issue_states(candidates, repo=repo)
    if "error" in listing:
        detail_notes.append(f"issue_state_read_failed: {str(listing['error'])[:120]}")
        if not listing.get("issues"):
            return [], 0
        # Partial read: the surviving issues are still evidence — process
        # them (the note above records what could not be read).
    issue_states = listing.get("issues") or {}
    matches = match_issue_state_closures(issue_states, posted_index, followup_index)
    # Issues observed OPEN again: an earlier closure proposal for one is
    # stale the moment the issue reopens, so it is superseded below rather
    # than left to misdescribe the follow_up until the stale sweep.
    reopened: list[tuple[dict, int]] = []
    for number, state in issue_states.items():
        if not isinstance(state, dict) or str(state.get("state") or "").upper() != "OPEN":
            continue
        followup_id = posted_index.get(number)
        item = followup_index.get(str(followup_id)) if followup_id else None
        if item is not None:
            reopened.append((item, number))
    if not matches and not reopened:
        return [], 0
    import aiosqlite

    annotations: list[dict] = []
    n_matches = 0
    async with _connect_rw(db_path) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        db.row_factory = aiosqlite.Row
        if not await pulse_crud.tables_available(db):
            return [], 0
        n_reopened = 0
        for item, number in reopened:
            prior = await pulse_crud.annotation_by_key(
                db, "exact", item["id"], number, target_kind="follow_up"
            )
            if (
                prior is not None
                and prior.get("status") == "proposed"
                and await pulse_crud.resolve_annotation(
                    db,
                    prior["id"],
                    status="superseded",
                    resolved_at=_now(),
                    resolution_ref="issue_reopened",
                )
            ):
                n_reopened += 1
        if n_reopened:
            detail_notes.append(f"issue_state reopened_superseded={n_reopened}")
        for m in matches:
            item, issue = m["item"], m["issue"]
            pseudo_pr = _issue_pseudo_pr(issue)
            closed_at = issue.get("closed_at")
            # Closure-EVENT dedup (not per-issue): this lane re-reads current
            # state every tick, so the guard must tell a replay of the closure
            # already handled from a distinct later closure of the same issue.
            # The durable first line is the follow_up's own resolution_notes:
            # a prior repo-pulse completion OF THIS ISSUE at or after the
            # observed closedAt means this closure already completed the
            # follow_up once (possibly via the PR lane, possibly before the
            # annotation was pruned) — a reopened follow_up must not be
            # re-completed by it. Only a strictly newer closedAt is new
            # evidence.
            prior_times = _prior_repo_pulse_closure_times(
                item.get("resolution_notes"), issue["number"]
            )
            notes_show_newer = False
            if prior_times:
                if not closed_at or not _ts_after_all(str(closed_at), prior_times):
                    continue
                notes_show_newer = True
            if closed_at and not notes_show_newer:
                # PR-mediated completions recorded before the issue was
                # associated in the evidence sit under the PR number: an
                # 'applied' issue-close annotation whose mergedAt is the
                # observed closure time (GitHub closes the issue at merge)
                # is the same event.
                handled_by_pr = False
                for ann in await pulse_crud.list_annotations(
                    db, target_kind="follow_up", item_ids=[item["id"]], limit=2000
                ):
                    if ann.get("status") != "applied":
                        continue
                    if not str(ann.get("rationale") or "").startswith("issue-close"):
                        continue
                    if _ts_within_seconds(ann.get("pr_merged_at"), str(closed_at), 120):
                        handled_by_pr = True
                        break
                if handled_by_pr:
                    continue
            prior = await pulse_crud.annotation_by_key(
                db, "exact", item["id"], pseudo_pr["number"], target_kind="follow_up"
            )
            if prior is not None:
                if _is_same_closure_event(
                    prior,
                    closed_at=str(closed_at) if closed_at else None,
                    reason=issue.get("state_reason"),
                    notes_show_newer=notes_show_newer,
                ):
                    continue  # replay of the same closure event
                # Distinct later closure: the prior observation (e.g. a
                # not-planned proposal) is superseded by this event. Since
                # the unique index now includes ``pr_merged_at``, the old row
                # is kept and the new annotation coexists under a different key.
            n_matches += 1
            pinned = bool(item.get("pinned"))
            completed = issue.get("state_reason") == "COMPLETED"
            if completed and mode == "live" and not pinned:
                evidence = (
                    f"issue #{issue['number']}: {str(issue.get('title') or '')[:120]} "
                    f"(closed {issue.get('closed_at') or 'date unknown'}) "
                    "[repo-pulse issue-state]"
                )
                if await followups_crud.absorb_followup(
                    db, item["id"], evidence=evidence, require_unpinned=True, commit=False
                ):
                    applied = _followup_annotation(
                        "applied",
                        item,
                        pseudo_pr,
                        rationale="issue-state (closed as completed)",
                    )
                    await pulse_crud.insert_annotation(db, applied, run_id=run_id, commit=True)
                    annotations.append(applied)
                    continue
                annotations.append(
                    _followup_annotation(
                        "proposed",
                        item,
                        pseudo_pr,
                        rationale="issue-state (closed as completed, absorb missed)",
                    )
                )
            elif not completed:
                reason = (
                    "not planned"
                    if issue.get("state_reason") == "NOT_PLANNED"
                    else "reason unknown"
                )
                annotations.append(
                    _followup_annotation(
                        "proposed", item, pseudo_pr, rationale=f"issue-state (closed as {reason})"
                    )
                )
            elif pinned:
                annotations.append(
                    _followup_annotation(
                        "proposed",
                        item,
                        pseudo_pr,
                        rationale="issue-state (closed as completed, pinned, proposal-only)",
                    )
                )
            else:  # propose_only
                annotations.append(
                    _followup_annotation(
                        "proposed",
                        item,
                        pseudo_pr,
                        rationale="issue-state (closed as completed, propose_only)",
                    )
                )
    return annotations, n_matches


async def run_pulse_worker(
    *,
    trigger: str = "manual",
    force: bool = False,
    claude_path: str = "claude",
    db_path: Path | str | None = None,
    lookback_days: int | None = None,
) -> dict:
    """One pulse run. Returns the outcome dict, never raises."""
    try:
        return await _run(
            trigger=trigger,
            force=force,
            claude_path=claude_path,
            db_path=db_path or genesis_db_path(),
            lookback_days=lookback_days,
        )
    except Exception as exc:  # noqa: BLE001 — detached: record, never raise
        return {"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}


async def _run(
    *,
    trigger: str,
    force: bool,
    claude_path: str,
    db_path: Path | str,
    lookback_days: int | None,
) -> dict:
    if os.environ.get("GENESIS_REPO_PULSE_DISABLED") == "1":
        return {"status": "skipped_disabled"}
    mode = effective_mode()
    if mode == "off":
        # No run row, no lock, cursor untouched — indistinguishable from
        # the feature not existing (the hook-side kill switch is the
        # cheaper lever; this one catches settings flips).
        return {"status": "skipped_off"}

    root = _pulse_root()
    root.mkdir(parents=True, exist_ok=True)
    started_at = _now()
    t0 = time.monotonic()

    lock_fh = (root / LOCK_FILENAME).open("w")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            await _record_run(
                db_path,
                run_id=uuid.uuid4().hex,
                started_at=started_at,
                finished_at=_now(),
                trigger=trigger,
                repo=None,
                cursor_before=None,
                cursor_after=None,
                status="lock_busy",
                mode=mode,
            )
            return {"status": "lock_busy"}
        return await _run_locked(
            trigger=trigger,
            force=force,
            claude_path=claude_path,
            db_path=db_path,
            lookback_days=lookback_days,
            root=root,
            started_at=started_at,
            t0=t0,
            mode=mode,
        )
    finally:
        lock_fh.close()


async def _verification_lane(
    db_path: Path | str,
    prs: list[dict],
    repo: str | None,
    now_iso: str,
) -> tuple[int, int, bool]:
    """Open one pr_verifications row per merged PR (issue #1718 half B).

    The durable half of the post-merge E2E obligation: a merge-time
    declaration is advisory (#1824), so this row is what survives the merge.
    A DOCS-ONLY diff (every changed path passes ``is_doc_path``) is born
    CLOSED with the reason recorded — the owner's deterministic exemption, no
    model in the loop. Everything else is born OPEN for the validator.

    Fail directions, each deliberate:
    - changed-file list unreadable (API error, cap, malformed row, or EMPTY —
      a merged PR touches at least one file, so empty means the read lied,
      the exact empty-vs-unreadable ambiguity measured as a security HIGH on
      the hook's sibling reader) → the PR is NOT docs-only; its row opens.
      Cost: one validator look. The other direction silently forgives an
      unverified merge.
    - tables absent (pre-migration subprocess window) → nothing written and
      COMPLETE=FALSE, which makes the caller fail the run and KEEP the cursor.
      That third value is load-bearing and was missing in review: idempotency
      is not recovery. The unique index guarantees a retry cannot duplicate,
      but nothing retries a PR the shared cursor has already advanced past —
      so a silent no-op here would strand exactly the merges this lane exists
      to record. The window is real and structural on every existing install:
      the run-recording tables predate this one, so between a code deploy and
      the next server restart (when migrations run) ``_record_run`` succeeds
      while this lane cannot write.
    - ``exists`` pre-check before the files fetch: window re-coverage must
      not re-spend a GitHub API call per already-recorded PR. The INSERT OR
      IGNORE against the unique index remains the actual guard; the
      pre-check is an API-cost optimization only.

    Returns (opened, auto_closed, complete). ``complete`` is False when this
    run could not record every PR it was given — the caller then keeps the
    cursor so the next tick re-covers the window (every other lane's writes
    are dedup-guarded, so re-coverage is safe, and the ``exists`` pre-check
    makes it nearly free). The caller also wraps this in its own try/except:
    an exception must never break the absorb lanes or ``_record_run``.
    """
    if not repo:
        # NOT complete: with no slug there is no (repo, pr_number) to address,
        # so nothing could have been recorded. Returning True here would let the
        # caller advance the watermark past PRs that got no row — the permissive
        # value on the wrong side of the invariant this PR spent four rounds
        # establishing. Unreachable today (`list_merged_prs` guarantees a slug on
        # any non-error return); stated so it stays unreachable (audit, #1836).
        return 0, 0, False
    if not prs:
        return 0, 0, True
    import aiosqlite

    opened = auto_closed = 0
    async with _connect_rw(db_path) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        db.row_factory = aiosqlite.Row
        if not await verif_crud.tables_available(db):
            return 0, 0, False
        for pr in prs:
            number = pr["number"]
            if await verif_crud.exists(db, repo=repo, pr_number=number):
                continue
            listing = await list_pr_files(number, repo=repo)
            reason: str | None = None
            if (
                "error" not in listing
                and listing["files"]
                and all(is_doc_path(p) for p in listing["files"])
            ):
                reason = (
                    f"docs-only by path rule "
                    f"({len(set(listing['files']))} path(s), doc_paths.is_doc_path)"
                    " — deterministic exemption"
                )
            outcome = await verif_crud.open_verification(
                db,
                repo=repo,
                pr_number=number,
                pr_title=str(pr.get("title") or "")[:200] or None,
                merged_at=str(pr["mergedAt"]),
                now=now_iso,
                closed_reason=reason,
                # The path-rule exemption is the worker's own decision, not a client's.
                closed_by="repo-pulse",
            )
            if outcome == "unavailable":
                # The table vanished mid-loop (a restore, a hostile drop).
                # Everything after this PR is unrecorded too — stop and let
                # the caller keep the cursor.
                return opened, auto_closed, False
            if outcome == "created":
                if reason:
                    auto_closed += 1
                else:
                    opened += 1
    return opened, auto_closed, True


async def _run_locked(
    *,
    trigger: str,
    force: bool,
    claude_path: str,
    db_path: Path | str,
    lookback_days: int | None,
    root: Path,
    started_at: str,
    t0: float,
    mode: str,
) -> dict:
    from genesis.db.integrity import assert_not_quarantined

    assert_not_quarantined(db_path)
    run_id = uuid.uuid4().hex
    cfg = load_config()
    cursor = _read_cursor(root)

    if not force and _within_minutes(
        cursor.get("last_run_ts"), knob_int(cfg, "min_interval_minutes")
    ):
        # Silent by design: a debounced boundary is the COMMON case (every
        # session start within the interval) — rows for it would swamp the
        # run-table denominator. --force bypasses for manual/E2E runs.
        return {"status": "debounced"}

    cursor_before = cursor.get("last_merged_at")
    # The verification lane's own watermark (see `_write_cursor`). ABSENT is
    # deliberately NOT read as "caught up": on the first tick after this ships
    # it leaves the lane's window at the ordinary lookback, so PRs stranded by
    # an earlier disabled window are re-covered rather than written off. That
    # re-coverage is free of side effects — the (repo, pr_number) unique index
    # dedups, and the lane's `exists` pre-check skips the API call per already
    # recorded PR — and it is bounded by `lookback_days`, so it can never walk
    # all history. PRs stranded LONGER than the lookback stay stranded; that is
    # a stated limit of the self-heal, not a claim it cannot happen.
    verification_before = cursor.get("verification_through")
    # SCOPED TO ITS REPOSITORY, because the obligation's identity is
    # (repo, pr_number) while this watermark is a bare timestamp. Retarget the
    # checkout at a fork, or rename the repo so the resolved slug changes, and
    # the old repository's timestamp would silently apply to the new one —
    # every merge at or before it omitted forever, with no row and nothing to
    # notice (Codex P2, PR #1836). A watermark recorded against a DIFFERENT
    # repo is not information about this one, so it is discarded rather than
    # trusted: the lane then re-covers its lookback, which the unique index
    # makes free.
    verification_repo = cursor.get("verification_repo")
    now_iso = _now()
    detail_notes: list[str] = []

    # ── Open-PR lane (session-manager PR-4c) ─────────────────────────────────
    # Fetch the open-PR set into a home-anchored cache for the SessionStart
    # surface. Placed HERE — after the debounce gate, before the merged-PR
    # enumeration and its no_new_prs/failed early-returns — because open PRs go
    # stale on WALL-CLOCK, not on new merges: behind those early-returns the cache
    # would never refresh on a boundary with no newly-merged PRs. Own try/except
    # (a gh/parse failure must never skip the merged lanes or _record_run); it
    # NEVER touches the cursor and writes only the fetch cache. A failure is
    # surfaced on the run row's detail (this module reports via DB telemetry, not
    # logging).
    if knob_bool(cfg, "open_pr_enabled"):
        try:
            open_listing = await list_open_prs(limit=knob_int(cfg, "max_open_prs"))
            if "error" in open_listing:
                detail_notes.append(f"open_pr_lane: {str(open_listing['error'])[:120]}")
            else:
                _atomic_write_json(
                    open_prs_cache_path(),
                    {
                        "version": 1,
                        "computed_at": now_iso,
                        "repo": open_listing["repo"],
                        "prs": open_listing["prs"],
                        "limit_hit": open_listing["limit_hit"],
                    },
                )
        except Exception as exc:  # never break the merged lanes / _record_run
            detail_notes.append(f"open_pr_lane_failed: {str(exc)[:120]}")

    reconciled = await _reconcile(db_path, now_iso)
    if reconciled:
        detail_notes.append(
            "reconciled " + ", ".join(f"{k}={v}" for k, v in sorted(reconciled.items()))
        )

    def _base_row(**over) -> dict:
        row = dict(
            run_id=run_id,
            started_at=started_at,
            finished_at=_now(),
            trigger=trigger,
            repo=None,
            cursor_before=cursor_before,
            cursor_after=cursor_before,
            mode=mode,
            latency_ms=int((time.monotonic() - t0) * 1000),
            detail="; ".join(detail_notes) or None,
        )
        row.update(over)
        return row

    # The fetch window must cover the EARLIER of the two watermarks, or the
    # verification lane could never see a PR the shared cursor already passed
    # — the re-coverage above would be a window that never contains anything.
    # When the lane is disabled its watermark is irrelevant: nothing will read
    # those PRs, so paying for a wider gh query would be waste.
    verification_on = knob_bool(cfg, "verification_enabled")
    # THE WINDOW CANNOT BE TRUSTED WHEN THE REPOSITORY MAY HAVE CHANGED, and the
    # identity is not known until the fetch returns. An earlier attempt hoisted
    # `resolve_repo()` above the window to learn it early; that added a live API
    # call and a NEW failure mode to this path — CI has no gh auth, so it
    # returned None, the reset never fired, and the tests only passed locally
    # because of ambient credentials. A check that silently stops checking is
    # worse than a late one.
    # So the check stays AFTER the fetch, and the recovery takes one extra tick
    # instead of one extra call: on a repo change the watermark is RESET IN THE
    # CURSOR (see `verification_reset` below), so the NEXT tick derives its
    # window from the plain lookback and re-covers correctly. No API call, no
    # new failure mode, and self-healing without operator action.
    fetch_from = cursor_before
    if verification_on and (verification_before is None or not cursor_before):
        fetch_from = None  # fall back to the plain lookback (bounded)
    elif verification_on and verification_before:
        fetch_from = min(str(cursor_before), str(verification_before))
    since = _since_date(fetch_from, lookback_days or knob_int(cfg, "lookback_days"))
    max_prs = knob_int(cfg, "max_prs")
    # Pagination on capped windows: GitHub search can't sort by mergedAt
    # ascending, so a single capped call may silently drop OLDER PRs in the
    # window — advancing the cursor past them would strand them forever
    # (Codex P1 on #1081). On limit_hit, page DOWN with a closed
    # merged:since..until range bounded by the oldest returned date, until
    # a page comes back uncapped. If the window can't shrink (>limit PRs
    # merged on one day), the run FAILS loudly and the cursor stays put —
    # retryable, never a silent hole.
    prs_by_number: dict[int, dict] = {}
    repo: str | None = None
    until: str | None = None
    pages = 0
    dropped_rows = 0
    limit_hit_unresolved = True
    for _page in range(5):
        listing = await list_merged_prs(
            since_date=since, until_date=until, limit=max_prs, repo=repo
        )
        if "error" in listing:
            detail_notes.append(str(listing["error"])[:300])
            recorded = await _record_run(db_path, **_base_row(status="failed", repo=repo))
            if recorded:
                _write_cursor(root, cursor, merged_at=None)
            await _record_telemetry(db_path, "failed", str(listing["error"])[:120])
            return {"status": "failed", "detail": listing["error"]}
        repo = listing["repo"]
        pages += 1
        dropped_rows += int(listing.get("dropped") or 0)
        for p in listing["prs"]:
            prs_by_number.setdefault(p["number"], p)
        if not listing["limit_hit"]:
            limit_hit_unresolved = False
            break
        if not listing["prs"]:
            # capped yet empty after row-validation drops — cannot bound
            break
        oldest = min(str(p["mergedAt"]) for p in listing["prs"])[:10]
        if oldest == until:
            break  # window can't shrink further
        until = oldest
    if pages > 1:
        detail_notes.append(f"limit_hit paged={pages}")
    if limit_hit_unresolved:
        detail_notes.append("limit_hit_unresolved")
        recorded = await _record_run(
            db_path, **_base_row(status="failed", repo=repo, n_prs=len(prs_by_number))
        )
        if recorded:
            _write_cursor(root, cursor, merged_at=None)
        await _record_telemetry(db_path, "failed", "limit_hit_unresolved")
        return {"status": "failed", "detail": "limit_hit_unresolved"}
    prs = sorted(
        (
            p
            for p in prs_by_number.values()
            if not cursor_before or str(p["mergedAt"]) > str(cursor_before)
        ),
        key=lambda p: str(p["mergedAt"]),
    )
    # The verification lane's window, derived from ITS watermark rather than
    # the shared cursor (see `_write_cursor`). Computed HERE, above the
    # no-new-PRs early return, because the recovery case is precisely the one
    # where the shared cursor has passed every fetched PR and this lane has
    # not: returning early on `not prs` would skip the lane on exactly the
    # ticks it exists to catch up on, leaving the fix inert.
    #
    # THE LANE'S WATERMARK ADVANCES ONLY OVER A WINDOW IT CAN PROVE COMPLETE.
    # That single invariant is the CLASS behind five separate round-2 findings
    # (Codex, PR #1836): the watermark was advancing from `max(mergedAt)` of
    # whatever happened to be in hand, while every mechanism that verifies a
    # window IS complete — the limit_hit paging, the row-validation filter, the
    # early returns — had been written for the shared cursor alone and knew
    # nothing about this second window. Each finding was one way for the two to
    # disagree; the fix is to make completeness a precondition of advancing,
    # once, rather than to patch the ways it can fail.
    #
    # `verification_window_complete` is that precondition. It is False when the
    # gh listing silently DROPPED a malformed merged-PR row (`dropped_rows`),
    # because advancing past a dropped merge strands it forever — nothing
    # re-presents a PR the watermark has passed. The capped-window case cannot
    # reach here at all: `limit_hit_unresolved` already returns above.
    verification_reset = bool(verification_repo and repo and verification_repo != repo)
    if verification_reset:
        detail_notes.append(
            f"verification_watermark_reset: recorded for {verification_repo}, now {repo}"
        )
        verification_before = None
    # A reset tick never ADVANCES the watermark: the window it fetched was
    # derived from the OLD repository's cursor and may be narrower than the
    # lookback, so anything older would be skipped. It clears the stored value
    # instead, and the next tick re-covers from the lookback.
    verification_window_complete = dropped_rows == 0 and not verification_reset
    if dropped_rows:
        detail_notes.append(f"verification_window_incomplete: {dropped_rows} row(s) dropped")
    verif_prs: list[dict] = []
    if verification_on:
        verif_prs = sorted(
            (
                p
                for p in prs_by_number.values()
                if not verification_before or str(p["mergedAt"]) > str(verification_before)
            ),
            key=lambda p: str(p["mergedAt"]),
        )
    # ── issue-state lane (issue #1779) ──────────────────────────────────────
    # ABOVE the no-new-PRs early return on purpose: a hand-closed issue produces
    # no merged PR at all, so this lane must run on ticks where the PR window is
    # empty (the issue read is its own event source).
    state_annotations, n_state = await _issue_state_lane(
        db_path, repo=repo, prs=prs, mode=mode, run_id=run_id, detail_notes=detail_notes
    )
    if n_state:
        detail_notes.append(f"issue-state exact={n_state}")

    if not prs and not verif_prs and not state_annotations:
        recorded = await _record_run(db_path, **_base_row(status="no_new_prs", repo=repo, n_prs=0))
        if recorded:
            _write_cursor(root, cursor, merged_at=None)
        await _record_telemetry(db_path, "no_new_prs", f"repo={repo}")
        return {"status": "no_new_prs"}
    # `new_max_merged` stays the SHARED cursor's advance and is therefore
    # derived from `prs` alone — a lane-only tick (nothing new for the other
    # lanes) must not move it. None means "do not advance", which
    # `_write_cursor` already honours.
    new_max_merged = max((str(p["mergedAt"]) for p in prs), default=None)

    open_items = await _load_open_items(db_path)
    if open_items is None:
        # A failed ledger snapshot is not an empty one: recording ok here
        # would advance the cursor past PRs whose matches were never
        # computed. Fail, keep the cursor, replay the window next run.
        detail_notes.append("ledger_read_failed")
        recorded = await _record_run(
            db_path, **_base_row(status="failed", repo=repo, n_prs=len(prs))
        )
        if recorded:
            _write_cursor(root, cursor, merged_at=None)
        await _record_telemetry(db_path, "failed", "ledger_read_failed")
        return {"status": "failed", "detail": "ledger_read_failed"}

    annotations: list[dict] = list(state_annotations)
    absorbed: list[str] = []
    exact_pairs: set[tuple[str, int]] = set()
    n_exact = 0
    exact_matches = match_exact(prs, open_items)
    if exact_matches:
        import aiosqlite

        async with _connect_rw(db_path) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            if not await pulse_crud.tables_available(db):
                # Pre-migration window (Codex P1 on #1081): the annotation
                # record for an absorb could not land, leaving an invisible,
                # replay-unguarded ledger mutation. Verify storage BEFORE
                # touching the live ledger — the run fails at record_run
                # below, the cursor stays put, and the window replays
                # normally once migration 0062 lands.
                exact_matches = []
            for m in exact_matches:
                item, pr, via = m["item"], m["pr"], m["via"]
                if await pulse_crud.annotation_exists(db, "exact", item["id"], pr["number"]):
                    # Re-absorb guard: this (item, pr) pair was already acted
                    # on in a prior run — a deliberately reopened item must
                    # not be re-absorbed by the same PR on window re-coverage.
                    continue
                exact_pairs.add((item["id"], pr["number"]))
                n_exact += 1
                if via == "marker" and item["id"] in absorbed:
                    # A second PR in the SAME window citing an item already
                    # absorbed this run must not re-absorb and overwrite the
                    # first PR's evidence (attribution corruption). Record a
                    # proposal instead — the reconcile sweep supersedes it
                    # under the same-PR attribution guard.
                    annotations.append(
                        _annotation(
                            "exact",
                            "proposed",
                            item,
                            pr,
                            rationale="ledger-marker (item absorbed earlier this run)",
                        )
                    )
                    continue
                if via == "marker" and mode == "live":
                    evidence = (
                        f"PR #{pr['number']}: {str(pr.get('title') or '')[:120]} "
                        f"(merged {pr.get('mergedAt')}) [repo-pulse exact]"
                    )
                    ok = await ledger_update(db, item["id"], status="absorbed", evidence=evidence)
                    if ok:
                        absorbed.append(item["id"])
                        annotations.append(
                            _annotation("exact", "applied", item, pr, rationale="ledger-marker")
                        )
                        continue
                    annotations.append(
                        _annotation(
                            "exact",
                            "proposed",
                            item,
                            pr,
                            rationale="ledger-marker (ledger update missed)",
                        )
                    )
                elif via == "marker":
                    annotations.append(
                        _annotation(
                            "exact",
                            "proposed",
                            item,
                            pr,
                            rationale="ledger-marker (propose_only)",
                        )
                    )
                else:
                    annotations.append(
                        _annotation("exact", "proposed", item, pr, rationale="bare-hex")
                    )

    # ── follow-up lane (a8a4f59e) ────────────────────────────────────────
    # Exact-marker reconciliation of standalone HOT follow_up rows, mirroring
    # the ledger exact tier and riding the SAME already-fetched `prs`. Fuzzy is
    # deferred (hundreds of open rows x MAX_ITEMS=40 would be a lottery;
    # marker/bare-hex is self-scoping). A failed follow_up snapshot is
    # fail-closed like the ledger one: keep the cursor, re-cover next run (the
    # ledger exact writes already happened and are re-absorb-guarded).
    followup_items = await _load_open_followups(db_path)
    if followup_items is None:
        detail_notes.append("followup_read_failed")
        recorded = await _record_run(
            db_path,
            **_base_row(
                status="failed",
                repo=repo,
                n_prs=len(prs),
                n_open_items=len(open_items),
                n_exact=n_exact,
            ),
            annotations=annotations,
        )
        if recorded:
            _write_cursor(root, cursor, merged_at=None)
        await _record_telemetry(db_path, "failed", "followup_read_failed")
        return {"status": "failed", "detail": "followup_read_failed", "n_exact": n_exact}

    n_followup = 0
    followup_matches = match_followup(prs, followup_items)
    if followup_matches:
        import aiosqlite

        async with _connect_rw(db_path) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = aiosqlite.Row
            if not await pulse_crud.tables_available(db):
                followup_matches = []
            for m in followup_matches:
                item, pr, via = m["item"], m["pr"], m["via"]
                if await pulse_crud.annotation_exists(
                    db, "exact", item["id"], pr["number"], target_kind="follow_up"
                ):
                    continue  # per-store re-absorb guard
                n_followup += 1
                pinned = bool(item.get("pinned"))
                if via == "marker" and mode == "live" and not pinned:
                    evidence = (
                        f"PR #{pr['number']}: {str(pr.get('title') or '')[:120]} "
                        f"(merged {pr.get('mergedAt')}) [repo-pulse follow-up]"
                    )
                    if await followups_crud.absorb_followup(
                        db, item["id"], evidence=evidence, require_unpinned=True, commit=False
                    ):
                        applied = _followup_annotation(
                            "applied", item, pr, rationale="follow-up-marker"
                        )
                        # Commit the completion + its audit annotation ATOMICALLY
                        # (one transaction): a crash before the end-of-run
                        # _record_run can then never orphan either — no completed
                        # follow_up without its annotation (Codex P1). The later
                        # _record_run re-write is an INSERT OR IGNORE no-op.
                        await pulse_crud.insert_annotation(db, applied, run_id=run_id, commit=True)
                        annotations.append(applied)
                        continue
                    # Absorb no-op: the row moved off open between load and now
                    # (concurrent writer) — record a proposal, not a false absorb.
                    annotations.append(
                        _followup_annotation(
                            "proposed", item, pr, rationale="follow-up-marker (absorb missed)"
                        )
                    )
                elif via == "marker" and pinned:
                    # Pinned invariant: automation never auto-resolves a pinned
                    # row — a marker hit is a proposal a human confirms.
                    annotations.append(
                        _followup_annotation(
                            "proposed",
                            item,
                            pr,
                            rationale="follow-up-marker (pinned, proposal-only)",
                        )
                    )
                elif via == "marker":  # propose_only mode
                    annotations.append(
                        _followup_annotation(
                            "proposed", item, pr, rationale="follow-up-marker (propose_only)"
                        )
                    )
                else:  # bare hex — context citation, proposal-only
                    annotations.append(
                        _followup_annotation("proposed", item, pr, rationale="bare-hex")
                    )
    if followup_items:
        detail_notes.append(f"followup exact={n_followup}/{len(followup_items)} open")

    # ── issue-close lane (WS-A) ──────────────────────────────────────────
    # Resolve a follow_up when an EXTERNAL contributor PR CLOSES the
    # Genesis-posted issue that follow_up spawned (`Closes #N` ->
    # closingIssuesReferences). Complements the `Follow-up: <id>` marker lane
    # above — contributors cite the ISSUE, not our internal follow_up id, so the
    # marker lane never fires for them. Rides the SAME already-fetched `prs`;
    # reuses absorb_followup + the target_kind="follow_up" annotation store +
    # re-absorb dedup verbatim. The join is scoped by the pulse-resolved `repo`
    # (SF1) so a config/origin divergence can only silence it, never mis-target.
    # Only fires for POSTED, follow_up-sourced issues -> an empty index (the
    # common case) is a cheap no-op.
    n_closes = 0
    if followup_items:  # nothing to resolve if there are no open follow_ups
        posted_index = await _load_posted_index(db_path, repo)
        if posted_index is None:
            detail_notes.append("posted_index_read_failed")
            recorded = await _record_run(
                db_path,
                **_base_row(
                    status="failed",
                    repo=repo,
                    n_prs=len(prs),
                    n_open_items=len(open_items),
                    n_exact=n_exact,
                ),
                annotations=annotations,
            )
            if recorded:
                _write_cursor(root, cursor, merged_at=None)
            await _record_telemetry(db_path, "failed", "posted_index_read_failed")
            return {"status": "failed", "detail": "posted_index_read_failed", "n_exact": n_exact}
        if posted_index and any(pr.get("closingIssuesReferences") for pr in prs):
            # Resolve the default branch (one gh call) ONLY when there are posted
            # follow_up issues AND at least one PR in the window carries a closing
            # reference — the common empty case never pays for the round-trip.
            default_branch = await resolve_default_branch()
            if not default_branch:
                # Can't confirm the default branch -> FAIL the run and keep the
                # cursor (fail-safe): honoring `Closes #N` on the wrong branch would
                # falsely absorb a still-open issue's follow_up. Falling THROUGH to
                # the end-of-run ok would advance the watermark past this skipped
                # closing PR, permanently dropping the close event — so we must fail
                # exactly like the posted_index_read_failed branch above and let the
                # window re-cover next run. Mirrors that branch verbatim.
                detail_notes.append("issue-close skipped (default-branch unresolved)")
                recorded = await _record_run(
                    db_path,
                    **_base_row(
                        status="failed",
                        repo=repo,
                        n_prs=len(prs),
                        n_open_items=len(open_items),
                        n_exact=n_exact,
                    ),
                    annotations=annotations,
                )
                if recorded:
                    _write_cursor(root, cursor, merged_at=None)
                await _record_telemetry(db_path, "failed", "default_branch_unresolved")
                return {
                    "status": "failed",
                    "detail": "default_branch_unresolved",
                    "n_exact": n_exact,
                }
            else:
                followup_index = {str(f["id"]): f for f in followup_items if f.get("id")}
                closes_matches = match_closed_issues(
                    prs,
                    posted_index,
                    followup_index,
                    run_repo=repo,
                    default_branch=default_branch,
                )
                if closes_matches:
                    import aiosqlite

                    async with _connect_rw(db_path) as db:
                        await db.execute("PRAGMA busy_timeout=5000")
                        db.row_factory = aiosqlite.Row
                        if not await pulse_crud.tables_available(db):
                            closes_matches = []
                        for m in closes_matches:
                            item, pr = m["item"], m["pr"]
                            issue_number = m.get("issue_number")
                            # Associate this PR-mediated decision with the issue
                            # closure it handled: the annotation title and the
                            # absorb evidence name the issue (with the merge
                            # time GitHub stamps as its closedAt), so the
                            # issue-state lane can later tell this handled
                            # closure from a distinct later one.
                            pr_for_ann = (
                                {
                                    **pr,
                                    "title": (
                                        f"{str(pr.get('title') or '')} "
                                        f"(closes issue #{issue_number})"
                                    ),
                                }
                                if issue_number
                                else pr
                            )
                            if await pulse_crud.annotation_exists(
                                db, "exact", item["id"], pr["number"], target_kind="follow_up"
                            ):
                                # Re-absorb guard, status-agnostic (any prior annotation
                                # for this (follow_up, PR) key blocks — incl. a same-PR
                                # marker hit). The one divergent case — a contributor PR
                                # that ALSO carries the raw follow_up id as a bare token,
                                # so the marker lane wrote a 'proposed' first — is
                                # effectively impossible (contributors don't know internal
                                # follow_up ids) and can only ever UNDER-absorb, never
                                # falsely complete.
                                continue
                            n_closes += 1
                            pinned = bool(item.get("pinned"))
                            if mode == "live" and not pinned:
                                evidence = (
                                    f"PR #{pr['number']}: {str(pr.get('title') or '')[:120]} "
                                    f"(merged {pr.get('mergedAt')})"
                                )
                                if issue_number:
                                    evidence += (
                                        f" closes issue #{issue_number} "
                                        f"(closed {pr.get('mergedAt')})"
                                    )
                                evidence += " [repo-pulse issue-close]"
                                if await followups_crud.absorb_followup(
                                    db,
                                    item["id"],
                                    evidence=evidence,
                                    require_unpinned=True,
                                    commit=False,
                                ):
                                    # Atomic absorb+annotation (Codex-P1 invariant):
                                    # commit the completion together with its audit
                                    # annotation so a crash can't orphan either.
                                    applied = _followup_annotation(
                                        "applied", item, pr_for_ann, rationale="issue-close (Closes #N)"
                                    )
                                    await pulse_crud.insert_annotation(
                                        db, applied, run_id=run_id, commit=True
                                    )
                                    annotations.append(applied)
                                    continue
                                # Absorb no-op: the follow_up left 'open' between load
                                # and now (e.g. the marker lane completed it this run
                                # via another PR) — a proposal, not a false absorb.
                                annotations.append(
                                    _followup_annotation(
                                        "proposed",
                                        item,
                                        pr_for_ann,
                                        rationale="issue-close (absorb missed)",
                                    )
                                )
                            elif pinned:
                                # Pinned invariant: automation never auto-resolves a
                                # pinned row — a close hit is a proposal a human confirms.
                                annotations.append(
                                    _followup_annotation(
                                        "proposed",
                                        item,
                                        pr_for_ann,
                                        rationale="issue-close (pinned, proposal-only)",
                                    )
                                )
                            else:  # propose_only mode
                                annotations.append(
                                    _followup_annotation(
                                        "proposed",
                                        item,
                                        pr_for_ann,
                                        rationale="issue-close (propose_only)",
                                    )
                                )
    if n_closes:
        detail_notes.append(f"issue-close exact={n_closes}")

    # ── PR-verification lane (issue #1718 half B) ────────────────────────────
    # One durable row per merged PR; docs-only diffs auto-close (deterministic).
    # Placed BEFORE the fuzzy tier: that tier can return early on a judge
    # timeout, and this lane must run on every tick that has new PRs. Own
    # try/except + knob (the open-PR-lane posture): a gh/DB failure surfaces on
    # the run row's detail and never breaks the absorb lanes or _record_run.
    # Rides its own dedup (the (repo, pr_number) unique index), so the cursor
    # advancing past a failed tick is recovered by the next window re-coverage
    # only when the failure was per-PR transient — a hard lane failure is
    # visible in detail and the rows self-heal on the next tick that sees the
    # same PRs; PRs the cursor has passed are backfilled by nothing, which is
    # why the failure note matters.
    verif_through: str | None = None
    if verification_on:
        verif_complete = True
        # `verif_prs` was derived above the no-new-PRs early return — the lane
        # reads from its OWN watermark, not the shared cursor, and those two
        # diverge exactly when it was off (or failed) while the cursor moved.
        try:
            n_verif_open, n_verif_autoclosed, verif_complete = await _verification_lane(
                db_path, verif_prs, repo, now_iso
            )
            # THE INVARIANT: advance only over a window proven complete. Both
            # conjuncts are load-bearing and neither implies the other —
            # `verif_complete` says the LANE recorded every PR it was handed,
            # `verification_window_complete` says the FETCH handed it every PR
            # there was. A lane that perfectly records a listing which silently
            # lost a row still moves the watermark past that row, forever.
            if verif_complete and verification_window_complete and verif_prs:
                verif_through = max(str(p["mergedAt"]) for p in verif_prs)
            if n_verif_open or n_verif_autoclosed:
                detail_notes.append(
                    f"verification opened={n_verif_open} auto-closed={n_verif_autoclosed}"
                )
        except Exception as exc:  # never break the absorb lanes / _record_run
            detail_notes.append(f"verification_lane_failed: {str(exc)[:120]}")
            verif_complete = False
        if not verif_complete:
            # The lane could not record every PR in this window. FAIL the run and
            # KEEP the cursor, the same posture every other lane takes on an
            # incomplete read (posted_index_read_failed above) — because the
            # cursor is SHARED: advancing it would retire these PRs from every
            # future enumeration, and no mechanism re-presents them. Idempotency
            # is not recovery. Re-coverage is cheap and safe: every lane's writes
            # are dedup-guarded, and this lane's `exists` pre-check means the
            # already-recorded PRs cost no GitHub calls on the retry.
            detail_notes.append("verification_lane_incomplete")
            recorded = await _record_run(
                db_path,
                **_base_row(
                    status="failed",
                    repo=repo,
                    n_prs=len(prs),
                    n_open_items=len(open_items),
                    n_exact=n_exact,
                ),
                annotations=annotations,
            )
            if recorded:
                _write_cursor(root, cursor, merged_at=None)
            await _record_telemetry(db_path, "failed", "verification_lane_incomplete")
            return {
                "status": "failed",
                "detail": "verification_lane_incomplete",
                "n_exact": n_exact,
            }

    # A LANE-ONLY TICK HAS NO PRs FOR THE TIERS BELOW. When the shared cursor is
    # current but the verification watermark is behind, `prs` is empty while
    # `verif_prs` is not — the recovery case the early return was widened to
    # reach. The fuzzy tier would then invoke the headless judge with no PRs at
    # all: pure cost, and a timeout or malformed reply FAILS the run before
    # `verification_through` is written, so the window the lane just recorded
    # repeats on every later tick (Codex P2, PR #1836). Nothing below this point
    # has anything to match, so skip straight to recording.
    lane_only_tick = not prs
    remaining = [] if lane_only_tick else [i for i in open_items if i["id"] not in absorbed]
    n_fuzzy = 0
    fuzzy_ran = False
    served = PULSE_MODEL  # the id CC reports having served, once the judge runs
    if remaining:
        fuzzy_ran = True
        prompt, inc_items, inc_prs = build_fuzzy_prompt(
            remaining[: knob_int(cfg, "max_items")], prs
        )
        result = await run_headless_json(
            prompt, model=PULSE_MODEL, claude_path=claude_path, timeout_s=PULSE_TIMEOUT_S
        )
        served = result.get("served_model") or PULSE_MODEL
        matches = (
            parse_matches(result["stdout"], len(inc_items), len(inc_prs))
            if result["status"] == "ok"
            else None
        )
        if matches is None:
            # Exact-tier work is persisted (its ledger writes already
            # happened and are re-absorb-guarded); the cursor stays put so
            # the window re-covers and fuzzy retries next run.
            status = "timeout" if result["status"] == "timeout" else "failed"
            reason = result.get("reason") or ("unparseable" if result["status"] == "ok" else "")
            if reason:
                detail_notes.append(str(reason)[:200])
            recorded = await _record_run(
                db_path,
                **_base_row(
                    status=status,
                    repo=repo,
                    n_prs=len(prs),
                    n_open_items=len(open_items),
                    n_exact=n_exact,
                    prompt_version=PROMPT_VERSION,
                    model=served,
                ),
                annotations=annotations,
            )
            if recorded:
                _write_cursor(root, cursor, merged_at=None)
            await _record_telemetry(db_path, status, str(reason)[:120], model=served)
            return {"status": status, "detail": reason, "n_exact": n_exact}
        cap = knob_int(cfg, "max_proposals_per_run")
        for m in sorted(matches, key=lambda x: -x["confidence"])[:cap]:
            item = inc_items[m["item"] - 1]
            pr = inc_prs[m["pr"] - 1]
            if (item["id"], pr["number"]) in exact_pairs:
                continue  # the exact tier already carries this pair
            n_fuzzy += 1
            annotations.append(
                _annotation(
                    "fuzzy",
                    "proposed",
                    item,
                    pr,
                    confidence=m["confidence"],
                    rationale=m["reason"] or None,
                )
            )

    recorded = await _record_run(
        db_path,
        **_base_row(
            status="ok",
            repo=repo,
            # `new_max_merged` is None on a lane-only tick (the verification
            # lane had work, the other lanes did not), and max(str, None)
            # raises — so the unchanged cursor is reported as itself.
            cursor_after=(
                max(str(cursor_before), new_max_merged)
                if cursor_before and new_max_merged
                else (new_max_merged or cursor_before)
            ),
            n_prs=len(prs),
            n_open_items=len(open_items),
            n_exact=n_exact,
            n_fuzzy=n_fuzzy,
            prompt_version=PROMPT_VERSION if fuzzy_ran else None,
            model=served if fuzzy_ran else None,
        ),
        annotations=annotations,
    )
    if recorded:
        # `verif_through` is None on any tick where the lane did not run to
        # completion over its own window — disabled, failed, or nothing new —
        # and `_write_cursor` then leaves that watermark standing while the
        # shared cursor advances. That asymmetry IS the fix.
        _write_cursor(
            root,
            cursor,
            merged_at=new_max_merged,
            verification_through=verif_through,
            verification_repo=repo,
            verification_reset=verification_reset,
        )
    else:
        detail_notes.append("pulse_write_failed_cursor_preserved")
    await _record_telemetry(
        db_path,
        "ok" if recorded else "failed",
        f"repo={repo}|prs={len(prs)}|exact={n_exact}|fuzzy={n_fuzzy}|recorded={recorded}",
        model=served if fuzzy_ran else None,
    )
    return {
        "status": "ok" if recorded else "failed",
        "repo": repo,
        "n_prs": len(prs),
        "n_open_items": len(open_items),
        "n_exact": n_exact,
        "n_fuzzy": n_fuzzy,
        "absorbed": absorbed,
        "recorded": recorded,
    }
