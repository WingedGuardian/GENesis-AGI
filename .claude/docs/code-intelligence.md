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
| **3. codebase-memory-mcp** | `mcp__codebase-memory-mcp__*` | 66 languages | Code graph, architecture overview, call tracing, cross-language search |
| **4. GitNexus** | `mcp__gitnexus__*` | Git + graph | Blast radius, impact analysis, execution flows, rename across codebase |
| **5. Ripwire** | `mcp__ripwire__explore`, `mcp__ripwire__situational_awareness` | Target project | Orientation and affected tests |

## Foreground Claude pilot

From the target checkout launch a fresh session with
`claude --settings .claude/code-intelligence-pilot.json`. Omit that option
to roll back. No user settings, registrations or permissions are changed.
If a linked checkout has newer pilot settings, the original discovery tip
continues until the canonical launcher finds the pilot script and a Python
interpreter. The readiness check does not execute the hook.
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
| "Where is class X defined?" | Serena | `find_symbol(name_path="X", include_body=True)` |
| "What methods does class X have?" | Serena | `find_symbol(name_path="X", depth=1)` |
| "Who calls function Y?" | Serena | `find_referencing_symbols(name_path="Y", relative_path="src/module.py")` |
| "What's the project architecture?" | CBM | `get_architecture(aspects=["overview"])` |
| "Find all functions related to Z" | CBM | `search_graph(name_pattern="Z")` |
| "Trace the call chain from A to B" | CBM | `trace_path(function_name="A")` |
| "What would break if I change Y?" | GitNexus | `impact(target="Y", direction="upstream")` |
| "Show execution flow through endpoint" | GitNexus | `query(search_query="endpoint")` |
| "Rename symbol across the codebase" | Serena (Python) / GitNexus (any) | `rename_symbol` / `rename` |

## When Tools Overlap

- **Finding Python callers**: Serena `find_referencing_symbols` (LSP-precise)
  vs CBM `trace_path` (graph-based, cross-language). Serena is more precise
  for Python; CBM works across languages and shows the full chain.
- **Symbol lookup**: Serena `find_symbol` (type signatures, containing class)
  vs CBM `search_graph` (label/pattern-based, all languages). Use Serena
  for Python type info; CBM for broader structural search.
- **Rename**: Serena `rename_symbol` (LSP-safe, Python only) vs GitNexus
  `rename` (git-aware, any language). Serena for Python refactors;
  GitNexus when you need blast-radius awareness.

## Exploration & Planning Rule

When exploring code for extraction, coupling analysis, or planning:
- **Dependency tracing** ("what depends on X?", "how many callers?") →
  Serena `find_referencing_symbols` or GitNexus `impact`
- **Coupling analysis** ("what Genesis imports does this file have?") →
  GitNexus `context` for 360° view
- **Architecture understanding** ("how do these subsystems connect?") →
  CBM `get_architecture` or `trace_path`
- **Reading specific known files** → Direct Read/Grep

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

**codebase-memory-mcp** — Tree-sitter code graph, SQLite index (~48MB for
Genesis). Supports 66 languages. Managed execution disables visualization,
watching and automatic indexing.
Routine changes leave the graph untouched. Verify freshness separately.
`.claude/mcp/run-codebase-memory` selects the installed interpreter through literal
absolute `VENV_PATH` or the primary checkout `.venv`, without a system-Python
fallback. Empty/unset HOME uses the passwd home before managed path selection.
The capped child uses a fixed environment bridge for literal paths with systemd
249-compatible options. The launcher requires immutable pinned managed settings and
an explicitly enabled, running native query service. Each analysis reader has
256MiB/zero-swap/Tasks32 under a 2GiB/zero-swap/Tasks512 aggregate; the permanent
backend has its separate2GiB cap. There is no raw/PATH or address-space fallback
and no legacy cap override. Missing setup refuses; registration never activates
the service. A contained reader failure can be reconnected with `/mcp`; backend
failure requires deliberate recovery. See `docs/reference/codebase-managed.md`.
Queued Codebase indexing uses the exact pinned native worker in the existing
8 GiB, zero-swap batch scope, with a 6 GiB native budget and fresh in-scope
managed admission. Unavailability preserves pending Codebase work; a combined
request can complete GitNexus and retain Codebase. There is no PATH-provider
fallback or automatic activation. The coordinator retains its inherited
nonmaximum OOM adjustment; only the native indexing child is promoted to 1000.
Canonical repository-lock failure refuses managed work. These mechanisms do
not establish production capacity or unattended resource-failure readiness.

**GitNexus** — LadybugDB graph (v1.6.12). Snapshot-based: correct only when the
indexed files match the working tree. Commits and deployments no longer
queue refreshes. Verify results against live source. Reserve indexing for
[supervised rollback](../../docs/reference/codebase-managed.md#gitnexus-retirement-and-rollback). `query` (FTS) may be unavailable depending on the LadybugDB
extension — it degrades gracefully (skips FTS, no crash).

**Grep/Glob/Read** — Always available, zero overhead. Preferred for config
files, markdown, YAML, JSON, shell scripts, SQL, and any non-code content.

## Worktrees Are Never Indexed

Linked git worktrees get NO CBM/GitNexus indexing — by design, not oversight.
Each worktree index builds a full separate graph (gigabytes of RAM + heavy
disk writes); three concurrent worktree indexers once saturated the
container's disk-write throttle and wedged the whole container in a D-state
I/O storm. In a worktree session, use Serena only when attached to that
tree. Treat main graphs as leads.

Automatic graph refresh is retired. Keep the timer disabled. Existing
requests remain available for supervised work. Use live source for current
answers. Follow the [supervised refresh procedure](../../docs/reference/codebase-managed.md#supervised-codebase-memory-refresh)
for a configured main checkout. A fast request can still run a full build.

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

Never call `index_repository` directly. It bypasses managed admission.

---

For deep GitNexus reference (Cypher syntax, edge types, MCP resources,
graph schema): `.claude/docs/code-intelligence-guide.md`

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
