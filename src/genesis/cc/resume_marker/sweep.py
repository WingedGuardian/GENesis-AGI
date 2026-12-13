"""The morning sweep: judge idle interactive sessions and mark the finished ones.

Candidates are transcripts in the main project folder (the one the /resume picker
lists) that are not ``wt-*`` stubs, started from the interactive CLI (entrypoint
``cli``), carry no ``agent-name`` (a named session keeps its name), are not
already marked, have had no timestamped entry for ``idle_hours`` (24 by owner
ruling), and have no live process: no fresh heartbeat, and every recorded pid
provably dead. Any doubt about liveness counts as live.

A session whose transcript size, last-entry timestamp, judge prompts and
charter/ledger are unchanged since its stored verdict is not judged again. A
marked session gets one appended ``custom-title`` line, written only in ``live``
mode, only after liveness, size, last entry and the charter/ledger hash are
checked again, and through the strip hook's
own ``title_line`` so the hook recognises it. Each write puts the file's prior
mtime back: the picker orders by the last timestamped entry, but it picks which
transcripts to load by mtime, so a bumped mtime crowds recent sessions off its
first page (measured, #5591). The same pass re-applies the strip hook's rule to
marked sessions that are no longer live, as a backstop for a missed SessionEnd.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import logging
import mmap
import os
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

from genesis.cc.resume_marker import config, judges
from genesis.db.crud import resume_marks, session_heartbeats
from genesis.env import cc_project_dir, repo_root
from genesis.util.proc_io import claude_pid_dead

logger = logging.getLogger(__name__)

MARK = "✓ "
# Per-call price estimates for the run summary (API-price equivalents measured in
# M1/M1d; observability only, never a limit).
JUDGE_CALL_USD = 0.0075
AUDIT_CALL_USD = 0.03
_HEAD_BYTES = 2_000_000  # where the entrypoint and the first prompt are looked for
# The quick read looks for the latest title only this far back. A resumed session
# re-appends its title every turn, so a mark sits near the end.
_TAIL_BYTES = 262_144


@cache
def strip_hook() -> ModuleType:
    """``scripts/hooks/resume_mark_strip.py``: the one home of ``title_line`` and the strip rule."""
    path = repo_root() / "scripts" / "hooks" / "resume_mark_strip.py"
    spec = importlib.util.spec_from_file_location("genesis_resume_mark_strip", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"strip hook not loadable at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def project_folder() -> Path:
    return Path.home() / ".claude" / "projects" / cc_project_dir()


def prompt_hash() -> str:
    """Hash of the three judge prompts: an owner edit to one re-judges every session."""
    text = "\0".join(
        judges.load_prompt(n)
        for n in (judges.JUDGE_A_PROMPT, judges.JUDGE_B_PROMPT, judges.AUDITOR_PROMPT)
    )
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def scan_key(name: str, now: datetime) -> str:
    """The order transcripts are triaged in, a fresh permutation each UTC day.

    The per-run cap fills during triage and a failed judgement is never stored,
    so a fixed order would hand the same capped slots to the same failing
    sessions every morning and starve the rest. Judged sessions are cached and
    leave the pool, so the backlog still clears at the cap's rate.
    """
    return hashlib.sha256(f"{now.astimezone(UTC).date()}:{name}".encode()).hexdigest()


def context_hash(ctx: dict) -> str:
    """Hash of the charter and ledger the judges read (from :func:`session_context`).

    Another session can add, reopen or close this session's ledger rows without
    touching its transcript, so a verdict is only as current as this hash.
    """
    text = json.dumps(
        [ctx.get("mission"), ctx.get("origin_prompt"), ctx.get("ledger") or []],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# ── transcript facts ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Facts:
    size: int
    entrypoint: str | None = None
    agent_named: bool = False
    last_entry_ts: str | None = None
    custom_title: str | None = None
    title: str | None = None  # what the picker shows now, without any mark

    @property
    def marked(self) -> bool:
        return bool(self.custom_title and self.custom_title.startswith(MARK))


def _line(data, start: int) -> dict | None:
    stop = data.find(b"\n", start)
    try:
        entry = json.loads(data[start : stop if stop >= 0 else len(data)])
    except (ValueError, UnicodeDecodeError):
        return None
    return entry if isinstance(entry, dict) else None


def _last_entry(data, kind: str, floor: int = 0) -> dict | None:
    """The last line of type ``kind`` at or after ``floor``. Its prefix cannot occur
    unescaped inside a JSON string."""
    prefix, end = b'{"type":"' + kind.encode() + b'"', len(data)
    while (at := data.rfind(prefix, floor, end)) >= 0:
        end = at
        if at == 0 or data[at - 1 : at] == b"\n":
            entry = _line(data, at)
            if entry and entry.get("type") == kind:
                return entry
    return None


def _last_timestamp(data) -> str | None:
    """The newest entry's timestamp, skipping entries without one (title lines have none)."""
    end = len(data)
    while end > 0:
        start = data.rfind(b"\n", 0, end - 1) + 1
        if b'"timestamp"' in data[start:end]:
            entry = _line(data, start)
            if entry and isinstance(entry.get("timestamp"), str):
                return entry["timestamp"]
        end = start
    return None


