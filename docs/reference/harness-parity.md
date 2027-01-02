# Genesis harness parity

This table describes the repository configuration for attended development.
Update it as each client gains support. Local settings, client permissions and
the working directory can affect which tools and instructions a session gets.

| Capability | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| Project instructions | Native [CLAUDE.md](../../CLAUDE.md) | [AGENTS.md](../../AGENTS.md) points to CLAUDE.md | [GEMINI.md](../../GEMINI.md) and AGENTS.md point to CLAUDE.md |
| Skill and tool discovery | Native skills and MCP | Linked workflow skills and the portable inventory | Workflow links and the portable inventory |
| [Managed versions](harness-version-pins.md) | [Claude Code pin](../../scripts/lib/cc_version.sh) | Verified Linux x64 executable pair with startup checks disabled | Optional verified Linux x64 release with automatic updates disabled |
| Genesis MCP | Health, memory, outreach and recon | Same four servers for the owner, with client attribution and per-tool approvals | Restricted stdio support available for qualification. Project activation and write approvals remain pending. |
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

### Antigravity stdio qualification

The project does not start these servers automatically or edit Antigravity
settings. The [launcher](../../scripts/codex_owner_mcp.py) accepts
`--antigravity --server <name>` for a dedicated embedded CLI session. Both
roles use the primary checkout. An older server rejects this invocation.
The shared launcher ignores inherited Git location overrides. A linked
worktree whose common Git directory has a nonstandard name must launch
from the primary checkout instead.
This opt-in route assumes a dedicated test process. An unmarked direct
invocation selects owner reads without checking the parent. Do not point a
workspace or shared CLI at it. Step 5A.2 must verify the dedicated parent
before selecting owner reads (AM-10) and reconcile the user's read grants
(AM-11). Shared and ambiguous workspace launches must take the restricted
profile. The Genesis shared HTTP route does not accept this launch mode.

An owner sees the four catalogs. Genesis admits only the exact preapproved
server and tool pairs. It refuses all other calls before tool execution,
including a direct request without prior discovery. This applies in both
`request-review` and `always-proceed`, even if the client allows a call or
a hook supplies no decision. In isolated terminal tests on 1.6.1 and 1.6.2,
saved asks did not reliably prompt in `always-proceed`. Selecting a one-time
Yes on a synthetic MCP form in `request-review` did not deliver a usable
confirmation to the server. Approval-required writes remain unavailable.

The [workspace entry](../../scripts/antigravity_workspace.py) re-enters the
primary checkout before selecting a role. On Linux x64 it recognizes the
qualified 1.6.1 and 1.6.2 executables as direct parents. Use a foreground
terminal whose CLI settings keep local defaults (`sharedServer` off,
`agentViewOnStart` false), with or without `--no-server`. Print mode
requires the explicit embedded flag (`agy --no-server -p ...`). Unknown versions, shared servers,
unsupported arguments and unreadable provenance get the restricted profile.
This distinguishes session types within a trusted account. It cannot
authenticate other code running as the same OS user.

Removing a preapproval takes effect on the next call in a running server.
Missing or malformed policy blocks calls. New grants require a restart.
The launcher's dispatch markers select the existing five health and eight
memory tools. Outreach and recon stay off for those runs. Audit labels are
`antigravity` and `antigravity-external`. Preapproved operations can still
update retrieval metrics or audit records. This step registers no sessions.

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
