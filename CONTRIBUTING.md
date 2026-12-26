# Contributing to Genesis

Thanks for your interest in Genesis. This guide covers everything you need to get started.

## Quick start

Genesis runs inside an Incus container. The fastest way to get a dev environment:

```bash
# On a fresh Linux VM (Ubuntu 22.04+, Debian 13+)
git clone https://github.com/WingedGuardian/GENesis-AGI.git ~/genesis-setup
cd ~/genesis-setup
./scripts/host-setup.sh

# Inside the container
incus exec genesis --user 1000 --env HOME=/home/ubuntu -- bash
cd ~/genesis
source .venv/bin/activate
```

## Development workflow

```bash
# Activate the venv (required for all Python work)
source ~/genesis/.venv/bin/activate

# Lint
ruff check .

# Run tests
pytest -v

# Both (run before every commit)
ruff check . && pytest -v
```

## Making changes

### Two contribution paths

**For bug fixes while running Genesis** — use the pipeline. Genesis detects `fix:` commits and offers to contribute them upstream. Just accept. The pipeline auto-creates your fork, sanitizes the diff (stripping personal paths, secrets, PII), and opens the PR against `main`. See [`.claude/docs/your-genesis.md`](.claude/docs/your-genesis.md).

**For features or larger changes** — use the standard open-source flow below.

### Avoiding install-specific data

Genesis scans contributions for machine-specific details so nothing personal
reaches the public repo. Two things keep your PRs clean:

- **Use RFC 5737 ranges for example IPs** — `192.0.2.0/24`, `198.51.100.0/24`,
  `203.0.113.0/24` (and `2001:db8::/32` for IPv6). These are reserved for
  documentation and are never flagged. Real private-range addresses (any
  `10.x`, `172.16–31.x`, `192.168.x`, `100.64–127.x`, or `fc00::/7` ULA) trigger
  a **non-blocking CI warning** so you can swap them — they won't block your PR,
  but please use the doc ranges.
- **Keep home paths generic** — write `/home/<user>/…` or `~/…`, not a real
  username. Absolute `/home/<user>/genesis` and CC project-dir slugs are flagged.

Install-specific *exact* values (private hostnames, repo names, account IDs) are
matched only from a per-install fingerprint file and a private CI secret — never
from anything tracked in this repo — so forks and outside contributors are never
gated on values they can't know.

### Standard flow (features, larger changes)

