Run a fresh-context, un-anchored ADVERSARIAL-LOGIC review of the current diff before
pushing — the review that catches real bugs, not a lint/secrets/"structural CLEAN" scan.
Use it on any substantial change, and ALWAYS before pushing a hook, gate, parser, or
security-surface change.

Why this exists: an internal review-loop analysis of recent PRs found that first-round Codex
findings were real, pre-existing bugs — the initial pushes had been self-reviewed with the
WRONG SHAPE (a pattern/secrets scan), not an adversarial logic audit. This command makes the
right-shape pass the easy default. (It reliably kills the first round; it is NOT a cure for the
whole loop — fix-churn and hand-rolled parsing drive the tail. See build-session's Common Traps entry on
CLI parsing.)

Note: `/deep-review` is the LOCAL pre-push adversarial pass (Claude-model reviewers). It does
NOT replace the independent-model Codex review, which runs on the PR — automatically when the PR
opens, and after any later push only when you comment `@codex review` (an
owner-tunable setting that has flipped before — verify at the PR rather than
trusting this sentence) — and is required by the
merge gate. The two are complementary (Codex catches cross-model blind spots). This command
clears the local commit review-depth gate; it does not certify the PR by itself.
A build session's work on an item ends when the **PR EXISTS** — not here. Clearing this
gate merely unblocks the commit that this command's own later steps make, and the push and
`gh pr create` after it: stopping at the gate would end the session before the durable
handoff exists, leaving finished work in a local worktree that no closing session can see
(Codex P2, PR #1638). From the open PR onward — the Codex round, the findings, the merge —
the item belongs to a **closing session** (`.claude/skills/closing-session/`), which is why
this command does not tell you to wait for a review it never triggers.

## 1. Stage everything, then scope the FULL branch diff

- `ROOT="$(git rev-parse --show-toplevel)"` — the repo root. Use `$ROOT/scripts/…` for every
  `scripts/…` path below: this repo's Bash cwd drifts, so a bare relative `scripts/…` can
  resolve against the wrong directory and fail. (`git` commands find the root on their own.)
- **Stage all intended changes first** (`git add …`) and skim `git status`: `git diff` never
  shows UNTRACKED (never-added) files, so a brand-new source/test/hook/config file is invisible
  to the review until it is staged. Nothing untracked = the diff is complete.
- `git diff "$(git merge-base HEAD origin/main)"` — everything the branch changes vs the
  merge-base, INCLUDING staged and unstaged tracked work (`git diff <commit>` compares the
  working tree). Add `--stat` for the file list. Do NOT use `..HEAD` alone (misses uncommitted
  work) or plain `git diff` alone (misses STAGED work).

## 2. Dispatch the reviewer(s) — FRESH CONTEXT, sequential, un-anchored

Use the Agent tool. Do NOT self-review — a self-review is anchored to your own blind spots,
which is exactly what lets Round-1 bugs through.

**Name this branch's worktree path FIRST in each reviewer's prompt.** `gh pr create` is refused
until a finished reviewer is tied to the branch, and the prompt is read before the session's
branch: a review whose first worktree path is another worktree, or whose prompt names no path
and only another branch, does not count for this one (build-session, "a PR opens only after an
independent review"). Naming them anchors nothing: it says where the diff is, not what to
think of it.

- **`genesis-architect`** over the full diff — follow its protocol
  (`.claude/agents/genesis-architect.md`): scope-drift check first, then the **premise check**
  (Step 0.6 — is this the right change at all, and is it the best available shape?), then the
  BLOCKER / SHOULD-FIX / NOTE ladder with per-finding `file:line` + confidence, completion
  status, then the `Spec check:` line last. Whenever the build has a spec, the dispatch names
  the spec's path and the plan's path; this dispatch is the one whose verdict counts.
- **ALSO `genesis-security-reviewer`** when the diff touches auth, credentials/secrets,
  subprocess, SQL, path handling, external input (Telegram/dashboard/MCP), or hooks/gates.
- Run them SEQUENTIALLY, almost never in parallel on the same diff (standing rule — the second
  reviewer must see the fixed code, and parallel doubles spend). Sequential means WAIT for a
  running reviewer to finish; it never means killing one to start the next. The one
  exception is an ORPHAN — its session gone, or wedged holding a slot — which is
  ordinary cleanup once you have established that is what it is.

Prime each reviewer with the RIGHT SHAPE (what a lint scan misses). Paste this into the prompt:

> Run the PREMISE CHECK (your Step 0.6) before reviewing the code: extract the claims this
> change depends on, verdict each independently with evidence and a falsifier, ask what the
> caller does differently because of its output, and say whether a better shape exists (an
> existing chokepoint it re-implements, a simpler mechanism, a place the problem disappears).
> Emit the `Design-premise:` block exactly as `.claude/docs/premise-check.md` "The output"
> specifies (the required Expected line under the verdict, verdict first on each `P<n>`
> line, one line per trailer, plain lines, a blank line after it, one block); code reads it.
> A correct fix to the wrong problem is the one defect another review round cannot find.
>
> Assume there are bugs; enumerate the whole CLASS, not just the named cases. Read the
> authoritative source (the library/loader/protocol you mirror) END-TO-END before deriving.
> Apply the AI-code failure taxonomy in `.claude/skills/genesis-development/references/ai-code-audit.md`.
> Hunt specifically for: fail-OPEN where fail-closed was intended; unhandled states in a state
> machine; TOCTOU / non-atomic check-then-act; silently-swallowed errors that read as "all
> clear"; and **hand-rolled CLI / `gh` / bash / argv parsing** — flag that as an ARCHITECTURAL
> defect and recommend atomic binding + fail-closed-on-unparseable, NOT case-by-case patches
> (it is the root of the Codex review loop).
>
> ENUMERATE THE POPULATION BEFORE JUDGING IT. Name the call sites, consumers, states, branches
> or axes the change touches, THEN say which you examined. Findings are a sample drawn from
> that population; without it you cannot tell whether you sampled 3 of 3 or 3 of 9, and the
> next round's "new" defect is usually the member nobody listed.
>
> REPORT WHERE YOU FOUND NOTHING, as explicitly as what you found. A bare findings list cannot
> distinguish a CLEAN area from an UNEXAMINED one, so it silently reads as full coverage — and
> the reader cannot audit a gap they cannot see. "I looked hard at X and found nothing" is a
> first-class result; state it per area, not as a closing reassurance.
>
> Where a claim is load-bearing, RUN something rather than reasoning about it, and say what you
> ran and observed. Prefer a reading over an argument — including about the review's own
> instruments, whose output can be wrong in the flattering direction.

## 3. Triage → stage the class-level fix (don't commit yet)

First verify the findings. Re-derive each load-bearing, contradictory or surprising one
from ground truth (the code, a run, live state), refuting by default. An inconclusive
refutation never overturns a well-grounded finding, and a refutation needs the same
evidence as the finding (closing-session, "Review-loop discipline").

Then the 3-bucket disposition: FIX real+material now / evidence-tiered documented-accept / escalate.
When you fix, fix the mechanism/class — a per-instance patch is what spawns the next review
round. `git add` the fix, but do NOT commit yet — the commit is the last step, after the marker.
If the PR's open review round owes a round reflection (`python3 scripts/review_reflection.py status`),
commit that reflection BEFORE you stage the fix: the commit gate denies content commits while it is
owed, and refuses a reflection commit while anything is staged (closing-session's SKILL.md, Rule R).
Internal self/subagent audits like this one are never review rounds.

**A fix is not done until you have enumerated the CLASS'S OTHER MEMBERS and said what you
found there.** The reviewer named the instance it happened to reach; the same defect usually
sits at the sibling call sites nobody looked at, so patching only the named one leaves them
for the next round and makes the loop look like bad luck rather than an unfinished fix. Write
the enumeration down — "this shape appears at A, B and C; A was reported, B and C are fixed
here / are not affected because …". A fix with no such list is a claim about one line.

Two failure modes to watch for while fixing, both of which end the round *worse* than it
started, and neither of which the findings list will tell you about:

- **The fix that becomes the next finding.** When a round's defect was introduced by the
  previous round's fix, stop patching and change the MECHANISM — the design is generating
  them. Count findings by FILE across rounds; a file that keeps reappearing is the signal.
- **Widening a check under cover of a regression fix.** Restoring what a change broke is not
  the same as hardening a pre-existing case, and bundling them hides a new over-block inside
  a "fix". Measure the pre-existing case's real rate before touching it, and say the number.

## 4. Record evidence, mark, THEN commit (satisfies the commit review-depth gate)

- The marker binds the **final staged content**, not the text the reviewer saw. So after
  applying §3's fixes: re-inspect the fixes (re-run the reviewer if they are non-trivial) and
  write the evidence to describe the FINAL staged state — the findings AND that the fixes were
  applied and verified. Do not let a marker attach a pre-fix review to post-fix code no one
  re-read.
- `EVID="$(python3 "$ROOT/scripts/review_state.py" evidence-path)"` — the per-worktree evidence
  file. Write the findings to `$EVID`: must carry a validator-recognized severity label
  (BLOCKER / SHOULD-FIX / CRITICAL / HIGH / MEDIUM / LOW / P1-P3 — a security-reviewer WARNING is
  NOT recognized by the validator, so render it as SHOULD-FIX in the text), at least one
  `file:line`, and ≥400 chars, or the gate rejects the evidence as non-adversarial.
- **Carry the COVERAGE into the evidence, not just the findings.** The evidence is what a later
  reader — a closing session, the next round, whoever inherits this branch — has instead of the
  review. A findings-only file tells them what was wrong and NOTHING about what was checked, so
  a gap and a clean bill look identical on disk. State the population §2 enumerated, which parts
  were examined, and where you looked and found nothing. A `Scope Check:` heading is the
  conventional place to put it — the validator recognises that phrase in place of a severity
  ladder, though the `file:line` and length requirements above still apply on their own. It
  costs one paragraph.
- `python3 "$ROOT/scripts/review_state.py" mark --agent-output "$EVID"` — this is an INTERNAL
  (same-model) audit, so a plain `mark` is correct: it satisfies the commit review-depth gate,
  whatever it found. No outcome flag is needed. (EXTERNAL is judged by the reviewing MODEL, not the gateway: only a non-Anthropic model —
  Codex, or the install's configured secondary reviewer (`merge_gate.secondary_reviewer`);
  NOT OpenRouter, and never a Genesis internal model — is marked
  `--source external --defects|--clean`, which records the outcome in the marker.)
- Run `mark` AFTER the final `git add` and BEFORE `git commit`. The evidence must be recent when
  you `mark` (its age is checked at mark time), so write-then-mark promptly. Once marked, an
  unchanged staged diff stays cleared by its diff-hash — if you restage or amend, re-mark.

For a quick self-check of a small change, use `/audit-changes` instead — this command is the
heavyweight adversarial pass.
