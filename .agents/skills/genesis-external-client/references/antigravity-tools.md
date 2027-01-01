# Using Genesis workflows in Antigravity

Start with [GEMINI.md](../../../../GEMINI.md). Shared skills use Claude Code
tool names. Check the tools actually declared for the current model and
mode. If a required operation is unavailable, report the missing step.
A guard denial stops the action across tools.

## Tool names

| Workflow term | Antigravity CLI 1.6.2 | Use |
| --- | --- | --- |
| Bash | `run_command` | Supply `CommandLine`, `WaitMsBeforeAsync` and `toolSummary`. Start in a linked worktree. Check the result even if the CLI exits successfully. |
| TaskOutput, TaskStop | `manage_task` | Use the returned task ID for status or cancellation. |
| Read | `read_file` | Supply an absolute `Path`. Continue with `StartLine` and `EndLine` until the requested text is complete. |
| Grep, Glob | `run_command` | Use `rg` or `git ls-files` in the worktree. |
| Edit, MultiEdit | `edit_file` | Use `Path` and a unique `Target` with `Replacement`, or an `Edits` array of non-overlapping changes. |
| Write | `write_file` | Use `Path` and `Content`. Check existing contents before requesting `Overwrite` or `Append`. |
| AskUserQuestion | `ask_question` | Use `questions` with a question and options for a real decision. Use plain text when the tool is absent. Never use this as proof of MCP authorization. |
| TodoWrite, TaskCreate, TaskUpdate | `update_steps` | Send the complete `steps` list. This tracks local progress. It performs no Genesis ledger write. |
| Skill | `read_file` | Open the listed SKILL.md and follow references relative to that skill's directory. |
| Agent, Task for delegation | `define_subagent`, `invoke_subagent` | Follow the named role procedure below. |

## Named roles

When the workflow calls for a named agent, read its repository definition,
for example `.claude/agents/genesis-architect.md`. If the requested role or
plugin is missing, report that limitation. Do not substitute a similarly
named agent or claim its review.

1. Read the entire definition. For a new role use `define_subagent` with
   `Name`, `Description` and the body as `SystemPrompt`. Include necessary
   tool translations. Keep `EnableWriteTools`, `EnableMCPTools` and
   `EnableSubagentTools` disabled unless required and authorized for the role.
2. Use `invoke_subagent` with the defined `TypeName`, a short `Role` and a
   self-contained `Prompt`. Include the precise worktree, revision, task,
   applicable spec and plan, limits and required evidence.
3. Check the result against the source. A role name alone cannot establish
   review completion, model independence or eligibility under a Genesis gate.

## Genesis tools

For a deferred tool, read its advertised schema and call `call_mcp_tool`
with `ServerName`, `ToolName` and `Arguments`. An eager tool can appear
directly, for example `mcp_genesis-memory_memory_recall`. Use the advertised
name exactly. Visibility confers no permission.

Check the [client limits](../../../../docs/reference/harness-parity.md)
before relying on a tool. Protected calls, including memory and ledger
writes, remain denied even in `always-proceed`. Do not turn a denial into
a new confirmation request. A visible workflow, local checklist, conversation
ID or native permission setting cannot authorize a protected call.
