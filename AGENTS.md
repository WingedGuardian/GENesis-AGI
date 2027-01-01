# Agent Instructions

Antigravity starts with [GEMINI.md](GEMINI.md). Codex-specific sections
apply only to Codex. All clients read [CLAUDE.md](CLAUDE.md) in full before
acting. Shared branch, deployment and review rules below apply across clients.

For Genesis development, follow the [session router](.claude/skills/genesis-development/SKILL.md).
Resume an existing assignment first. Subagents and dispatched sessions
follow their prompts. Supervised channel conversations have no session type.
Record the type in the handoff when no registered mission line is available.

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

**When a session is finished** (owner ruling, 2026-12-30):

| Type | Finished when | Drives a merge |
|---|---|---|
| spec | its spec is approved and handed off | no |
| build, rebuilder | all PRs open and author handoffs complete | only the dependency exception below |
| closing, reviewer | every PR it took on is merged, sent back, closed under an authorized replacement, or handed off with its `ready` follow-up | yes, under `closing-session`'s authorization rule |
| validating | every merged PR it took on has a recorded open verdict, a closing verdict saved for independent review, or a tracked reason it has none | no |
| multi-purpose | all items done or disposed of | for build work, only the dependency exception below |

- A status question or acknowledgment ("ok", "continue", "do it") keeps the
  assignment. Build, rebuilder and multi-purpose sessions finish each build
  item at PR opening and author handoff, then continue the next planned item.
  Report completed builds separately from PRs awaiting review.
  Closing owns CI watching, follow-up review requests, fixes and merging.
  Board builders still make one opening review request and never merge.
  Their dispatch restrictions apply even to dependencies.
- Build on the dependency branch and target `main`. Try isolated execution
  first. Use a local candidate only under the router's deployment rules.
  A branch that changes a hook requires the owner's permission.
- **Dependency exception.** If remaining work requires a merged PR, name the
  blocked task and PR and explain why neither stacking nor safe local execution
  works. Get owner direction before proceeding. Pursue only that PR under
  `closing-session`. Its gates and separate merge authorization still apply.
  Resume building as soon as unblocked.

## Codex and Genesis

Codex connects to Genesis through the project `.codex/config.toml`. An
owner-operated Codex session gets the same Genesis MCP servers and tools a
Claude Code session gets (owner ruling); read tools run without a prompt and
anything that writes, sends, spends or spawns asks first. Its calls are
recorded as client `codex`. A Codex run Genesis starts unattended keeps a
restricted read floor. Codex is not yet a registered Genesis session: do not
register its transcript, create a charter for it, send its identifiers to
session tools, or add lifecycle hooks; that is a later phase. See
`.agents/skills/genesis-external-client/SKILL.md` when working through Codex.

## Working on a pull request branch

These rules apply to every PR branch, from a fork or from this repository, and
to agents working on a contributor's behalf. The merge gate reads a PR's
commit history, so a rewritten branch costs the PR its existing reviews and
exemptions.

- **Never rewrite a branch once it is pushed.** Do not rebase or amend it, do
  not squash or reset its pushed commits, and do not force-push. (The squash a
  maintainer applies at merge is separate, and so is work you have not pushed
  yet.) Fix review findings with new commits on top.
- **Do not delete or rename the branch while its pull request is open.**
  GitHub closes a pull request whose head branch is renamed, and a replacement
  pull request starts with none of the reviews.
- **Update the branch by merging `main` into it, by branch name.** On a fork,
  add this repository once as `upstream`
  (`git remote add upstream <this repository's URL>`), then
  `git fetch upstream && git merge upstream/main`. On a branch in this
  repository, `git fetch origin && git merge origin/main`. Never merge a raw
  commit id: the 40-character id lands in the merge commit's message, and on a
  branch in this repository the history secret scan reads it as a possible
  secret and keeps failing. If that has already happened, tell a maintainer,
  who can allowlist that finding; do not rewrite the branch to remove it.