def _head(data, *, need_prompt: bool = True) -> tuple[str | None, str | None]:
    """``(entrypoint, first typed prompt)`` from the start of the file. Without
    ``need_prompt`` it stops at the entrypoint, so the quick read never parses
    a long head looking for a prompt it would not use."""
    from genesis.session_awareness.transcript import typed_prompt_text

    entrypoint = prompt = None
    pos, limit = 0, min(len(data), _HEAD_BYTES)
    while pos < limit and (entrypoint is None or (need_prompt and prompt is None)):
        entry = _line(data, pos) or {}
        if entrypoint is None and entry.get("entrypoint"):
            entrypoint = str(entry["entrypoint"])
        if need_prompt and prompt is None and (text := typed_prompt_text(entry)):
            prompt = " ".join(text.split())[:80]
        nxt = data.find(b"\n", pos)
        pos = nxt + 1 if nxt >= 0 else limit
    return entrypoint, prompt


def read_facts(path: Path, *, full: bool = True) -> Facts:
    """What the sweep needs from a transcript. ``full=False`` touches only the head
    and the tail (no agent-name or display title; the custom title only from the
    tail), which keeps a morning over gigabytes of unchanged transcripts cheap."""
    size = path.stat().st_size
    if size == 0:
        return Facts(size=0)
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        entrypoint, first_prompt = _head(data, need_prompt=full)
        if entrypoint != "cli":
            return Facts(size=size, entrypoint=entrypoint)
        if not full:
            tail = _last_entry(data, "custom-title", max(0, size - _TAIL_BYTES)) or {}
            return Facts(
                size=size,
                entrypoint=entrypoint,
                last_entry_ts=_last_timestamp(data),
                custom_title=tail.get("customTitle") or None,
            )
        custom = (_last_entry(data, "custom-title") or {}).get("customTitle") or None
        ai = (_last_entry(data, "ai-title") or {}).get("aiTitle")
        summary = (_last_entry(data, "summary") or {}).get("summary")
        shown = custom.removeprefix(MARK) if custom else None
        return Facts(
            size=size,
            entrypoint=entrypoint,
            agent_named=data.find(b'{"type":"agent-name"') >= 0,
            last_entry_ts=_last_timestamp(data),
            custom_title=custom,
            title=(shown or ai or summary or first_prompt or "").strip() or None,
        )


def idle_since(ts: str | None, now: datetime) -> timedelta | None:
    try:
        when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return now - (when if when.tzinfo else when.replace(tzinfo=UTC))


# ── database ──────────────────────────────────────────────────────────────────


