---
name: code-intelligence
description: Pick a code lookup for caller discovery, dependency tracing, architecture, change impact or test selection in Genesis.
user-invocable: false
---

# Code intelligence

Use one focused lookup, then inspect the files it identifies. In Claude,
discover a deferred tool with `ToolSearch`, for example
`select:mcp__serena__find_referencing_symbols`. Call the returned tool
within the session's permissions. Use its current schema.

| Question | First lookup |
|---|---|
| What belongs to this subsystem? | `mcp__ripwire__explore` with the task and smallest relevant directory |
| Where is this Python symbol? | `mcp__serena__find_symbol` |
| Who uses it? | `mcp__serena__find_referencing_symbols` with the definition's relative path and name path |
| Which modules call into this one? | `mcp__ripwire__uses` for a symbol, then verify the calling files |
| What depends on this change? | `mcp__ripwire__impact` with the symbol and relevant directory |
| Which distant entry points reach a function? | For unresolved multi-hop questions, use managed Codebase Memory on demand with a verified main graph. Follow aliases in source. |
| Which tests cover my changes? | `mcp__ripwire__situational_awareness` against the worktree diff |
| Where is this literal or configuration? | Local text search |

Check which checkout the provider actually serves. Branches can differ
even when the session started on main. Confirm snapshot results, aliases,
dynamic imports and test coverage in the target source. Missing tools, stale
data, errors or delays mean switch to local search immediately. No lookup
is a gate. Never start an index from a hook or a linked worktree.
See `.claude/docs/code-intelligence.md` for freshness and operation.
