#!/usr/bin/env python3
"""Required issue labels: exactly one ``kind:``, ``area:``, ``source:`` and
``priority:`` label on every issue, from one file (``config/issue_labels.yaml``).

Every filing path judges with these functions over that file, so they cannot
disagree: the issue hook (``hooks/issue_premise_gate.py``) and the filing script
(``file_tracker_issue.py``) refuse before anything is published, and the server
gate (``premise_gate.py``) labels what arrives another way, adding what it can
derive and ``labels-missing`` for the rest. A label outside the four axes is never
judged.

Derivation is deliberately small, because a wrong label is worse than a missing
one (it reads as an answer):

* ``kind:defect`` when the issue carries ``bug`` or came through the bug form;
* ``source:contributor`` when the author is an outside GitHub user
  (``external_author``; the server alone knows the author).

Each fills only an EMPTY axis: one with no allowed value on it. An axis holding
only an unknown value (``kind:bug``) is not empty, so nothing is derived there and
the value is reported as invalid instead.

Not covered yet: the contributor-issue drain
(``autonomy/contributor_issue_watcher._create_issue``, fed by the
``contributor_issue_propose`` MCP tool and board promotion) validates only its
area and difficulty labels, so its issues reach the server and are flagged
``labels-missing`` (tracked: issue #5369).

Matching is case-insensitive, as gh resolves a label name to the repository's
label. Stdlib only, plus ``yaml`` imported when the file is read, so the Action's
sparse checkout needs no other module.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

AXES_FILE = Path(__file__).resolve().parents[1] / "config" / "issue_labels.yaml"
#: The axes, in the order they are reported. The file must name exactly these.
AXES = ("kind", "area", "source", "priority")
#: Issues created before this are never newly labelled or flagged by the server
#: (new issues only). The filing paths judge every new create.
EPOCH = "2026-12-05T06:47:54Z"
_BUG = "bug"
_DEFECT = "kind:defect"
_CONTRIBUTOR = "source:contributor"
#: ``author_association`` values of an author from outside the repository (GitHub's
#: CommentAuthorAssociation enum). MANNEQUIN, a placeholder for an unclaimed user,
#: is left out: it names no one who filed anything.
_EXTERNAL = frozenset({"NONE", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "CONTRIBUTOR"})
_EXAMPLE = "-l kind:gap -l area:memory -l source:session -l priority:normal"
_PROBLEM = {
    "missing": "missing",
    "duplicate": "more than one",
    "invalid": "not an allowed value",
}


class LabelConfigError(ValueError):
    """The label file is missing, unparseable or the wrong shape."""


@dataclass(frozen=True)
class Axes:
    #: axis -> its allowed label names, in file order.
    values: dict[str, tuple[str, ...]]
    #: label name -> (colour, description), for creating a missing label.
    defs: dict[str, tuple[str, str]]


def load(path: Path = AXES_FILE) -> Axes:
    """The axes and their values from ``path``. Raises ``LabelConfigError``."""
    try:
        import yaml  # noqa: PLC0415

        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — every read failure is the same error
        raise LabelConfigError(f"{path}: {type(exc).__name__}: {exc}") from exc
    axes = doc.get("axes") if isinstance(doc, dict) else None
    if not isinstance(axes, dict) or tuple(axes) != AXES:
        raise LabelConfigError(f"{path}: `axes` must map exactly {', '.join(AXES)}, in that order")
    values: dict[str, tuple[str, ...]] = {}
    defs: dict[str, tuple[str, str]] = {}
    for axis in AXES:
        items = axes[axis]
        if not isinstance(items, list) or not items:
            raise LabelConfigError(f"{path}: axis {axis!r} needs a non-empty list")
        names = []
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            color = item.get("color") if isinstance(item, dict) else None
            description = item.get("description") if isinstance(item, dict) else None
            if not (isinstance(name, str) and name.startswith(f"{axis}:") and name != f"{axis}:"):
                raise LabelConfigError(f"{path}: {name!r} is not a {axis}: label")
            if not (isinstance(color, str) and re.fullmatch(r"[0-9a-fA-F]{6}", color)):
                raise LabelConfigError(f"{path}: {name}: colour must be six hex digits")
            if not isinstance(description, str):
                raise LabelConfigError(f"{path}: {name}: description must be text")
            if name.casefold() in (n.casefold() for n in names):
                raise LabelConfigError(f"{path}: {name} is listed twice")
            names.append(name)
            defs[name] = (color, description)
        values[axis] = tuple(names)
    return Axes(values, defs)


def _on_axis(labels: Iterable[str], axis: str) -> list[str]:
    prefix = f"{axis}:"
    return [x.strip() for x in labels if x.strip().casefold().startswith(prefix)]


def gaps(labels: Iterable[str], axes: Axes) -> dict[str, str]:
    """``{axis: "missing" | "duplicate" | "invalid"}`` for every axis that does not
    carry exactly one allowed value. An unknown value wins over a duplicate, since
    its fix (rename it) comes first."""
    labels = list(labels)
    out: dict[str, str] = {}
    for axis in AXES:
        allowed = {v.casefold() for v in axes.values[axis]}
        present = {x.casefold() for x in _on_axis(labels, axis)}
        if present - allowed:
            out[axis] = "invalid"
        elif len(present) > 1:
            out[axis] = "duplicate"
        elif not present:
            out[axis] = "missing"
    return out


def derived(
    labels: Iterable[str], axes: Axes, *, bug_form: bool = False, external: bool = False
) -> list[str]:
    """The labels the rules above add to ``labels``: only on an empty axis."""
    labels = list(labels)
    out = []
    bug = bug_form or any(x.strip().casefold() == _BUG for x in labels)
    if bug and not _on_axis(labels, "kind") and _DEFECT in axes.values["kind"]:
        out.append(_DEFECT)
    if external and not _on_axis(labels, "source") and _CONTRIBUTOR in axes.values["source"]:
        out.append(_CONTRIBUTOR)
    return out


def external_author(issue: Mapping) -> bool:
    """Whether the issue's author is a GitHub user from outside the repository.
    A bot (a workflow's own issue) never is."""
    user = issue.get("user")
    kind = user.get("type") if isinstance(user, dict) else None
    return kind == "User" and issue.get("author_association") in _EXTERNAL


def message(problems: Mapping[str, str], axes: Axes, *, example: str = _EXAMPLE) -> str:
    """The fix for ``problems`` (``gaps`` output), for the agent or person filing."""
    lines = [
        "Every issue carries exactly one label on each of kind, area, source and "
        "priority (config/issue_labels.yaml); other labels stay free."
    ]
    for axis in AXES:
        if axis in problems:
            lines.append(
                f"  {axis}: {_PROBLEM[problems[axis]]}. Allowed: {', '.join(axes.values[axis])}"
            )
    lines.append(f"Example: {example}")
    lines.append(
        "If gh then says a label was not found, the repository lacks it: run "
        "`python3 scripts/sync_issue_labels.py` once."
    )
    return "\n".join(lines) + "\n"