async def is_live(db: Any, session_id: str, *, now: datetime) -> bool:
    """A fresh heartbeat, or a recorded pid not provably dead. Any error counts as live."""
    try:
        cutoff = (now - session_heartbeats._STALE_THRESHOLD).isoformat()
        cur = await db.execute(
            "SELECT 1 FROM session_heartbeats WHERE cc_session_id = ? AND updated_at > ?",
            (session_id, cutoff),
        )
        if await cur.fetchone():
            return True
        cur = await db.execute(
            "SELECT pid, started_at, last_activity_at FROM cc_sessions "
            "WHERE cc_session_id = ? AND pid IS NOT NULL",
            (session_id,),
        )
        for pid, started_at, last_activity_at in await cur.fetchall():
            row = {"started_at": started_at, "last_activity_at": last_activity_at}
            if not claude_pid_dead(int(pid), row):
                return True
        return False
    except Exception:
        logger.warning("resume marker: liveness unknown for %s; treating as live", session_id[:8])
        return True


def snapshot_ledger(rows: list[tuple], cutoff: str | None) -> list[dict]:
    """Ledger rows as they stood at ``cutoff`` (the measurement harness's semantics).

    A row created after the cutoff is dropped, and one resolved after it was still
    open then. With no cutoff the rows are returned as they are now.
    """
    out = []
    for text, status, created_at, updated_at in rows:
        if cutoff and created_at and created_at > cutoff:
            continue
        if cutoff and updated_at and updated_at > cutoff and status not in ("open", "in_progress"):
            status = "open(at snapshot)"
        out.append({"text": text, "status": status})
    return out


async def session_context(db: Any, session_id: str, cutoff: str | None = None) -> dict:
    cur = await db.execute(
        "SELECT mission, origin_prompt FROM session_charters WHERE session_id = ?", (session_id,)
    )
    charter = await cur.fetchone()
    cur = await db.execute(
        "SELECT text, status, created_at, updated_at FROM session_ledger "
        "WHERE session_id = ? ORDER BY created_at",
        (session_id,),
    )
    return {
        "mission": charter[0] if charter else None,
        "origin_prompt": charter[1] if charter else None,
        "ledger": snapshot_ledger([tuple(r) for r in await cur.fetchall()], cutoff),
    }


# ── writing ───────────────────────────────────────────────────────────────────


def append_line(path: Path, line: str) -> None:
    """One ``os.write`` with O_APPEND; never creates, truncates or rewrites a file."""
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        os.write(descriptor, line.encode())
    finally:
        os.close(descriptor)


_MAX_TITLE_LINE = 64 * 1024  # a title line is a few hundred bytes; more means another writer


def _is_one_title_line(added: bytes) -> bool:
    if len(added) > _MAX_TITLE_LINE or not added.endswith(b"\n") or added.count(b"\n") != 1:
        return False
    try:
        entry = json.loads(added)
    except ValueError:
        return False
    return isinstance(entry, dict) and entry.get("type") == "custom-title"


