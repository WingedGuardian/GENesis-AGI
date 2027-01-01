#!/usr/bin/env python3
"""Issue premise gate: an issue carries its answers, and `devin-ready` does not stay on one without them.

``.claude/docs/premise-check.md`` ("At plan and issue time") asks every issue that
specifies work to answer the premise form (six questions before ``FORM_EPOCH``). The ``devin-ready`` label starts a PAID
Devin session; MEASURED 2026-10-28, of the 7 issues labelled ``devin-ready``
since the sixth question was added (2026-10-06), 4 carried no premise section.

Run by ``.github/workflows/premise-gate.yml`` on ``issues`` events. Two jobs:

1. **Label.** On opened, edited and reopened, and when ``bug`` is added or
   removed, an issue without its OWN answers gets ``premises-missing``, and loses
   it once they are complete. That label has one meaning everywhere: this
   issue's own section is incomplete. A work issue owes its premise answers
   (``## Premise checks``: the nine-item form's Problem block, or the six
   questions before ``FORM_EPOCH``). A bug report (labelled ``bug``) created
   before the epoch owes the five verification answers instead (``## Verification``:
   reproduced, evidence, reporter-side causes ruled out, searched, expected vs
   actual), because a bug report's question is whether the bug is real, not how
   to build a change. This applies to ALL issues (owner rulings 2026-10-28;
   MEASURED the same day, 396 of the 399 issues opened since 2026-10-06 carry no
   answers, so this labels most new issues by design). Two exemptions: issues
   created before ``GATE_EPOCH`` are
   grandfathered, and bug reports filed through the bug-report form are exempt
   (owner ruling). For both, the label is never ADDED, though a label an issue
   already carries is still removed once its answers are complete.
   The same event also brings ``summary-missing`` in line: an issue opens with a
   plain-words summary of what is wrong or wanted, at least ``SUMMARY_MIN_CHARS``
   of prose before its first section heading (What happens, Expected, Premise
   checks or Verification; owner 2026-11-20, boundary 2026-12-02). It is added only to an
   issue created from ``SUMMARY_EPOCH``, never to a bug-form report, and removed
   once a summary is there. ``sections-missing`` works the same way for the
   narrative sections (``REQUIRED_SECTIONS``: ``## What happens`` and
   ``## Expected``, owner 2026-12-01), from ``SECTIONS_EPOCH``.
2. **Guard.** When ``devin-ready`` is applied to an issue without ALL its
   premise answers (all nine, now that ``FORM_EPOCH`` is set), it is removed and
   a comment names the missing ones. Devin builds a change, so it always needs
   them, bug report or not (owner ruling
   2026-10-28); a verified bug report bound for Devin carries both sections. The
   comment's first line is ``(aside)``, because a non-aside comment on a Devin
   issue can start a paid session. Removing ``devin-ready`` ignores
   grandfathering: the label event is the paid trigger, whenever the issue was
   written. ``premises-missing`` follows the label rule above, exemptions
   included (one shared ``_may_add``), so the two jobs never disagree about it.
   The guard acts only while ``devin-ready`` is still on the issue, so a re-run
   posts no second comment (two runs overlapping in time still can, inside the
   race accepted below). A PROPOSAL (answer 2 says ``Stated: nowhere``: nothing
   states the behaviour it asks for) loses ``devin-ready`` too, all nine
   answered or not, until an edit cites the decision (spec 5.4).
3. **Proposal label.** The label job keeps ``proposal`` in line with the body,
   as it does ``premises-missing``. It mirrors the body and nothing reads it
   back, so a label added or removed by hand decides nothing; the label job does
   not run on that event, so it stays as set until the next event the gate does
   run on (an edit, a reopen, a ``bug`` relabel, ``devin-ready`` applied; owner
   ruling 2026-11-15).
4. **Required labels.** The label job also holds every issue created from
   ``issue_labels.EPOCH`` to exactly one ``kind:``, ``area:``, ``source:`` and
   ``priority:`` label (``config/issue_labels.yaml``; ``scripts/issue_labels.py``
   has the rule the filing hook and script share). It adds what it can derive,
   only on an empty axis: ``kind:defect`` from ``bug`` or the bug form, and
   ``source:contributor`` for an outside author. Whatever is still missing,
   doubled or not an allowed value gets ``labels-missing``, which is removed once
   all four axes are right. Adding or removing an axis label by hand runs the
   job again, so a fix clears the flag. It judges its own additions in the same
   run: an edit made with the workflow's token starts no new run. An unreadable
   label file skips this rule (the log says so) and leaves the other labels to
   the rules above. Not covered: an issue a workflow opens with its own token,
   which starts no run at all, so those filers pass their labels themselves.
5. **No invitation while waiting.** An invitation label (``INVITE_LABELS``:
   ``help wanted``, ``good first issue``, ``first-timers-only``,
   ``needs-genesis-instance``) never stays beside a hold label (``HOLD_LABELS``:
   ``blocked``, ``proposal``, ``needs-architecture-session``, ``parked``,
   ``premises-missing``, ``maintainers-only``): the gate removes the invitation
   (owner rulings 2026-12-12, after a contributor took a blocked issue, and
   2026-12-13). Nor does one stay on a ``kind:gap``, ``kind:hardening`` or
   ``kind:tracking`` issue (``DESIGN_KINDS``) unless a maintainer has applied
   ``design-decided`` (``DESIGN_LABEL``): new capability and hardening are design
   calls, so an invitation there needs the design declared settled (owner ruling
   2026-12-13). A hold label still wins over ``design-decided``; two kinds where
   one is gated count as gated; an issue with no kind is untouched by this half.
   And none stays on an ``area:gates`` issue (``MAINTAINER_AREAS``), with no
   ``design-decided`` route back: review-gate work is maintainers-only, always
   (owner ruling 2026-12-16). Moving an issue into that area is an axis relabel,
   so it runs the job too.
   It runs at the end of the label job, judging the labels as the run leaves
   them, so a ``proposal`` or ``premises-missing`` it adds counts at once (both are
   the gate's own labels, added with the workflow's token, which starts no run).
   Adding a hold label (other than those two) or an invitation, and adding or
   removing ``design-decided``, runs the whole label job, like a ``bug`` or axis
   relabel, so a pending open-time run a concurrency cancel drops is not lost.
   Names compare without case, as GitHub's do. It only removes, permanently:
   restoring an invitation once the hold clears or the premises are answered is
   a maintainer's call, and a maintainer adding one to a gated kind applies
   ``design-decided`` in the same edit (``gh issue edit --add-label``), or the
   invitation's own run strips it first. The issue's timeline is where the
   restorer reads which invitation it carried. Nothing is removed when the
   current labels could not be read (``STALE``).

``python3 scripts/premise_gate.py check <issue>`` is the read-only check a
session runs BEFORE applying ``devin-ready`` (exit 0 ready, 1 answers missing or
a proposal, 2 unreadable): the guard acts only after the paid label event. Both
read ``paid_build_refusal``, so they cannot disagree.

The answers are read by the plan reader's own parser
(``scripts/hooks/plan_doc.premise_answers`` with the plan gate's emptiness rule),
so a plan and an issue are held to one format. Both forms are read
(``premise_gaps``): the six questions, and the nine-item form, whose Problem
block (items 1 to 5) an issue owes and whose nine a paid build owes. With
``plan_premise_gate.FORM_EPOCH`` set, a paid build owes the nine at once and an
issue created on or after the date owes the Problem block; an issue created
before it keeps the either-form rule, so it changes no state.

Residual, accepted by the owner and stated rather than hidden: Devin's own
integration watches the label, so removing ``devin-ready`` can come after a
session has already started. The visible label and comment are the control.

The issue body is untrusted input. It is read from the event file and handed to
the parser and to ``gh`` only as argv list items or a file, never through a shell.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import plan_doc as _plan_doc  # noqa: E402
import plan_premise_gate as _plan_gate  # noqa: E402
from plan_doc import premise_answers, strip_quoted  # noqa: E402
from plan_premise_gate import _QUESTIONS, _empty, _problem  # noqa: E402

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.append(_SCRIPTS)  # after the hooks dir, so sibling names stay the hooks'
import issue_labels as _labels  # noqa: E402

MISSING_LABEL = "premises-missing"
#: Answer 2 says ``Stated: nowhere``: nothing states the behaviour the issue asks
#: for, so it is a proposal, not a fix (``plan_premise_gate.is_proposal``).
PROPOSAL_LABEL = "proposal"
#: The body has no summary ahead of its first section heading (``summary_chars``).
SUMMARY_LABEL = "summary-missing"
#: An issue opens with a plain-words summary of what is wrong or wanted (owner,
#: 2026-11-20: "every issue gives a summary of the actual problem first"). The
#: premise form is supporting material, not the issue: a body that is only the
#: form leaves out whatever the form has no slot for. 200 is a judgement: of one
#: week's 272 issues with a premise section, 24 had less before their first heading.
SUMMARY_MIN_CHARS = 200
#: Issues created before this are never newly labelled ``summary-missing``.
SUMMARY_EPOCH = "2026-11-28T00:00:00Z"
#: The body lacks a narrative section (``missing_sections``).
SECTIONS_LABEL = "sections-missing"
#: The narrative sections every issue body carries beside its summary and form
#: (owner, 2026-12-01: the shape premise-check.md documents is enforced, not
#: recommended). Each is a heading whose text starts with the name, with prose
#: under it before the next heading; any heading depth, so the issue form's
#: rendered ``### What happens`` counts.
REQUIRED_SECTIONS = ("What happens", "Expected")
#: Issues created before this are never newly labelled ``sections-missing``.
SECTIONS_EPOCH = "2026-12-02T00:00:00Z"
#: The labels this gate adds, created before each add (``apply``).
_LABEL_DEFS = {
    MISSING_LABEL: ("D93F0B", "Premise answers missing; see .claude/docs/premise-check.md"),
    PROPOSAL_LABEL: (
        "C5DEF5",
        "Nothing states the intended behaviour (Stated: nowhere); see .claude/docs/premise-check.md",
    ),
    SUMMARY_LABEL: (
        "D93F0B",
        "No summary before the premise section; see .claude/docs/premise-check.md",
    ),
    SECTIONS_LABEL: (
        "D93F0B",
        "No What happens or Expected section; see .claude/docs/premise-check.md",
    ),
}
LABELS_FLAG = "labels-missing"
#: Set by ``live`` on an issue whose current labels could not be read; rule 4
#: then derives no label, and syncs only the flag.
STALE = "_labels_stale"
_LABEL_DEFS[LABELS_FLAG] = (
    "D93F0B",
    "Needs exactly one kind:, area:, source: and priority: label; see config/issue_labels.yaml",
)
DEVIN_LABEL = "devin-ready"
BUG_LABEL = "bug"
#: Labels that invite outside contributors to take an issue. ``needs-genesis-instance``
#: invites contributors who run Genesis (owner ruling 2026-12-13).
INVITE_LABELS = (
    "help wanted",
    "good first issue",
    "first-timers-only",
    "needs-genesis-instance",
)
#: The label a maintainer files a waiting issue under (rule 5).
MAINTAINERS_ONLY_LABEL = "maintainers-only"
#: An issue carrying one of these is waiting (on a prerequisite, an owner decision,
#: an architecture session, its own premise answers, a maintainer, or deliberately
#: parked), so it invites nobody (rule 5).
HOLD_LABELS = (
    "blocked",
    PROPOSAL_LABEL,
    "needs-architecture-session",
    "parked",
    MISSING_LABEL,
    MAINTAINERS_ONLY_LABEL,
)
#: Hold labels whose ADD runs the whole label job (rule 5 included). ``proposal``
#: is not one: a hand-set
#: ``proposal`` decides nothing and the label job does not run on it (owner ruling
#: 2026-11-15); the gate's own ``proposal`` add is judged in the same run instead.
#: ``premises-missing`` is not one either: it is usually the gate's own add, judged in
#: the same run; a hand-applied one strips at the issue's next label job.
HOLD_EVENT_LABELS = ("blocked", "needs-architecture-session", "parked", MAINTAINERS_ONLY_LABEL)
#: Kinds whose design is a maintainer's call: an invitation stays on them only beside
#: ``DESIGN_LABEL`` (rule 5, owner ruling 2026-12-13).
DESIGN_KINDS = ("kind:gap", "kind:hardening", "kind:tracking")
#: A maintainer's declaration that a gated kind's design is settled. Its add AND its
#: removal run the label job.
DESIGN_LABEL = "design-decided"
#: Areas whose work is maintainers-only, always: an invitation never stays beside one
#: and ``design-decided`` does not change that (rule 5, owner ruling 2026-12-16).
MAINTAINER_AREAS = ("area:gates",)
#: A bug report answers whether the bug is REAL, not how to build a change (owner
#: ruling 2026-10-28): each answer closes a way a false report happens.
VERIFICATION_TITLE = re.compile(r"verification\b", re.IGNORECASE)
VERIFICATION_QUESTIONS = (
    "reproduced: how, and on which commit (a fresh main, not a stale checkout)",
    "evidence: the exact command and its output",
    "reporter-side causes ruled out: misuse, local config, a stale tree, credentials",
    "searched: no existing issue, and no fix already on main",
    "expected vs actual",
)
#: Job 1 never adds the label to an issue created before this instant, so the
#: backlog is not labelled. Issues opened between this instant and the gate's
#: merge were opened before the workflow existed: they get the label on their
#: next edit, not at opening.
GATE_EPOCH = "2026-10-28T00:00:00Z"
#: The bug-report form. The headings of its STABLE fields (``BUG_FORM_FIELDS``)
#: are read from the form itself, so new reports track a renamed field, and adding
#: a field cannot un-exempt the reports filed before it. Renaming one of these
#: fields DOES un-exempt reports filed before the rename (their bodies carry the
#: old heading), so rename them only with that in mind.
BUG_FORM = Path(__file__).resolve().parents[1] / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
BUG_FORM_FIELDS = ("description", "steps")


def _bug_form_headings(path: Path = BUG_FORM) -> list[str]:
    """The ``### <label>`` headings GitHub renders for the bug form's stable
    fields, or [] when the form cannot be read (then nothing is exempted)."""
    try:
        import yaml  # noqa: PLC0415

        form = yaml.safe_load(path.read_text(encoding="utf-8"))
        return [
            f"### {item['attributes']['label']}"
            for item in form.get("body", [])
            if isinstance(item, dict)
            and item.get("id") in BUG_FORM_FIELDS
            and isinstance((item.get("attributes") or {}).get("label"), str)
        ]
    except Exception:  # noqa: BLE001 — an unreadable form exempts nothing
        return []


def is_bug_form(body: str, headings: Sequence[str] | None = None) -> bool:
    """Whether ``body`` was filed through the bug form.

    Judged on where the form PUTS its headings, not on how the body renders: the
    body opens with the form's first heading, and every heading sits on a line of
    its own. Raw lines, deliberately: an unclosed fence or HTML comment that a
    reporter left in the Description would otherwise swallow the later headings
    and drop a real report's exemption. A work issue that merely quotes the
    headings in an example does not open with them, so it is not exempt.
    """
    wanted = _bug_form_headings() if headings is None else list(headings)
    raw = [line.rstrip() for line in (body or "").splitlines()]
    first = next((line for line in raw if line), "")
    return bool(wanted) and first == wanted[0] and all(h in set(raw) for h in wanted)


@dataclass
class Plan:
    """What to do to one issue. Empty means leave it alone."""

    add: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    comment: str = ""


def missing_answers(body: str, *, bug: bool = False) -> list[int]:
    """The answer numbers that are missing or empty, all of them without a section.

    A work issue answers the six premise questions (``## Premise checks``; the
    old form, kept for issues created before ``FORM_EPOCH``); a bug
    report answers the five verification questions (``## Verification``).
    """
    if bug:
        answers = premise_answers(strip_quoted(body or ""), VERIFICATION_TITLE)
        count = len(VERIFICATION_QUESTIONS)
    else:
        answers = premise_answers(strip_quoted(body or ""))
        count = len(_QUESTIONS)
    if answers is None:
        return list(range(1, count + 1))
    return [n for n in range(1, count + 1) if _empty(answers.get(n, ""))]


def _written(n: int, answer: str) -> bool:
    """Whether answer ``n`` says anything past its nine-item labels (the whole
    answer is judged when the label is absent), so a bare ``Mechanism:``, a run
    of labels, or the template's placeholder reads as not written."""
    fields = _plan_gate.form_fields(n, answer)
    if fields is None:
        return not _empty(answer)
    return not _plan_gate.field_empty(fields[0])


def premise_gaps(
    body: str, *, build: bool, created_at: str = ""
) -> tuple[tuple[str, ...], list[int], dict[int, str]]:
    """``(questions, missing, why)`` for the premise section of ``body``.

    Two forms are read: the six questions and the nine-item form
    (``plan_premise_gate.FORM``), told apart by the section's first answer. A
    section in the nine-item form is judged by it, whenever it was written.
    Otherwise the six apply, unless the nine-item form is REQUIRED: from
    ``FORM_EPOCH``, for an issue created on or after it and for every paid build
    (``build``; the ``devin-ready`` guard ignores grandfathering). While the
    epoch is unset nothing requires it, so a complete six still passes.

    ``build`` owes all nine; an issue owes the Problem block (1 to 5), and the
    Change block too if any of it is written. ``why`` holds a reason for an
    answer that is present but malformed; a missing answer has none.
    """
    answers = premise_answers(strip_quoted(body or ""))
    epoch = _plan_gate.form_epoch()
    new_form = _plan_gate.is_new_form(answers)
    required = epoch is not None and (build or created_at >= epoch)
    old_missing = missing_answers(body)
    # An issue created before the epoch keeps that rule after it too; a paid build
    # never does (the guard ignores grandfathering).
    grandfathered = not build and epoch is not None and created_at < epoch
    # The either-form rule reads the six with form labels taken off when the
    # section is in the nine-item form (``six_missing``): bare labels are not
    # answers, so the unfilled template does not pass as six answered questions.
    either_missing = _plan_gate.six_missing(answers) if answers is not None else old_missing
    if (epoch is None or grandfathered) and not either_missing:
        # Until the epoch, EITHER complete form passes (spec, PR 2a): six
        # non-empty answers pass as they do today, whatever form they look
        # like, so the nine-item rules only loosen before then.
        return _QUESTIONS, [], {}
    if not new_form and not required:
        return _QUESTIONS, old_missing, {}
    change_written = new_form and any(
        _written(n, answers.get(n, "")) for n in _plan_gate.CHANGE_BLOCK
    )
    need = _plan_gate.PROBLEM_BLOCK
    if build or change_written:
        need = _plan_gate.PROBLEM_BLOCK + _plan_gate.CHANGE_BLOCK
    if not new_form:
        return _plan_gate.FORM_QUESTIONS, list(need), {}  # owes the nine-item form, has none
    found = _plan_gate.form_problems(answers, need)
    return _plan_gate.FORM_QUESTIONS, [n for n, _ in found], dict(found)


def _label_names(issue: dict) -> set[str]:
    """Label names, from objects (``{"name": ...}``) or plain strings."""
    names = set()
    for lbl in issue.get("labels") or []:
        name = lbl.get("name") if isinstance(lbl, dict) else lbl
        if isinstance(name, str):
            names.add(name)
    return names


def _owes_verification(issue: dict) -> bool:
    """Whether the issue's OWN section is the Verification one: labelled ``bug``
    and created before ``FORM_EPOCH`` (or the epoch unset). From the epoch on the
    ``bug`` label no longer switches forms: a bug report owes the Problem block,
    whose items 1, 2 and 4 cover what the five verification answers asked."""
    if BUG_LABEL not in _label_names(issue):
        return False
    epoch = _plan_gate.form_epoch()
    return epoch is None or (issue.get("created_at") or "") < epoch


def _sync_missing_label(plan: Plan, issue: dict, labels: set[str], *, may_add: bool) -> None:
    """Bring ``premises-missing`` in line with the issue's OWN section: the
    verification answers for a bug report filed before ``FORM_EPOCH``, the
    premise answers otherwise."""
    if _owes_verification(issue):
        missing = missing_answers(issue.get("body") or "", bug=True)
    else:
        _, missing, _ = premise_gaps(
            issue.get("body") or "", build=False, created_at=issue.get("created_at") or ""
        )
    # Matched without case and removed under its actual spelling, as rule 5 reads it
    # without case: an exact-case miss would leave a stale hold stripping invitations.
    held = sorted(n for n in labels if n.casefold() == MISSING_LABEL)
    if missing and not held and may_add:
        plan.add.append(MISSING_LABEL)
    elif not missing and held:
        plan.remove.extend(held)


def _sync_proposal_label(plan: Plan, issue: dict, labels: set[str]) -> None:
    """Bring ``proposal`` in line with the issue's body. The label mirrors the
    body and nothing reads it back: the guard and ``check`` read the body, so a
    label added or removed by hand decides nothing (and stays until the next
    edit; the label job does not run on that event, by owner ruling)."""
    proposal = _plan_gate.is_proposal(premise_answers(strip_quoted(issue.get("body") or "")))
    # Matched without case, as GitHub matches label names, so a repository whose
    # label is spelled `Proposal` re-syncs it too (rule 5 reads it the same way).
    held = sorted(n for n in labels if n.casefold() == PROPOSAL_LABEL)
    if proposal and not held:
        plan.add.append(PROPOSAL_LABEL)
    elif not proposal and held:
        plan.remove.extend(held)


#: Each required section's title rule: the name at the start of the heading,
#: as whole words (so "Expectedly" is not "Expected").
_SECTION_TITLE = {
    name: re.compile(r"\s+".join(map(re.escape, name.split())) + r"\b", re.IGNORECASE)
    for name in REQUIRED_SECTIONS
}


def _heading_kind(tokens, i: int) -> tuple[int, str, str | None] | None:
    """``(depth, kind, name)`` for a top-level heading at ``tokens[i]``, else None.
    ``kind`` is ``form`` (the premise or verification section), ``required`` (a
    ``REQUIRED_SECTIONS`` title, ``name`` set) or ``other``. One classifier for
    the summary count and the section scan, so they agree where a section ends."""
    tok = tokens[i]
    if tok.type != "heading_open" or tok.level != 0:
        return None
    depth = int(tok.tag[1:]) if tok.tag[1:].isdigit() else 1
    title = _plan_doc._visible_text(tokens[i + 1]).strip() if i + 1 < len(tokens) else ""
    if _plan_doc._PREMISE_TITLE.match(title) or VERIFICATION_TITLE.match(title):
        return depth, "form", None
    name = next((n for n in REQUIRED_SECTIONS if _SECTION_TITLE[n].match(title)), None)
    return depth, ("required" if name else "other"), name


def summary_chars(body: str) -> int | None:
    """Characters of rendered prose before ``body``'s first section heading: a
    form section (``## Premise checks`` or ``## Verification``) or a required
    narrative section (``## What happens``, ``## Expected``; owner 2026-12-02,
    the summary must stand alone), or the whole body when it has none; None
    without a parser. Headings are not counted, so a ``## Summary`` heading over
    the paragraph is fine; paragraphs, list items and quotes count as they render."""
    parsed = _plan_doc._blocks(body or "")
    if parsed is None:
        return None
    _, _, tokens = parsed
    count = 0
    for i, tok in enumerate(tokens):
        if tok.type == "heading_open":
            kind = _heading_kind(tokens, i)
            if kind and kind[1] in ("form", "required"):
                return count
        elif tok.type == "inline" and not (i and tokens[i - 1].type == "heading_open"):
            count += len(_plan_doc._rendered_text(tok).strip())
    return count


def summary_short(issue: dict) -> bool:
    """Whether ``issue`` lacks its summary: fewer than ``SUMMARY_MIN_CHARS`` of
    prose before its first section heading. A bug-form report is exempt (its Description field is
    the summary), and an unreadable body is never called short."""
    body = issue.get("body") or ""
    if is_bug_form(body):
        return False
    chars = summary_chars(body)
    return chars is not None and chars < SUMMARY_MIN_CHARS


def _sync_summary_label(plan: Plan, issue: dict, labels: set[str]) -> None:
    """Bring ``summary-missing`` in line with the body: added only to an issue
    created from ``SUMMARY_EPOCH``, removed from any issue once it has one."""
    short = summary_short(issue)
    new = (issue.get("created_at") or "") >= SUMMARY_EPOCH
    if short and new and SUMMARY_LABEL not in labels:
        plan.add.append(SUMMARY_LABEL)
    elif not short and SUMMARY_LABEL in labels:
        plan.remove.append(SUMMARY_LABEL)


#: What GitHub writes into an issue-form field left empty; never prose.
_NO_RESPONSE = "No response"


def _section_scan(body: str) -> tuple[set[str], set[str]] | None:
    """``(present, filled)``: the ``REQUIRED_SECTIONS`` whose heading appears, and
    those with prose under it; None without a parser. Sections nest: every open
    required section sits on a stack, a heading pops each open section at the same
    or a deeper depth, and prose fills every section still open, so a
    ``### Expected output`` inside ``## What happens`` leaves What happens open.
    The premise or verification heading closes them all, so the form's answers
    never count as narrative. Prose is rendered inline text: a code block, an
    image or an HTML comment alone is not, and neither is GitHub's empty-field
    placeholder."""
    parsed = _plan_doc._blocks(body or "")
    if parsed is None:
        return None
    _, _, tokens = parsed
    present: set[str] = set()
    filled: set[str] = set()
    stack: list[tuple[str, int]] = []
    for i, tok in enumerate(tokens):
        kind = _heading_kind(tokens, i)
        if kind:
            depth, what, name = kind
            while stack and stack[-1][1] >= depth:
                stack.pop()
            if what == "form":
                stack.clear()
            elif what == "required" and name:
                stack.append((name, depth))
                present.add(name)
        elif stack and tok.type == "inline" and not (i and tokens[i - 1].type == "heading_open"):
            text = _plan_doc._rendered_text(tok).strip()
            if text and text != _NO_RESPONSE:
                filled.update(n for n, _ in stack)
    return present, filled


def missing_sections(body: str) -> list[str] | None:
    """The ``REQUIRED_SECTIONS`` that ``body`` lacks (absent, or present with no
    prose under it), in order, or None without a parser. A bug-form report lacks
    none (its fields are its shape)."""
    if is_bug_form(body or ""):
        return []
    scan = _section_scan(body)
    if scan is None:
        return None
    return [name for name in REQUIRED_SECTIONS if name not in scan[1]]


def sections_short(issue: dict) -> list[str]:
    """The required sections ``issue`` lacks ([] when complete, a bug-form report,
    or unreadable: an unparseable body is never called short)."""
    return missing_sections(issue.get("body") or "") or []


def _sync_sections_label(plan: Plan, issue: dict, labels: set[str]) -> None:
    """Bring ``sections-missing`` in line with the body: added only to an issue
    created from ``SECTIONS_EPOCH``, removed from any issue once it has them."""
    short = bool(sections_short(issue))
    new = (issue.get("created_at") or "") >= SECTIONS_EPOCH
    if short and new and SECTIONS_LABEL not in labels:
        plan.add.append(SECTIONS_LABEL)
    elif not short and SECTIONS_LABEL in labels:
        plan.remove.append(SECTIONS_LABEL)


def _sync_labels_flag(plan: Plan, issue: dict, labels: set[str]) -> None:
    """Rule 4: add the derivable axis labels and bring ``labels-missing`` in line,
    judged on the labels as they will be once this run's additions land. Before
    ``issue_labels.EPOCH`` it only removes the flag. A real event always carries
    ``created_at``; a payload without one reads as old, so it is never flagged."""
    if (issue.get("created_at") or "") < _labels.EPOCH:
        if LABELS_FLAG in labels:
            plan.remove.append(LABELS_FLAG)
        return
    try:
        axes = _labels.load()
    except _labels.LabelConfigError as exc:
        print(f"premise_gate: required-label check skipped: {exc}", file=sys.stderr)
        return
    if issue.get(STALE):
        # A derived label cannot be taken back (``--add-label`` never replaces),
        # so none is derived from a stale snapshot. The flag still follows it: any
        # label change since fired its own event, queued behind this run, which
        # judges the flag again.
        print(
            "premise_gate: no labels derived: the issue's current labels could not be read",
            file=sys.stderr,
        )
        add: list[str] = []
    else:
        add = _labels.derived(
            labels,
            axes,
            bug_form=is_bug_form(issue.get("body") or ""),
            external=_labels.external_author(issue),
        )
    plan.add.extend(add)
    owed = _labels.gaps([*labels, *add], axes)
    if owed and LABELS_FLAG not in labels:
        plan.add.append(LABELS_FLAG)
    elif not owed and LABELS_FLAG in labels:
        plan.remove.append(LABELS_FLAG)


def _axis_label(name: str | None) -> bool:
    return isinstance(name, str) and name.casefold().startswith(
        tuple(f"{a}:" for a in _labels.AXES)
    )


def sections_message(missing: Sequence[str], body: str = "") -> str:
    """The fix for a body without its narrative sections, for whoever files it.
    A section whose heading is there but holds no prose is named as such, so the
    message never contradicts the heading the author can see."""
    scan = _section_scan(body) if body else None
    present = scan[0] if scan else set()
    absent = [n for n in missing if n not in present]
    empty = [n for n in missing if n in present]
    lines = []
    if absent:
        names = " and ".join(f"`## {n}`" for n in absent)
        lines.append(f"The body has no {names} section.")
    if empty:
        names = " and ".join(f"`## {n}`" for n in empty)
        lines.append(
            f"The {names} {'headings are' if len(empty) > 1 else 'heading is'} there but "
            "has no sentence under it (a code block, "
            "image or comment alone does not count; say in words what it shows)."
        )
    return (
        " ".join(lines) + " Every issue carries, in this order: `## Summary`, "
        "`## What happens` (the behaviour, with the command, output and commit), "
        "`## Expected` (what should happen instead, and where that is stated), then "
        '`## Premise checks` (.claude/docs/premise-check.md, "An issue opens with a '
        'summary").\n'
    )


def paid_build_refusal(body: str) -> tuple[tuple[str, ...], list[int], dict[int, str], bool]:
    """``(questions, missing, why, proposal)``: why a paid build (``devin-ready``)
    is refused on ``body``, if it is. The guard and ``check`` both read this, so
    they cannot disagree: missing premise answers, or a proposal."""
    questions, missing, why = premise_gaps(body, build=True)
    proposal = _plan_gate.is_proposal(premise_answers(strip_quoted(body or "")))
    return questions, missing, why, proposal


def _may_add(issue: dict) -> bool:
    """Whether the gate may newly ADD ``premises-missing`` to this issue: created
    at or after ``GATE_EPOCH``, and not a bug-form report. The ONE rule both jobs
    use, so they never disagree about an exempt issue."""
    new = (issue.get("created_at") or "") >= GATE_EPOCH
    return new and not is_bug_form(issue.get("body") or "")


def owed_answers(issue: dict) -> tuple[str, list[int]]:
    """What the label job would hold against ``issue`` were it opened now.

    Returns ``("premise" | "verification", missing)`` when an ``opened`` event would
    add ``premises-missing``, else ``("", [])``: the issue is complete or exempt.
    Built only from ``_may_add``, ``_label_names``, ``missing_answers`` and
    ``premise_gaps``, the
    pieces ``decide`` uses, so a check run before filing (the
    ``hooks/issue_premise_gate.py`` PreToolUse hook) agrees with the gate that runs
    after it. A test pins that agreement cell by cell, at one commit: the hook runs
    the local copy, the Action the default branch's.

    It adds no module, deliberately: the Action sparse-checks out a fixed file
    list (``.github/workflows/premise-gate.yml``), so a new module here fails every
    run there until it joins that list. ``issue`` needs
    ``body``, ``labels`` and ``created_at``; a caller filing a new issue passes the
    current UTC time.
    """
    if not _may_add(issue):
        return "", []
    bug = _owes_verification(issue)
    if bug:
        missing = missing_answers(issue.get("body") or "", bug=True)
    else:
        _, missing, _ = premise_gaps(
            issue.get("body") or "", build=False, created_at=issue.get("created_at") or ""
        )
    return ("verification" if bug else "premise", missing) if missing else ("", [])


def owed_message(issue: dict) -> str:
    """The fix for what ``owed_answers`` reports, written for the agent, or ""."""
    section, missing = owed_answers(issue)
    if not section:
        return ""
    bug = section == "verification"
    heading = "## Verification" if bug else "## Premise checks"
    reasons: dict[int, str] = {}
    if bug:
        questions = VERIFICATION_QUESTIONS
    else:
        questions, _, reasons = premise_gaps(
            issue.get("body") or "", build=False, created_at=issue.get("created_at") or ""
        )
    body = strip_quoted(issue.get("body") or "")
    answers = premise_answers(body, VERIFICATION_TITLE) if bug else premise_answers(body)
    if answers is None:
        why = " (the issue is labelled `bug`)" if bug else ""
        if not bug and BUG_LABEL in _label_names(issue):
            why = (
                " (a `bug` issue created from FORM_EPOCH on owes the Problem block, not "
                "Verification; its five answers map to items 1, 2 and 4)"
            )
        problems = [f"the body has no `{heading}` section{why}"]
    elif questions is _QUESTIONS or bug:
        problems = [_problem(n, questions[n - 1], answers.get(n, "")) for n in missing]
    elif note := conversion_note(issue.get("body") or "", questions):
        problems = [note]
    else:
        problems = [
            f"answer {n} ({questions[n - 1].split(':', 1)[0]}) "
            + reasons.get(n, "is missing: this issue owes the nine-item form")
            for n in missing
        ]
    return (
        "".join(f"  - {p}\n" for p in problems)
        + "\nAdd or complete this section in the body, then run the command again:\n"
        + f"\n  {heading}\n"
        + (
            _plan_gate._form_template()
            if questions is _plan_gate.FORM_QUESTIONS
            else "".join(f"  {n}. <{q}>\n" for n, q in enumerate(questions, start=1))
        )
        + "\n`n/a — <reason>` is a valid answer; a bare `n/a`, `TBD` or `<placeholder>` "
        'is not. Questions: .claude/docs/premise-check.md, "At plan and issue time".\n'
    )


def _sync_invitation(plan: Plan, issue: dict, labels: set[str]) -> None:
    """Rule 5: an issue that is waiting invites no outside contributor: none beside
    a hold label, none on a ``DESIGN_KINDS`` issue without ``DESIGN_LABEL``, and none
    on a ``MAINTAINER_AREAS`` issue at all.
    Judged on the labels as this run leaves them (``labels`` plus ``plan.add`` minus
    ``plan.remove``), because a label added with the workflow's token starts no
    new run: a ``proposal`` or ``premises-missing`` added here must count now.
    Only removes; restoring an
    invitation once the hold clears is a maintainer's call. Nothing is removed
    when the current labels could not be read (``STALE``): the hold may have
    been cleared since the snapshot, removing a hold starts no run, and a wrong
    removal is never undone."""
    if issue.get(STALE):
        print(
            "premise_gate: rule 5 skipped: the issue's current labels could not be read",
            file=sys.stderr,
        )
        return
    after = (labels | set(plan.add)) - set(plan.remove)
    folded = {name.casefold() for name in after}  # GitHub label names ignore case
    held = any(h in folded for h in HOLD_LABELS)
    undecided = any(k in folded for k in DESIGN_KINDS) and DESIGN_LABEL not in folded
    reserved = any(a in folded for a in MAINTAINER_AREAS)
    if held or undecided or reserved:
        plan.remove.extend(n for n in sorted(after) if n.casefold() in INVITE_LABELS)


def _rule5_label(name: str | None) -> bool:
    """A label whose ADD re-runs the label job for rule 5 (not ``proposal``)."""
    return bool(name) and name.casefold() in (*HOLD_EVENT_LABELS, *INVITE_LABELS)


def _design_label(name: str | None) -> bool:
    """``design-decided``, whose add or removal re-runs the label job for rule 5."""
    return bool(name) and name.casefold() == DESIGN_LABEL


def decide(event: dict) -> Plan:
    """The label and comment changes for one ``issues`` event payload."""
    action = event.get("action") or ""
    issue = event.get("issue") or {}
    if issue.get("pull_request") is not None:
        return Plan()
    labels = _label_names(issue)
    changed = (event.get("label") or {}).get("name")
    plan = Plan()

    if action == "labeled" and changed == DEVIN_LABEL:
        if DEVIN_LABEL not in labels:
            return plan  # already removed (a re-run, or another guard run): no second comment
        # The paid trigger always needs the premise answers that specify a
        # change, bug or not, and never runs on a proposal (spec 5.4).
        body = issue.get("body") or ""
        questions, build_missing, why, proposal = paid_build_refusal(body)
        if build_missing or proposal:
            plan.remove.append(DEVIN_LABEL)
            note = conversion_note(body, questions) if build_missing else ""
            plan.comment = _comment(build_missing, questions, why, note, proposal=proposal)
        _sync_missing_label(plan, issue, labels, may_add=_may_add(issue))
        _sync_proposal_label(plan, issue, labels)
        _sync_summary_label(plan, issue, labels)
        _sync_sections_label(plan, issue, labels)
        # Not _sync_labels_flag: the label job alone owns labels-missing. This job
        # has no concurrency group, so a run that read the labels before a hand fix
        # could land a stale flag the label job never re-checks.
        return plan

    relabelled = (
        action in ("labeled", "unlabeled")
        and (changed == BUG_LABEL or _axis_label(changed) or _design_label(changed))
    ) or (action == "labeled" and _rule5_label(changed))
    if action not in ("opened", "edited", "reopened") and not relabelled:
        return plan
    _sync_missing_label(plan, issue, labels, may_add=_may_add(issue))
    _sync_proposal_label(plan, issue, labels)
    _sync_summary_label(plan, issue, labels)
    _sync_sections_label(plan, issue, labels)
    _sync_labels_flag(plan, issue, labels)
    _sync_invitation(plan, issue, labels)
    return plan


#: The comment's lead; ``apply`` swaps it for ``NOT_REMOVED_LINE`` when the
#: removal failed, whatever the reasons that follow it.
REMOVED_LINE = f"`{DEVIN_LABEL}` was removed"
NOT_REMOVED_LINE = (
    f"`{DEVIN_LABEL}` could NOT be removed automatically; remove it by hand before a "
    "Devin session starts"
)
PROPOSAL_LINE = (
    "Answer 2 says `Stated: nowhere`, so this is a proposal: nothing states the "
    "behaviour it asks for. It is cleared by an edit that replaces `nowhere` in "
    "answer 2 with the citation of the decision (for example `Stated: owner ruling "
    f"<date>, this issue`); removing the `{PROPOSAL_LABEL}` label does not clear it."
)


#: Said when a section owed in the nine-item form is not written in it, so an
#: issue whose six answers are all there is told why, not only that all nine are
#: missing (``plan_premise_gate.NOT_NINE_NOTE``, shared with the plan gate).
CONVERSION_NOTE = _plan_gate.NOT_NINE_NOTE


def conversion_note(body: str, questions: Sequence[str]) -> str:
    """``CONVERSION_NOTE`` when ``body`` has a premise section that is not in the
    nine-item form and the nine-item form is what it owes (``questions``), else ""."""
    if questions is not _plan_gate.FORM_QUESTIONS:
        return ""
    answers = premise_answers(strip_quoted(body or ""))
    return CONVERSION_NOTE if answers and not _plan_gate.is_new_form(answers) else ""


def _comment(
    missing: Sequence[int],
    questions: Sequence[str] = _QUESTIONS,
    why: dict[int, str] | None = None,
    note: str = "",
    *,
    proposal: bool = False,
) -> str:
    why = why or {}
    reasons = " and ".join(
        r
        for r, on in (
            ("this issue is missing premise answers", bool(missing)),
            ("this issue is a proposal", proposal),
        )
        if on
    )
    if not reasons:
        raise ValueError("a devin-ready comment needs missing answers or a proposal")
    head = f"(aside)\n\n{REMOVED_LINE}: {reasons}, so it is not ready for a paid build session.\n\n"
    if not missing:
        return head + f"{PROPOSAL_LINE} Then apply `{DEVIN_LABEL}` again.\n"
    rows = "".join(
        f"{n}. {questions[n - 1]}" + (f" ({why[n]})" if n in why else "") + "\n" for n in missing
    )
    return (
        head
        + (f"{note}\n\n" if note else "")
        + (f"{PROPOSAL_LINE}\n\n" if proposal else "")
        + f"Missing or empty ({len(missing)} of {len(questions)}):\n\n{rows}\n"
        f"Add a `## Premise checks` section with all {len(questions)} numbered answers "
        "(`n/a — <reason>` counts), then apply the label again. Format: "
        '`.claude/docs/premise-check.md`, "At plan and issue time".\n'
    )


Runner = Callable[[list[str]], int]


def _gh(args: list[str]) -> int:
    return subprocess.run(["gh", *args], check=False).returncode


def apply(plan: Plan, number: int, run: Runner = _gh) -> int:
    """Carry out ``plan`` with ``gh``. Every step is attempted; returns the
    largest exit code.

    Removing ``devin-ready`` goes FIRST and on its own, so no later or cosmetic
    step (creating a label, the comment) can stand between a paid trigger and
    its removal. Each label in ``_LABEL_DEFS`` (and each axis label from
    ``config/issue_labels.yaml``, for a derived add) is created before it is added;
    creating it fails when it already exists, which is the usual case, so that
    exit code is ignored: if the label really is missing, the add that follows
    fails and that failure is reported.
    """
    codes = []
    comment = plan.comment
    if DEVIN_LABEL in plan.remove:
        removed = run(["issue", "edit", str(number), "--remove-label", DEVIN_LABEL])
        codes.append(removed)
        if removed != 0:
            comment = comment.replace(REMOVED_LINE, NOT_REMOVED_LINE, 1)
    defs = dict(_LABEL_DEFS)
    with contextlib.suppress(_labels.LabelConfigError):
        defs.update(_labels.load().defs)  # derived axis labels, for a repo that lacks one
    for name in plan.add:
        if name in defs:
            color, description = defs[name]
            run(["label", "create", name, "--color", color, "--description", description])
    edit: list[str] = []
    for name in plan.add:
        edit += ["--add-label", name]
    for name in plan.remove:
        if name != DEVIN_LABEL:
            edit += ["--remove-label", name]
    if edit:
        codes.append(run(["issue", "edit", str(number), *edit]))
    if comment:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
            fh.write(comment)
        try:
            codes.append(run(["issue", "comment", str(number), "--body-file", fh.name]))
        finally:
            os.unlink(fh.name)
    return max((abs(c) for c in codes), default=0)


Viewer = Callable[[int], "dict | None"]


def _view(number: int) -> dict | None:
    """The issue's CURRENT body, labels and creation time, or None if gh fails."""
    try:
        out = subprocess.run(
            ["gh", "issue", "view", str(number), "--json", "body,labels,createdAt"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:  # gh missing or not executable: unreadable, not "no answers"
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except ValueError:
        return None


def live(event: dict, view: Viewer = _view) -> dict:
    """``event`` with its issue's body and labels replaced by their current values.

    The event carries a snapshot from when it fired; a run that waited behind
    another for the same issue would otherwise act on a stale body. When the
    read fails, the snapshot is used.
    """
    issue = event.get("issue") or {}
    number = issue.get("number")
    current = view(number) if isinstance(number, int) else None
    if not isinstance(current, dict):
        # Rule 4 adds labels: ``--add-label`` never replaces, so a label derived
        # from a stale snapshot would land beside one added since (``STALE``).
        return {**event, "issue": {**issue, STALE: True}}
    merged = dict(issue)
    merged["body"] = current.get("body") or ""
    # A read with no label LIST tells us nothing about the labels: keep the
    # event's, so the guard never mistakes "unknown" for "devin-ready is gone".
    live_labels = current.get("labels")
    if isinstance(live_labels, list):
        merged["labels"] = live_labels
    else:
        merged["labels"] = issue.get("labels") or []
        merged[STALE] = True
    merged["created_at"] = current.get("createdAt") or issue.get("created_at")
    return {**event, "issue": merged}


def check(number: int, view: Viewer = _view) -> int:
    """Read-only: whether issue ``number`` is ready for ``devin-ready``.

    Run it BEFORE applying the label. Prints the missing premise answers (and,
    for a ``bug`` issue, the missing verification answers). Returns 0 when the
    premise answers a paid build owes are complete (``premise_gaps`` with
    ``build``) and the issue is not a proposal, 1 when any is missing or it is
    a proposal (``paid_build_refusal``), 2 when the issue cannot be read. Only
    those decide the code, because they are exactly what the guard reads.
    """
    issue = view(number)
    if not isinstance(issue, dict):
        print(f"premise_gate: issue {number}: could not be read", file=sys.stderr)
        return 2
    body = issue.get("body") or ""
    # gh names the creation time createdAt; the predicates read created_at.
    issue = {**issue, "created_at": issue.get("created_at") or issue.get("createdAt") or ""}
    questions, missing, _, proposal = paid_build_refusal(body)
    if missing and (note := conversion_note(body, questions)):
        print(note)
    if proposal:
        print(PROPOSAL_LINE)
    for n in missing:
        print(f"missing premise answer {n}: {questions[n - 1]}")
    if _owes_verification(issue):
        for n in missing_answers(body, bug=True):
            print(f"missing verification answer {n}: {VERIFICATION_QUESTIONS[n - 1]}")
    if missing or proposal:
        why = [f"{len(missing)} of {len(questions)} missing"] if missing else []
        why += ["a proposal"] if proposal else []
        print(f"premise_gate: issue {number}: NOT ready for {DEVIN_LABEL} ({'; '.join(why)})")
        return 1
    print(f"premise_gate: issue {number}: ready for {DEVIN_LABEL}")
    return 0


def main(argv: Sequence[str] | None = None, run: Runner = _gh, view: Viewer = _view) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["check"]:
        number = re.fullmatch(r"#?([0-9]+)", args[1]) if len(args) == 2 else None
        if number is None:
            print("usage: premise_gate.py check <issue-number>", file=sys.stderr)
            return 2
        return check(int(number.group(1)), view)
    path = args[0] if args else os.environ.get("GITHUB_EVENT_PATH", "")
    if not path:
        print("premise_gate: no event file", file=sys.stderr)
        return 2
    event = live(json.loads(Path(path).read_text(encoding="utf-8")), view)
    number = (event.get("issue") or {}).get("number")
    plan = decide(event)
    if not isinstance(number, int) or not (plan.add or plan.remove or plan.comment):
        print(f"premise_gate: issue {number}: no change")
        return 0
    print(
        f"premise_gate: issue {number}: add={plan.add} remove={plan.remove} comment={bool(plan.comment)}"
    )
    return apply(plan, number, run)


if __name__ == "__main__":
    sys.exit(main())
