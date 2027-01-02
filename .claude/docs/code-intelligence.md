# Code Intelligence — Decision Guide

Choose one lookup for the question. When Claude defers the schema, use
`ToolSearch` with the exact name, for example
`select:mcp__serena__find_referencing_symbols`, then invoke the tool.
Check the client's actual tools, permissions and served checkout. Skill
visibility, a running process and a connected MCP are separate facts.

## Tool Layers

| Layer | Tools | Scope | Best for |
|-------|-------|-------|----------|
| **1. Text search** | Grep, Glob, Read | All files | String patterns, config, docs, non-code, known file paths |
| **2. Serena** | `mcp__serena__*` | Python only | Symbol definitions, references, type hierarchies, safe rename/refactor |
| **3. Ripwire** | `explore`, `impact`, `uses`, `situational_awareness` | Selected tree | Orientation, change impact and regression tests |
| **4. Codebase Memory** | Managed on-demand analysis | Verified main snapshot | Deep dependency investigations |

## Foreground Claude pilot

From the target checkout launch a fresh session with
`claude --settings .claude/code-intelligence-pilot.json`. Omit that option
to roll back. No user settings, registrations or permissions are changed.
Use the hook version available on the canonical checkout. Generated
task notifications are excluded from prompt recommendations.
The [shared Serena launcher](../../docs/reference/serena-shared-main.md)
has its own configuration. This pilot leaves its transport unchanged.

The prompt hook recommends one lookup before the first search. Explore
and genesis-codebase-mapper subagents get an orientation route at startup. Plain
symbol searches through Bash or Grep can also trigger a route for eligible
agents. Claude's native Bash conditions select rg or grep before starting the
advisory hook. The hook still checks the complete command and ignores compound
commands. Bash and built-in Grep apply the same target rule for Python caller
suggestions. Explicit files with a non-Python extension are skipped. A trailing
slash denotes a directory. Prompt guidance and built-in Grep provide other ways to reach the
same lookup. For a caller search, an already permitted Python Read can yield
a local call-site lead, including an aliased import. This examines only
parseable snippets up to 65,536 characters to bound hook work. Larger or
partial snippets still reach the agent unchanged. The pilot never runs search
commands, opens source files itself, starts providers or queues indexes.
The agent makes the actual MCP call using its own allowed tools. Dispatches
marked `GENESIS_CC_SESSION=1` and builder slots retain the usual behavior.

Pilot state lives in the existing private session directory under
`~/.genesis/sessions/<session>/code-intel-*.json`. Each working directory and
agent gets its own counters. The file contains hashes for deduplication
and pending calls, timestamps and counts. It stores no raw prompt, path,
symbol, command, source or tool response. Equivalent suggestions cool down
for five minutes. Inspect `counts` for candidate and suggested routes,
local leads, provider attempts, returns, failures and elapsed-time buckets
(up to 250 ms, up to two seconds, slower). These reflect hook events.
A return can contain a tool-level error. A suggested route cannot establish
that an agent followed it. A busy state file can drop observations.
Use the session trace to verify which evidence informed the answer.

## Decision Matrix

| Question | Tool | Call |
|----------|------|------|
| "Where is this config value set?" | Grep | `Grep(pattern, glob="*.yaml")` |
| "What files match this name?" | Glob | `Glob(pattern)` |
| "Read this specific file" | Read | `Read(file_path)` |
| "Where is class X defined?" | Serena | `find_symbol(name_path_pattern="X", include_body=True)` |
| "What methods does class X have?" | Serena | `find_symbol(name_path_pattern="X", depth=1)` |
| "Who calls function Y?" | Serena | `find_referencing_symbols(name_path="Y", relative_path="src/module.py")` |
| Map a subsystem | Ripwire | `explore(task, path)` |
| Locate non-Python definitions | Ripwire | `find_symbol` with a narrow scope, then search local declarations |
| Find the implementation of an MCP tool | Local search | Follow its registered name to the handler and dispatch tests |
| Trace an outbound call or execution flow | Source and Ripwire | Read the entry point, then follow calls with `path_between` when the destination is known |
| Trace the users of a symbol | Ripwire | `uses(symbol, path)` |
| Assess the impact of a change | Ripwire | `impact(symbol, path)`, then check direct callers |
| Connect two known endpoints | Ripwire | `path_between` with a scope containing both |
| Trace several packages from one endpoint | Codebase Memory | On demand, use a qualified function name, direction and depth on a verified main graph |
| Find a missing API consumer | Local search | Search the literal route, client helpers and tests |
| Understand a traceback | Ripwire | `from_trace`, then reproduce the failure |
| Select regression tests | Ripwire | `situational_awareness` with the actual diff |
| Check changed execution paths | Git and Ripwire | Review the actual diff and use `affected` for changed files. Confirm by running the affected paths. |
| Review an edit | Ripwire | `edit_check`, then `quality_delta` with a valid baseline |

