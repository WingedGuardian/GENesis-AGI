---
name: genesis-development
description: >
  This skill should be used when developing, debugging, refactoring, or
  building Genesis itself — tasks like "fix this in Genesis", "add a new
  MCP tool", "wire up the runtime", "Genesis won't start", "create a
  worktree", "debug the bridge", or "add a capability". Applies to any
  task modifying files under src/, .claude/, or tests/. Do NOT load for
  Genesis-as-tool work ("summarize this", "write a LinkedIn post",
  "research X") or general questions unrelated to Genesis internals.
keywords: [genesis, worktree]
consumer: cc_foreground
phase: 10
skill_type: workflow
---

## Load Gate

Before reading any reference, confirm the task is Genesis-*development*,
not Genesis-*as-tool*. If uncertain, ask the user: "Are we modifying
Genesis itself, or using Genesis for something else?"

## Which session are you? Load that skill now

This is the shared core. Each session type has its own skill: load it with the
Skill tool, or Read its file if this text reached you by injection.

For ordinary Codex sessions, load `genesis-external-client` for the supported
workflow and approval handoff. The same assignment rules apply.

- **spec**, shaping a change before anyone plans it: `spec-session`
  (`.claude/skills/spec-session/SKILL.md`).
- **build**, one item from Ready to its open PR, including rework from a
  send-back spec: `build-session` (`.claude/skills/build-session/SKILL.md`).
  A build session whose item is a PR sent back with a rework spec is also called
  a **rebuilder** (rebuilding, revival) session, and loads `revive-pr` too. A
  revival request without a rework spec starts with `revive-pr`'s read-only
  investigation, whose evidence picks the type.
- **closing**, driving open PRs to merge and fixing their review findings:
  `closing-session` (`.claude/skills/closing-session/SKILL.md`). Also called a
  **reviewer** session.
- **validating**, post-merge verification, deploy and E2E: `validating-merges`
  (`.claude/skills/validating-merges/SKILL.md`).
- **multi-purpose**, a session the owner opens to do any kind of work. It loads
  the type skill for the work in hand, and that skill's rules apply while it does
  that work, except where "When a session is finished" below says otherwise. It
  trades structure for freedom, so only the owner names it, with one exception:
  a foreground session whose type is unnamed works as multi-purpose while the
  owner's answer to the type question is pending (below).

**A channel conversation** (Telegram, the dashboard, or another channel Genesis
marks `GENESIS_SESSION_SUPERVISED=1`) has no session type: it stays universal,
and the question below about its type does not apply to it.

**A foreground session with the owner present** takes its type from,
in this order: the owner's words naming a type (a type word counts only when it
names the session: "this is a build session", "build session for X"); a handoff file's `For: <type> session`
line; a handed-over spec whose frontmatter status counts as approved (its first
word is `approved`), which makes it a build session. Anything else, including a
handed-over spec with any other status, leaves the type unnamed: the session
**asks the owner which type it is**, through `AskUserQuestion` (in plain text
where the client has no question tool) in its first
reply, recommending one, and works as a **multi-purpose** session until the
owner answers, writing `Multi-purpose: (type pending)` at the start of its
mission line (owner rulings, 2026-12-21). The answer re-types the session from
then on; work already done stays done. A session whose mission still says
`(type pending)` asks again after a compaction or resume.
- A request for a change ("fix X", "add Y", "build X") names a task, not a type:
  the session asks, and recommends spec unless the change is on the skip list
  (spec-session, "Skipping the spec stage").