@contextlib.contextmanager
def _transcript_lock(path: Path) -> Iterator[None]:
    """Exclusive advisory lock on ``path`` itself, for one :func:`keeping_times` call.

    ``flock`` on the transcript's own inode: no sidecar residue in the project
    folder, and a second sweep process (a manual run overlapping the morning
    job, say) blocks in ``flock`` until the holder's stat/write/restore sequence
    finishes, then stats the file the holder left — so two processes can never
    interleave ``stat()`` -> append -> read-back -> repair on one transcript.
    This covers both callers: the title append in :func:`write_mark` and the
    strip check in :func:`run_sweep` go through :func:`keeping_times`.

    Writers that never take the lock (Claude Code itself) are unaffected —
    ``flock`` is advisory — and are still handled by the title-only check in
    :func:`keeping_times`. Degrades open when the file cannot be opened or
    ``flock`` is unsupported here: proceeding unserialized matches the pre-lock
    behaviour rather than failing a write that would otherwise have landed.
    """
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDWR)
    except OSError:
        logger.warning(
            "resume marker: could not lock %s; proceeding unserialized", path.name, exc_info=True
        )
    if descriptor is not None:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except OSError:
            logger.debug(
                "resume marker: flock unavailable for %s; proceeding unserialized",
                path.name,
                exc_info=True,
            )
    try:
        yield
    finally:
        if descriptor is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def keeping_times(path: Path, write: Callable[..., Any], *args: Any) -> Any:
    """Run ``write(*args)`` (an append), then put back the file's access and modify times.

    The /resume picker chooses which transcripts make its first page by mtime, so a
    title append that bumps it pushes recently active sessions off that page (#5591).
    The times go back only when everything added since the stat is one custom-title
    line: a write that added nothing, or Claude Code writing alongside us, leaves the
    mtime as it is, and an append that lands during the restore sets it to now.
    The restore is best effort and never fails the write.
    The whole stat -> write -> repair sequence runs under :func:`_transcript_lock`,
    so overlapping sweep processes serialize on this transcript rather than
    interleaving their restores.
    Cost: the backup re-encrypts a transcript only when its mtime moves, so a title
    added this way reaches the backup with the session's next real activity."""
    with _transcript_lock(path):
        before = path.stat()
        result = write(*args)
        if result is False:  # strip wrote nothing; any title added since is someone else's
            return result
        try:
            with path.open("rb") as handle:
                handle.seek(before.st_size)
                added = handle.read(_MAX_TITLE_LINE + 1)
            if _is_one_title_line(added):
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                if path.stat().st_size != before.st_size + len(added):
                    os.utime(path)  # a writer appended after the read; its activity is now
        except OSError:
            logger.warning(
                "resume marker: could not restore the mtime of %s", path.name, exc_info=True
            )
        return result


async def write_mark(db: Any, path: Path, session_id: str, judged: dict, *, now: datetime) -> str:
    """Append the ✓ title if nothing changed since judging. Returns what happened."""
    if await is_live(db, session_id, now=now):
        return "live"
    facts = await asyncio.to_thread(read_facts, path)
    if facts.marked:
        return "already_marked"
    if (facts.size, facts.last_entry_ts) != (
        judged["size_at_judge"],
        judged["last_entry_ts_at_judge"],
    ):
        return "changed"
    if not facts.title:
        return "no_title"
    # Bind the write to the stored verdict: another run (a manual one can overlap
    # the morning job) may have stored a newer, non-MARK verdict since this one judged.
    row = await resume_marks.get(db, session_id)
    if row is None or row["verdict"] != judges.MARK:
        return "not_mark"
    if row.get("context_hash") != context_hash(await session_context(db, session_id)):
        return "context_changed"  # the charter or ledger moved since judging; the next run re-judges it
    line = strip_hook().title_line(MARK + facts.title, session_id)
    keeping_times(path, append_line, path, line)
    await resume_marks.mark(db, session_id)
    return "marked"


# ── the run ───────────────────────────────────────────────────────────────────


def _store_kwargs(decision: judges.Decision) -> dict:
    out: dict[str, Any] = {"reason": decision.reason[:500], "veto": decision.veto}
    for name, stage in (("judge_a", decision.judge_a), ("judge_b", decision.judge_b)):
        if stage:
            out |= {
                name: stage.verdict,
                f"{name}_confidence": stage.confidence,
                f"{name}_reason": stage.reason,
                f"{name}_model": stage.model,
            }
    if decision.audit:
        out |= {
            "audit": decision.audit.verdict,
            "audit_reason": decision.audit.reason,
            "audit_model": decision.audit.model,
        }
    return out


_STAGES = (
    (judges.JUDGE_A_SITE, "judge_a", judges.JUDGE_MODEL),
    (judges.JUDGE_B_SITE, "judge_b", judges.JUDGE_MODEL),
    (judges.AUDITOR_SITE, "audit", judges.AUDITOR_MODEL),
)


