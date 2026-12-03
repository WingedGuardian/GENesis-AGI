---
name: revive-pr
description: Revalidate and revive a stalled Genesis pull request or rebuild one sent back for rework. Use for an explicit revival session or a request to rebuild from a rework spec.
keywords: [revival session, revive a PR, revive a pull request, rebuild from rework spec]
consumer: cc_foreground
phase: 10
skill_type: workflow
---

# Revive a pull request

**Revalidate on current main before choosing a design or split, acknowledging a
rework spec, or editing code.** The old spec records the owner's intent and
decisions. Check whether its premises, mechanism, and scope still fit the
current code. Age, labels, and a conflicting branch are leads for investigation.

Revival includes deciding what should exist now. Recover the outcome the old
PR was meant to deliver, then discuss which parts are still wanted in the
system that exists today. An overlapping capability may absorb the whole
change, leave a narrower gap, or make a different design appropriate.

Load `.claude/skills/genesis-development/SKILL.md` and its
`references/due-diligence.md`. The core router still selects the session
role. A revival request on its own starts with read-only investigation.
Use the resulting evidence to route the work:

- Review findings on an active PR go to `closing-session`.
- If the remaining outcome or its design needs a decision, use `spec-session`
  to develop the options with the owner. Use the architecture handoff in
  `closing-session` when sending an active PR back for that decision.
- A current, decision-complete maintainer spec goes to the rework procedure
  in `build-session`.

## Check each proposed replacement

1. Read the old PR, the maintainer's spec and amendments, and the decisions
   and linked work that followed. Record the old PR head and pin current
   `origin/main`. For a stack, check the actual base and its dependencies.
2. State the problem and who still needs the outcome. Read the current
   implementation and callers. Look for merged replacements, overlapping
   work, changed contracts, and existing mechanisms that can deliver the
   same outcome. Check runtime evidence when a claim depends on what runs.
3. Try to disprove the problem, the proposed mechanism, and its safety
   assumptions. Use a focused read-only check or an isolated probe with
   controls. Compare the smallest credible change, including reuse, with
   the proposed scope and split. Investigate every material unknown a read
   or probe can settle.
4. Record the evidence, separate confidence in the problem and mechanism,
   what would disprove each conclusion, and the acceptance and regression
   checks. Apply the existing due-diligence and plan review rules.

## Decide and carry the work forward

- Present the live options when the codebase changed the premise. Reuse or
  extend the current capability, redesign the remaining work, or retire
  covered scope. Explain what the owner would gain or give up with each
  viable option and record their decision before rebuilding.
- If the spec still fits, the build session acknowledges it on the old PR
  and follows `.claude/skills/build-session/SKILL.md`, “Building a rework.”
- If a guarantee is already covered, map it to current code or a successor.
  Keep uncovered guarantees visible. Retirement follows the coverage and
  authorization rules in `.claude/skills/closing-session/SKILL.md`.
- If an original reviewer explicitly retracts a finding at the always-fix
  floor, follow [Work the findings](../closing-session/SKILL.md#3-work-the-findings)
  to verify the withdrawal and determine whether to seek owner approval.
- If the evidence changes a material owner decision, propose an amendment
  with the evidence and alternatives. Wait for that decision before the
  affected build. Continue independent work within its existing authority.
- If evidence is unavailable, record the result as unproven, name the missing
  evidence and next check, and preserve the open handoff.

Keep one Markdown checkpoint per batch under `~/.genesis/output/`. Include
each old PR and head, current baseline, spec and amendment links, evidence and
disposition, acknowledgement when posted, replacement order and actual bases,
coverage still owed, and the next authorized action. Use GitHub for the
authoritative decisions and coverage. On resume, recheck the current refs
and new decisions before carrying the checkpoint forward.

Continue under the core router's rules if the current session already has the
needed role. Otherwise leave a handoff with `For: spec session`,
`For: build session`, or `For: closing session` in its first ten lines and
point it to the checkpoint.

In Codex, read `.agents/skills/genesis-external-client/SKILL.md` for the
current client boundary. At an unsupported approval or review gate, record
the exact stop and hand off through the existing procedure.
