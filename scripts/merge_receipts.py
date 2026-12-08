#!/usr/bin/env python3
"""Tabulate the merge gate's receipts on main (#5027).

WHY. The merge arm writes its verdict into the squash commit as ``Gate-*``
trailers (``scripts/hooks/gh_merge.py``, ``RECEIPT_GRAMMAR``). This reads them
back over a window of first-parent merges, so "how many merges were overridden,
by which sigil, with which stand-in reviewer" is one command, not an audit.

HOW IT READS. The raw commit message (``%B``), never git's own trailer reader:
that one is lenient (it folds continuation lines, accepts ``Key:value`` and
``Key : value``, and lets ``trailer.separators`` in any config change what
counts), while the writer emits a closed grammar. So the reader takes the last
paragraph itself and holds every line to the writer's exact form, with git's
signature output switched off and its output encoding pinned. The date window
is applied to each commit after a full first-parent walk. Anything gate-shaped
it cannot hold to that form is MALFORMED, never absent.

WHAT A MERGE IS. Each first-parent commit in the window falls in one class:

- ``receipt``: ``Gate-*`` lines exactly as the writer makes them, in the same
  final paragraph as ``Squashed-From``. Each of the writer's five keys
  (verdict, rows, sigils, session, install) is present or named in
  ``Gate-incomplete``; a verdict named there reads ``unknown``. The verdict must
  follow from the rows. Counted by verdict, sigil, stand-in and row outcome.
- ``malformed``: gate-shaped lines that are not that: a value off its grammar,
  a repeated or unknown key, a key in the wrong case, a line that is not
  ``Key: value``, a missing key, a verdict the rows contradict, a stand-in head
  not this merge's, or ``Gate-*`` with no ``Squashed-From`` (receipt-shaped text
  from a PR body on a merge that did not use the gate's file). Always listed.
- ``body-file, no receipt``: ``Squashed-From`` is present (the merge used the
  gate's body file) but no ``Gate-*`` line is. The gate writes the receipt into
  that file when it allows, so the merge ran without this gate: a command the
  owner typed with ``!`` (hooks do not see it), a merge from outside any session,
  or an install whose hook copy predates #5040. MEASURED 2026-12-06 over the 27
  merges since #5040: 12 such, 9 from an install that had not yet pulled it, 1
  owner ``!`` merge, 2 from no session on either install.
- ``no gate record``: neither. A merge without the body file leaves no receipt by
  design (owner ruling, 2026-11-25), so this says only that there is no record.

``--rounds`` adds each PR's review-round count from ``review_budget.evaluate_pr``
(GitHub reads, one PR at a time): a round is a head that drew findings from a
GitHub App reviewer, so ``0`` on a reviewed PR means a clean review, not none.
The PR number is the subject's trailing ``(#N)``. Stdlib only.

EXITS. 0 table printed / 2 the log could not be read (a shallow clone included)
or a date is not ISO.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS / "hooks"))
sys.path.insert(0, str(_SCRIPTS))
from gh_merge import RECEIPT_GRAMMAR  # noqa: E402

RECEIPT, MALFORMED, BODY_NO_RECEIPT, NO_RECORD = (
    "receipt",
    "malformed",
    "body-file, no receipt",
    "no gate record",
)
#: The keys the writer always passes (git_push_guard._merge_receipt): each is
#: written, or named in Gate-incomplete when unknown. Gate-stand-in is optional.
_REQUIRED = ("Gate-verdict", "Gate-rows", "Gate-sigils", "Gate-session", "Gate-install")
_PR = re.compile(r"\(#(\d+)\)\s*$")
_LINE = re.compile(r"([A-Za-z][A-Za-z0-9-]*): (\S.*)")
#: A gate-shaped key in any case (prose that merely starts "Gate-" is not one).
_GATE_ANY_CASE = re.compile(r"^\s*gate-[A-Za-z0-9-]*\s*:", re.IGNORECASE)
#: The only other keys the writer puts in the receipt paragraph.
_WRITER_KEYS = ("Squashed-From", "Genesis-Session")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?)?")
_GIT = ["git", "-c", "log.showSignature=false", "log", "--no-show-signature"]


def read_log(
    ref: str, since: datetime | None, until: datetime | None, cwd: str = "."
) -> list[dict] | str:
    """One dict per first-parent commit on ``ref`` in ``[since, until)``, or why not.

    The whole first-parent history is walked and the window applied here, on each
    commit's committer date. git's ``--since`` stops the walk at the first older
    commit, so a skewed or hand-set date would hide newer merges behind it. A
    shallow clone is refused: its walk ends at the cut with a clean exit, which
    would read as the whole window. ``--encoding=UTF-8`` keeps a configured
    ``i18n.logOutputEncoding`` from changing the bytes the NUL framing splits."""
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"], capture_output=True, cwd=cwd, check=False
    )
    if shallow.stdout.strip() == b"true":
        return "shallow clone: history past the cut is missing (git fetch --unshallow)"
    argv = [*_GIT, "--encoding=UTF-8", "--first-parent", "-z", "--format=%H%x00%cI%x00%B", ref]
    done = subprocess.run(argv, capture_output=True, cwd=cwd, check=False)
    if done.returncode != 0:
        return f"git log failed: {done.stderr.decode(errors='replace').strip()[:300]}"
    fields = done.stdout.decode("utf-8", errors="replace").split("\0")
    if fields and fields[-1].strip() == "":
        fields.pop()
    if len(fields) % 3:
        return f"git log output did not split into commits ({len(fields)} fields)"
    merges = []
    for i in range(0, len(fields), 3):
        sha, when, message = fields[i].strip("\n"), fields[i + 1], fields[i + 2]
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return f"unparseable git log record: {sha[:60]!r}"
        try:
            at = datetime.fromisoformat(when)
        except ValueError:
            return f"unparseable committer date on {sha[:12]}: {when[:40]!r}"
        if (since and at < since) or (until and at >= until):
            continue
        merges.append(classify(sha, when, message))
    return merges


def _last_paragraph(message: str) -> list[str]:
    paragraphs = [p for p in re.split(r"\n[ \t]*\n", message.strip("\n")) if p.strip()]
    return paragraphs[-1].split("\n") if paragraphs else []


def classify(sha: str, when: str, message: str) -> dict:
    """The merge's class and, for a receipt, its parsed fields."""
    subject = message.split("\n", 1)[0]
    pr = _PR.search(subject)
    row = {"sha": sha, "when": when, "subject": subject, "pr": int(pr.group(1)) if pr else None}
    lines = _last_paragraph(message)
    # The subject alone is a paragraph too; it is never a trailer block.
    if lines == [subject]:
        lines = []
    gate: dict[str, str] = {}
    others: list[tuple[str, str]] = []
    problems: list[str] = []
    gateish = False
    for line in lines:
        m = _LINE.fullmatch(line)
        if _GATE_ANY_CASE.match(line):
            gateish = True
        if not m:
            # In a paragraph with gate lines, every line must be the writer's
            # form: a folded continuation is how git would join two values.
            problems.append(f"not 'Key: value': {line[:60]!r}")
            continue
        key, value = m.groups()
        if not key.lower().startswith("gate-"):
            others.append((key, value))
            continue
        if key not in RECEIPT_GRAMMAR:
            canon = next((k for k in RECEIPT_GRAMMAR if k.lower() == key.lower()), None)
            problems.append(
                f"{key} is not the writer's spelling" if canon else f"unknown key {key}"
            )
        elif key in gate:
            problems.append(f"{key} repeated")
        elif not RECEIPT_GRAMMAR[key].fullmatch(value):
            problems.append(f"{key} fails its grammar")
        gate.setdefault(key, value)
    froms = [v for k, v in others if k == "Squashed-From"]
    squashed = froms[0] if froms else None
    if not gateish:
        row.update(cls=BODY_NO_RECEIPT if squashed else NO_RECORD, gate={}, problems=[])
        return row
    if not squashed:
        problems.append("Gate-* without Squashed-From")
    else:
        # The writer's paragraph: one 40-hex Squashed-From first, then its
        # Genesis-Session lines, then the receipt. Anything else is not its own.
        if len(froms) > 1:
            problems.append("Squashed-From repeated")
        if not re.fullmatch(r"[0-9a-f]{40}", squashed):
            problems.append("Squashed-From is not a full sha")
        if not lines[0].startswith("Squashed-From: "):
            problems.append("Squashed-From is not the paragraph's first line")
    stray = sorted({k for k, _ in others if k not in _WRITER_KEYS})
    if stray:
        problems.append(f"keys the writer never puts there: {', '.join(stray)}")
    named = [k for k in gate.get("Gate-incomplete", "").split(",") if k]
    incomplete = set(named)
    if len(named) != len(incomplete):
        problems.append("Gate-incomplete names a field twice")
    unknown = sorted(incomplete - set(RECEIPT_GRAMMAR))
    if unknown:
        problems.append(f"Gate-incomplete names unknown fields: {', '.join(unknown)}")
    both = sorted(k for k in incomplete if k in gate)
    if both:
        problems.append(f"written and named incomplete: {', '.join(both)}")
    # The writer sets the verdict and the rows together, or neither.
    if ("Gate-verdict" in incomplete) != ("Gate-rows" in incomplete):
        problems.append("verdict and rows not both known or both unknown")
    for key in _REQUIRED:
        if key not in gate and key not in incomplete:
            problems.append(f"{key} missing and not named in Gate-incomplete")
    verdict = gate.get("Gate-verdict", "unknown" if "Gate-verdict" in incomplete else None)
    pairs = [p.partition("=") for p in gate.get("Gate-rows", "").split()]
    outcomes = {o for _, _, o in pairs}
    # The writer emits each row once and notes each sigil once (a fixed tuple in
    # the merge arm), so a repeated name would count one merge twice.
    names = [n for n, _, _ in pairs]
    if len(names) != len(set(names)):
        problems.append("Gate-rows names a row twice")
    sigils = _sigils(gate.get("Gate-sigils", "none"))
    if len(sigils) != len(set(sigils)):
        problems.append("Gate-sigils names a sigil twice")
    if verdict == "PASSED" and outcomes & {"waived", "unverified"}:
        problems.append("PASSED with a waived or unverified row")
    if verdict == "PASSED-UNVERIFIED" and ("waived" in outcomes or "unverified" not in outcomes):
        problems.append("PASSED-UNVERIFIED does not match its rows")
    # OVERRIDDEN comes from a waived row or a sigil-skipped one, and _receipt_skip
    # records the skipped row as unverified: one of the two is always there.
    if verdict == "OVERRIDDEN" and pairs and not outcomes & {"waived", "unverified"}:
        problems.append("OVERRIDDEN with no waived or unverified row")
    # Both of those come only from a sigil, and the merge arm notes every sigil
    # it acts on, so an override never reads "none".
    if verdict == "OVERRIDDEN" and gate.get("Gate-sigils") == "none":
        problems.append("OVERRIDDEN with no sigil")
    stand_in = gate.get("Gate-stand-in")
    # A stand-in waives codex-at-head, so the writer never pairs one with a pass.
    if stand_in and verdict in ("PASSED", "PASSED-UNVERIFIED"):
        problems.append("a stand-in on a passing verdict")
    if stand_in and squashed and not squashed.startswith(stand_in.rsplit("@", 1)[-1]):
        problems.append("Gate-stand-in names another head")
    row.update(cls=MALFORMED if problems else RECEIPT, gate=gate, problems=problems)
    if not problems:
        row["verdict"] = verdict
    return row