- **Keep "Allow edits by maintainers" enabled** where GitHub offers it, so
  maintainers can push a fix or a merge of `main` to the branch.
- **Say what you knowingly built differently, and why.** In the pull request
  body, under a `## Known gaps` heading, list each point of the linked issue
  that the change does not build as written, with the reason, or write
  `None.`, only after checking the change against each point. A maintainer
  reads it before asking for changes.

## Deploy and working-tree boundary

The repository checkout you are working in is the tree the running server
deploys from. Do not mutate it in place.

- **Never edit tracked files in the main checkout directly.** Make changes on a
  branch in a git worktree and open a PR; the checkout is advanced only by a
  deploy, never by hand.
- **Deploy only through the scripts** — `scripts/update.sh` (full update),
  `scripts/deploy_code_only.sh` (locked code-only pull + restart), or
  `scripts/deploy_candidates` within the limits below. Do not run
  `git pull`, `git checkout <ref>`, `git reset`, or `pip install` against the
  checkout yourself: those bypass the deploy lock, the guardian pause, and the
  serving-commit record that the deploy path maintains.
- **Run `scripts/deploy_candidates` only as the session router allows**
  (`.claude/skills/genesis-development/SKILL.md`, "When a session is
  finished"): a build, rebuilder or multi-purpose session may add its own
  branch to the local `live` integration branch (`add`, then `rebuild`, then a
  restart) when its next item needs that code running, and drops it afterwards.
  A branch that changes a hook needs the owner's yes. A reviewer or validating
  session may run `rebuild`, `status` and `list` to deploy while the install is
  on `live`. Never build on `live` itself.

## Reading a merge record

A self-authored PR merges through the maintainer's admin bypass of GitHub's
approval rule (CLAUDE.md, "Code review after code changes"), so GitHub records
every such merge as a bypass. That record is expected and is not a skipped
review. Report GitHub's native review state as it is, never call a bot comment
an approval, and never judge a past merge's readiness from the bypass record or
from a merge-gate run that finished after the merge.

## Rebuilding a PR that was sent back

A `needs-rework` PR, or a `needs-architecture-session` PR whose owner decision
has since been posted as a rework spec, carries that spec in a maintainer
comment headed `## Rework spec` (and any design issue that comment names). An
audit or proposal without that heading is not a spec. A
`needs-architecture-session` PR with no posted spec has an undecided design: do
not build it. When you build a rework:

- **Before building, acknowledge the spec on the OLD PR** in one comment headed
  `## Rework acknowledgement`. Give the spec in your own words, the split you
  will build, and every question you need answered first. Open no PR, not even
  a draft, until it is posted. If it asks no questions, proceed once it is
  posted; otherwise wait for an answer on the old PR. On a Devin-built old PR,
  put `(aside)` on the first line and the heading under it, or the comment
  starts a paid Devin session. Post it with
  `gh api repos/<owner>/<repo>/issues/<N>/comments -F body=@<file>`;
  `gh pr comment` can be refused on a PR past its review limit.
- **Open NEW PRs** with fresh round counts. When the last one opens, close the
  old PR with a comment that maps every part of it, file by file, to the
  `file:line` in a
  replacement covering it (or says why that part is moot), and leave its labels
  on. Judge each part by the problem it solved, never by whether its code
  survived: covered means a replacement or `main` delivers that guarantee, moot
  means the problem itself is gone or the owner dropped it. If any part is
  neither, leave the old PR open and name that part on it.
  If the spec ends with a `Follow-up: <id>` line, copy that line into the body
  of the replacement that will merge into main LAST. A merge into any other
  base completes it too, so never put it on a PR that merges into another PR.
- **Follow the spec's split plan.** Each PR carries one concern and names the
  PRs it depends on. Open them in dependency order against main; a PR whose
  dependency has not merged waits as a branch, or opens against main too, built
  on that dependency's branch and naming it in the body (never with its base
  set to that branch: CI does not run there). Being a rework is not itself a
  reason to stay unsplit.
