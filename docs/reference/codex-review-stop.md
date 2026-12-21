# Codex commit review, budgets and handoff

The project `.codex/config.toml` wires a local CLI `PreToolUse` shell hook. It
reuses Genesis's review-request and commit-budget decisions. By default the
review hook checks budgets. Owner-attended review and multipurpose sessions
can also enable the shared staged-review, depth and reflection checks.

This adapter cannot obtain approval. On Codex CLI 0.159.2, a hook returning
`ask`, malformed JSON, or an uncaught exception was measured to permit execution.
This adapter emits no approval JSON: denial is exit code 2. Its shell launcher
requires an explicit allow result and converts missing/malformed results and
evaluator/import failures into exit 2, with an outer configuration
fallback if the script cannot launch. This does not guarantee denial when the
outer hook command itself cannot start or is killed.

## Opt in for one foreground session

Use the qualified local Codex 0.177.4 CLI or app-server with a trusted project
and hooks enabled. Update the primary checkout through the normal deploy path,
sync the Git hooks (`bash scripts/hooks/sync-hooks.sh`), and inspect and trust
the updated project hook in Codex. When launching from a linked worktree,
check that its tracked `.codex` directory is present. In the pinned clients
a linked fixture without that directory discovered no project hook. Verify
that the active hook list includes the trusted primary checkout's updated
review declaration before relying on the flag. An absent or untrusted hook
cannot enforce the opt-in. Start a fresh process with the flag set only for
that process.

```bash
GENESIS_CODEX_COMMIT_REVIEW=1 codex
```

Use the same launch environment on the app-server process. A setting on the
individual Git command cannot enable the hook. To roll back, start a new
process with the flag and any custom pins unset. An empty flag or a value
other than `1` refuses protected commits. The dedicated validator profile is
unchanged. Dispatched jobs and builder slots cannot use this foreground mode.

Run the updated primary checkout's `scripts/review_state.py` from the target
worktree for both `evidence-path` and `mark`. After staging and completing
the required independent review, use strict marking. Substitute the absolute
primary checkout path for `$PRIMARY` and the canonical worktree for the
example directory.

```bash
GENESIS_REQUIRE_REVIEW_EPOCH=1 python3 "$PRIMARY/scripts/review_state.py" mark
git -C /absolute/worktree commit -m "Reviewed change"
```

Keep exclusive use of the worktree from staging until Git finishes. The
hook checks the index before execution. Another process can still change
it after the check returns. Use separate worktrees for concurrent writers.
If the index changes, inspect it again, repeat review and mark it again.

The opt-in accepts a standalone commit of the reviewed index. Stage files
separately. Automatic staging (`-a`), interactive selection, paths, path
lists, abbreviated options and unknown forms are refused. Use literal
arguments such as `-m 'message'` or `-F /path/to/message` for messages.
Use a file for complex shell text. Normal metadata options such as
`--amend --no-edit` and `--allow-empty --cleanup=verbatim -F file` work.
The shared checker's fallback for content-selecting commits remains
available to ordinary Claude Code sessions.

The active adapter verifies the selected worktree's file-backed HEAD reflog
and executable Git post-commit hook before each commit, including commits
exempt from staged review. The managed hook and its installed helper must
match the primary checkout. A linked launch with separately stored Git
metadata is unsupported when Git cannot identify the primary checkout.
The shared checker must explicitly allow each activated commit. The project
launcher also requires the active adapter's completion signal along with a
successful exit. A missing or silent adapter, a broken review-state
dependency and an unreadable staged diff stop the action. Strict marking
requires successful reads of both the raw Git diff and the full patch.
The outer timeout is 60 seconds in
both modes to leave the shared request evaluator its 45-second budget.
There is no fallback to budget-only enforcement.