async def _record_stages(db: Any, decision: judges.Decision) -> None:
    """One ``call_site_last_run`` row per stage that ran, for the neural monitor.

    Only the verdict is recorded, never a reason: reasons quote the session.
    """
    from genesis.observability.call_site_recorder import record_last_run

    for site, name, alias in _STAGES:
        stage = getattr(decision, name)
        if stage is None:
            continue
        text = "failed" if stage.failed else f"verdict={stage.verdict}"
        await record_last_run(db, site, "cc", stage.model or alias, text, success=not stage.failed)


async def run_sweep(
    db: Any,
    *,
    mode: str | None = None,
    folder: Path | None = None,
    now: datetime | None = None,
    settings_path: Path | None = None,
) -> dict:
    """One sweep. Returns a summary; raises only if the folder cannot be listed."""
    cfg = config.load_config()
    mode = mode or config.effective_mode(cfg)
    summary: dict[str, Any] = {"mode": mode, "status": "ok", "skipped": Counter()}
    summary |= dict.fromkeys(
        ("judged", "failed", "errors", "marked", "stripped", "retired", "deferred"),
        0,
    )
    summary["verdicts"], summary["writes"] = Counter(), Counter()
    summary["judge_calls"] = summary["audit_calls"] = 0
    if mode == "off":
        summary["status"] = "off"
        return summary
    if mode == "live" and not config.strip_hook_wired(settings_path):
        logger.warning("resume marker: live refused, the SessionEnd strip hook is not wired")
        summary["status"] = "refused: strip hook not wired"
        return summary
    now = now or datetime.now(UTC)
    folder = folder or project_folder()
    idle = timedelta(hours=config.knob_int(cfg, "idle_hours"))
    phash = prompt_hash()
    limit = config.knob_int(cfg, "max_judged_per_run")
    present: list[str] = []
    to_judge: list[tuple[str, Path, Facts]] = []
    to_write: list[tuple[str, Path, dict]] = []
    to_strip: list[tuple[str, Path]] = []

    for entry in sorted(os.scandir(folder), key=lambda e: scan_key(e.name, now)):
        if not entry.name.endswith(".jsonl"):
            continue
        sid, path = entry.name[: -len(".jsonl")], Path(entry.path)
        present.append(sid)
        try:
            reason = await _triage(
                db, sid, path, now, idle, phash, (to_judge, to_write, to_strip), limit
            )
        except Exception:
            logger.warning("resume marker: triage failed for %s", sid[:8], exc_info=True)
            reason = "error"
            summary["errors"] += 1
        if reason:
            summary["skipped"][reason] += 1

    summary["deferred"] = summary["skipped"].get("deferred", 0)
    if summary["deferred"]:
        logger.info("resume marker: %d sessions wait for the next run", summary["deferred"])
    gate = asyncio.Semaphore(config.knob_int(cfg, "concurrency"))

    async def judge_one(sid: str, path: Path, facts: Facts) -> None:
        async with gate:
            try:
                ctx = await session_context(db, sid)
                decision = await judges.classify(path, **ctx)
            except Exception:
                logger.warning("resume marker: judging %s failed", sid[:8], exc_info=True)
                summary["errors"] += 1
                return
            await _record_stages(db, decision)
            summary["judged"] += 1
            summary["verdicts"][decision.verdict] += 1
            summary["judge_calls"] += 2 if decision.judge_a else 0
            summary["audit_calls"] += 1 if decision.audit else 0
            if summary["judged"] % 25 == 0:
                logger.info("resume marker: %d sessions judged", summary["judged"])
            if decision.verdict == judges.FAILED:
                summary["failed"] += 1  # never stored: judged again next run
                return
            judged = {"size_at_judge": facts.size, "last_entry_ts_at_judge": facts.last_entry_ts}
            await resume_marks.upsert_verdict(
                db, session_id=sid, verdict=decision.verdict, prompt_hash=phash,
                context_hash=context_hash(ctx), **judged, **_store_kwargs(decision),
            )  # fmt: skip
            if decision.mark:
                to_write.append((sid, path, judged))

    await asyncio.gather(*(judge_one(*item) for item in to_judge))

    for sid, path, judged in to_write:
        if mode != "live":
            summary["writes"]["would_mark"] += 1
            continue
        try:
            outcome = await write_mark(db, path, sid, judged, now=now)
        except Exception:
            logger.warning("resume marker: marking %s failed", sid[:8], exc_info=True)
            outcome = "error"
        summary["writes"][outcome] += 1
        summary["marked"] += outcome == "marked"

    for sid, path in to_strip:
        if mode != "live":
            summary["writes"]["would_check_strip"] += 1
            continue
        try:
            if not await is_live(db, sid, now=now) and keeping_times(
                path, strip_hook().strip, path, sid
            ):
                summary["stripped"] += 1
                await resume_marks.record_stripped(db, sid)
        except Exception:
            logger.warning("resume marker: strip check for %s failed", sid[:8], exc_info=True)
            summary["errors"] += 1

    summary["retired"] = await resume_marks.delete_missing(db, present)
    summary["est_cost_usd"] = round(
        summary["judge_calls"] * JUDGE_CALL_USD + summary["audit_calls"] * AUDIT_CALL_USD, 4
    )
    logger.info(
        "resume marker sweep (%s): judged=%d verdicts=%s marked=%d stripped=%d est=$%.2f",
        mode,
        summary["judged"],
        dict(summary["verdicts"]),
        summary["marked"],
        summary["stripped"],
        summary["est_cost_usd"],
    )
    return summary


