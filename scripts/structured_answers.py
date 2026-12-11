"""Owner answers to structured questions, read from a Claude Code transcript.

An ``AskUserQuestion`` answer reaches Claude Code's transcript as a ``type=user``
record whose ``toolUseResult`` holds ``questions`` (question, header, options,
multiSelect), ``answers`` ({question text: answer}) and ``annotations``, with the
call's ``tool_use_id`` on its ``tool_result`` block. Nothing else records it, so a
ruling given that way is lost unless the session remembers to call
``ego_decision``. This module turns each answered question into one
``ruling_candidates`` row: a RAW capture, never a ruling. No reader of rulings
selects from that table; a later judge decides which captures become rulings.

Who counts as the owner: only records with ``entrypoint == "cli"`` (an
interactive Claude Code session). SDK harnesses (``sdk-cli``, ``sdk-py``,
``sdk-ts``) can answer the tool themselves, and sub-agent records
(``isSidechain``) are never answered by the owner. MEASURED 2026-11-28 in a
sample of this install's transcripts: every answered question sat on a ``cli``
record (77 of 77).

Every stored text passes the known-values redaction and then the pattern scrub
(the pair ``hooks/session_observer_hook.py`` uses), AFTER answers are matched to
option labels, so a label holding a secret still matches. ``redaction`` records
whether the known values loaded; without them only patterns were removed.

Idempotent: rows are keyed by (tool_use_id, question index) with INSERT OR
IGNORE, so re-reading a transcript, or a resumed copy of one, adds nothing.

Stdlib only: callers are a Stop hook and a one-off backfill
(``scripts/backfill_structured_answers.py``), both outside the server.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_HOOKS = _HERE / "hooks"
_ANCHORS_PATH = _HERE.parent / "src" / "genesis" / "memory" / "entity_anchors.py"

OWNER_ENTRYPOINT = "cli"
SOURCES = frozenset({"hook", "backfill"})
REDACTIONS = frozenset({"full", "patterns_only"})

_modules: dict[str, object] = {}


def _load(name: str, path: Path):
    """A module loaded by path under a private name, cached (no package imports)."""
    if name not in _modules:
        spec = importlib.util.spec_from_file_location(f"_structured_answers_{name}", path)
        if spec is None or spec.loader is None:
            raise ImportError(str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _modules[name] = mod
    return _modules[name]


def _secret_values():
    return _load("secret_values", _HOOKS / "secret_values.py")


def _secret_scrub():
    return _load("secret_scrub", _HOOKS / "secret_scrub.py")


def _anchors():
    return _load("entity_anchors", _ANCHORS_PATH)


def redaction_status() -> str:
    """``full`` when this install's known secret values loaded, else ``patterns_only``.

    Reads the SAME cached load ``_clean`` uses, and requires at least one value:
    ``secret_values`` returns an empty list both when its loader fails and when
    the secrets file is missing, and either way nothing but patterns is removed.
    """
    try:
        return "full" if _secret_values()._load() else "patterns_only"
    except Exception:
        return "patterns_only"


def _clean(text):
    if not isinstance(text, str) or not text:
        return text
    return _secret_scrub().scrub(_secret_values().redact(text))


def _clean_deep(value):
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, list):
        return [_clean_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean_deep(v) for k, v in value.items()}
    return value


def split_answer(answer: str, labels: list[str], multi: bool) -> tuple[list[str], str | None]:
    """(option labels the answer chose, the rest as free text or None).

    A multi-select answer is the chosen labels joined by ", ", and a label may
    itself contain ", ", so labels are matched longest first from the start.
    """
    if answer in labels:
        return [answer], None
    if not multi:
        return [], answer
    rest, chosen = answer, []
    ordered = sorted(set(labels), key=len, reverse=True)
    while rest:
        for label in ordered:
            if rest == label:
                chosen.append(label)
                rest = ""
                break
            if rest.startswith(label + ", "):
                chosen.append(label)
                rest = rest[len(label) + 2 :]
                break
        else:
            break
    return chosen, (rest or None)


def _tool_use_id(rec: dict) -> str | None:
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_result":
                tid = item.get("tool_use_id")
                if isinstance(tid, str) and tid:
                    return tid
    return None


def _session_id(rec: dict, hint: str | None) -> str | None:
    # The record's own sessionId leads: a resumed copy keeps the session the
    # answer was given in (order and measurement: edit_failure_sensor._session_id).
    for value in (rec.get("sessionId"), hint, rec.get("session_id")):
        if isinstance(value, str) and value.strip():
            return value
    return None


def _unresolved_refs(anchors: list) -> list:
    """``entity_anchors`` names every ``#N`` a PR; a number can be a PR or an
    issue, so it is stored as an unresolved ``ref#N`` for the judge to resolve."""
    return [(f"ref#{name.removeprefix('pr#')}", "ref") if kind == "pr" else (name, kind) for name, kind in anchors]