def _sigils(value: str) -> list[str]:
    return [] if value == "none" else [p.split("=", 1)[0] for p in value.split(",")]


def _stand_ins(value: str) -> list[str]:
    return value.rsplit("@", 1)[0].split(",")


def tabulate(merges: list[dict], rounds: dict[int, object] | None = None) -> dict:
    classes = Counter(m["cls"] for m in merges)
    receipts = [m for m in merges if m["cls"] == RECEIPT]
    verdicts = Counter(m["verdict"] for m in receipts)
    sigils = Counter(s for m in receipts for s in _sigils(m["gate"].get("Gate-sigils", "none")))
    stand_ins = Counter(
        s
        for m in receipts
        if "Gate-stand-in" in m["gate"]
        for s in _stand_ins(m["gate"]["Gate-stand-in"])
    )
    rows: Counter = Counter()
    for m in receipts:
        for pair in m["gate"].get("Gate-rows", "").split():
            name, _, outcome = pair.partition("=")
            if outcome in ("waived", "unverified"):
                rows[f"{name}={outcome}"] += 1
    incomplete = Counter(
        k for m in receipts for k in m["gate"].get("Gate-incomplete", "").split(",") if k
    )
    summary = {
        "merges": len(merges),
        "classes": dict(classes),
        "verdicts": dict(verdicts),
        "sigils": dict(sigils),
        "stand_ins": dict(stand_ins),
        "rows_waived_or_unverified": dict(rows),
        "incomplete": dict(incomplete),
    }
    if rounds is not None:
        summary["rounds"] = dict(Counter(str(rounds.get(m["pr"], "no PR")) for m in merges))
    return summary


