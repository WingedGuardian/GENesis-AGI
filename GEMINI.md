# Working on Genesis from Antigravity

Read [CLAUDE.md](CLAUDE.md) for Genesis architecture, memory, services, and
project rules. Read the [Genesis development skill](.claude/skills/genesis-development/SKILL.md)
before changing the project.

## Genesis tools

In a trusted workspace, use `agy --no-server` for a dedicated local session.
The [harness guide](docs/reference/harness-parity.md) explains owner reads,
the restricted health and memory profile, and account-wide permissions.
Genesis blocks calls requiring approval even in always-proceed mode.
Do not register this session, create a charter or pass its identifiers to
session tools.

## Checkout and deployment

- Treat the primary checkout (normally `~/genesis`) as the running install.
  Never hand-edit its tracked files.
- Create a linked worktree from current `origin/main` before making changes.
  Open Antigravity in that worktree for terminal work, and submit changes
  through a pull request.
- Deploy only when authorized, using `scripts/deploy_code_only.sh` from the
  primary checkout. Never start Genesis with `nohup` or a bare
  `python -m genesis serve`.

## Development checks

- From the worktree, activate `~/genesis/.venv` and run `ruff check .`.
- Run targeted tests with `PYTHONPATH="$PWD/src" pytest <file> -v`.
  Use `gh pr checks <PR>` for the full suite.
- Put large temporary files in `~/tmp/`. Keep them out of `/tmp/` and
  `~/.genesis/cc-tmp/`.

## Session workflows

Read [spec-session](.claude/skills/spec-session/SKILL.md) to shape a change,
[build-session](.claude/skills/build-session/SKILL.md) to implement and open
its PR, or [closing-session](.claude/skills/closing-session/SKILL.md) to
drive an open PR through review.
