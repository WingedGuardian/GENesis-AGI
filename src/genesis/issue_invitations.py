"""Which runtime-proposed issues may invite outside contributors.

The runtime filing paths (the contributor-issue lane and board promotion) propose
issues with free-form labels, and usually with no ``kind:`` label: the drain adds
none (#5369). An invitation label there would sit on the public tracker until
someone added a kind for the premise gate to judge, which is exactly the gap the
owner ruled closed (2026-12-12, 2026-12-13): an invitation means "ready to pick
up", and gap, hardening and tracking work waits on a maintainer's design call.

So a runtime proposal may carry an invitation only beside ``kind:defect`` or
``kind:docs`` and no gated kind, and may never carry ``design-decided``, which is a
maintainer's act on GitHub. Nor beside ``area:gates`` at all: review-gate work is
maintainers-only, always (owner, 2026-12-16). ``maintainers-only`` is the
non-inviting value. The
session filing script (``scripts/file_tracker_issue.py``) applies the same kinds
with its own copy of these names; ``scripts/premise_gate.py`` rule 5 is the
server-side backstop for issues its workflow sees (not one a workflow opens with its
own token, which starts no run).
"""

from __future__ import annotations

INVITATION_LABELS = frozenset(
    {"good first issue", "first-timers-only", "needs-genesis-instance", "help wanted"}
)
WAITING_LABEL = "maintainers-only"
#: The labels that say an issue is waiting; ``scripts/premise_gate.py`` rule 5 strips an
#: invitation beside any of them, so a proposal never pairs the two (PR #5769 round 3).
#: Held equal to the gate's ``HOLD_LABELS`` by a contract test.
HOLD_LABELS = frozenset(
    {"blocked", "proposal", "needs-architecture-session", "parked", "premises-missing",
     WAITING_LABEL}
)
DESIGN_LABEL = "design-decided"
DESIGN_KINDS = frozenset({"kind:gap", "kind:hardening", "kind:tracking"})
INVITABLE_KINDS = frozenset({"kind:defect", "kind:docs"})
#: Held equal to the gate's ``MAINTAINER_AREAS`` and the filing script's by a contract test.
MAINTAINER_AREAS = frozenset({"area:gates"})


def invitation_refusal(labels: list[str]) -> str | None:
    """Why *labels* may not be proposed as they stand, or None when they may.
    Names compare without case, as GitHub's do. An invitation is refused beside any
    hold label (``HOLD_LABELS``), as well as on a gated or missing kind. An entry
    holding a comma is refused:
    `gh issue create --label` splits on commas, so "kind:gap,help wanted" would
    reach GitHub as two labels this check never saw (PR #5769 round 1)."""
    joined = [name for name in labels if "," in name]
    if joined:
        return (
            f"label {joined[0]!r} holds a comma, which gh splits into several labels; "
            "pass each label as its own entry"
        )
    folded = {name.casefold() for name in labels}
    if DESIGN_LABEL in folded:
        return (
            f"{DESIGN_LABEL!r} is a maintainer's declaration on GitHub; a proposal may not carry it"
        )
    invites = sorted(folded & INVITATION_LABELS)
    if not invites:
        return None
    reserved = sorted(folded & MAINTAINER_AREAS)
    if reserved:
        return (
            f"{', '.join(invites)} invites outside contributors, but {', '.join(reserved)} "
            f"is review-gate work, which is maintainers-only; use {WAITING_LABEL!r}"
        )
    held = sorted(folded & HOLD_LABELS)
    if held:
        return (
            f"{', '.join(invites)} invites outside contributors, but {', '.join(held)} "
            "says the work is waiting, and the premise gate strips an invitation beside "
            "it; propose one or the other"
        )
    if folded & DESIGN_KINDS or not folded & INVITABLE_KINDS:
        return (
            f"{', '.join(invites)} invites outside contributors, which needs kind:defect "
            "or kind:docs and no kind:gap/hardening/tracking; use "
            f"{WAITING_LABEL!r} for work waiting on a maintainer's design"
        )
    return None