def _rounds(repo: str, prs: list[int]) -> dict[int, object]:
    from review_budget import evaluate_pr

    out: dict[int, object] = {}
    for pr in prs:
        try:
            result = evaluate_pr(repo, str(pr))
        except Exception as exc:  # noqa: BLE001 - a per-PR read failure is reported, not fatal
            out[pr] = f"unknown ({type(exc).__name__})"
            continue
        if result.get("status") == "ok":
            out[pr] = result.get("count")
        else:
            why = result.get("reason") or "; ".join(map(str, result.get("errors") or [])) or "?"
            out[pr] = f"unknown ({str(why)[:80]})"
    return out


def _table(title: str, counts: dict) -> str:
    if not counts:
        return f"\n{title}: none\n"
    width = max(len(str(k)) for k in counts)
    lines = [f"\n{title}:"]
    for key, n in sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0]))):
        lines.append(f"  {str(key).ljust(width)}  {n}")
    return "\n".join(lines) + "\n"


def render(merges: list[dict], summary: dict, rounds: dict[int, object] | None, header: str) -> str:
    out = [header, f"{summary['merges']} first-parent merges"]
    out.append(_table("By class", summary["classes"]))
    out.append(_table("Receipt verdicts", summary["verdicts"]))
    out.append(_table("Sigils on receipts", summary["sigils"]))
    out.append(_table("Stand-in reviewers", summary["stand_ins"]))
    out.append(_table("Rows waived or unverified", summary["rows_waived_or_unverified"]))
    out.append(_table("Gate-incomplete fields", summary["incomplete"]))
    if rounds is not None:
        out.append(
            _table("Review rounds (heads that drew App-reviewer findings)", summary["rounds"])
        )
    listed = [m for m in merges if rounds is not None or m.get("verdict") != "PASSED"]
    if listed:
        out.append("\nMerges (all but plain PASSED receipts, unless --rounds):")
        for m in listed:
            extra = f"  rounds={rounds.get(m['pr'], '-')}" if rounds is not None else ""
            why = f"  ({'; '.join(m['problems'])})" if m["problems"] else ""
            pr = f"#{m['pr']}" if m["pr"] else "no PR"
            verdict = m.get("verdict") or ""
            out.append(f"  {m['sha'][:12]}  {pr:<7} {m['cls']:<22} {verdict:<17}{extra}{why}")
    return "\n".join(out) + "\n"


