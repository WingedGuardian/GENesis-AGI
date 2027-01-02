"""The link read: which pull requests name which spec, rebuilt on every worker run.

The repo-pulse worker calls :func:`run_link_read` once per real run. It reads
every pull request whose body mentions ``Spec:`` with one GitHub search, and
only when that read is COMPLETE replaces the whole ``spec_pr_links`` table in
one transaction, stamping every row with the read's id. Then it records the
read in ``repo_pulse/spec_links_read.json``. A read that is short, flagged
incomplete, fails, or finds no table writes no row and records a failed read;
the last complete read stays what the spec list shows.

Why the record names the read id, the row count and the database: rows and
record are written one after the other, and a database can be restored from a
backup that does not carry the record. A reader trusts the rows only when all
three agree, so it never shows states from rows the record does not describe.

Nothing from a pull request body is stored except the spec file names its
``Spec:`` lines give.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from genesis.env import genesis_home

RECORD_FILENAME = "spec_links_read.json"
RECORD_VERSION = 1

# A PR body's `Spec:` line, whose first word names the spec. Copied from the
# PR-open gate (`scripts/hooks/pr_open_review_gate.py`, `_BODY_SPEC`), which a
# runtime module cannot import; a test runs both over one table of cases.
_BODY_SPEC = re.compile(
    r"^[ \t]*(?:[-*>][ \t]+)?(?:\*\*)?spec(?:\*\*)?:(?:\*\*)?[ \t]*(\S+)",
    re.IGNORECASE | re.MULTILINE,
)
_SPEC_NAME = re.compile(r"^[A-Za-z0-9._-]{1,255}$")


def normalise(word: str) -> str | None:
    """The spec file name a ``Spec:`` value names, or None.

    As the PR-open gate does: surrounding quotes and backticks and trailing
    punctuation removed, then any folder path. Then ``.md`` is added when absent.
    ``none`` names nothing, and a name outside letters, digits, dots,
    underscores and hyphens, or over 255 characters, is not recorded.
    """
    word = word.strip("`'\"").rstrip(".,;:!?)`'\"")
    if word.lower() == "none":
        return None
    name = os.path.basename(word)
    if not name.endswith(".md"):
        name += ".md"
    if name == ".md" or not _SPEC_NAME.match(name):
        return None
    return name


def links_from_body(body: str) -> list[str]:
    """Every spec a PR body's ``Spec:`` lines name, in order, without repeats."""
    names: list[str] = []
    for match in _BODY_SPEC.finditer(body or ""):
        name = normalise(match.group(1))
        if name and name not in names:
            names.append(name)
    return names


def pr_state(pr: dict) -> str:
    if pr["state"] == "open":
        return "open"
    return "merged" if pr.get("merged_at") else "closed"


def link_rows(repo: str, prs: list[dict]) -> list[dict]:
    """One row per (pull request, named spec) from a complete search."""
    rows = []
    for pr in prs:
        for name in links_from_body(pr.get("body") or ""):
            rows.append(
                {
                    "repo": repo,
                    "spec_name": name,
                    "pr_number": pr["number"],
                    "pr_state": pr_state(pr),
                    "merged_at": pr.get("merged_at"),
                }
            )
    return rows


def record_path(root: Path | None = None) -> Path:
    return (root or genesis_home() / "repo_pulse") / RECORD_FILENAME


def read_record(path: Path) -> dict | None:
    """The record as written, or None when absent or not a JSON object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_record(path: Path, record: dict) -> None:
    from genesis.session_awareness.repo_pulse_worker import _atomic_write_json

    _atomic_write_json(path, record)


async def run_link_read(
    db_path: Path | str,
    root: Path,
    *,
    repo: str | None = None,
    runner=None,
) -> dict:
    """Read every linked pull request, replace the table when complete, record the read.

    ``repo`` is the slug the worker already resolved this run, when it has one.
    Returns ``{"outcome": "complete"|"failed", ...}`` and never raises.
    """
    from genesis.db.connection import connect_aiosqlite_rw
    from genesis.db.crud import spec_pr_links as crud
    from genesis.session_awareness.repo_pulse_gh import search_spec_prs

    path = record_path(root)
    prior = read_record(path) or {}
    db_id = str(Path(db_path).resolve())
    started = datetime.now(UTC).isoformat()

    def _failed(reason: str) -> dict:
        record = {
            "version": RECORD_VERSION,
            "last": {"at": started, "outcome": "failed", "reason": reason},
            "complete": prior.get("complete") if isinstance(prior.get("complete"), dict) else None,
        }
        # The read itself already failed; an unwritable record changes nothing
        # a reader would see (it keeps judging the last complete read).
        with contextlib.suppress(Exception):
            _write_record(path, record)
        return {"outcome": "failed", "reason": reason}

    try:
        listing = await search_spec_prs(repo=repo, runner=runner)
        if "error" in listing:
            return _failed(str(listing["error"]))
        rows = link_rows(listing["repo"], listing["prs"])
        read_id = uuid.uuid4().hex
        async with connect_aiosqlite_rw(db_path, timeout=10) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            if not await crud.replace_all(db, rows, read_id):
                return _failed("table missing (the migration has not run here yet)")
    except Exception as exc:  # noqa: BLE001 — detached worker lane: record, never raise
        return _failed(f"{type(exc).__name__}: {exc}"[:300])

    record = {
        "version": RECORD_VERSION,
        "last": {"at": started, "outcome": "complete", "reason": None},
        "complete": {
            "at": started,
            "repo": listing["repo"],
            "read_id": read_id,
            "n_rows": len(rows),
            "n_prs": len(listing["prs"]),
            "db": db_id,
        },
    }
    try:
        _write_record(path, record)
    except Exception as exc:  # noqa: BLE001
        # The rows are in; without their record a reader shows `unknown`
        # (their read id matches no record) until the next run rewrites both.
        return {"outcome": "failed", "reason": f"record not written: {type(exc).__name__}"}
    return {"outcome": "complete", "rows": len(rows), "prs": len(listing["prs"])}
