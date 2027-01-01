# Working on Genesis from Antigravity

Read [CLAUDE.md](CLAUDE.md) in full before acting. Check for missing parts
if startup supplied only some of it. Use the [Antigravity tool map](.agents/skills/genesis-external-client/references/antigravity-tools.md)
for Claude Code tool names throughout Genesis instructions.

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

## Choose the workflow

Read the assigned skill's SKILL.md before starting the work.

- Shape the change with [spec-session](.claude/skills/spec-session/SKILL.md).
- Implement it with [build-session](.claude/skills/build-session/SKILL.md).
  A rebuilder also reads [revive-pr](.claude/skills/revive-pr/SKILL.md).
- Reviewers use [closing-session](.claude/skills/closing-session/SKILL.md).
  Post-merge validation uses [validating-merges](.claude/skills/validating-merges/SKILL.md).
- In a multi-purpose session, load the skill for the task in hand. A skill's
  presence grants no authority to review, publish, merge or deploy.

Use the exact paths in the [capability inventory](docs/reference/capability-surface.md)
for other skills. Read [AGENTS.md](AGENTS.md) for shared branch, rework and
review rules. Its Codex launcher and registration instructions are client-specific.

## Work in a linked worktree

Start terminal work in a linked worktree. The primary checkout serves the
running install. Commands starting there are blocked, and its tracked files
must never be edited in place. Use current `origin/main` for independent work
or the dependency branch for stacked work. Open PRs against `main`. Update
published branches by merging `main` by name. Never rewrite published history.

Activate the install's virtual environment and run targeted tests with
`PYTHONPATH="$PWD/src" pytest <file> -v`. Run `ruff check .` from the worktree.
Keep large temporary files under `~/tmp/`. Deploy only through the authorized
Genesis scripts. Never start the server with `nohup` or a bare `python -m genesis serve`.

## Respect the active client boundary

Only use session context supplied by Genesis for this conversation. Never
invent an ID or register a session by hand. If a guard stops an action,
report the reason and stop that action. Do not retry it through another tool.
Protected Genesis calls, including ledger writes, remain unavailable. Use
`update_steps` for local progress and a permitted handoff for continuity.
See [harness parity](docs/reference/harness-parity.md) for activation,
launch restrictions and gaps.