async def _triage(db, sid, path, now, idle, phash, queues, limit) -> str | None:
    """Sort one transcript into a queue. Returns the skip reason, or None when queued.

    The quick read and the cache decide most files; only a session that will be
    judged gets the full read, and at most ``limit`` of those per run.
    """
    to_judge, to_write, to_strip = queues
    if sid.startswith("wt-"):
        return "wt_stub"
    quick = await asyncio.to_thread(read_facts, path, full=False)
    if quick.entrypoint != "cli":
        return "not_cli"
    row = await resume_marks.get(db, sid)
    if quick.marked:
        if row and row["verdict"] == judges.MARK and not row.get("marked_at"):
            await resume_marks.mark(db, sid)  # the line landed; the run stopped before recording it
        to_strip.append((sid, path))
        return "marked"
    # The strip hook took the mark off, provided the quick read found the latest
    # title and it is unmarked; no title in the tail it reads proves nothing.
    if row and row.get("marked_at") and not row.get("stripped_seen_at") and quick.custom_title:
        await resume_marks.record_stripped(db, sid)
    age = idle_since(quick.last_entry_ts, now)
    if age is None:
        return "no_timestamp"
    if age < idle:
        return "recent"
    key = (quick.size, quick.last_entry_ts, phash)
    if (
        row
        and (row["size_at_judge"], row["last_entry_ts_at_judge"], row.get("prompt_hash")) == key
        # A named session is never marked whatever its ledger says.
        and (
            row.get("veto") == "named"
            or row.get("context_hash") == context_hash(await session_context(db, sid))
        )
    ):
        # A mark written after this verdict is current; one older than it was
        # stripped before the session was judged MARK again, so write again.
        if row["verdict"] != judges.MARK or (row.get("marked_at") or "") >= row["judged_at"]:
            return "cached"
        to_write.append((sid, path, row))  # judged MARK, never written (dry, or it changed)
        return None
    if await is_live(db, sid, now=now):
        return "live"
    if len(to_judge) >= limit:
        return "deferred"
    facts = await asyncio.to_thread(read_facts, path)
    if facts.marked:
        to_strip.append((sid, path))
        return "marked"
    if facts.agent_named:
        # Stored as a veto so an unchanged named session is not read in full again.
        await resume_marks.upsert_verdict(
            db, session_id=sid, verdict=judges.VETO, veto="named",
            reason="named session (agent-name): never marked", prompt_hash=phash,
            size_at_judge=facts.size, last_entry_ts_at_judge=facts.last_entry_ts,
        )  # fmt: skip
        return "agent_named"
    to_judge.append((sid, path, facts))
    return None
