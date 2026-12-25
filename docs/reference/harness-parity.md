# Genesis harness parity

This table describes the repository configuration for attended development.
Update it as each client gains support. Local settings, client permissions and
the working directory can affect which tools and instructions a session gets.

| Capability | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| Project instructions | Native [CLAUDE.md](../../CLAUDE.md) | [AGENTS.md](../../AGENTS.md) points to CLAUDE.md | [GEMINI.md](../../GEMINI.md) and AGENTS.md point to CLAUDE.md |
| Skill and tool discovery | Native skills and MCP | Linked workflow skills and the portable inventory | Workflow links and the portable inventory |
| Genesis MCP | Health, memory, outreach and recon | Same four servers for the owner, with client attribution and per-tool approvals | Four workspace servers with preapproved reads for qualified owners. Ambiguous and dispatched launches get 13 tools. Protected calls are blocked. |
| Checkout and secret guards | Shared repository hooks | [Shared guards](../../scripts/codex_shared_guards.py) and post-shell reporting | [Pre-tool guard](../../scripts/hooks/antigravity_guard.py) protects secrets, blocks tracked primary file edits and denies commands starting in the primary checkout |
| Session context and continuity | Startup and prompt hooks, session registration, charter and ledger | No Genesis registration or equivalent context injection | No Genesis registration or equivalent context injection |

Native approval settings still matter. See the [Codex client contract](../../.agents/skills/genesis-external-client/SKILL.md)
for approval behavior and the restricted unattended tool set. Neither external
client has Claude Code's full transcript processing, compaction and end-of-session
hooks, cross-session visibility, PR updates or code graph reminders.

## MCP tool classification

The [shared classification](../../config/mcp_tool_classification.toml) lists
the existing Codex preapprovals by Genesis server and tool. Update the file
and Codex's explicit approval entries together when changing that policy. The
[owner launcher tests](../../tests/test_scripts/test_codex_owner_mcp.py) check
both directions and preserve the prompt default on all four Genesis servers.

The file also records the five tools Antigravity loads eagerly. This controls
schema availability. Even eager tools such as memory storage and ledger
updates stay blocked when they need approval.

### Antigravity workspace startup

The [workspace manifest](../../.agents/mcp_config.json) starts four
dedicated stdio entries in a trusted checkout. They discover the repository
from the working directory. Both roles use the primary checkout. If it lacks
the workspace entry, finish the full update and reopen the CLI.
The shared launcher ignores inherited Git location overrides. A linked
worktree whose common Git directory has a nonstandard name must launch
from the primary checkout instead.
Keep shared CLI attachment out of qualification until dispatch identity has
been verified across sessions. The Genesis shared HTTP route is separate and
does not accept this launch mode.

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
terminal with local defaults or start with `agy --no-server`. Print mode
requires the explicit embedded flag. Unknown versions, shared servers,
unsupported arguments and unreadable provenance get the restricted profile.
This distinguishes session types within a trusted account. It cannot
authenticate other code running as the same OS user.

Removing a preapproval takes effect on the next call in a running server.
Missing or malformed policy blocks calls. New grants require a restart.
The launcher's dispatch markers select the existing five health and eight
memory tools. Outreach and recon stay off for those runs. Audit labels are
`antigravity` and `antigravity-external`. Preapproved operations can still
update retrieval metrics or audit records. This step registers no sessions.

### Antigravity read permissions

On Linux x86-64, install, standalone bootstrap and healthy full updates
reconcile permissions when `agy` is present or
`GENESIS_INSTALL_ANTIGRAVITY=1` is set. This includes the managed launcher.
An older updater defers setup on the first upgrade. Run `scripts/update.sh`
again after it succeeds. A healthy same-commit run retries setup and clears
an `antigravity_setup` degradation on recovery. Stopped services, failed
health checks and code-only deployment do not publish new grants.
Genesis uninstall attempts cleanup even if the CLI has already been removed.

Run `python3 -I -S scripts/setup_antigravity.py --dry-run` with Python 3.11+
to preview drift against the primary checkout. Omit `--dry-run` to apply.
Use `--check` for a read-only
comparison or `--remove` to withdraw exact Genesis grants. Exit 1 indicates
drift in check mode or a global configuration conflict. Exit 2 indicates
setup could not finish. The automatic `--if-installed` mode returns 3 when
it skips an unsupported or absent CLI. A skip does not clear an earlier
setup warning on a same-commit retry. Close the CLI while applying changes. The installer
locks against other setup runs and rechecks inputs before replacement.
An editor that ignores the lock can still race the last check.

These grants apply to the entire account. Reserve `genesis-health`,
`genesis-memory`, `genesis-recon` and `genesis-outreach` for Genesis in
every trusted workspace. Setup owns exact tool allows under those IDs in
`~/.gemini/antigravity-cli/settings.json`, including obsolete names.
It preserves unrelated entries and wildcards. It skips grants covered by
ask or deny, because an explicit allow can override an ask on 1.6.1.
A matching server in `~/.gemini/config/mcp_config.json`, even disabled,
preempts the workspace. Setup withdraws its exact grants and warns.
Unreadable global configuration withholds all four sets. Resolve collisions
and rerun setup. User wildcards may still authorize other servers.

Existing files are backed up privately under the Genesis home's
`deploy-backups` before replacement. Linked files, unsafe permissions,
extended attributes and malformed settings need manual attention.
New settings files are private. Restart the CLI after changes.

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
