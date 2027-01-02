# Codex terminal lifecycle

## Managed Linux terminal, 0.180.0

Trust the project SessionStart and UserPromptSubmit commands once per machine
in `/hooks`. Changes to their definitions require fresh trust. Both commands
use the primary checkout's interpreter and code, even in a linked worktree.
Codex 0.180.0 listed no hooks in the linked test checkout until its primary
also had the definitions. If the primary predates the adapter, no context
is delivered.

The managed launcher supplies `--no-daemon -c check_for_update_on_startup=false`.
Open it without arguments and type a prompt, pass one multiword prompt argument,
or use `--` before a single prompt. Exact `resume <uuid>` also works with an
optional prompt. Other flags, bare single words, shared servers, child agents,
dispatched sessions and the ordinary unqualified voice installation are outside
this qualification. Keep the existing tool permissions and guards in all cases.

Prompt recall uses the [shared external screening rules](harness-parity.md#antigravity-user-turns).
An older server can temporarily reduce recall to local keyword matches.
Tool-result continuations do not start another recall.

Every event checks the current direct foreground parent, executable digest,
arguments, dispatch markers and user-thread identity. Only the first bounded
metadata record of the owned rollout is inspected. The original source stays
unchanged across both directions of resume. A direct interactive resume of an
exec thread can qualify. Exec resuming an interactive thread receives no new
hook context. **Saved context remains in thread history** and Codex can replay
it to exec even when both hooks are silent. Use a fresh thread when that history
must stay out of an unattended run.

On qualified startup the status gives the named shell check count, running
version, pin and installation status. Unknown executables receive no hook
output. Check version drift separately with `python3 scripts/lib/harness_align.py --status`.
SessionStart delivers the complete screened CLAUDE.md, external identity and
knowledge parts, learned rules and handoffs. Manual compaction supplies fresh
context on the next user turn. UserPromptSubmit runs the external clock and
alerts, recall-only, skill suggestions and review reminder once per prompt.
A tool continuation gets no additional prompt injection.

The two nonzero `additionalContextLimit` settings are 420000 and 190000.
Genesis independently bounds the joined output in UTF-8 bytes. Startup allows
two rule segments and up to seven renderers, prompt delivery four renderers
plus framing. Each renderer stays below 45000 bytes. Test complete delivery
because a shortened preview can retain the last line. Hook failure leaves
the terminal usable. These hooks currently create no session or charter.

## Historical shared-server qualification

Codex CLI 0.171.0 on Linux x86-64 did not pass automatic enrollment for ordinary
Genesis terminals. The executable SHA-256 was
`b76a027d6b210f9a8da7aaf321dd235c700f0ef7a794d4a5314b9af6c134f0f0`.

The qualification used an isolated Codex home, a loopback fixture model,
a private tmux server, synthetic prompts and trusted fixture hook definitions.
The decision rule required distinguishing an owner's terminal from a
Genesis-dispatched process and an independent app-server client, including
when the local daemon was already running.

| Control | Rollout source | Originator | Hook ancestor | Terminal ancestor | Dispatch marker in hook |
|---|---|---|---|---|---|
| Ordinary terminal | vscode | codex-tui | app-server | absent | absent |
| Terminal started with dispatch marker | vscode | codex-tui | app-server | absent | absent |
| Independent app-server client using the same client name | vscode | codex-tui | app-server | absent | absent |

The two terminal controls shared a prestarted daemon. The independent client
used its own app-server over stdio. Both terminals recorded the same
client-supplied thread source (`user`). The hook session ID matched its
rollout in all three cases. In an embedded
terminal the hook could see the terminal ancestor and inherited dispatch marker.
That observation did not carry over to the warm daemon. A terminal ancestor
of a cold daemon can also belong to the process that started it.

Startup, exact resume, fork, and manual compaction context reached the fixture
model. Exact resume retained the thread ID and fork created a distinct one.
A clean exit emitted SessionEnd. A process killed with SIGKILL produced no
SessionEnd within the observation window. Separate controls observed automatic
compaction with a subsequent model request and native subagent start and stop.

Keep automatic registry writes, ledger injection, and peer delivery disabled
until a per-thread signal binds the current terminal and its dispatch role.
Repeat the three warm controls after a harness change. Positive lifecycle
events are insufficient to establish who owns the thread.

A separate idle-thread control verified that app-server `turn/start` accepts
empty user input and a named `toolOutput`. The fixture model received one
`function_call_output`, and thread readback preserved the namespace, name
and body. These are caller-supplied fields. A future Genesis relay must look
up the sender itself and bind the recipient's current enrollment before
using this transport. This control used one isolated Codex thread.

Tracking: [Codex session lifecycle, #4156](https://github.com/WingedGuardian/GENesis-AGI/issues/4156).