- **Size every PR in counted lines** (`python3 scripts/pr_shape.py --base origin/main`; the rule is in `.claude/docs/premise-check.md`, step 6).
  - Under 500 is the target.
  - From 500 to 1,000, add a `Shape:` line to the PR body saying why it cannot
    be smaller.
  - Over 1,000 needs the owner's approval: ask in the acknowledgement or the
    PR body; the owner decides before merge.

  Size a PR built on another PR's branch against that branch, not main: that
  is its own change. Until the earlier PR merges, a count against main includes
  both.

  This is a guideline: from 500 to 1,000, a stated, legitimate reason is enough.
- **Report against the spec** in each PR body:
  ```
  ## Rework
  Replaces: #N (spec: <link>; acknowledged: <link to your comment on the old PR>)
  Split: PR k of n (<the others>)
  Kept / deleted / reshaped as the spec asked: <one line each, or "as specified">
  Deviations: <each: what differs, and the complication that forced it> | none
  Questions answered: <each question the spec delegated or missed: the answer and why>
  ```
  Unforeseen complications are expected; unexplained deviations are not. Never
  settle a question the spec left open silently, and never in the most
  defensive direction without saying so. That is a design decision, and it
  belongs in this section.

Devin builds a rework the same way, as fresh PR(s) naming the old one, but never
closes the old PR: the closing session closes it after the same coverage check.

Full contract: `CLAUDE.md` ("Rework is a contract with two sides"),
`.claude/docs/premise-check.md` ("Handing a verdict to a builder"), and the
build-session skill ("Building a rework").

## Genesis skill path resolution

**Use the repository-relative path in the linked Genesis Capability Surface
for each skill. Never construct a path from the name.** The exporter indexes
TWO roots recursively, `.claude/skills/` (Tier 1) and `src/genesis/skills/`
(Tier 2), and a skill can sit at any depth under either, so no naming rule you
could infer holds across the whole inventory.

Two things the listing cannot tell you on its own:

- A name CAN exist under both roots — `voice-master` does today, with differing
  content. The inventory always means the Tier 1 copy: `.claude/skills/` wins a
  collision.
- Some skills are also linked under `.agents/skills/`. The inventory gives
  the path to the original instruction file.

This section used to carry a measured breakdown of which skills sit flat, which
nest, and which are Tier 2. The paths in the listing answer that directly now,
and a hand-maintained census of a generated artifact is a second source of truth
that can only go stale.

## Code Review Mandate (adversarial)

When reviewing a diff or PR (including automated PR review), review ADVERSARIALLY,
not to confirm:

- **Assume there are latent bugs and enumerate the CLASS.** For each concern, find
  EVERY instance, not one example — edge/boundary/sentinel/hierarchy/error cases,
  empty/None/zero/single-element inputs, rename/binary/unicode paths. A single
  spot-check is not a review. Do not confidence-filter to "no findings"; a
  precision-filtered "looks good" on a substantial change is false confidence.
- **READ the authoritative semantics before judging domain code** (cgroup/systemd,
  SQLite/WAL, async/cancellation, timezones, git plumbing, cryptography). Reason from
  the spec/source, not assumption — assumption is what produces serial defects.