def candidates_from_record(
    rec: dict,
    session_hint: str | None = None,
    stats: dict | None = None,
    *,
    asked: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    """One dict per answered question in an owner's AskUserQuestion result record.

    ``asked`` holds the ids of the AskUserQuestion calls seen in the same
    transcript; a result whose ``tool_use_id`` is not among them came from some
    other tool (an answer-shaped result from a web fetch, say) and is dropped.
    ``scan_file`` always passes it; None means the caller already checked.
    """
    # Only a user record carries a tool's result back; anything else naming
    # toolUseResult is not an answer.
    if not isinstance(rec, dict) or rec.get("type") != "user" or rec.get("isSidechain") is True:
        return []
    result = rec.get("toolUseResult")
    if not isinstance(result, dict) or not isinstance(result.get("questions"), list):
        return []
    answers = result.get("answers")
    if not isinstance(answers, dict):
        if stats is not None:
            stats["no_answers"] = stats.get("no_answers", 0) + 1
        return []
    if rec.get("entrypoint") != OWNER_ENTRYPOINT:
        if stats is not None:
            stats["not_owner"] = stats.get("not_owner", 0) + 1
        return []
    tid = _tool_use_id(rec)
    if tid is None:
        return []
    if asked is not None and tid not in asked:
        if stats is not None:
            stats["not_asked"] = stats.get("not_asked", 0) + 1
        return []
    notes = result.get("annotations") if isinstance(result.get("annotations"), dict) else {}
    rows, seen = [], set()
    for index, q in enumerate(result["questions"]):
        if not isinstance(q, dict) or not isinstance(q.get("question"), str):
            continue
        text = q["question"]
        if text in seen:
            # answers is keyed by question text, so a twin's answer is ambiguous.
            if stats is not None:
                stats["duplicate_text"] = stats.get("duplicate_text", 0) + 1
            continue
        seen.add(text)
        answer = answers.get(text)
        if not isinstance(answer, str):
            continue
        options = [o for o in q.get("options") or [] if isinstance(o, dict)]
        labels = [o["label"] for o in options if isinstance(o.get("label"), str)]
        multi = q.get("multiSelect") is True
        chosen, free = split_answer(answer, labels, multi)
        clean_q, clean_a, clean_free = _clean(text), _clean(answer), _clean(free)
        anchor_text = "\n".join(t for t in (clean_q, clean_a) if t)
        rows.append(
            {
                "tool_use_id": tid,
                "question_index": index,
                "session_id": _session_id(rec, session_hint),
                "entry_uuid": rec.get("uuid") if isinstance(rec.get("uuid"), str) else None,
                "asked_at": rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None,
                "header": _clean(q.get("header")) if isinstance(q.get("header"), str) else None,
                "question": clean_q,
                "options": _clean_deep(options),
                "multi_select": multi,
                "answer": clean_a,
                "chosen": [_clean(c) for c in chosen],
                "free_text": clean_free,
                "notes": _clean_deep(notes.get(text)) if notes.get(text) is not None else None,
                "anchors": _unresolved_refs(_anchors().extract_anchors(anchor_text)),
                "cwd": rec.get("cwd") if isinstance(rec.get("cwd"), str) else None,
                "git_branch": rec.get("gitBranch")
                if isinstance(rec.get("gitBranch"), str)
                else None,
                "cc_version": rec.get("version") if isinstance(rec.get("version"), str) else None,
                "entrypoint": rec.get("entrypoint"),
            }
        )
    return rows


# Bytes prefilters only: whether a line can matter. Every decision is made on
# the parsed record, so JSON spacing and a line that holds both markers (an
# assistant message quoting a result, an answer naming the tool) change nothing.
_ASK_MARK = b"AskUserQuestion"
_ANSWER_MARKS = (b'"toolUseResult"', b'"questions"')


def _ask_ids(rec: dict) -> set[str]:
    """Ids of AskUserQuestion tool calls in one assistant record (main session only)."""
    if not isinstance(rec, dict) or rec.get("type") != "assistant" or rec.get("isSidechain") is True:
        return set()
    content = (rec.get("message") or {}).get("content") if isinstance(rec.get("message"), dict) else None
    if not isinstance(content, list):
        return set()
    return {
        item["id"]
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "tool_use"
        and item.get("name") == "AskUserQuestion"
        and isinstance(item.get("id"), str)
    }


def scan_file(
    path: Path, *, max_bytes: int | None = None, session_hint: str | None = None
) -> tuple[list[dict], dict]:
    """Candidates in one transcript, and counts of what was skipped.

    ``max_bytes`` reads only the file's tail (the Stop hook's window); None
    streams the whole file (the backfill). Only complete lines are parsed, and a
    line that cannot hold an answer is never decoded.
    """
    path = Path(path)
    stats = {"records": 0, "unparseable": 0, "no_answers": 0, "not_owner": 0, "duplicate_text": 0, "not_asked": 0}
    rows: list[dict] = []
    asked: set[str] = set()
    hint = session_hint or path.stem
    with path.open("rb") as fh:
        size = path.stat().st_size
        if max_bytes is not None and size > max_bytes:
            # One byte before the window so readline() drops only the partial line.
            fh.seek(size - max_bytes - 1)
            fh.readline()
        for line in fh:
            maybe_call = _ASK_MARK in line
            maybe_answer = all(mark in line for mark in _ANSWER_MARKS)
            if not (maybe_call or maybe_answer):
                continue
            if not line.endswith(b"\n"):
                if maybe_answer:
                    stats["unparseable"] += 1  # still being written
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                if maybe_answer:
                    stats["unparseable"] += 1
                continue
            if maybe_call:
                # The assistant record that made the call: its id is what a
                # genuine answer's tool_use_id names (it always comes first).
                asked.update(_ask_ids(rec))
            if maybe_answer:
                stats["records"] += 1
                rows.extend(candidates_from_record(rec, hint, stats, asked=asked))
    return rows, stats


def _db_fenced(db_path: Path) -> bool:
    if str(_HOOKS) not in sys.path:
        sys.path.insert(0, str(_HOOKS))
    try:
        from db_admission_check import database_is_fenced
    except Exception:
        return True  # cannot tell: do not write
    return bool(database_is_fenced(db_path))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def insert(db_path: Path, rows: list[dict], *, source: str, redaction: str) -> int | None:
    """Insert rows; the number newly written, or None when nothing could be written."""
    if source not in SOURCES or redaction not in REDACTIONS:
        raise ValueError(f"source={source!r} redaction={redaction!r}")
    if not rows:
        return 0
    params = [
        (
            uuid.uuid4().hex,
            r["tool_use_id"],
            r["question_index"],
            r["session_id"],
            r["entry_uuid"],
            r["asked_at"],
            r["header"],
            r["question"],
            json.dumps(r["options"]),
            1 if r["multi_select"] else 0,
            r["answer"],
            json.dumps(r["chosen"]),
            r["free_text"],
            json.dumps(r["notes"]) if r["notes"] is not None else None,
            json.dumps(r["anchors"]),
            r["cwd"],
            r["git_branch"],
            r["cc_version"],
            r["entrypoint"],
            redaction,
            source,
            _now(),
        )
        for r in rows
    ]
    try:
        # mode=rw never creates a database where none exists (mid-restore, wrong
        # path), including one deleted between the check and the open.
        if not Path(db_path).is_file() or _db_fenced(Path(db_path)):
            return None
        conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=rw", uri=True, timeout=2)
        try:
            before = conn.total_changes
            conn.executemany(
                """INSERT OR IGNORE INTO ruling_candidates
                   (id, tool_use_id, question_index, session_id, entry_uuid, asked_at,
                    header, question, options_json, multi_select, answer, chosen_json,
                    free_text, notes_json, anchors_json, cwd, git_branch, cc_version,
                    entrypoint, redaction, source, captured_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                params,
            )
            conn.commit()
            return conn.total_changes - before
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        # No table yet (the server creates it at startup), a busy database, or a
        # file that is not a database:
        # the next read of the same transcript retries.
        print(f"structured_answers: ruling_candidates not written ({exc})", file=sys.stderr)
        return None
