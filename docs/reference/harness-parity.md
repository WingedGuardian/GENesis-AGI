# Genesis harness parity

This table describes the repository configuration for attended development.
Update it as each client gains support. Local settings, client permissions and
the working directory can affect which tools and instructions a session gets.

| Capability | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| Project instructions | Native [CLAUDE.md](../../CLAUDE.md) | [AGENTS.md](../../AGENTS.md) points to CLAUDE.md | [GEMINI.md](../../GEMINI.md) and AGENTS.md point to CLAUDE.md |
| Skill and tool discovery | Native skills and MCP | Linked workflow skills and the portable inventory | Workflow links and the portable inventory |
| [Managed versions](harness-version-pins.md) | [Claude Code pin](../../scripts/lib/cc_version.sh) | Verified Linux x64 executable pair with startup checks disabled | Optional verified Linux x64 release with automatic updates disabled |
| Genesis MCP | Health, memory, outreach and recon | Same four servers for the owner, with client attribution and per-tool approvals | No project Genesis MCP launchers yet |
| Checkout and secret guards | Shared repository hooks | [Shared guards](../../scripts/codex_shared_guards.py) and post-shell reporting | [Pre-tool guard](../../scripts/hooks/antigravity_guard.py) protects secrets, blocks tracked primary file edits and denies commands starting in the primary checkout |
| Commit review | Staged review, depth, reflection and review budgets | Review budgets by default. Staged review, depth and reflection with the [foreground opt-in](codex-review-stop.md) | No shared commit-review adapter yet |
| Session context and continuity | Startup and prompt hooks, session registration, charter and ledger | No Genesis registration or equivalent context injection | No Genesis registration or equivalent context injection |

Native approval settings still matter. See the [Codex client contract](../../.agents/skills/genesis-external-client/SKILL.md)
for approval behavior and the restricted unattended tool set. Neither external
client has Claude Code's full transcript processing, compaction and end-of-session
hooks, cross-session visibility, PR updates or code graph reminders.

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

The file also records which tools Antigravity will load eagerly when its MCP
wiring lands. Eager loading controls when tool schemas are available. Writes
such as storing a memory or changing a session ledger still require their
normal approvals.

## Project instruction delivery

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