1. **Open an issue or Discussion first** — describe what you want to change and why.
   This lets us confirm it fits the project direction before you write code.
   Skip this for typo fixes or small doc corrections. If you are picking up an
   existing issue, check [What to work on](#what-to-work-on) first, and look for
   an open PR that already links it, so two people don't build the same thing.
   The feature-request form
   asks nine premise questions. Items 1 to 5 describe the problem and every
   issue owes them: what you observed, what should happen and where that is
   stated, what it costs, what you searched, and what a fix must do and must
   not do. Items 6 to 9 describe your change; they can wait for the PR, but if
   you write any of them, write all four. `n/a — <reason>` is an answer; a bare
   `n/a` is not.
2. **Fork the repo** and clone your fork
3. **Create a branch**: `git checkout -b <scope>/<description>` (e.g., `feat/memory-recall-timeout`)
4. **Make your changes** — do only what the issue asks; anything beyond it goes
   in its own issue first. Keep each source file around 600 lines, 1,000 at most
   (a per-file rule; the PR size rule is under [Size and lanes](#size-and-lanes)).
5. **Run lint + tests**: `ruff check . && pytest -v`
6. **Commit** with a conventional prefix: `feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`
7. **Open a PR** against `main` and fill in the PR template completely. Its
   "Testing" section holds the commands you actually ran and their output. An
   empty `Closes #` links nothing, so the automated linked-issue review and the
   maintainer's delivery check have nothing to read. Link the issue:
   - `Closes #123` (or `Fixes`/`Resolves #123`) **only when the PR meets the
     issue's whole acceptance**. A closing keyword makes GitHub close the issue
     when the PR merges to the default branch.
   - Otherwise `Refs #123` or `Part of #123`: for a tracking issue, a partial
     fix, an issue that still needs a check on a running install, or required
     tests you could not run. With `Refs`, ask in the PR for a Codex review (see
     [Automated reviewers](#automated-reviewers)).

   **Stacked PRs are not supported yet.** Open each PR against `main` only
   after the PR it builds on has merged. A PR based on another branch gets no
   CI, and the merge gate blocks a non-`main` base. GitHub's native stacked
   PRs are pending a separate decision.

PRs without a prior issue or discussion may be closed if the change wasn't
discussed first. All PRs require a maintainer review before merging.

Before reviewing the code, a maintainer checks that the PR does what its linked
issue asks: each point of the issue's acceptance, the fix it warned against,
and any "fixed" claim against the diff. The result is posted as a comment on
the PR, so if a point is read as missing you will see which one and why.

A PR may be closed or sent back on design grounds even when its code is correct
and CI is green. The merge gate checks how a PR is put together; a maintainer
decides whether the change belongs.

### While your PR is open

- **Keep your branch current by merging `main` into it.** Once a branch is
  pushed, don't rebase or force-push: that rewrites commits reviewers have
  already seen, and merging `main` also drops copied commits out of the diff.
  Merge by branch name (`git merge upstream/main`), not by commit id
  ([AGENTS.md](AGENTS.md) says why). Where GitHub offers it, keep
  "Allow edits by maintainers" enabled, so a maintainer can push a fix or a
  merge of `main` to your branch.
- **One concern per PR.** No unrelated edits riding along.
- **Keep about 5 to 8 PRs open at a time.** That applies to AI agents working
  on your behalf too.
- **Answer each bot finding in its own thread** and push a real fix. Small
  findings may be split into a follow-up issue instead of growing the PR.
- **Don't post `@coderabbitai review`.** CodeRabbit already re-reviews every push.
- **Reworks:** a PR sent back comes with a written spec. Acknowledge it on the
  old PR, then open the replacement with `Replaces: #N` in its body.
- **Reviews of other people's PRs are welcome** when they say what was checked
  and how. A bare "checked" or "LGTM" is not a review.
- **AI-assisted contributions are welcome.** The person submitting is
  accountable for the PR, and the agent must read the issue and its maintainer
  comments before writing code.
- A PR with no activity for 30 days gets a `stale` label. Nothing is closed
  automatically, and any new commit or comment removes the label.

### Changes that need a maintainer decision first

Open a Discussion, or comment on the issue, and wait for a maintainer before
writing code that touches:

- hooks (`scripts/hooks/`, `.claude/hooks/`), the merge gate, or `.github/`;
- `.claude/skills/` or `CLAUDE.md`;
- anything that deletes or recreates runtime state.

PRs touching the hook and merge-gate scripts and their config get the
`gate-surface` label and a shorter review budget (see [Rounds](#rounds)).
`.github/` changes are in the critical lane but are not `gate-surface`. For
gate changes, and for any issue labelled `needs-genesis-instance`, install and
run Genesis first (see [Quick start](#quick-start)).

## How review and merging work here

You don't need to run any of this yourself. This is what happens to your PR, so
you know what you're looking at.

### Which checks are yours

- **Yours to make green:** the CI jobs, including `test`, `lint`,
  `leak-detector`, `collected-floor` and `skip-floor`. If a red one is not
  caused by your change, say so on the PR.
- **The merge gate:** `genesis-merge-gate`. The `merge-gate-run` job behind it
  never turns red on a block, and often shows as cancelled when a newer run
  replaces it; ignore it. Red on `genesis-merge-gate` usually means a review is
  pending. Read its
  report: a finding or a red CI job on your diff is yours to fix; a missing
  review is a maintainer's to request. You don't need to ask for the gate to be
  "refreshed".
- Adding a skipped test, or dropping a collected one, needs a
  `Skip-added: <test file or id>: <reason>` or `Collected-drop: <reason>` line
  in the PR body.

### Automated reviewers

- **Codex:** for an outside PR, a maintainer requests the Codex review. It
  starts automatically only when your PR closes an open `good first issue` or
  `first-timers-only` issue assigned to you. Codex does not re-review later
  pushes by itself, so after you push a fix a maintainer requests a fresh
  review. If your PR uses `Refs`, or you need a re-review, ask in the PR.
- **CodeRabbit** reviews on its own and re-reviews each push. **Devin** may
  review too.
- A maintainer also posts a structural review, and the check that the PR
  delivers what its linked issue asked for.

### What blocks a merge

- A Codex review must cover the head commit being merged. A push that changes
  more than a trivial amount needs a fresh review.
- **Always-fix floor:** any unresolved Codex **P1**, CodeRabbit **Critical or
  Major**, or Devin **severe bug / critical security** finding on a file in your
  PR blocks the merge, whatever the change (under the default setting,
  documentation files excepted).
- Below the floor, findings are scored, and how much a PR can carry depends on
  its lane (below). Findings on files your PR doesn't change don't count, and
  under the default setting findings on documentation files don't either.

### How a finding is cleared

1. Fix it with a real commit, and reply in the bot's thread saying what you
   changed.
2. For a floor finding, a **maintainer** then replies on a line starting
   `Fixed in <sha>`, citing a commit in your PR that touches the finding's file.
   Your own reply helps the reviewer but does not clear it.
3. A below-floor finding is cleared by a maintainer's reply, which may point to
   a follow-up issue instead of a change in your PR.

### Size and lanes

- Size is measured in **counted lines**, not raw additions: tests, prose,
  comments and blank lines don't count. Run
  `python3 scripts/pr_shape.py --base upstream/main` to see yours, where
  `upstream` is the remote pointing at this repository (in a fork, `origin` is
  your fork).
- Under 500 is the target. 500 to 1,000 needs a `Shape:` line in the PR body
  saying why it can't be smaller. Over 1,000 needs maintainer approval.
- The lane is worked out from your diff. It sets how many below-floor findings
  a change can carry. Codex P2 and Devin non-severe findings weigh the same:
  two block a **critical** change (hooks, `.github/`, CI scripts, API and
  migration paths, among others), four block **ordinary** code, and six block a
  change that is only **prose and tests**.

### Rounds

A round is a head commit that drew review findings. A PR normally settles
within four; a `gate-surface` PR within two. After that the choice is to merge
with the remaining issues accepted and tracked, or to send it back for rework.

### Maintainer-only lines

Override lines (special `#` comments) and scheduled-review markers are used only
by maintainers. Posting one in a PR body or comment does nothing, and makes a PR
look like it is trying to skip review.

## Commit conventions

```
feat(memory): add semantic deduplication to recall
fix(dashboard): uptime counter timezone offset
refactor(routing): extract fallback chain logic
docs: update install instructions for Debian 13
test(guardian): add probe timeout coverage
chore: pin wsproto dependency
```

Keep the subject line under 72 characters. Scope is optional but helpful.

## Code style

- **Python 3.12** — use modern syntax (type unions with `|`, etc.)
- **Ruff** for linting and formatting — config is in `pyproject.toml`
- **No unnecessary abstractions** — three similar lines > a premature helper
- **Catch specific exceptions** before generic `except Exception`
- **Log at appropriate levels** — ERROR for operational failures, DEBUG for tracing

## Architecture

The architecture docs in [`docs/architecture/`](docs/architecture/) are the primary reference:

- [`genesis-v3-vision.md`](docs/architecture/genesis-v3-vision.md) — Core philosophy
- [`genesis-v3-autonomous-behavior-design.md`](docs/architecture/genesis-v3-autonomous-behavior-design.md) — Primary design reference
- [`genesis-v3-build-phases.md`](docs/architecture/genesis-v3-build-phases.md) — Build plan and phase history

## What to work on

Build only issues that invite you:

- [`good first issue`](https://github.com/WingedGuardian/GENesis-AGI/labels/good%20first%20issue)
  and `first-timers-only` are scoped for new contributors. A `first-timers-only`
  issue is reserved for someone making their first contribution here. If you
  have contributed before, please leave those for newcomers; a PR you have
  already opened on one is still reviewed on its merits, not closed for it.
- [`help wanted`](https://github.com/WingedGuardian/GENesis-AGI/labels/help%20wanted)
  is open for community contribution.
- `needs-genesis-instance` is open to contributors running Genesis: install it
  (see [Quick start](#quick-start)) and reproduce and validate the change on
  your install. Other invited issues can generally start from a clone.

Issues labelled `maintainers-only`, `blocked`, `proposal`, `premises-missing`,
`needs-architecture-session` or `parked` are not open to outside contributors
yet: they are waiting on a maintainer decision. Respect any issue that says it is
reserved, or asks for no PR. For any other issue, propose your design in a
comment and wait for a maintainer before opening a PR.

- Each issue carries an **`area:*`** label (memory, dashboard, runtime, guardian,
  autonomy, channels, knowledge, eval) so you can find work in a domain you know.
- Check [Discussions](https://github.com/WingedGuardian/GENesis-AGI/discussions) for ideas and design conversations

## Questions?

Open a [Discussion](https://github.com/WingedGuardian/GENesis-AGI/discussions) — that's the best place for questions, ideas, and design conversations. Issues are for bugs and concrete feature requests.
