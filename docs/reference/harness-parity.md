# Genesis harness parity

This table describes the repository configuration for attended development.
Update it as each client gains support. Local settings, client permissions and
the working directory can affect which tools and instructions a session gets.

| Capability | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| Project instructions | Native [CLAUDE.md](../../CLAUDE.md) | [AGENTS.md](../../AGENTS.md) routes to CLAUDE.md | [GEMINI.md](../../GEMINI.md) routes to CLAUDE.md. Eligible startup also injects screened sections |
| Session assignment and completion | [Development router](../../.claude/skills/genesis-development/SKILL.md) | Same assignment and finish rules in AGENTS.md | Same rules in both entry files |
| Skill and tool discovery | Native skills and MCP | Linked workflows and portable inventory | Linked workflows, supplemental imports and [tool map](../../.agents/skills/genesis-external-client/references/antigravity-tools.md) |
| [Managed versions](harness-version-pins.md) | [Claude Code pin](../../scripts/lib/cc_version.sh) | Verified Linux x64 executable pair with startup checks disabled | Optional verified Linux x64 release with automatic updates disabled |
| Genesis MCP | Health, memory, outreach and recon | Same four servers for the owner, with client attribution and per-tool approvals | Requires workspace activation. Qualified owner reads only, restricted profile for ambiguous launches |
| Checkout and secret guards | Shared repository hooks | [Shared guards](../../scripts/codex_shared_guards.py) and post-shell reporting | [Shared guards](../../scripts/hooks/antigravity_guard.py) and post-shell reporting. Commands starting in the primary checkout remain blocked |
| Commit review by default | Staged review, depth, reflection and review budgets | Review budgets | Review budgets |
| Opt-in staged review (#5962) | Already part of the workflow | [Foreground opt-in](codex-review-stop.md) for staged review, depth and reflection | Unavailable |
| Session context and continuity | Startup and prompt hooks, session registration, charter and ledger | [Direct terminal context](codex-terminal-lifecycle.md) with trusted hooks, no registration | Attended startup and prompt context, registration, charter and read-only ledger inventory |
| Visibility in Claude Code | Prompt and tool-use heartbeats | Awaits attended registration | Prompt heartbeats include Antigravity and its model |

Native approval settings still matter. See the [Codex client contract](../../.agents/skills/genesis-external-client/SKILL.md)
for approval behavior and the restricted unattended tool set. Neither external
client has Claude Code's full transcript processing, compaction and end-of-session
hooks, PR updates or code graph reminders.

Existing commands on PATH can take precedence over managed versions. Run
`python3 -I -S scripts/lib/harness_align.py --status` to check both. The
opt-in Antigravity probes are being added with MCP and lifecycle support.
Record manual results and any untested cases separately until the suite
covers the full [version-change procedure](harness-version-pins.md#bumping-a-pin).

## Terminal session ownership

The nullable `cc_sessions.client` field identifies external coding terminals.
Legacy rows stay NULL, with `source_tag` still distinguishing voice and other
sources. The dashboard labels external terminals without expecting a Claude
process. They count towards foreground activity but stay outside Claude start
budgets, model controls, extraction and transcript-based reaper alerts.
Idle checkpointing still applies. The overview's aggregate process count
can differ from the active session count.

## MCP tool classification

The [shared classification](../../config/mcp_tool_classification.toml) lists
the existing Codex preapprovals by Genesis server and tool. Update the file
and Codex's explicit approval entries together when changing that policy. The
[owner launcher tests](../../tests/test_scripts/test_codex_owner_mcp.py) check
both directions and preserve the prompt default on all four Genesis servers.

Antigravity workspace activation depends on the separate setup changes
in #6055 through #6057. Check the workspace manifest and the primary
installation before relying on the four catalogs. The qualified dedicated
terminal can use preapproved server and tool pairs. Shared, ambiguous and
dispatched workspace launches have at most five health and eight memory
reads. Native restrictions still apply. Eager loading only makes schemas
available. Private session context has its own narrower launch checks.

Protected operations, including storage and ledger writes, remain denied in
both `request-review` and `always-proceed`. The tested native confirmation
did not give Genesis a decision tied to the specific request. Genesis adds
no second prompt. Registration and restoration of an existing ledger do
not establish permission to change it. Live ledger writes remain unverified.

## Project instruction delivery

The two entry files quote the assignment and finish rules from the
development router. A build ends with the open PR and author handoff.
The full router governs dependencies, deployment and the separate closing
assignment. A skill listing never assigns a role.

Keep the six shared workflow links under `.agents/skills/`. Antigravity
discovers these directly, including `revive-pr` and `validating-merges`.
The [supplemental import](../../.agents/skills.json) excludes those links'
targets only from its top-level scan. New unlinked skills there remain
eligible. The nested GitNexus directory retains its own import. Codex
continues to use the links. The workflow [tests](../../tests/test_scripts/test_client_instructions.py)
check both the quotations and the discovery paths.

AGENTS.md now links to the [Genesis Capability Surface](capability-surface.md)
instead of embedding it. Read that file on demand and resolve each skill path
from the repository root. It lists tracked skills and action tools. It excludes
local skill libraries, memory and cognitive tools. In a development worktree,
run `python3 scripts/export_agents_md.py` after changing skills or MCP tools.
Commit the generated file and any change to the managed link together.

The [exporter tests](../../tests/test_scripts/test_export_agents_md.py) cap
AGENTS.md at 24,000 UTF-8 bytes and GEMINI.md at 8,000. These are repository
budgets. Antigravity 1.6.1 applies its 24,000-byte file limit after expanding
includes and also has a combined rules budget of 20,000 tokens. Keep the link
as ordinary Markdown. [Codex project instructions](https://developers.openai.com/codex/guides/agents-md/)
share a default 32 KiB budget across the project hierarchy. No increase is
required for this repository's root file.

## How to check a client version

In a disposable linked worktree, copy the two instruction files and the linked
inventory. Append a fresh random value to the final line of AGENTS.md. Start
fresh sessions from the root and a nested directory. Inspect the first model
input or request the value without revealing it in the prompt or allowing
file reads. Repeat without the marker as a negative control. Then permit a
separate read of the inventory and verify a nested skill's exact path. In
headless mode check the returned value and denied actions even on exit zero.

On 2026-12-21 the final marker reached Codex 0.177.4 (CLI and app-server with
a local test provider) and Antigravity 1.6.1 (headless) in both directories.
The controls omitted the marker. A separate Antigravity read from the worktree
root resolved the nested skill with permission to read the inventory. These
checks cover fresh sessions with the project files in isolation. They leave
interactive clients, existing sessions and other combinations of rules untested.

On 2027-01-01 the root and nested marker checks passed with managed
Codex 0.180.0 and Antigravity 1.6.2 in disposable linked worktrees using
local test providers. Both listed each linked workflow once. Codex loaded
`$revive-pr` directly. Antigravity read the linked skill, nested skill path
in the inventory, architect definition and tool map. An extra unlinked skill
appeared only in Antigravity. These checks exercise instruction delivery
and discovery with isolated homes. They do not establish that a model will
follow the rules or that an installed server has been updated.

## Genesis hook event v1

The shared [guard dispatcher](../../scripts/hooks/guard_dispatch.py) accepts the
Claude Code tool event shape. Client adapters validate native input, preserve
the action's absolute working directory, and map tools into these fields.

| Field | Meaning |
| --- | --- |
| `hook_event_name` | `PreToolUse` for shell and file checks. `PostToolUse` for shell reporting. |
| `tool_name` | `Bash` for shell, `Write` for a file target. |
| `tool_input` | `command` for Bash or an absolute lexical `file_path` for Write. |
| `cwd` | Absolute action working directory. A post-shell event can name a directory the command moved. |
| `session_id`, `tool_use_id` | Native identifiers when present. An adapter can supply a separate, client-qualified identifier to pair checkout snapshots and reports. |

The Codex adapter passes through Bash events and produces one Write event for
each possible patch target. It keeps Codex's native replies and exit codes.
Ordinary guard child failures produce warnings. A hard denial or an unfinished
dispatcher deadline blocks a pre-tool action. Post-tool checks report failures
as advisories. Active commit review uses the existing checker directly and
requires its explicit allow. It does not fall back to the budget-only check
when the active checker is unavailable.

## Antigravity tool guards

Open a linked worktree for terminal work. The launcher runs the primary
checkout's guard code against the tool's working directory. Both native
permission modes must satisfy the shared shell and file checks. An approval
request stops the action for owner handoff. Budget-check failures also stop
shell execution. The existing synchronous checks for secrets, tracked
primary edits and commands starting in the primary checkout remain in force.
MCP authorization belongs to the server. A hook allow grants no MCP rights.

The wildcard hook checks unknown tools with a Path as writes and tools with
a CommandLine as shell actions. It checks both when both are present.
Unclassified names produce a warning on first use. The next
model call drains that conversation's warnings from its local artifact
directory, including checkout and holdout advisories. The queue is bounded
and best effort. An interrupted flush can repeat an advisory. Missing or
interrupted post hooks and mutations after a background command returns
can escape reporting. Silence gives no assurance that the checkout is clean.

The configured wrapper returns an explicit denial if the pre-tool guard
cannot start or finish. A disabled hook or a client that never starts the
wrapper cannot provide that protection. Recheck the primary and worktree
versions together after an upgrade. A new launcher rejects the bare
decision from a primary that predates shared guards. Older worktrees still
use their own hook wiring. As in the original Antigravity setup, access to
`secrets.env` stays denied even when the Codex credential prompt is disabled.

## Antigravity startup

The startup hook reports the configured shell guard count, pin and installation
status. Private context is available only to a top-level, foreground terminal
running the pinned binary with local server settings. Launch with plain
`agy`, optionally with a leading `--no-server` and one of `--model NAME`,
`-i PROMPT` or `--prompt-interactive PROMPT`. To resume, use `--continue`,
`-c` or `--conversation UUID` with the same UUID as the root conversation.
Print mode, shared servers, dispatch markers, unknown launch options and
unverifiable parents withhold private context. Subagents get their own
guard warnings only. The check distinguishes supported launch modes on
the same account. It grants no tool or write permissions.

The hook sends CLAUDE.md from the primary checkout in two messages. When
the Genesis context flag is enabled, the charter, soul, steering, user
identity and knowledge each get a separate message. The charter identifies
the registered session only after its row and charter commit.
Learned rules and pending handoffs keep their existing switches. The hook
skips Claude session files, hook synchronization and background maintenance.
A resumed session may retain earlier messages without firing startup again.

The adapter withholds a part on detected credential patterns, failed
screening or excessive size. Both external clients resolve a relative
`SECRETS_PATH` from the primary checkout. They check known values before
the session context writer clips blocks and check rendered parts for
token-like prefixes. The scanner is best effort. Session context
can still contain personal information and local paths. Claude resume
signals, previous message excerpts and MCP crash diagnostics stay out of
the injected knowledge block.

## Antigravity user turns

At invocation zero of a user turn, the same foreground check gates a native
conversation tag, clock and alerts, proactive recall, skill suggestions
and a review reminder for the active worktree. Later model calls and
subagents only drain their own queued advisories. A missing or malformed
turn number never requests recall.

The recall hook uses the existing server path with no Claude session ID.
The server can still record normal retrieval counts and traces. The external
hook only sends prompts to an HTTP endpoint on 127.0.0.1 with an explicit
port. A different override falls back to local keyword search. The existing
local and off modes still apply. Local searches use read-only SQLite.

Codex and Antigravity request version 1 of external screening. The server
checks complete memory text and live procedure suggestions before shortening
them. It omits optional graph labels and keeps safe identifier hints. The
hook checks shortened lines against its own known values. It marks shortened
prose with an ellipsis after a word boundary and omits the line if a possible
credential crosses that boundary. It also skips lines that cannot fit whole. A disabled server stays silent. With an older server
or an invalid reply, the hook discards the reply and tries independently
screened local keyword recall within the remaining time. No time or no safe
results means no recalled text. The ordinary Claude hook uses its existing
contract.

The adapter reuses the skill catalog, so suggestions can repeat. Its recall
path has no prompt buffering, trail, migration, working-set or background
maintenance writes. It can publish a heartbeat for an eligible registered
terminal. The heartbeat contains the client and its registered model and
expires from concurrent notes after ten minutes without a prompt.

At startup and on each eligible user turn the hook registers or refreshes
one foreground row with the native conversation UUID and a null pid. It
creates a missing charter and preserves existing mission and ledger entries.
The prompt carries the current mission and a bounded list of open items.
No new approval prompt is added. Protected tool calls, including ledger
writes, remain denied. A closed session may appear active on the dashboard
until the normal idle checkpoint (24 hours by default).

Missing, locked, quarantined or outdated storage leaves the prompt usable.
Registration retries on the next user turn. Conflicting ownership withholds
the session ID and ledger. A conversation that predates registration can
recover on resume without replaying the startup rules and context.

External context requires the known-value filter to load successfully.
An unreadable filter or secrets file suppresses affected output. A clean
installation without a secrets file still uses credential-pattern checks.
The review reminder runs in the current worktree with empty standard input.