def _iso(value: str | None) -> datetime | None:
    """``value`` as an aware datetime, or None; ValueError otherwise.

    Only ``YYYY-MM-DD[THH:MM[:SS][offset]]`` with a year in 1970-2099 is taken, so
    a typo, a compact or week form, or fractional seconds is refused rather than
    read as some other date. A bare date is midnight, and a value with no offset
    is UTC. :func:`read_log` applies the window as ``[since, until)``, so windows
    tiled by day never count a merge at exactly midnight twice."""
    if value is None:
        return None
    if not _ISO.fullmatch(value):
        raise ValueError(f"{value!r} is not YYYY-MM-DD[THH:MM[:SS][offset]]")
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not 1970 <= when.year <= 2099:
        raise ValueError(f"{value!r}: the year must be 1970-2099")
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--since", help="ISO date or datetime, inclusive; a value without an offset is UTC"
    )
    parser.add_argument(
        "--until", help="ISO date or datetime, exclusive; a value without an offset is UTC"
    )
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("--repo", help="owner/name, for --rounds")
    parser.add_argument("--rounds", action="store_true", help="add each PR's review-round count")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.rounds and not args.repo:
        parser.error("--rounds needs --repo")
    try:
        since, until = _iso(args.since), _iso(args.until)
    except ValueError as exc:
        print(f"merge_receipts: not an ISO date: {exc}", file=sys.stderr)
        return 2
    tip = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{args.ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if not tip:
        print(f"merge_receipts: {args.ref} does not name a commit", file=sys.stderr)
        return 2
    merges = read_log(tip, since, until)
    if isinstance(merges, str):
        print(f"merge_receipts: {merges}", file=sys.stderr)
        return 2
    rounds = (
        _rounds(args.repo, sorted({m["pr"] for m in merges if m["pr"]})) if args.rounds else None
    )
    summary = tabulate(merges, rounds)
    header = f"{args.ref} at {tip[:12]}, window {since.isoformat() if since else 'start'} .. {until.isoformat() if until else 'now'}"
    if args.json:
        print(
            json.dumps(
                {"ref": tip, "summary": summary, "merges": merges, "rounds": rounds},
                indent=2,
                default=str,
            )
        )
    else:
        sys.stdout.write(render(merges, summary, rounds, header))
    return 0


if __name__ == "__main__":
    sys.exit(main())