For a Python definition or caller, prefer the language server attached to
the target tree. Escalate to a managed dependency trace when the direct
references leave a multi-hop question unresolved.

Use text search alongside a graph or language server for aliased imports,
dynamic dispatch and tests that load scripts. Continue locally if a provider
is slow or unavailable. A missing edge cannot prove a caller is absent.

## Per-Tool Notes

**Ripwire** can return a partial graph when parsing hits a memory limit.
Use the smallest relevant directory for exploration. Check warnings and verify
against source, including callers outside that directory. A successful MCP
response can still omit a known symbol. For diff analysis confirm the root,
base and changed files before relying on the suggested tests.

**Serena** uses Pyright on its attached Python project. Initialization,
file synchronization and reference processing can all take time. A main-rooted
client editing a linked tree can still serve main. A fresh worktree does not
inherit the ignored project `.mcp.json`. Verify the root or use local search.

**Codebase Memory** is a specialist for repeated deep traces. Require
a managed backend, matching indexed revision and confirmed project root.
Use the [operator guide](../../docs/reference/codebase-managed.md) for
readiness, recovery and resource controls. A successful queue record alone
does not prove what a warm daemon has loaded.

## GitNexus retirement and reconsideration

Keep GitNexus off the automatic paths. A reader retained substantial memory
after an impact query and after closing the database. Refreshes also incurred
high CPU and peak memory costs, and the database reached its size ceiling
([#5935](https://github.com/WingedGuardian/GENesis-AGI/issues/5935)).
The caller sample showed limited extra coverage. These observations do
not prove an unbounded leak.

Watch stable releases for lower retained memory, cheaper and bounded
indexing, revision isolation across worktrees or distinctive verified
cross-language results. Before reactivation, compare discovery, one read,
idle cleanup and exit using process-tree PSS, swap, CPU and index size.
Repeat the Guardian inbound path, campaign JavaScript consumer and inbox
seven-hop trace against source. Include concurrent readers under separate
resource approval. Preserve rollback binaries, index and configuration
until a separate cleanup decision. A release alert grants no activation.

## Indexing boundaries

Never index linked worktrees. Use a live provider attached to that checkout
or inspect its files. The managed queue serializes indexing and checks
capacity. A timer can be active while an old queue still defers. Check
`python3 scripts/lib/index_marker.py automatic-ready` from the installation.
A legacy schema requires the supervised cutover in the operator guide.

**Emergency kill-switch — `genesis-code-intel-freeze`.** A managed systemd USER
unit (`scripts/code_intel_freeze.sh`) that holds BOTH single-flight locks (the
main-repo lock and the runner self-lock), so while armed nothing indexes at all:
the idle runner exits each tick untouched and a manual/hook entrypoint run exits
75 ("host-frozen — keep the marker"). Rendered by bootstrap but **not** enabled —
it is an on-demand lever. Arming stops any in-flight index scope first
(kill-then-seal), so it engages in ~a second even mid-storm:

```
systemctl --user start   genesis-code-intel-freeze    # arm now
systemctl --user enable  genesis-code-intel-freeze    # arm across reboots too
systemctl --user stop    genesis-code-intel-freeze    # disarm
```

For a single index run, `CODE_INTEL_INDEX_DISABLE=1` or stopping
`genesis-code-intel.timer` are lighter alternatives.

Never call `index_repository` directly. It bypasses managed admission.
Never start providers or request indexing from advisory hooks.

See the [versioned capability catalog](../../docs/reference/code-intelligence-catalog.md)
for exact operation names, task recipes, client exposure and source-scope
checks. The catalog records the observed profile for each provider. A configured
server and an operation exposed to the current agent are separate checks.

After changing `config/code_intelligence_catalog.json`, run
`python3 scripts/render_code_intelligence_catalog.py` and use `--check` to
verify the checked-in reference. For a provider inventory comparison, collect
all pages of `tools/list` and map each operation name to its
`inputSchema.properties` keys. Save those maps keyed by the observed surface
name, then run `python3 scripts/render_code_intelligence_catalog.py --compare capture.json`.
For example, a capture of one surface has this shape:

```json
{"ripwire/full": {"analyze": ["legend", "path", "paths"]}}
```

That example contains one operation. A complete capture for a selected surface
is needed to distinguish removed operations from omissions in collection.