- A request whose work is the open-PR queue ("close out the open PRs") names a
  closing session, and one whose work is verifying a merged PR ("validate the
  merged PRs") names a validating session.
- A change on the skip list makes a spec session a build session once it has
  said which entry applies; a multi-purpose session, one awaiting the type
  answer included, stays multi-purpose and applies `build-session`'s skip-list
  rule to that work. The owner's words in conversation skipping the spec stage
  make the session a build session (which also answers the type question), at
  any time, an outage included; the session records them.
- Diagnosing a failure needs no spec under any type.
- A closing or validating session, foreground or dispatched, that edits the
  repo to fix a finding on an existing PR is covered by that PR's own contract:
  its fix is checked against that PR's spec and plan, and it is not a new build.
- A foreground development session whose type was named states it in its first reply, so the
  owner can correct it before any work starts.
- A session writes its type as the first word of its mission line (`Spec:`,
  `Build:`, `Closing:`, `Validating:`, `Multi-purpose:`; `Rebuilder:` and
  `Revival:` are read as build and `Reviewer:` as closing, so a revival
  investigation writes `Revival:` only once its type is build). A Codex session without a registered
  mission line records the type in its work handoff. After compaction, recover
  the recorded type and load its skill. Run this router again only when
  there is no recorded type. A session that has already edited the repo under
  an earlier type keeps and records that type, unless the owner has since named
  another (an answer to the type question re-types it). A session has one type at a time
  and changes type only on the owner's word or by stating a
  skip-list entry. An owner who keeps one
  session for both spec and build updates its recorded type when the build starts.

**When a session is finished** (owner ruling, 2026-12-21):

| Type | Finished when | Drives a merge |
|---|---|---|
| spec | its spec is approved and handed off | no |
| build, rebuilder | every PR it owes is open | never |
| closing, reviewer | every PR it took on is merged, sent back, closed under an authorized replacement, or handed off with its `ready` follow-up | yes, under `closing-session`'s authorization rule |
| validating | every merged PR it took on has a recorded open verdict, a closing verdict saved for independent review, or a tracked reason it has none | no |
| multi-purpose | every ledger row is done or disposed of; an open PR completes a build row | only when the owner asks |

- An acknowledgment ("ok", "continue", "do it", "keep going") continues the
  current type; it never extends a session past the point where its type is
  finished. Asked "are we done?", a build or rebuilder session that has opened
  every PR it owes answers yes, and lists those PRs separately as waiting on
  review. Unmerged PRs count against it only when its own remaining work cannot
  be built without them.
- When a build or rebuilder session's next item depends on one of its own open
  PRs, it bases the next branch on that PR's branch and opens the next PR
  against main, naming that PR in the body. It never sets the base to that
  PR's branch: no CI runs for that base, and on the public repo the branch's
  next push is refused (#2035). When the next item needs the earlier code
  running, it adds the earlier branch to this install's local integration
  branch with `scripts/deploy_candidates add`, then `rebuild`, then a restart,
  and opens both PRs with the order they must merge in. The script's header
  has the rules: a stack goes on as its top branch.
  - This route is for building the next item, not for verifying the earlier one
    (build-session's "Verify BEFORE the PR" still governs that), and a branch on
    that skill's never-run list never goes on it.
  - A branch that changes a hook goes on only with the owner's yes; with no
    owner present the session stops and reports instead. A branch that changes
    no hook needs no yes, and the restart goes through
    `scripts/deploy_code_only.sh restart`, which refuses while the server is
    running work the restart would end.
  - It never builds on the integration branch itself.
  - The session that added a branch drops it
    (`scripts/deploy_candidates drop <branch>`) once nothing it is building needs
    it running, or leaves a `ready` follow-up naming the branch.
  - While the install is on the integration branch, a reviewer or validating
    session that needs to deploy may run `scripts/deploy_candidates rebuild`
    (it retires merged candidates and re-checks the rest) and `status` or
    `list`, never `add`, and never `drop` of another session's branch (owner,
    2026-12-21). One exception: a foreground closing session may `add`, and
    later `drop`, an own-repo branch the owner approved in its conversation as
    a change to how sessions work, under the limits in closing-session,
    "Working the queue", step 8 (owner, 2026-12-22, decisions 0132b3e2 and
    4eb27e5d). Any session may drop a gate candidate that crashes the gate
    or blocks falsely (step 8).
- A multi-purpose session has the same routes and one more: it may drive the
  earlier PR through the merge gate instead. It asks the owner once which,
  unless the owner has already said. Choosing that route is not merge
  authorization: the merge itself still needs what `closing-session` requires.

**A subagent** follows its prompt and loads a type skill only when the prompt
says so. **A dispatched session** (no owner attending: Genesis launched it with
`GENESIS_CC_SESSION=1` and without `GENESIS_SESSION_SUPERVISED=1`, or it is a
board builder slot, which sets `GENESIS_BUILDER_KEY`) takes its type from its
dispatcher's prompt and never asks for one;
one whose task is to change the repo is a build session for the task its
prompt names. Its contract is an approved spec or an issue answering all nine
premise items, named in its prompt, or, for the task executor, the build spec
on the build-lane greenlight card or a completed `/task` intake. Its plan is
one the owner approved; for the task executor, its plan review together with
the owner's approval of the task (the greenlight card, or the `/task`
submission's approval) is that approval. A board builder plans first and asks
the owner to approve its plan before its first edit: the Build move approves
building the issue, not a plan. Given a change on the skip list, it
may name the entry in its output in place of a contract. A build whose contract
is a nine-item issue saves the issue's body at the start as
`~/.genesis/output/specs/issue-<N>.md` and uses it as its spec; it has no
approval report, so the reviewer skips the hash check for it and cites its
items by line.

Build and closing sessions Read
`.claude/skills/genesis-development/references/commit-path.md` before their
first commit.

## Rules at every step

These hold at every step of the work, not only while their section is in view. After a compaction this list may be all that is left of this skill. Each line quotes its rule word for word from the section it names, which stays authoritative; a CI test keeps the quotes in sync.

- "**Private-data scan before every push (public repo).** Grep the ENTIRE diff (`git diff origin/main...HEAD`) for private/identifying data — real names, company/product names, emails, IPs, private career/project specifics, verbatim user messages. Check ALL surfaces, not just prose: **source comments, docstrings, and test fixtures/data** are the easy misses." (see "Private data never reaches")
- "If a value may carry a credential, token, or personal data, the unbounded default does NOT apply — for UNAUTHORIZED egress and for storage you cannot vouch for: there, fail closed, omit wholesale with a marker as the "omit explicitly" rule (build-session, "Select, don't amputate") says, and keep only non-sensitive metadata." (see "Size defaults are never")
- "Destination governs DISCLOSURE: what may cross a trust boundary is decided by where it lands, whoever wrote it — a user-authored secret bound for an external channel still gets scanned — and quarantined when a SUPPORTED pattern matches. Say that precisely, because the scanner is a high-confidence pattern gate by its own declaration, not a general secret filter: content carrying a secret outside its pattern set passes as safe, so nothing downstream may lean on that gate as proof of cleanliness (`security/output_scanner.py`; verified 2026-09-05)." (see "Size defaults are never")
- "Authorship is a RISK INPUT to sanitization, and the treatment itself is chosen by the CONSUMING SINK: the same stranger-authored email fields are HTML-escaped and truncated where the sink renders raw HTML (`outreach/engagement.py` `_sanitize_ping_field`, whose docstring names both the threat and the destination; verified 2026-09-04) and stored UNESCAPED where the sink is a parameterised database column (`db/crud/email_threads.py` `record_reply`; verified 2026-09-04)." (see "Size defaults are never")
- "**When something you told the owner turns out false after they decided on it, stop, state the corrected fact, and ask that decision again before going on.**" (see "A premise behind an owner's decision")
- "**Ask in the same turn you learn it**, through `AskUserQuestion`, before any further work that depends on the decision. Do not finish the step first and report the correction afterwards: the owner decided on the old fact, so work built since then has no decision behind it. (In a build, when a failed step showed the wrong premise, the investigator runs first: build-session, "Classing a departure".) A session with no owner present (a dispatched session, or a client without that tool) stops the dependent work and puts the question, with the corrected fact, in its returned output or on the PR, scrubbed like any public text." (see "A premise behind an owner's decision")
- "**If your reason for picking a command, a flag, a value or a procedure is a claim about how something OUTSIDE this repo behaves — git, the shell, the harness, a provider API — then "which of these is right?" is an experiment you have not run, not a judgement you are entitled to make.** Run it first. Ship what the run says." (see "Measure, Do Not Choose")
- "**And where you cannot measure, READ THE AUTHORITATIVE SOURCE — never your own recollection of it.** Measurement is the top of the ladder; this is the rung below, and the one most often skipped because recall feels like knowledge. For any claim about how something OUTSIDE this repo behaves — a flag's semantics, an exit code's meaning, an API's contract, a shell builtin's edge case — the order is MEASURE > the authoritative document (the vendor's own reference, the man page, the spec) > everything else." (see "Measure, Do Not Choose")
- "**What an external system DOES with a value is the whole path the value travels, not the file you opened.**" (see "Measure, Do Not Choose")
- "Before such a claim goes into a premise, an amendment, a code comment or a review reply, trace the value through every stage from where it enters the system to where it takes effect, in both directions from the stage you read, and cite each stage." (see "Measure, Do Not Choose")
- "Every FINALIZED plan gets exactly ONE `genesis-architect` review — premise check, scope drift, architecture — before it is presented for approval. The agent's Step 0.5/0.6 take the plan file as input; hand it the path. Revisions made in answer to that review do not re-trigger it; the one exception is a part whose design the plan deferred (below), which gets its own review once that design is written." (see "Architecture Review")
- "Before coding that part, write its design, and give the part its own architect review." (see "Architecture Review")
- "Your confidence is based on what you know; checking callers reveals what you don't. Serena `find_referencing_symbols` is live — run it." (see "Anti-Rationalization")
- "Records not created in-session are lost. File/reuse the public issue now while context is fresh; use a private task only for CLAUDE.md's concrete unavoidable disclosure harm. Verify the receipt." (see "Anti-Rationalization")
- "A separate PR never means a separate session. In-scope work waits only on one of the three grounds in CLAUDE.md "Where deferred work goes" (blocked on an unmet precondition, gated on time or data, big enough to derail the session) or the user's direction (#1721)." (see "Anti-Rationalization")
- "The budget decides, not you: a head that drew findings is a round whatever its class. Read the count from `review_budget.py`, and commit the round's reflection before its fixes. (Internal same-model reviews are never rounds.)" (see "Anti-Rationalization")
- "The round and fix-attempt caps CONSUME standing approval. Going past the lane's terminal round (or fix #4) on an old instruction is a violation, not obedience." (see "Anti-Rationalization")
- "**A different model is the real correctness gate; Codex is the default.** A Claude reviewer shares a Claude builder's blind spots, so it clears the LOCAL depth gate while the cross-model review remains due." (see "The review chain")
- "**Unavailable is established by ASKING**: comment `@codex review`, wait, and read the reply." (see "The review chain")
- "Do not merge on a same-model-only review." (see "The review chain")
- "**The Bash TOOL's own timeout is separate from the Timeout Policy (build-session) — default 120000ms, HARD CEILING 600000ms (10 min).** An inner `timeout N …` INSIDE the command does NOT extend it: the tool wrapper SIGTERMs the whole call at its own `timeout` param (default 120000ms → exit 143)." (see "The Bash tool's own timeout")
- "Deploys are the exception: detach them, never `run_in_background` (`.claude/skills/validating-merges/SKILL.md`, "Deploys: detach `update.sh` from the session")." (see "The Bash tool's own timeout")
- "Concurrent session safety exists because "quick" commits have destroyed work before. Always worktree." (see "Anti-Rationalization")
- "**Finish the work and clear blockers to entering review BEFORE opening a PR.**" (see "PR readiness and mode")
- "**A session opens every PR in regular, non-draft mode.** Never create a PR with `--draft`. The exception is the runtime's own automated openers, which open drafts by design: the executor's build lane (`autonomy/executor/pr_open.py`) and the contribution opener (`contribution/pr_opener.py`)." (see "PR readiness and mode")
- "**A design that falls back to a hand-edited file is unfinished.**" (see "No hand edits")

## On-Load Mindset

Internalize these immediately when this skill fires — they shape how to
work from the start, not just what to check before commit.

### No hand edits

**A design that falls back to a hand-edited file is unfinished.** The owner supplies decisions and Genesis does the work (CLAUDE.md,
"Genesis heals itself; no human operator"). This covers settings as well as
recovery: a setting only the owner may change is changed by Genesis on the
owner's decision, given in conversation or by an approval they tap, never by
the owner editing a config or overlay file. Genesis makes the change through
the verb built for it (`settings_update`, or an approval-gated action). Where
a setting is deliberately out of a session's reach (its validator or
`settings_update` refuses it), the missing piece is an owner-approved verb, so
build that first: never write the file yourself around the guard, and never
read this rule as waiving an approval gate. A lock the owner has ruled
deliberate is not unfinished: it stays as built. The contributor work-log's
`require_approval`, reachable only through its overlay file, is the one such
case. That is the single case where a session writes an overlay file itself,
and only when the owner tells it to in the current conversation. It never
reaches the autonomous-CLI approval gate or ego-proposal approvals, which no
instruction waives. Before writing "edit this file"
into owner-facing text (a doc, a setting's read-only reason, a question's
option, a PR's operator step), design the step Genesis executes instead, and
check a subagent's output for the same wording. One narrow exception stays:
build-session's Generalizability Gate allows a documented operator step for a
one-time privileged host action no session can run (packages, sudoers,
firmware). It never covers a setting or a config file.

### PR readiness and mode

**Finish the work and clear blockers to entering review BEFORE opening a PR.**
Complete the implementation, required local review, and verification required
before publication. If unfinished work or an unresolved prerequisite prevents
normal review from proceeding, keep the change local, resolve the blocker, and
then open its PR. A draft PR is not a place to park incomplete or blocked work.

**A session opens every PR in regular, non-draft mode.** Never create a PR with
`--draft`. The exception is the runtime's own automated openers, which open
drafts by design: the executor's build lane (`autonomy/executor/pr_open.py`) and
the contribution opener (`contribution/pr_opener.py`).

**Moving an open PR to draft** is for a blocker to review that appeared AFTER it
opened (a prerequisite found missing, a design question raised in review); it
needs no explicit user request. It is never a way to hold work that was already
unfinished when the PR opened.

**A PR in draft returns to regular once the blocker that put it there is
resolved.** That holds for drafts opened before this rule. A draft from one of
the automated openers is different: it has no blocker to clear, neither opener
ever marks a PR ready, and the closing session counts and lists drafts without
closing them, so marking it ready is the owner's decision, which the closing
session's draft list is there to surface. Whoever resolves a blocker marks the
PR ready (`gh pr ready <N>`) and requests review (`@codex review`), because
marking a draft ready is not a step to rely on for triggering review. A draft
is never abandoned in that state.

CI and external review that run after opening, and verification explicitly
required after merge, remain their normal gates; waiting for those is not a
reason to use draft mode. Distinguish a blocker to entering review from a check
that review or merge will subsequently require. Open review findings, and a
dependency on another open PR named in the body, are of the second kind. A PR
sent BACK for rework or for an architecture decision is of the first kind,
because review stops until the rework lands (closing-session, "Sending a PR
back").

### Measure, Do Not Choose

**If your reason for picking a command, a flag, a value or a procedure is a claim
about how something OUTSIDE this repo behaves — git, the shell, the harness, a
provider API — then "which of these is right?" is an experiment you have not run,
not a judgement you are entitled to make.** Run it first. Ship what the run says.

The tripwire is mechanical, so it cannot be reasoned around: you are about to write
an instruction someone will execute, and your justification is a sentence about
another program's semantics that you did not observe. Reading the manual feels like
evidence. It is not.

Three clauses, each bought by a defect:

1. **Enumerate the space; do not pick cases from it.** List the AXES that
   independently change the behaviour, sweep the cross product, score every
   candidate on every cell. The cases you would think of are the cases you already
   believe in, which is exactly why they pass.
2. **Pre-register the predicate, the decision rule, and what you will do if
   nothing passes.** That last clause is what stops the least-bad option being
   rationalised into the right one.
3. **Control the instrument.** An ORACLE arm that must score 100% and a NO-OP arm
   that must fail. If the oracle is not perfect, every number in the run is void —
   including the flattering ones. Treat a surprising result as a suspicion about
   the harness before it is a finding about the code.

MEASURED instance: a hook note telling a reader how to undo a destructive git
operation was wrong FOUR times, each version reasoned out and each refuted by a
state nobody had constructed. The fifth was swept rather than chosen — 320 states x
6 procedures with an oracle and a no-op. Of the 240 states where the reader's HEAD
had not moved, the winner scored 240/240; the best alternative managed 80, and the
procedure that had actually SHIPPED managed 56. The sweep also surfaced a boundary
no reasoning had: that same winner scores 0/80 once the reader has committed, where
a different command gets 72. Twenty minutes of compute against three review rounds
of guessing.

Full method, including how to split a space where the question stops being
well-posed: `references/high-stakes-verification.md` section 9.

**And where you cannot measure, READ THE AUTHORITATIVE SOURCE — never your own
recollection of it.** Measurement is the top of the ladder; this is the rung
below, and the one most often skipped because recall feels like knowledge. For
any claim about how something OUTSIDE this repo behaves — a flag's semantics, an
exit code's meaning, an API's contract, a shell builtin's edge case — the order
is MEASURE > the authoritative document (the vendor's own reference, the man
page, the spec) > everything else. Pretraining recall is not a source. It is a
hypothesis phrased confidently, and it is wrong most often exactly where a
flag's NAME supports the assumption everyone makes about it.

READ, from an external audit of a sibling toolkit (2026-09): its CI documented
`uv --frozen` as the check that fails when the lockfile has drifted from the
project file. It is not. Per the vendor's own reference — uv docs, "Locking and
syncing", consulted 2026-09-15 — `--frozen` uses the lockfile as the source of
truth *instead of* checking whether it is up to date, while `--locked` is the
flag that "requires that the lockfile is up-to-date" and errors when it is not.
(That citation is this passage obeying its own rule: an earlier draft asserted
the same thing from recall and cited nothing, which an adversarial review
caught.) The claim was plausible, the flag name invites the misreading, and
nothing in that pipeline could ever have contradicted it — the verification
everyone believed was running simply was not, and a green run said so every
time.

The habit that prevents it costs one lookup: when you write an instruction, a
CI step, or a code comment that names an external tool's flag, open that tool's
documentation in the same minute, and cite what you consulted so the next reader
re-checks rather than re-derives. "I am fairly sure that flag means X" is the
sentence to catch yourself in.

**What an external system DOES with a value is the whole path the value travels,
not the file you opened.** "It ignores X", "it treats Y as Z" and "X caps
nothing" are claims about every stage between where the value is written and
where it takes effect: parsing, normalising, validating, consuming. Reading only
the consuming stage is CLAUDE.md's "one file supports 'this file says X', never
'the system does X'" broken where it is easiest to miss, because the file you
read really does say what you quote. Before such a claim goes into a premise, an
amendment, a code comment or a review reply, trace the value through every stage
from where it enters the system to where it takes effect, in both directions
from the stage you read, and cite each stage. READ instance (PR
#5183, 2026-11-29): an amendment said Proxmox's deprecated `bps*` disk limits
cap nothing, from the throttle builder (`Blockdev.pm`) alone. One stage earlier
the drive parser (`Drive.pm`, `parse_drive`) converts them to `mbps*`, so they
do cap. A review caught it before merge, but only after the owner had ruled on
the amendment as written.

### Due diligence before building (standing owner rule, 2026-10-04)

**Get it right the first time. On everything that could change the plan, the
bar is beyond reasonable doubt BEFORE building, not after review finds it.** A
PR that comes out half-built because half its premises were never checked is
the failure this rule exists to stop. The checklist, which every development
plan presented for approval answers (task-executor plans from `/task` keep their
own `TASK_INTAKE.md` section contract instead):

1. **Every free read is done.** A free read is anything this session can settle
   read-only, or by a probe that changes nothing beyond scratch state, using
   tools it already holds. It is owed whenever its answer could change a decision. That covers: the code and every caller the change touches,
   its `CURRENT.md` entry, recent commits and PRs in the area, overlapping open
   PRs and issues, existing implementations outside the repo (public repos,
   grep.app, and the Claude Code mods catalogue for anything that runs inside
   a CC session), peer sessions, code intelligence, an API or renderer probe,
   and a corpus measurement. "I did not verify X, but it should be fine" is not
   an answer for an X like that: verify it, or name it as a residual with the
   reason no read or probe settles it.
2. **Premises measured, then red-teamed.** Try to disprove the root cause and the
   change's consequences, and name the alternatives weighed, simplest first.
3. **The plan body states:** what, why and how; confidence per item with what
   would disprove it; what was verified and what was NOT; alternatives; the
   red-team of the root cause and consequences; regression markers; and the
   test plan (targeted tests midway and at the end, CI for the full suite, a
   functional check of the built thing, "Verify BEFORE the PR" (build-session), and the
   `E2E:` line for post-merge verification).
4. **A revised plan opens with a "Changed in this revision" section** right
   after its title (YAML frontmatter stays on line 1, and the title stays the
   first heading): what changed, and why.
5. **Ask the owner about intent, priorities and trade-offs. Decide measured
   technical edge cases yourself** and state the call; the owner overrides at
   approval. Design principles and standing axioms, approval and sovereignty
   gates, irreversible or outward-facing actions, and anything user-visible
   still go to the owner.

A question is material when its answer could change the plan; stakes set how
deep to go on each one, never whether it is asked. On the material ones, this
bar is higher than CLAUDE.md's investigate-below-90% floor. Detail, the
evidence behind the rule, and how it fits the rules it ties together:
`references/due-diligence.md`.

### A premise behind an owner's decision turns out wrong: re-ask at once (standing owner rule, 2026-11-30)

**When something you told the owner turns out false after they decided on it,
stop, state the corrected fact, and ask that decision again before going on.**
This applies to every session type: spec, build (including a session reviving a
sent-back PR), closing and validating. The trigger is any premise you stated
that the decision rested on: a measurement, a cost, a claim about how code or an
outside tool behaves, or the absence of an alternative. It does not matter
whether the correction came from your own probe, a reviewer or a peer session.

- **Ask in the same turn you learn it**, through `AskUserQuestion`, before any
  further work that depends on the decision. Do not finish the step first and
  report the correction afterwards: the owner decided on the old fact, so work
  built since then has no decision behind it. (In a build, when a failed step
  showed the wrong premise, the investigator runs first: build-session,
  "Classing a departure".) A session with no owner present (a dispatched
  session, or a client without that tool) stops the dependent work and puts the
  question, with the corrected fact, in its returned output or on the PR,
  scrubbed like any public text.
- **The question carries the corrected fact, its evidence, and what changes.**
  Name the original premise, the corrected value (MEASURED or READ, with its
  source), and how each option's cost now looks. Recommend an answer. Keeping
  the decision is a valid answer, but it is the owner's to give.
- **Record both answers.** Where the decision lives in a spec, a plan or a
  ledger row, write the correction and the new answer there (in a spec, under
  `## Clarifications` before approval, or as an `## Amendments` item after it:
  spec-session, step 7; build-session, "Amending a spec"), and update any
  memory or issue that carried the wrong premise. A correction that reaches
  only the conversation is lost at the next compaction.
- **A premise you are not sure of yet is a question, not a correction.** If you
  only suspect it was wrong, pause the work that depends on it and measure
  first, then ask. A measurement you cannot run this turn goes to the owner as
  an open question. Do not re-open a decision on a hunch.

Origin: in one spec session the owner chose to defer a fix on the stated
premise that slow lookups would make a guard block. Measured afterwards, slow
lookups made the guard allow (a fail-open). The decision had to be asked again
with the measured fact.

### Before building: plan mode, a formal plan, the architect check (standing owner rule, 2026-12-31, refined 2027-01-01)

**Before anything is built from a plan, the plan was written in Claude Code plan mode, presented formally through `ExitPlanMode`, and had its one architect review. The owner's go-ahead after that counts in any form; a plan that skipped any of the three cannot be approved.**

- Enter plan mode before drafting. The free reads ("Due diligence before
  building"), the architect review (below) and questions about intent and
  trade-offs (`AskUserQuestion`) all happen inside it.
- A go-ahead is any form of yes after the presentation: for example,
  accepting the `ExitPlanMode` prompt, or declining it and then telling the
  session to proceed. An "Approve the plan?" question outside plan mode, or an
  answer to a plan never presented through `ExitPlanMode`, is not one; that
  plan goes back into plan mode first.
- A revision after approval (a `plan-change` or `contract-discovery`) goes
  back through `ExitPlanMode` the same way (build-session, "Building from a
  spec"). It owes no new architect review, unless it writes a design part the
  plan had deferred (below).
- A change on spec-session's skip list needs no plan. A client with no plan
  mode (Codex), a session with no owner present (a dispatched session, a board
  builder, the task executor), and a `/task` intake keep the approval route
  their own contract names (the router above; `genesis-external-client`;
  `.claude/commands/task.md`).

Origin: after a compaction, a build session wrote a plan outside plan mode,
asked "Approve the plan?" in a question prompt, and was about to build on the
answer, although CLAUDE.md already said "Plan mode by default".

### Architecture Review

Every FINALIZED plan gets exactly ONE `genesis-architect` review — premise
check, scope drift, architecture — before it is presented for approval.
The agent's Step 0.5/0.6 take the plan file as input; hand it the path.
Revisions made in answer to that review do not re-trigger it; the one
exception is a part whose design the plan deferred (below), which gets its own
review once that design is written. A change on spec-session's skip list needs
no plan and no review; anything presented as a plan has had its review. `/plan-ceo-review` and `/office-hours` are
optional extras, if installed. Its findings are claims, handled under
CLAUDE.md's "Verify agent output": re-derive them, then fold the confirmed ones
into the plan BEFORE presenting it.

**A plan part that defers its own design is not finalized.** "Read X first, then
design it" is a placeholder, and a review of the plan reviews the placeholder.
Before coding that part, write its design, and give the part its own architect
review. For anything that persists state another program reads, the design
itself carries the writer-state × reader table: every state the writer can
leave (complete, skipped, partial, failed midway, killed, a leftover from an
earlier run) against every reader, with what each reader does in each cell.
Hand that table to the architect and ask it to hunt for the missing cells.
(genesis-architect Step 0.7 covers the lifecycle of state inside a guard or
gate only, so it does not do this for you.)
(Origin: PR #2853 — the plan reviewed once, its backup part was a placeholder,
and ten of 25 external findings over five rounds were cells of the
backup/restore state table nobody had written down.)

### The Bash tool's own timeout

**The Bash TOOL's own timeout is separate from the Timeout Policy (build-session) — default 120000ms, HARD CEILING
600000ms (10 min).** An inner `timeout N …` INSIDE the command does NOT extend it:
the tool wrapper SIGTERMs the whole call at its own `timeout` param (default
120000ms → exit 143). To allow longer, set that `timeout` PARAMETER explicitly —
**but you cannot exceed 600000ms.** A larger value does not buy more time; the
call still dies at 10 minutes (MEASURED 2026-08-27: `timeout: 1600000` was killed
at exactly `10m 0s`). Treat "raise the timeout" as a fix that tops out, not one
that scales.

For long or unbounded work generally, use **`run_in_background: true`** in a
session the owner runs —
harness-tracked, notifies on completion, and it does NOT inherit the 120s default
(MEASURED 2026-09-16: a 400s background task completed clean, exit 0). Prefer it
over a foreground timeout or `nohup … &` (detached but untracked → no completion
signal, so you end up hand-polling anyway). A session Genesis dispatches runs one
turn by default (#5948): no `run_in_background`, no workflows, and `ScheduleWakeup`,
`CronCreate`, `CronDelete`, `RemoteTrigger`, `Monitor` and `PushNotification`
denied. There a shell command stops at its limit (2 minutes unless the call asks
for up to 2 hours), a longer job runs with `nohup … &` and a foreground wait loop,
and work longer than a turn goes to `direct_session_run`. The `headless_background`
setting (or `GENESIS_HEADLESS_BACKGROUND`) set to `allow` turns this off
(`.claude/docs/background-sessions.md`).

Deploys are the exception: detach them, never `run_in_background`
(`.claude/skills/validating-merges/SKILL.md`, "Deploys: detach `update.sh`
from the session").

### Size defaults are never about secrecy

The truncation default (build-session, "Select, don't amputate") is about SIZE, never about secrecy, and the two must not be
confused. If a value may carry a credential, token, or personal data, the
unbounded default does NOT apply — for UNAUTHORIZED egress and for storage you
cannot vouch for: there, fail closed, omit wholesale with a marker as the "omit
explicitly" rule (build-session, "Select, don't amputate") says, and keep only non-sensitive metadata. Losing diagnostic
prose is recoverable; leaking a token is not. The scope qualifier is
load-bearing and an earlier revision dropped it while restructuring — read
unconditionally, "omit wholesale" would delete values existing features exist
to hold: the References store deliberately RETAINS credentials, and its own
dashboard tab masks the value behind an explicit reveal
(`dashboard/routes/references.py`; verified 2026-09-04). That is a statement
about ONE surface, not a security guarantee — other readers of the same store
return raw bodies (`reference_lookup`, the knowledge routes), which is worth
knowing precisely because a rule reader might otherwise lean on the reveal
gate as if it covered them. An authorized, gated store holding a secret is the
feature working, not a leak.

**Then ask WHO WROTE IT as well as where it is going — two independent axes,
and each governs a different decision.** Destination governs DISCLOSURE: what
may cross a trust boundary is decided by where it lands, whoever wrote it — a
user-authored secret bound for an external channel still gets scanned — and
quarantined when a SUPPORTED pattern matches. Say that precisely, because the
scanner is a high-confidence pattern gate by its own declaration, not a general
secret filter: content carrying a secret outside its pattern set passes as
safe, so nothing downstream may lean on that gate as proof of cleanliness
(`security/output_scanner.py`; verified 2026-09-05). Authorship is a RISK INPUT to sanitization, and the treatment
itself is chosen by the CONSUMING SINK: the same stranger-authored email
fields are HTML-escaped and truncated where the sink renders raw HTML
(`outreach/engagement.py` `_sanitize_ping_field`, whose docstring names both
the threat and the destination; verified 2026-09-04) and stored UNESCAPED
where the sink is a parameterised database column (`db/crud/email_threads.py`
`record_reply`; verified 2026-09-04). Unescaped is not unbounded, and an
earlier draft conflated them: what reaches that column is `body_preview`,
already cut to 500 characters upstream (`mail/reply_poller.py`,
`parsed.body[:500]`) — a silent mid-value cut of exactly the kind "Select, don't amputate" (build-session)
exists to surface, sitting inside the example chosen to demonstrate the
opposite. The escaping point stands; the "canonical, unbounded" flourish did
not survive following its own pointer. Escaping at
ingestion would corrupt the stored copy; passing raw markup to a live
renderer hands a stranger the user's most trusted channel. Maximally
authorized destination, maximally defensive treatment AT THE RENDERER — any
rule that reads "it's going somewhere trusted, so pass it whole" deletes that
defence, and any rule that reads "a stranger wrote it, so escape it
everywhere" corrupts the stored original.

**And an authorized destination does not mean untreated.** The rule is narrow:
do not strip the USER'S OWN content on its way to the user. It is not a licence
to stop scrubbing on owner-facing surfaces, and this repo does not (each
verified 2026-09-04): it rewrites username-bearing paths out of what the owner's
own dashboard renders (`dashboard/routes/backup.py` `_scrub_reason`), gates
credential values behind an explicit reveal rather than showing them (the
References tab — that one surface, per the caveat above), applies the safe
mechanical rewrite to the draft the user reviews (`content/egress.py`
`should_gate`, `category == "content"` — non-fixable tells are FLAGGED, not
removed, so the copy they approve has been treated, not certified clean), and
in at least one subsystem deliberately keeps captured text out of its own
private store entirely (`attention/types.py`: "never stored";
`db/crud/attention.py`: "value-free … NO text"). "Into a private store" is
emphatically not a blanket exemption; some stores are built specifically to
never receive the value.

### Code Intelligence

At first exploration use the route in CLAUDE.md “Code Intelligence”.
For a Python caller check, discover a deferred tool with
`ToolSearch select:mcp__serena__find_referencing_symbols` and call it with
the definition file and name. Give a development subagent the target
checkout and question. A client started on main can still serve main
while editing a linked tree. Verify branch-sensitive results locally and
use local search immediately if the tool is unavailable or slow.
See `.claude/docs/code-intelligence.md` for the decision matrix and
`.claude/docs/code-intelligence-guide.md` for graph syntax.

### Anti-Rationalization

These are excuses sessions use to skip discipline. If you catch yourself
thinking any of these, STOP — you are rationalizing a shortcut.

| Rationalization | Why it's wrong |
|---|---|
| "This is just a simple fix, no tests needed" | Simple fixes break complex systems. The Qdrant regression was a "simple fix." Write the test. |
| "I'll clean this up in the next commit" | Next commit never comes in autonomous sessions. Do it now, or file it — Genesis-repo work is a GitHub issue, not a local row. |
| "This file is too large to read fully" | Read the relevant section. Partial reads lead to partial understanding and wrong fixes. |
| "The linter is happy, ship it" | Linters catch syntax, not logic. Clean lint with broken behavior is worse than a warning with correct behavior. |
| "This change is low-risk, no impact analysis needed" | Your confidence is based on what you know; checking callers reveals what you don't. Serena `find_referencing_symbols` is live — run it. For multi-hop blast radius from the main checkout, run `scripts/lib/code_intel_index.sh "$PWD" gitnexus fast`, then `impact`; in a linked worktree, use Serena for live branch truth. |
| "I can skip the worktree, I'll be quick" | Concurrent session safety exists because "quick" commits have destroyed work before. Always worktree. |
| "The error is transient, retry will fix it" | Diagnose first. Retrying a misdiagnosed error wastes tokens and masks root causes. |
| "I'll add the follow-up later" | Records not created in-session are lost. File/reuse the public issue now while context is fresh; use a private task only for CLAUDE.md's concrete unavoidable disclosure harm. Verify the receipt. |
| "It's a separate PR, so it's for another session" | A separate PR never means a separate session. In-scope work waits only on one of the three grounds in CLAUDE.md "Where deferred work goes" (blocked on an unmet precondition, gated on time or data, big enough to derail the session) or the user's direction (#1721). |
| "I don't need a skill for this" | If a skill exists, use it. The using-superpowers Red Flags table exists for this exact rationalization. |
| "This review round is the same class, it doesn't really count" | The budget decides, not you: a head that drew findings is a round whatever its class. Read the count from `review_budget.py`, and commit the round's reflection before its fixes. (Internal same-model reviews are never rounds.) |
| "The user already said proceed, so I can keep looping" | The round and fix-attempt caps CONSUME standing approval. Going past the lane's terminal round (or fix #4) on an old instruction is a violation, not obedience. |
| "I'll just add the field the reviewer flagged" | A spec's required-set is closed — derive and enforce ALL of it at once, with one test locking the whole set, or the next round finds the next missing field (see build-session, Debugging Discipline: spec required-sets). |

### The review chain: a different model is the gate

- **A different model is the real correctness gate; Codex is the default.** A Claude
  reviewer shares a Claude builder's blind spots, so it clears the LOCAL depth
  gate while the cross-model review remains due. On a Codex-authored change,
  verify reviewer-model independence separately from the required GitHub review.
  When the GitHub Codex reviewer is unavailable AND the install
  has an approved alternative external reviewer — a DIFFERENT model, with explicit
  per-use user approval every time — run it non-interactively over the diff with an
  adversarial mandate. Which reviewer that is (if any) is install-local and belongs in
  user-level config, not here.
  **Unavailable is established by ASKING**: comment `@codex review`, wait, and read the
  reply. An explicit usage-limits comment is the STRONGEST evidence available — but it
  is not proof, and treating it as proof is how an alternate-reviewer approval gets
  spent on a Codex that was never down. The two channels are INDEPENDENT: a
  usage-limits ISSUE comment can sit there while a later trigger delivers real INLINE
  findings (MEASURED on #1484 — see the Pre-Merge Gate in closing-session). So: re-trigger,
  let time pass, and check the INLINE endpoint before concluding unavailable.
  A second shape carries the same weight and the same caveat: an explicit
  REVIEW-FAILURE reply that REPRODUCES. The bot answering `Codex Review: Something went
  wrong` names its own cause, and a cause you can DISPROVE locally is the strongest
  reading available — MEASURED 2026-09-09 on two PRs, twice each 43 minutes apart,
  `Provided git ref <sha> does not exist` while `git ls-remote origin refs/heads/<branch>`
  returned that exact sha, and two other PRs on the same account reviewed normally in the
  same window. Reproduces + refuted locally + not account-wide = a defect on their side,
  not a quota and not something a further retry fixes. One such reply is an incident, not
  yet evidence: retry once, let time pass, and check the INLINE endpoint first, exactly
  as the usage-limits case demands.
  Everything weaker is not evidence at all — silence is not, and neither is
  `--check-pr` reporting no review, which says the same thing whether the reviewer is
  down or was simply never triggered at this head. Nor is a
  `codex exec` quota error: that is a separate surface on separate quota.
  Scope what you hand it exactly as `.claude/commands/deep-review.md` §1 specifies.
  **Verify it saw a diff at all**: a clean verdict that does not demonstrate WHAT it
  reviewed is void, and a false clean from the cross-model gate is worse than no review.
  Do not merge on a same-model-only review.
- **A named model is not a route.** "Use model X" names a model, not a vendor,
  transport or API. Resolve the name to the route this install has sanctioned for the
  PURPOSE at hand: `config/model_routing.yaml` (with its install overlay
  `config/model_routing.local.yaml`, `docs/architecture/CONFIG_SOURCES.md`) maps call
  sites to providers, while `config/model_profiles.yaml` only describes models and where
  they are available, not what this install has sanctioned. An install may keep further
  routes (a reviewer, for example) in local config the public repo does not ship, so
  "not in the repo" never means "does not exist". A provider registered for one purpose
  (triage, say) is not thereby a route for another (review). If no sanctioned route is
  found, stop and ask; never supply the transport yourself. Your training data answers
  with the best-known vendor for that model, not the one this install uses, and a key
  that happens to exist in `secrets.env` is not permission to call that service.

### Private data never reaches the public repo

- **Private-data scan before every push (public repo).** Grep the ENTIRE diff
  (`git diff origin/main...HEAD`) for private/identifying data — real names,
  company/product names, emails, IPs, private career/project specifics, verbatim
  user messages. Check ALL surfaces, not just prose: **source comments,
  docstrings, and test fixtures/data** are the easy misses. Use a synthetic
  stand-in in tests, never the real private artifact. (2026-07-01: a verbatim
  private DM leaked via a test docstring + a code comment after the commit
  message and PR body were already clean.)

- **No sensitive data in commits** — voice data, research profiles, IPs,
  and secrets must never enter the repo. User data lives in overlays
  outside the repo (e.g., `~/.claude/skills/*/`, `~/.genesis/`).

## Reference Router

Read references ONLY when relevant to the specific task. Do NOT load all
references on every trigger.

| When you need... | Read... |
|---|---|
| Subsystem purpose/maturity/do-not-touch (judgment layer) | `docs/architecture/CURRENT.md` |
| Codebase structure, package map, gotchas, debugging | `references/codebase-map.md` |
| Package/module/symbol navigation (progressive drill) | `codebase_navigate` MCP tool (L0→L1→L2) |
| venv, DB paths, Qdrant, Ollama, network, commands | `references/environment.md` |
| Worktree rules, concurrent sessions, branch naming | `references/worktrees.md` |
| tracked_task, exc_info, os.killpg, logging patterns | `references/observability.md` |
| V3 state, build order, GROUNDWORK, architecture docs | `references/architecture.md` |
| Phase 6 contribution pipeline, sanitizer | `references/contribution.md` |
| Pending work, active incidents, subsystem status | `references/build-state.md` |
| Auditing/deep-reviewing AI-generated code (failure taxonomy, audit passes) | `references/ai-code-audit.md` |
| Writing or revising a multi-session plan document | `references/plan-docs.md` |
| What a plan owes before building: free reads, red-team, body fields, ask vs decide | `references/due-diligence.md` |
| Pre-release review, bug hunt, guard/gate change — verification method | `references/high-stakes-verification.md` |
| Choosing a command/value/procedure by reasoning about an external tool | same, section 9 |
| Auditing the CLAIMS a session wrote (wrap-up, or before any permanent record) | same, section 11 |
| Which code tool to use (CBM vs Serena vs GitNexus vs Grep) | `.claude/docs/code-intelligence.md` |
| Committing: review_state sequence, sigils, Pre-Commit Gate, depth gate, verify-RED | `references/commit-path.md` (mandatory before a commit) |
| SYSTEMIC vs PARTIAL guard failure, and the worked example | `references/guard-failure-regimes.md` |
| What each `gh` listing caps at before you pass a flag | `references/gh-listing-caps.md` |
| A blocked call, `secrets.env`, ask keys | `references/ask-keys-and-sigils.md` |
| Merge-gate findings: Devin scoring, `auth`, outside-diff, doc paths | `references/merge-gate-findings.md` |
| A PR whose diff touches the enforcement-hook surface (gate-fix lane) | `references/gate-fix-lane.md` |
| Release review: scope, pre-existing defects a release recruits for | `references/release-review.md` |
| Which session type you are | the router at the top of this file |

**Freshness rule:** On first read of `codebase-map.md` in a session,
verify structural claims against current code. If a package status or
gotcha has changed, flag to user before acting on stale assumptions.
`docs/architecture/CURRENT.md` carries per-entry `verified:` stamps
enforced by `scripts/check_subsystem_map.py` (CI `subsystem-map-check`) —
after changing a subsystem's capabilities, update its entry and stamp.
