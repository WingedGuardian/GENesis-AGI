# Working on Genesis from Antigravity

Read [CLAUDE.md](CLAUDE.md) for Genesis architecture, memory, services, and
project rules. Read the [Genesis development skill](.claude/skills/genesis-development/SKILL.md)
before changing the project.

## Checkout and deployment

- Treat the primary checkout (normally `~/genesis`) as the running install.
  Never hand-edit its tracked files.
- Create a linked worktree from current `origin/main` before making changes.
  Open Antigravity in that worktree for terminal work, and submit changes
  through a pull request.
- Deploy only when authorized, using `scripts/deploy_code_only.sh` from the
  primary checkout. Never start Genesis with `nohup` or a bare
  `python -m genesis serve`.

## Pull request branches

Follow [AGENTS.md](AGENTS.md), "Working on a pull request branch": never
rebase, amend or force-push a pushed branch, and update it by merging `main`
by branch name.

## Development checks

- From the worktree, activate `~/genesis/.venv` and run `ruff check .`.
- Run targeted tests with `PYTHONPATH="$PWD/src" pytest <file> -v`.
  Use `gh pr checks <PR>` for the full suite.
- Put large temporary files in `~/tmp/`. Keep them out of `/tmp/` and
  `~/.genesis/cc-tmp/`.

## Session workflows

Build, rebuilder and multi-purpose sessions doing build work finish the item
with an open PR and its author handoff. Continue the next item. Use the
Genesis development skill’s "When a session is finished" rule for dependencies.
Try safe local options first. Only pursue a necessary merge on owner direction.

Read [spec-session](.claude/skills/spec-session/SKILL.md) to shape a change,
[build-session](.claude/skills/build-session/SKILL.md) to implement and open
its PR, or [closing-session](.claude/skills/closing-session/SKILL.md) to
drive an open PR through review.