For a custom hook, first inspect the hook and forwarding chain. Observe it
retire a disposable worktree's review marker after a successful test commit
and preserve it after a rejected one. Have the owner verify the effective
absolute path reported by `git rev-parse --path-format=absolute --git-path hooks/post-commit`
and the SHA-256 of those tested bytes. Supply that fixed pair at launch as
`GENESIS_CODEX_POST_COMMIT_PATH` and `GENESIS_CODEX_POST_COMMIT_SHA256`
along with the opt-in. Do not compute a new pin automatically on launch.
Requalify after any change in the forwarding chain. The pin checks only the
entrypoint. It cannot observe a later change to a custom hook's dependencies.

## Budget-only compatibility

Verified with local CLI 0.159.2; re-run the probes for another version before
claiming support. Use a local CLI with hooks enabled. Trust this project's configuration and
inspect/approve its hook through the client's hook-trust flow. Start a new
session after updating. Disabled, untrusted or unsupported hooks supply no
protection. This is not an assertion about hosted/cloud orchestration.

Codex CLI 0.159.2 takes linked-worktree hook declarations from the primary
checkout, replacing worktree-local declarations. Updating only a linked worktree
does not activate a new hook. After landing, update the primary checkout and
trust its hook before starting another session. The command then resolves scripts
from the current git checkout; reconcile old branches before relying on their
policy. A worktree on a branch from before the fd-3 deny signal runs the new
config with its old launcher, so each denial there also prints "review guard
failed (exit 2)" under the real reason until the branch is rebased; it still
denies. No Genesis server restart is needed. This behavior was checked against
the [configuration loader](https://github.com/openai/codex/blob/main/codex-rs/config/src/loader/mod.rs)
and reproduced with harmless CLI probes: regular-checkout configuration blocked
an exhausted request, while declarations present only in a linked worktree did not.

## Shared guards in ordinary Codex sessions

The repository exposes the canonical development and review skills through
`.agents/skills/`. See the development guidance in `genesis-external-client`
for role handoffs and the supported action paths.

The ordinary project hook on Codex 0.173.0 calls the shared shell guards for
destructive commands, protected paths, secrets, repository routing, worktree
operations, push and merge, builder permissions, issue creation, and local
test and process safety. Shell advisories cover pre-push privacy review,
oversized reads, trash, and PR closure. The hook uses the primary checkout's
guard code and judges the tool's effective working directory.
For `apply_patch`, it checks every target with the shared tracked-file and
secrets guards before Codex applies the patch. For Bash, it compares the primary
checkout before and after the command and reports changes to tracked files.
The shell report is advisory, including when the command returns a nonzero
status. Trust both the pre-tool and post-tool hooks for this report.

Trust the project hook through Codex's hook-trust flow. A guard's ask or denial
stops the action and carries the guard's reason. For a publish that requires
approval, wait for the remaining checks and include any privacy advisory when
handing the command to the owner. A hard denial takes precedence.
An individual guard crash or timeout produces a warning. Other guards can still
stop the action, and valid advisories reach Codex. If the dispatcher cannot load
or cannot run the full set of checks within its overall deadline, Codex stops
the action. Native
coverage uses 0.177.4, whose hook payload reports the tool's effective working
directory.

The supervised validator launcher continues to supply its existing profile.
Codex branch-review enforcement and the native outgoing-history scan have
their own integration work in #3864 and #4114.

## Protected actions and limits

The existing request guard recognizes shell review requests; the shared parser
recognizes `git commit`. Public-repository scope, no-open-PR exemptions, standing
limits and gate-surface marked confirmation remain the shared evaluator's rules.
The adapter does not define another counter or policy. Unrelated read-only shell
commands perform no cloud budget lookup.

The shared evaluator re-reads the PR head, reviews, comments and commit graph.
An unrelated comment added, edited or removed between reads does not stop an
action when both complete policy results are successful and identical. This
comparison includes findings, reflection keys, marks and reviewer attribution,
not just the approval decision. Different or unknown results still stop; an
exhausted budget still requires approval. Existing pagination and bounded
read-failure recovery remain; this adds no lookup or action retry.

Guarded actions must be standalone, unwrapped commands. Compounds, prior `cd`,
`pushd`, `env -C`, command-scoped assignments and other wrappers are refused.
For commits, use exactly `git -C /absolute/canonical/path commit …`: one literal,
absolute `-C` directory that is already its own real path (no symlink, no `..`, no
process-relative path such as `/proc/self/cwd`). The payload directory alone, repeated
`-C` and other global Git options are unsupported. For review requests, use one
literal PR number with `--repo github.com/OWNER/REPO`, or one literal github.com PR
URL; a host-less `OWNER/REPO` would resolve against gh's configured default host.
Inherited `GH_REPO`, `GIT_DIR`,
`GIT_WORK_TREE` and `GIT_COMMON_DIR` are refused before either budget lookup.

Help and positively identified dry-run modes bypass budget lookup. Option values
(message text, body files and pathspecs) cannot supply that exemption. Git's
`--no-dry-run` cancels an earlier `--dry-run`, including after the optional
attached signing key of `--gpg-sign`/`-S`; unknown option arity keeps the action
guarded. Some read-only forms can consequently remain conservatively blocked.
The default budget-only path adds no review-current marker, depth, push or merge gates.

This is accident prevention for recognized shell actions. It does not inspect
arbitrary Python programs, binaries or scripts that perform actions internally,
arbitrary MCP calls, or later `write_stdin` input. Deliberate hook disabling is
also outside its protection claim. It is not a universal enforcement boundary.

## Worktree marker freshness

New review markers can record the worktree HEAD and file-backed reflog identity.
The mark command samples the identity before reading review evidence and
checks it again before and after publishing the marker. Updated writers
take a per-worktree lock during publication and replace the complete file
atomically. A busy lock, a changed identity, or retirement detected during
publication makes marking fail. Check the worktree and the staged diff
before marking again. Sync the managed hooks along with the writer. The
updated post-commit helper cancels the worktree's pending publication
before retiring the marker, including when commit succeeds just before
replacement. Older helpers cannot cancel that pending file. A later
cleanup can still require a fresh mark.

With `GENESIS_REQUIRE_REVIEW_EPOCH=1`,
marker reads require that identity to still match. A stale or unbound marker
cannot clear a review requirement in this mode, even if it is still on disk
after a successful commit. The strict reader uses the selected worktree's
marker and treats unreadable, malformed or larger-than-1-MiB records as
invalid. Strict marking requires a usable reflog. Ordinary marking can still
proceed if the identity stays unavailable throughout. Both writers refuse
when availability changes during marking.

Failures before replacement leave the previous file alone unless Git retires
it. If confirmation fails after replacement, the writer replaces its own
unconfirmed marker with an empty object to prevent legacy fallback. A newer
mark is left alone. Readers do not wait for confirmation, so wait for `mark`
to succeed before committing. If storage errors prevent retirement, check the
worktree and re-mark before using it. Neither reader's lookup policy changes.

The reflog fingerprint uses a 4 KiB tail. Strict mode validates the complete
final reflog record up to 1 MiB, including its terminating newline.

The read-only hook verifier resolves the effective `post-commit` with Git
and compares the executable file to a trusted SHA-256 fingerprint. That
checks the selected entrypoint at the time of the read. A custom hook also
needs an observed callback run before activation. Hook sync can succeed
while Git selects a different directory through `core.hooksPath`.

Git reports an unsuccessful cleanup. The strict reader protects subsequent
review decisions even if the marker survives.

## Handoff

A block is one of two kinds, and its message says which.

- **Rewrite and run again.** The guard could not read or scope the command: an
  action chained to another step, a heredoc or quoting it cannot parse, an
  unsupported git global option. Rewrite the command as the message says and run
  it again. The rewritten command is checked in full, budget included, so this is
  not a way around a stop.
- **Stop and hand off.** A review-budget or approval boundary, unreadable
  evidence, or a guard failure ("review guard unavailable", "review guard
  failed"). Stop and present the reason to the user.

After a stop, earlier “continue” does not authorize another action. Do not add a sigil, persist an approval file,
disable hooks, or retry through another tool. The user may choose merge with
accepted issues, rework, or further work in a client with a supported fresh native
approval boundary. That client's decision cannot become a reusable Codex receipt.

Codex remains external: this action hook does not register a transcript/session,
create a charter, or add Genesis lifecycle management.

## Git-side review marker cleanup

The managed Git post-commit hook retires the committed worktree's local
review marker after Git reports success, including a same-object amend.
Rejected commits leave the marker in place. When a legacy global marker
may exist, the hook leaves an empty worktree marker so the legacy reader
cannot fall back to the global one. The next review replaces the empty
marker.

Hook sync installs the cleanup helper before publishing the managed
post-commit hook. If that helper fails to install, sync preserves any
installed post-commit, attempts the independent hooks, and reports an
incomplete install. It preserves user-modified hooks. With a custom Git
hook path, cleanup runs only if Git executes the managed hook or the
selected custom hook forwards to it. The helper requires Git to confirm
the worktree root. Worktrees
whose names end in whitespace need a fresh review after upgrading because
their markers now use the exact path. A cleanup warning means Git finished
the commit, but marker retirement could not be confirmed. Check hook sync,
Git worktree access, and the review marker directory under the user's home.

## Interaction with the review-gate series

The adapter intentionally consumes private budget helpers in `git_push_guard`
and `review_enforcement_commit` rather than extracting another policy layer.
Changes to those helpers must run the adapter's integration tests too.

Reviewer identities, round counting and reflection policy remain in the
shared implementation. The opt-in enforces commit-time reflection through
that checker. It adds no edit-time reflection gate. Separate CI checks cover
merge eligibility.
Issue #2166 remains open for cross-agent approval and broader enforcement.

### Shared commit-review adapter

The isolated native fixture invokes `codex_review_stop.py --shared-commit-review`
with a trusted PreToolUse hook and `onFailure = "block"`. The project opt-in
uses `--active-commit-review` to add target qualification and strict reads.
The no-argument launcher retains the budget-only path.

For one validated commit with a canonical absolute `git -C` target, the
adapter runs the shared commit checker once. The checker decides whether
staged review and depth are sufficient, whether the round owes a reflection,
and whether owner approval is needed. The existing command and target limits
still apply. A valid terminal-round reflection can proceed under the shared
decision. Review-request budgets keep their existing route.

A shared approval request becomes a Codex refusal with the owner's decision
still owed. Transport failures also refuse. The shared checker's deliberate
allowances with advisories remain visible as native hook context.

## Verification

Run the `test_codex_review_stop.py`, `test_codex_commit_activation.py` and
`test_codex_commit_review.py` suites in `tests/test_hooks` plus the shared request
and budget suites. Before trusting another CLI version, use harmless fake git/gh
executables, fixture PR evidence and the actual hook in an isolated directory.
A below-budget control must execute; exhausted-budget and evaluator-failure
cases must not. Observe command execution events and fake action receipts,
not the model's final answer or CLI exit status. Repeat E2E after final review
changes and on the merged checkout. The native activation suite executes
Git only in disposable fixture worktrees. Never trigger a live review for the probe.

Contract: [official OpenAI hooks documentation](https://learn.chatgpt.com/docs/hooks),
checked 2026-09-30. Local tool coverage and unsupported `ask` are explicit.

Option semantics: [Git commit](https://git-scm.com/docs/git-commit) and
[GitHub CLI comment](https://cli.github.com/manual/gh_pr_comment), checked
2026-10-01. Mode ordering is additionally measured against the installed Git.