- **Quote `file:line` for every finding**, state why it matters in THIS codebase, and
  rank by real severity: **P1** (bug/security/data-loss) · **P2** (wrong under edge
  conditions, missing handling) · **P3** (quality/nit). Generic advice ("validate
  input") without a specific code path is not P1.
- **Three kinds of finding are P1 whatever their size**, because the merge gate's
  always-fix floor reads the severity label (Codex P1, CodeRabbit Critical or Major, Devin
  severe), not what the finding is. The finding shows that the code:
  - **leaks:** the change exposes data that is actually private (personal data, a
    secret, a credential) to an audience beyond the one it is meant for, such as a
    commit, a PR, an issue, a public log or a published file;
  - **destroys:** it deletes or overwrites user data, or runs an irreversible operation
    nobody asked for, with no trash, backup or confirmation to recover from;
  - **fails open:** a check whose job is to stop data loss, credential exposure,
    deletion or an unreviewed merge lets the action through when it errors, times out or
    cannot read its input.

  Not every fail-open qualifies. A fail-open the code documents as deliberate (an
  advisory hook that must never wedge a session, for example) and a deliberate
  multi-step evasion of an accident-prevention guard are notes at most; the threat-model
  bullet below governs them.

  Put one line naming the kind, exactly `Kind: leak`, `Kind: destructive` or
  `Kind: fail-open`, as the first line of the finding's description: after your own
  severity header or badge, never ahead of it. The gate reads the label from the
  comment's first line, so a line ahead of the header hides the label.
  Other reviewers' labels for this level: CodeRabbit **Critical**, Devin **severe**
  (`REVIEW.md`).
- **Check the fix does not REMOVE constraints** (validation, guards, type enforcement)
  and does not break existing behavior; a finding whose "fix" regresses something is
  itself a finding. Verify claims against the code — a stated mechanism can be wrong
  even when the concern is real.
- **Historical/removed behavior quoted in comments is not a current bug.** A fix's
  comments and commit messages routinely *quote the old vulnerable pattern* to justify
  the change ("this closes the fail-open where `strict=False` let it through"; "NEL-safe:
  splits on `\n`, NOT `splitlines()`"). Before flagging a concern, confirm the pattern
  exists in the **current code** — grep the code, not the prose. A symbol or clause that
  appears ONLY inside a comment describing what was removed is a FALSE POSITIVE, not a
  P1/P2; flagging it re-opens a closed loop round after round.
- **Calibrate severity to the code's DECLARED threat model — do not harden low-stakes
  code ad infinitum.** Adversarial rigor above stays FULL for high-consequence surfaces
  (auth, credentials, financial, data-loss, external input, approval gates). But a
  guard/module often states its own scope — e.g. "accident-prevention on a single-author
  repo, not adversarial; a deliberate evader already has `python -c 'subprocess…'`,
  invisible to any string guard." Weigh findings against THAT model: a bypass that
  requires deliberate multi-step evasion of an *accident-prevention* layer is a **NOTE /
  P3**, not a P1. **Do not re-flag documented accepted-residue** — a form the code
  explicitly marks out-of-scope ("accepted residue", "outside the threat model") — as a
  new blocking finding round after round. When, after ~3 review→fix rounds on one change,
  the only new findings are adjacent evasion variants on such a surface, say so in the
  verdict ("remaining items are out-of-threat-model residue, not blocking") instead of
  continuing to enumerate: over-hardening code whose functionality doesn't warrant it is
  itself a review failure.
- **"The approach itself is wrong" is a legitimate review verdict — say it when the
  evidence supports it.** Rounds accumulate for two different reasons and the round
  count cannot tell them apart: a sound solution carrying defects converges, while a
  WRONG-SHAPED solution does not — each fix creates the surface for the next finding,
  so the loop reads like whack-a-mole while it is really a design error accruing
  interest. You are the only reviewer positioned to notice, because the author has
  three rounds of sunk cost and the read-model that produced the design.
  Three signals, none of which requires you to judge intent — all are visible in the
  diff and the review history:
  * findings CONCENTRATE in one file or one function rather than scattering;
  * a finding lands on a line THIS pull request itself added in an earlier round
    (the fix is generating its own bug supply);
  * the diff GROWS across rounds instead of shrinking.
  When two or more hold, say so plainly and name the alternative shape — delete the
  mechanism, move it one layer up, make the problem impossible rather than detected.
  A denylist defeated by a caller does not become correct by enumerating callers.
  Scope it honestly, because the opposite error is just as expensive: findings that
  SCATTER across a diff, each with a local fix, are ordinary defects in a sound
  design, and telling that author their architecture is wrong sends them hunting a
  problem that is not there. Absent the signals, review the code.
- **End with a verdict:** `Ready to merge: Yes | No | With fixes` + a one-line reason.

### Documentation is out of scope for review

Do not review CHANGELOG entries, release notes, README, or ordinary `docs/`
prose, and do not raise findings on them. They ship no behaviour: an imprecise
sentence in a changelog cannot break an install, while a review round spent on
one costs the same as a round spent on the code that can. Skip them and put the
whole budget on executable code.

This does NOT relax factual accuracy where prose makes a CHECKABLE claim about
behaviour — "restores the previous behaviour exactly", "defaults to off", a
config key or a path. If such a statement contradicts the diff it describes, that
is a code-adjacent defect and is still worth one line. The distinction is between
*wrong* and merely *improvable*: report the first, ignore the second.

<!-- BEGIN prose-review-scope (temporary; remove this block to restore full prose review) -->
### Prompts, skills and other prose: basic factual accuracy only

Markdown, agent and skill definitions, and other prose surfaces get a
FACTUAL-ACCURACY pass, not the adversarial enumeration above. Check that what the
text asserts matches the code it describes — a named file, function, flag,
default or command that does not exist, or a claim the diff contradicts. Stop
there.

Do not enumerate wording, structure, tone, completeness, redundancy, or
hypothetical misreadings by a future reader, and do not open a finding whose
remedy is a rewrite for clarity. Prose in this repository is deliberately long
and argumentative because it has to survive being read out of context by a fresh
session; density there is a feature, and reviewing it as if it were code produces
volume without defects.

Executable code is unaffected by this section — review it in full.
<!-- END prose-review-scope -->

## GitNexus — Code Intelligence (advisory)

When the preferred graph tools are unavailable or cover a different
revision, use a live provider attached to the target checkout or local
search. Ripwire's `explore` and `situational_awareness`, when exposed,
can orient a session and suggest tests for a diff. Confirm aliases,
dynamic imports and test callers in the actual tree. Claude-specific
discovery and pilot settings are in `.claude/docs/code-intelligence.md`.

This repo is indexed by GitNexus. The MCP tools (`impact`, `query`,
`context`, `explain`, `trace`, `detect_changes`) give call-graph, blast-radius,
and execution-flow answers that grep can't. Use them when they fit the
question — **none is a mandatory pre-edit gate** (see CLAUDE.md → Code
Intelligence for the tool-selection matrix; Serena is the live-symbol
default, GitNexus is snapshot-based. From the main checkout, run
`scripts/lib/code_intel_index.sh "$PWD" gitnexus fast` when freshness matters;
linked worktrees deliberately skip indexing, so use Serena for live branch truth).

Useful entry points:

| Tool/Resource | Use for |
|---|---|
| `impact({target, direction: "upstream"})` | multi-hop blast radius before large refactors |
| `query({search_query})` | find execution flows by concept |
| `context({name})` | callers/callees/flows for one symbol |
| `detect_changes({scope: "compare", base_ref: "main"})` | regression-scope check on a branch |
| `gitnexus://repo/GENesis-AGI/processes` | all indexed execution flows |

GitNexus doc/skill injection is disabled at the source via the committed
`.gitnexusrc` (`skipAgentsMd` + `skipSkills`) — this file is hand-curated;
`surplus/jobs/gitnexus.py` strips any marker block an rc-unaware GitNexus
version re-injects.

<!-- genesis:skills:start -->

Look up individual skills and MCP tools in the [Genesis Capability Surface](docs/reference/capability-surface.md).
Use the listed skill paths relative to the repository root.

<!-- genesis:skills:end -->
