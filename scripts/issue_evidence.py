"""The Evidence section an agent-filed issue carries, and the Cause line a defect adds.

Spec R-40 to R-43 (owner-approved 2026-11-20; rulings 2026-11-28 and 2026-12-08):
an issue says whether its problem was seen in real operation. A finding that was
not, and that no normal use is shown to reach, is below the filing bar: it is
tabled with a dedup key instead of filed (``follow_up_create``), and a later
filing that sees it cites ``Tabled: <id>``. A defect also says whether its cause
is confirmed or suspected.

Format, after ``## Expected`` and before the premise or verification section::

    ## Evidence
    Seen in operation: <where: a live run, a real session, a CI run, a query on a real install> | no
    Reachable because: <how normal use reaches the trigger>      (when no; or)
    Exempt: owner | Exempt: security                           (when no)
    Tabled: <first 7 characters of the follow-up id>          (optional)
    Cause: confirmed: <the evidence> | suspected, <NN>%: <what would falsify it>   (defects)

The rule checks only that the lines exist and what form they take, never whether
they are true (R-43). It is applied before anything is published by the issue
hook (``hooks/issue_premise_gate.py``) and by ``file_tracker_issue.py``; the
premise-gate Action never applies it, because the server cannot tell an agent
filing from the owner or a contributor, whom the bar exempts (owner, 2026-12-08).
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

_HOOKS = str(Path(__file__).resolve().parent / "hooks")

_EVIDENCE_TITLE = re.compile(r"\s*evidence\s*:?\s*$", re.IGNORECASE)
_EXPECTED_TITLE = re.compile(r"\s*expected\b", re.IGNORECASE)
#: A bug report's own section (``premise_gate.VERIFICATION_TITLE``): it marks a defect.
_VERIFICATION_TITLE = re.compile(r"\s*verification\b", re.IGNORECASE)
#: A field line: optional list marker and bold around the label.
_FIELD = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*|__)?(?P<label>Seen in operation|Reachable because|Exempt|Tabled|Cause)"
    r"(?:\*\*|__)?\s*:\s*(?:\*\*|__)?\s*(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
#: A line that can be a field once rendered: a label before a colon, with only
#: markup (``*``, ``_``, backticks, ``+``, ``-``, spaces) around it. Only these
#: lines are rendered, so the work stays one inline parse per field line.
_FIELD_HINT = re.compile(
    r"^[\s*_`+-]*(?:Seen in operation|Reachable because|Exempt|Tabled|Cause)[\s*_`]*:",
    re.IGNORECASE,
)
#: A "not seen" spelled any way but the one the rule reads.
_NOT_SEEN_SPELLING = re.compile(r"(?:no|not|none|never|nowhere|n/?a|unknown)\b", re.IGNORECASE)
_CAUSE = re.compile(
    r"(?:confirmed\s*:\s*\S.{3,}|suspected\s*,\s*(?P<pct>[0-9]{1,2})\s*%\s*:\s*\S.{3,})",
    re.IGNORECASE,
)
#: The lines that justify filing an unseen finding; exactly one is allowed.
_REASONS = ("reachable because", "exempt")
#: A ``Tabled:`` value: the first 7 characters of the follow-up id. The filing
#: script's privacy scan runs ``detect-secrets scan --string`` per line, which
#: flags a hex run at entropy 3.0 or more (MEASURED: a whole 32-hex id always,
#: 8 hex whenever all 8 differ, about 12% of ids); 7 hex tops out at 2.81 and is
#: never flagged (owner, 2026-12-08: a short prefix).
TABLED_ID = re.compile(r"[0-9a-f]{7}")
#: A reason long enough to name a path, not just a word.
_MIN_REASON = 10

FORMAT = (
    "## Evidence\n"
    "Seen in operation: <where it happened: a live run, a real session, a CI run, a query on a real install> | no\n"
    "Reachable because: <how normal use reaches the trigger>   (when no; or Exempt: owner | Exempt: security)\n"
    "Tabled: <first 7 characters of the follow-up id>   (optional: a tabled finding now filed)\n"
    "Cause: confirmed: <the evidence> | suspected, <NN>%: <what would falsify it>   (a defect)"
)

TABLING_CALL = (
    'follow_up_create(content="<the finding>", reason="below the filing bar: not seen in '
    'operation", strategy="user_input_needed", work_state="deferred_cold", '
    'dedup_key="<repo path or component>::<defect-in-up-to-eight-words>")'
    ' (a validator passes request_key="<letters, digits, _ or -; up to 128>" in place of'
    " dedup_key)"
)


@dataclass
class Evidence:
    """What an Evidence section says. ``present`` is False when there is none."""

    present: bool = False
    after_expected: bool = True
    verification: bool = False
    fields: dict[str, list[str]] = field(default_factory=dict)

    def one(self, label: str) -> str | None:
        values = self.fields.get(label, [])
        return values[0] if len(values) == 1 else None


def _plan_doc():
    if _HOOKS not in sys.path:
        sys.path.insert(0, _HOOKS)
    import plan_doc  # noqa: PLC0415

    return plan_doc


def read(body: str) -> Evidence | None:
    """The Evidence section of ``body``, or None without a markdown parser.

    Quoted material (code fences, indented code, raw HTML) is ignored, as the
    other body rules do. The section runs from its heading, at any depth, to the
    next heading at the same or a shallower depth."""
    plan_doc = _plan_doc()
    # One parse of the body as given (the hook reuses it; ``plan_doc._blocks``
    # keeps the last parse), with quoted lines blanked from its own tokens, as
    # ``plan_doc.strip_quoted`` does, rather than a second parse of a copy.
    parsed = plan_doc._blocks(body or "")
    if parsed is None:
        return None
    lines, offset, tokens = parsed
    md = plan_doc._parser()
    lines = list(lines)
    for tok in tokens:
        if tok.type in plan_doc._QUOTED and tok.map:
            for idx in range(offset + tok.map[0], offset + tok.map[1]):
                lines[idx] = ""
    headings = []
    for i, tok in enumerate(tokens):
        if tok.type == "heading_open" and tok.level == 0 and tok.map:
            depth = int(tok.tag[1:]) if tok.tag[1:].isdigit() else 1
            title = plan_doc._visible_text(tokens[i + 1]) if i + 1 < len(tokens) else ""
            headings.append((offset + tok.map[0], depth, title.strip()))
    found = Evidence()
    found.verification = any(_VERIFICATION_TITLE.match(t) for _, _, t in headings)
    expected_at = next((line for line, _, t in headings if _EXPECTED_TITLE.match(t)), None)
    for n, (line, depth, title) in enumerate(headings):
        if not _EVIDENCE_TITLE.fullmatch(title):
            continue
        found.present = True
        # Ordered against Expected when the body has one. One without it is a
        # bug-form body (whose summary is exempt) or one the sections rule refuses.
        found.after_expected = expected_at is None or expected_at < line
        end = next((ln for ln, d, _ in headings[n + 1 :] if d <= depth), len(lines))
        for raw in lines[line + 1 : end]:
            if not _FIELD_HINT.match(raw):
                continue
            # The line as it renders, one line at a time: `no`, **no** and no
            # all read as no, and no closing marker is left in the value.
            inline = md.parseInline(raw)
            m = _FIELD.match(plan_doc._visible_text(inline[0]) if inline else raw)
            if m:
                label = m.group("label").casefold()
                found.fields.setdefault(label, []).append(m.group("value"))
        break
    return found


def problems(body: str, *, defect: bool = False) -> list[str] | None:
    """What is wrong with ``body``'s Evidence section, [] when nothing, None when
    it cannot be read (no markdown parser). A defect owes a Cause line: the caller
    says so from the labels (``kind:defect`` or ``bug``), and a body with a
    Verification section is one whatever the labels say."""
    return check(body, defect=defect)[0]


def is_defect(labels, body: str) -> bool:
    """Whether a filing with ``labels`` and ``body`` is a defect, so owes a Cause
    line: a ``kind:defect`` or ``bug`` label, or a bug-form body with no ``kind:``
    label (``issue_labels.derived`` gives it ``kind:defect``). Both filing hooks
    use this, so the pre- and after-filing checks agree. A Verification section
    makes a body a defect too; ``problems`` reads that from the body itself."""
    given = [x.strip().casefold() for x in labels or []]
    if {"kind:defect", "bug"} & set(given):
        return True
    if any(x.startswith("kind:") for x in given):
        return False
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.append(here)
    import premise_gate  # noqa: PLC0415

    return premise_gate.is_bug_form(body)


def check(body: str, *, defect: bool = False) -> tuple[list[str] | None, str | None]:
    """``(problems(body), tabled_id(body))`` from one read of ``body``."""
    ev = read(body)
    return (_problems(ev, defect=defect), _tabled(ev)) if ev is not None else (None, None)


def _problems(ev: Evidence, *, defect: bool) -> list[str]:
    defect = defect or ev.verification
    if not ev.present:
        return ["the body has no `## Evidence` section"]
    out: list[str] = []
    if not ev.after_expected:
        out.append("`## Evidence` must come after `## Expected` (it never belongs in the summary)")
    for label, values in ev.fields.items():
        if len(values) > 1 and label not in _REASONS:
            out.append(f"`{label.capitalize()}:` appears {len(values)} times; give it once")
    seen = ev.one("seen in operation")
    if seen is None:
        if "seen in operation" not in ev.fields:
            out.append("no `Seen in operation:` line: say where it happened, or `no`")
    elif not seen:
        out.append("`Seen in operation:` is empty: say where it happened, or `no`")
    elif seen.casefold().rstrip(".") == "no":
        reasons = [
            "Reachable because"
            for v in ev.fields.get("reachable because", [])
            if len(v) >= _MIN_REASON
        ]
        for v in ev.fields.get("exempt", []):
            # The first word decides: "Exempt: owner (asked 2026-12-01)." is owner.
            word = (v.split() or [""])[0].casefold().rstrip(".,;:")
            if word in ("owner", "security"):
                reasons.append(f"Exempt: {word}")
            else:
                out.append(f"`Exempt: {v}` is not a reason: only `owner` or `security`")
        if any(len(v) < _MIN_REASON for v in ev.fields.get("reachable because", [])):
            out.append("`Reachable because:` must name the path normal use takes to the trigger")
        if not reasons:
            out.append(
                "`Seen in operation: no` with nothing that justifies filing: this finding is "
                "below the filing bar. Add `Reachable because: <how normal use reaches the "
                "trigger>`, `Exempt: owner` (the owner asked for it) or `Exempt: security` (an "
                f"attacker can reach it); otherwise table it instead of filing it:\n    {TABLING_CALL}\n"
                "  and when it is later seen in real operation, file it with `Tabled: <the first 7 "
                "characters of that id>`"
            )
        elif len(reasons) > 1:
            out.append(f"give exactly one reason for filing, not {' and '.join(reasons)}")
    elif _NOT_SEEN_SPELLING.match(seen):
        out.append(
            f"`Seen in operation: {seen}` reads as not seen: write exactly `no` and give the "
            "reason it is still worth filing, or say where it happened"
        )
    tabled = ev.one("tabled")
    if tabled is not None and not TABLED_ID.fullmatch(tabled.casefold()):
        out.append(
            f"`Tabled: {tabled}` is not the first 7 characters of a follow-up id "
            "(7 hex characters; a longer one can trip the privacy scan)"
        )
    cause = ev.one("cause")
    if defect and cause is None and "cause" not in ev.fields:
        out.append(
            "a defect needs a `Cause:` line: `confirmed: <the evidence>` or "
            "`suspected, <NN>%: <what would falsify it>`"
        )
    elif cause is not None and cause:
        m = _CAUSE.fullmatch(cause)
        if not m or (m.group("pct") is not None and not 1 <= int(m.group("pct")) <= 99):
            out.append(
                f"`Cause: {cause}` is not `confirmed: <the evidence>` or "
                "`suspected, <1-99>%: <what would falsify it>`"
            )
    elif cause is not None:
        out.append("`Cause:` is empty")
    return out


def tabled_id(body: str) -> str | None:
    """The id prefix a ``Tabled:`` line in the Evidence section names, or None."""
    return check(body)[1]


def _tabled(ev: Evidence) -> str | None:
    value = ev.one("tabled")
    return value.casefold() if value and TABLED_ID.fullmatch(value.casefold()) else None


def message(found: list[str]) -> str:
    """The fix for ``found``, written for the agent filing the issue."""
    rows = "".join(f"  - {p}\n" for p in found)
    return (
        f"{rows}\nThe Evidence section (after `## Expected`):\n\n"
        + "".join(f"    {line}\n" for line in FORMAT.split("\n"))
        + "\nThe lines are checked for form only, never truth (.claude/docs/premise-check.md)."
    )
#: The follow_up_update call a session runs when the promotion cannot.
_UPDATE_CALL = (
    'follow_up_update(follow_up_id="{id}", status="completed", resolution_notes="filed as {url}")'
)


def _db_path(timeout: float = 5.0) -> Path | None:
    """The Genesis DB the server uses, by ``genesis.env.genesis_db_path``'s
    precedence: ``GENESIS_DB_PATH`` (``~`` expanded), then ``GENESIS_REPO_ROOT``
    (``~`` expanded) plus ``data/genesis.db``. With neither set, the root is the
    MAIN checkout of the repository this script sits in, found through git's
    common directory: a session filing from a linked worktree must reach the
    serving install's database, not a worktree path (where a stray copy may
    exist). Outside git, this script's own checkout. None when git does not
    answer within ``timeout`` seconds: a guess could be that worktree path."""
    import os  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    override = os.environ.get("GENESIS_DB_PATH")
    if override:
        return Path(override).expanduser()
    root = os.environ.get("GENESIS_REPO_ROOT")
    if root:
        return Path(root).expanduser() / "data" / "genesis.db"
    repo = Path(__file__).resolve().parent.parent
    try:
        common = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=max(0.05, timeout), check=True,
        ).stdout.strip()
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        common = ""
    if common:
        repo = Path(common).parent
    return repo / "data" / "genesis.db"


def promote(prefix: str, issue_url: str, *, timeout: float) -> str:
    """Complete the tabled finding whose id starts with ``prefix`` (the 7
    characters a ``Tabled:`` line names), now filed as ``issue_url`` (spec
    R-45), and say what happened, for the agent. An unknown or ambiguous prefix
    completes nothing.

    One statement, changing only a row that is tabled, unpinned and not already
    completed: a pinned row is never auto-resolved, and the note carries the
    ``follow_up_update`` call instead. ``escalated_to`` keeps the issue URL, which
    ``follow_up_create`` returns for the finding's dedup key from then on. Never
    raises: a missing or fenced database, or one busy past ``timeout`` seconds,
    is reported with the call to finish it by hand."""
    import sqlite3  # noqa: PLC0415
    import time  # noqa: PLC0415
    from datetime import UTC, datetime  # noqa: PLC0415

    # One budget for the whole promotion: resolving the database (a git call)
    # and waiting on it share ``timeout``.
    end = time.monotonic() + timeout
    follow_up_id = prefix
    by_hand = _UPDATE_CALL.format(id=f"<the id starting {prefix}>", url=issue_url)
    db = _db_path(timeout)
    if db is None:
        return f"Tabled {follow_up_id}: the database was not found in time; finish it with {by_hand}"
    if not db.is_file():
        return f"Tabled {follow_up_id}: no Genesis database here; finish it with {by_hand}"
    try:
        if _HOOKS not in sys.path:
            sys.path.insert(0, _HOOKS)
        from db_admission_check import database_is_fenced  # noqa: PLC0415

        fenced = database_is_fenced(db)
    except Exception:  # noqa: BLE001 - unknowable is treated as fenced
        fenced = True
    if fenced:
        return f"Tabled {follow_up_id}: the database is fenced; finish it with {by_hand}"
    now = datetime.now(UTC).isoformat()
    note = f"filed as {issue_url}"
    try:
        # mode=rw: never create a database that vanished since the check above.
        # as_uri percent-encodes the path, so a `?` or `#` in it stays the path.
        conn = sqlite3.connect(
            db.resolve().as_uri() + "?mode=rw", uri=True,
            timeout=max(0.05, end - time.monotonic()),
        )
        try:
            rows = conn.execute(
                "SELECT id, kind, pinned, status, escalated_to FROM follow_ups"
                " WHERE substr(id, 1, ?) = ?",
                (len(prefix), prefix),
            ).fetchall()
            if not rows:
                return f"Tabled {prefix}: no follow-up id starts with it; check the `Tabled:` line"
            tabled = [r for r in rows if r[1] == "tabled"]
            if len(tabled) > 1:
                return (
                    f"Tabled {prefix}: {len(tabled)} tabled follow-ups start with it; nothing "
                    f"completed. Finish the right one with {by_hand}"
                )
            follow_up_id, kind, pinned, status, escalated = (tabled or rows)[0]
            by_hand = _UPDATE_CALL.format(id=follow_up_id, url=issue_url)
            if kind != "tabled":
                return f"Tabled {follow_up_id}: it is a {kind} item, not tabled; left as it is"
            if status == "completed":
                return f"Tabled {follow_up_id}: already completed; left as it is"
            # As the automatic absorb (crud.follow_ups): only an open row, and never
            # one that already records where it went.
            if status not in ("pending", "in_progress") or escalated:
                return (
                    f"Tabled {follow_up_id}: it is {status}"
                    + (f" and already points at {escalated}" if escalated else "")
                    + f"; left as it is. If it is this finding, finish it with {by_hand}"
                )
            if pinned:
                return (
                    f"Tabled {follow_up_id}: it is pinned, so it is never auto-resolved; "
                    f"finish it with {by_hand}"
                )
            changed = conn.execute(
                "UPDATE follow_ups SET status = 'completed', completed_at = ?, escalated_to = ?,"
                " resolution_notes = COALESCE(resolution_notes || char(10), '') || ?"
                " WHERE id = ? AND kind = 'tabled' AND pinned = 0"
                " AND status IN ('pending', 'in_progress') AND escalated_to IS NULL",
                (now, issue_url, note, follow_up_id),
            ).rowcount
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return (
            f"Tabled {follow_up_id}: not completed ({type(exc).__name__}); finish it with {by_hand}"
        )
    if not changed:
        return f"Tabled {follow_up_id}: changed under us; check it, or finish it with {by_hand}"
    return f"Tabled {follow_up_id}: completed, filed as {issue_url}."
