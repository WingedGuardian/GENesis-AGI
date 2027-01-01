# Background Sessions — Decision Guide

Genesis can run background CC sessions via the `direct_session_run` MCP tool.
Read this guide any time you're considering a background session or sub-agent.

## Background Session vs Sub-agent

| Situation | Use |
|---|---|
| Task > 20 minutes | Background session |
| Needs browser automation with a persistent profile | Background session |
| Quick research returning results to this conversation | Sub-agent |
| Parallel analysis with no memory writes needed | Sub-agent |

**Default heuristic:** If you'd need to resume it later, or if results need to
outlive this conversation → background session. If you just need an answer in
the next few minutes → sub-agent.

**Name what you leave behind.** Any session that launches another session (a
background session, a new tmux slot, a workflow run) names the slot or session
it will create and leave behind, in its approval question or, where the approval
comes from the autonomous-CLI gate instead, in its dispatch report. A
validator is never launched this way: only the owner starts one
(validating-merges, "Rules for every validator").

Server-side machine connectors use an opt-in prepared native receipt rather than
the MCP queue. This mode has explicit cancellation, a receipt-to-execution
deadline, private full results and no automatic parking/replay. It does not
enable peer access by itself. See
[prepared native sessions](../../docs/reference/native-managed-sessions.md).

> **Note:** the background lane owns a longer CC background-wait ceiling (set to its
> full `timeout_s`), so a dispatched `Workflow` inside a background session runs to
> completion instead of the CLI's default 600s truncation.
>
> **Origin delivery:** pass `deliver_to_origin=True` to `direct_session_run` (from a
> channel/foreground turn) and the session's terminal outcome — success *or* failure
> — is delivered back to the exact conversation it was dispatched from (the DM or
> forum topic). This is how you hand off long work from a channel and actually
> "report back." Without it, a successful background run is silent (only failures
> raise a Telegram alert); poll `direct_session_status` for the output. Delivery is
> framework-owned (the session need not — and for `observe`/`research` cannot — send
> its own report); oversized output is saved under `~/.genesis/output/` and delivered
> as a summary + file pointer.

## Dispatched from a channel? Long work MUST be a background session

When you are a foreground session driving a **Telegram/voice/OpenClaw reply**, your
turn **ends after you respond** — there is no live session left to report back when a
later-finishing task completes. A deep-research `Workflow` (or any 100+-agent fan-out)
run **inline** in such a turn is force-killed by the CLI's headless background-wait
ceiling (`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`, ~10 min) with only a partial result,
and nothing delivers it. This silently killed a real Telegram deep-research request on
2026-07-20.

So for a channel-dispatched request needing deep/multi-source research or any
background work likely to exceed a few minutes: **do NOT run it inline — dispatch it
via `direct_session_run` (`profile="research"`, `deliver_to_origin=true`) and reply
that it's running in the background.** The background lane owns a longer wait ceiling
(set to its full `timeout_s`), runs to completion, and — with `deliver_to_origin` —
delivers the finished outcome back to this exact conversation (the delivery model
merged in #1192). Terminal/interactive sessions may still run Workflows inline (you're
present to see them). The foreground system prompt (`conversation._BG_RESEARCH_ROUTING`)
nudges this automatically — but only for channels the delivery model can actually
report back to (**Telegram**, per `origin_delivery_supported`). On channels the
resolver can't address (WEB/OpenClaw, WhatsApp, VOICE) the result would fall back to
the owner surface, so the nudge is withheld rather than promise a report-back that
lands elsewhere.

## Profiles

| Profile | Browser | observation_write | outreach_send | follow_up_create | Web search |
|---|---|---|---|---|---|
| `observe` | ✗ | ✗ | ✗ | ✗ | ✓ |
| `research` | ✗ | ✓ | ✗ | ✓ | ✓ |
| `interact` | ✓ | ✓ | ✓ | ✓ | ✓ |

Most profiles block: Bash, Edit, task_submit, settings_update,
direct_session_run, module_call. Use `interact` for workflows that operate
external platforms (publishing, form filling) and need to communicate with the
user. Use `research` for investigation that writes observations/follow-ups;
it also reaches the `genesis-recon` tools, including read-only GitHub.com search and
source inspection of public repositories through a fixed unauthenticated API endpoint.
File reads are limited to 8 MiB. Its shared `web-research` skill and
research MCP configuration are required; dispatch fails clearly if either cannot
be loaded. Every other recon tool is derived from the live registry and denied.
Use `observe` for read-only investigation.

**MCP scoping is secure-by-default.** `CCInvocation.strict_mcp_config` defaults to
True, so every background session gets `--strict-mcp-config`: it loads ONLY the
servers in its generated `--mcp-config` (its `mcp_profile`) and never additively
inherits the operator's user-scoped `~/.claude.json` MCP servers (Claude Code's
`--mcp-config` is additive without strict — probe-verified). A profile that maps to
no genesis servers therefore runs with zero MCP tools (fail-closed), not the
operator's full set. Only human-driven foreground/interactive sessions
(`cc/conversation.py`, `cc/checkpoint.py`) opt out (`strict_mcp_config=False`) to
keep the full user-scoped toolset. As defense-in-depth, `_UNIVERSAL_DISALLOW` also
denies the user-scoped servers by name (`_USER_SCOPED_MCP_WILDCARDS`).

**NO BUILT-IN PROFILE GRANTS Bash.** A `steward` profile did until 2026-09-26 —
the only one — and it was REMOVED rather than confined; see "Why the one
Bash-enabled profile was removed" below. Everything in this section still applies,
because it describes the MECHANISM rather than that profile, and an install can
still grant a scoped shell to a profile of its own through
`genesis.cc.profile_overlay`.

A profile with Bash restricted to a single binary has that restriction enforced by
`scripts/hooks/bash_allowlist_guard.sh`, which
the invoker registers in the `--settings` file it injects into every dispatched
session, reading the `GENESIS_BASH_ALLOWLIST` env var set from
`CCInvocation.bash_allowlist`. That injected registration is the one that
matters: a dispatched session's working directory is outside any git repo, so
Claude Code's git-root settings discovery never loads the repo's
`.claude/settings.json`, and this repo wires the hook there in no ref anyway.
An install may ALSO wire the global chokepoint `scripts/bash_safety_hook.sh` in
its user-level settings; both share one predicate
(`scripts/hooks/bash_allowlist_lib.sh`), so the second copy reaches the same
verdict rather than a different one. The invoker refuses to launch a profile
whose allowlist it cannot arm, including when `bare` or `safe_mode` would
disable hooks, and verifies the registered guard actually refuses and permits
before launching.

The same injected settings deny fork subagents: `permissions.deny` carries
`Agent(fork)` (`genesis.cc.invoker.FORK_DENY`), also when the settings file cannot
be written and the invoker passes the pins inline. A deny rule holds under
`--dangerously-skip-permissions` and matches only the fork type, so named
subagents still run (MEASURED 2026-12-16 on Claude Code 2.1.299: a fork refused
"by permission rule 'Agent(fork)'", with and without that flag; a
`general-purpose` agent launched; without the rule a fork launched). Detached
builders get the same rule from `config/builder_settings.json`; the live voice and
attach agent passes `--disallowedTools` with `Agent(fork)` alone; Guardian diagnosis
and its canary, the dashboard update's resolver sessions, and remote module sessions
pass it with `Agent(fork)` and, by default, the future-turn tools below. The
continuous ego window session takes the invoker's settings, so it carries the rule too.
Terminal sessions the owner starts are not launched by Genesis and keep forks.

**A dispatched or channel session runs one turn** (#5948, `genesis.cc.child_env`).
Claude Code can run more turns after a headless session's first answer (one per
finished background task, Monitor event, wakeup or workflow), and Genesis records
only one answer. So by default every headless launch Genesis makes starts with
Claude Code's background tasks and workflows off
(`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, `CLAUDE_CODE_DISABLE_WORKFLOWS=1`) and
`ScheduleWakeup`, `CronCreate`, `CronDelete`, `RemoteTrigger`, `Monitor` and
`PushNotification` denied, in the injected settings and on the command line of the
sites that pass their own deny list. What that means for a session's work:

- `run_in_background` is refused, and helpers run in the foreground. Start several
  helpers in one message to run them together.
- A shell command is stopped at its limit: 2 minutes unless the call passes a
  longer `timeout`, up to 2 hours (`BASH_MAX_TIMEOUT_MS=7200000`). For a job
  longer than that, start it with `nohup <cmd> > <log> 2>&1 &` and wait on it with
  a foreground loop in later calls.
- Work longer than one turn belongs in its own background session
  (`direct_session_run`), not in a session's tail.

The `headless_background` settings domain turns this off (`allow`), or
`GENESIS_HEADLESS_BACKGROUND` in the environment of the process that starts the launch, which outranks it; in
`allow` a session's recorded answer may not be its last word. The Ego window
session reads every turn and is exempt.

A same-owner managed peer turn (an `agent_api` turn with no contained segment)
launches with its own variant of the injected settings (#5933,
`genesis.cc.turn_deadline`). Its `env` also pins
`CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS=8` and `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=1`
(at most 8 helpers at once, no nested helpers), `CLAUDE_CODE_DISABLE_WORKFLOWS=1`
(no Workflow tool: its agents draw on a separate pool the helper cap does not bind,
and it runs in the background, where its final answer would arrive in a later
turn; a managed turn keeps workflows off in both `headless_background` modes)
and `CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION=120` (a per-turn WebSearch budget
shared by every agent; WebFetch and MCP web tools are not counted), overriding the
user-level values for that session only. MEASURED 2026-12-20 on Claude Code
2.1.299: a settings-file depth of 1 left a helper with no Agent tool, a cap of 2
refused a third helper, three workflow agents ran past that cap, the workflow
switch removed the tool, and a search budget of 2 refused a helper's second search,
all with other values set in user settings and the inherited environment. The
variant also registers `scripts/hooks/turn_deadline_hook.py` on PostToolUse and
PostToolUseFailure, which tells the main agent and each helper to stop gathering
once the turn's wrap-up time passes (env `GENESIS_TURN_DEADLINE_AT` and
`GENESIS_TURN_WRAPUP_AT`, set at launch). The launch system prompt names the
deadline and, for a turn with tools, the research budget. Contained turns get the
deadline line only; ordinary dispatches and builder slots are unchanged.

A profile grants a scoped shell by appearing in `_PROFILE_BASH_ALLOWLIST`
(`src/genesis/cc/direct_session.py`); without an entry there, a Bash-granting
profile's shell is governed only by the global destructive-op blocks. The
allowlist matches the command's **first token** and blocks embedded newlines
plus chaining/piping/substitution/redirection — `; & && || |` backtick `$() > <`
and also `( )`. Two of those are worth knowing about: `&` on its own backgrounds
the first command and RUNS THE NEXT one, so it is not covered by `&&`; and the
parentheses are defence in depth rather than a measured escape — against real
bash a subshell is unreachable in every position the other entries leave open,
so the cost they carry is real (a parenthesis in a `--jq` filter, a search
query or a PR title is refused) while the protection is speculative. If that
trade ever wants revisiting, the enumeration is in
`scripts/hooks/bash_allowlist_lib.sh` and the cost is pinned by tests.

**What first-token allowlisting cannot do on its own** — and this is now the
reason no built-in profile uses it: it bounds WHICH binary runs, never what that
binary can be told to do. An allowlisted binary
that can be configured to run commands hands the session a shell while every
token is still the allowed one — the same limit the overlay-profile note below
records for interpreters.

`gh` is such a binary, so it gets **per-binary hardening** alongside the
allowlist. It will run a program of its own accord through an alias, the pager,
the editor, the browser, or an extension — the set `gh help environment`
documents — and every one of them is reached with `gh` as the first token, so
the allowlist permits both the command that installs an escape and the command
that fires it. An allowlisted session therefore runs with all of them pinned:
`GH_CONFIG_DIR` at a read-only configuration Genesis maintains that carries no
aliases and a pager that is not a shell, the editor and browser variables at an
inert command, and `XDG_DATA_HOME` at that same read-only directory.

**`XDG_DATA_HOME` is the one that is easy to get wrong**, so it is called out
rather than left to the reader: extensions do NOT live under `GH_CONFIG_DIR`.
MEASURED — an extension planted under the config directory was not found, while
one under the data directory ran. Sealing the config directory alone therefore
leaves `gh extension install` followed by `gh extension exec` as arbitrary
execution with both first tokens allowed. Pinning the data directory at the
same read-only seal closes both halves: the install cannot create the directory
it needs, and the exec finds nothing.

`GH_PATH` is deliberately NOT pinned. It tells `gh` where its own binary is for
extension callbacks, and it was measured inert: with a planted value an
ordinary read still ran the real `gh`, and with extensions unreachable it
redirects nothing.

NO CREDENTIAL IS IN THE SEALED DIRECTORY, as of 2026-09-25. It used to hold a
copy of `hosts.yml`, because that is the only place `gh` looks for the token —
owner-only inside an owner-only directory, so the copy widened nobody's read
access. It was removed anyway: the reachability argument was sound and answered
the wrong question, because it handed a session that reads external pull requests
a token with the operator's full scopes (on the install where this was measured:
`delete_repo`, `gist`, `read:org`, `repo`, `workflow` — the list is a property of
that `gh auth login`, not of this code; what generalises is that the session held
whatever the operator held). On an ALLOWLISTED session `gh` now holds no
credential (MEASURED: `gh auth status` under the seal reports "not logged into any
GitHub hosts", against a control that authenticates). That is a claim about `gh`,
not about the session — the same profile permits `Read`, and the operator's own gh
config is still on disk.

**All four** of gh's documented credential variables are pinned to the empty
string for EVERY dispatched session, not only allowlisted ones, because
`_build_env` starts from an unfiltered copy of this process's environment and `gh`
resolves them AHEAD of `hosts.yml` (MEASURED: a bogus token returns 401 against a
good `hosts.yml`). An empty value reads as UNSET, so the pin neutralises an
inherited token without inventing one.

The set is enumerated from `gh help environment` (gh 2.100.0, consulted
2026-09-26) and lives in
`_GH_CREDENTIAL_ENV`: `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`,
`GITHUB_ENTERPRISE_TOKEN`. The first version pinned `GH_TOKEN` alone and was
bypassed — MEASURED, `GH_TOKEN="" GITHUB_TOKEN=<value> gh auth token` returns the
fallback, and gh documents the two on the same line. If a gh release adds a
credential variable, add it there and cite the release; a name recalled without a
citation is how this broke.

The dashboard's update sessions (`dashboard/routes/updates.py`) start outside
`CCInvoker` and import this set rather than keeping their own: Tier 3 pins it and
passes `_assert_no_gh_credentials`, and Tiers 1/2 get it substituted into the
generated orchestrator script, so a name added to `_GH_CREDENTIAL_ENV` reaches
both. They pass no `--settings`, so the second copy of these pins that the
invoker writes into its `--settings` file does not cover them
(`docs/architecture/CURRENT.md`, section 2).

**Read this before assuming a non-allowlisted session is unauthenticated — it is
not.** MEASURED: with no `GH_CONFIG_DIR` pin, a session with `GH_TOKEN=""` is
STILL FULLY AUTHENTICATED, because `gh` falls back to `hosts.yml` on disk. The
deciding variable is `GH_CONFIG_DIR`, and it is pinned ONLY on the allowlisted
path. So a dispatched session that has `Bash` without a declared allowlist — the
common case, since the allowlist is set at exactly one call site — still reaches
the operator's GitHub credential.

Pinning `GH_CONFIG_DIR` more widely was tried and rejected, for two reasons worth
keeping. Keying it on `origin == external_untrusted` reads tight and is not:
MEASURED, that origin covers six dispatch profiles and every non-owner-attended
conversation channel, dashboard included, and the pin would also have pointed
`XDG_DATA_HOME` — a process-global base directory — at a read-only tree for all
of them. And pinning the SEAL is a fail-OPEN on exactly the installs that need
it, because a rewrite that fails before its stale sweep leaves a pre-heal seal
still holding the copied credential. The honest fix for that surface is denying
`Bash` on the one path that processes external content: unrestricted `Bash` can
read the config file whatever `GH_CONFIG_DIR` says, so an env pin buys the loss
of AMBIENT authentication and never confinement.

Hardening is keyed by
binary in `_BINARY_HARDENING` (`src/genesis/cc/invoker.py`) and applied in
`_build_env`, which REFUSES to return an environment whose hardening it could
not prepare or that a later override stripped — the environment that was
checked is the environment that launches, because there is only one that both
spawn paths build. A new allowlisted binary that can spawn a shell needs an
entry there, and the allowlist alone should not be read as confining it.

### Why the one Bash-enabled profile was removed

`steward` shipped with Bash-for-`gh` for upstream-PR stewardship: read PR state,
comment, reopen, close, and escalate code-change requests rather than editing. It
was removed on 2026-09-26 without ever having run — 0 sessions, against 257/167/154
for the three busiest profiles — and the reasoning is the specification for anyone
adding a Bash-granting profile next.

Four MEASURED facts, each closing off a different repair:

1. **`gh` runs arbitrary programs through its own configuration** — alias, pager,
   editor, extension — each reached with `gh` as the first token. VERIFIED by
   execution: two permitted calls ran an arbitrary program. The sealed config dir
   closes this, and is retained.
2. **`gh` READS arbitrary local files** through documented flags:
   `gh pr comment -F <file>`, `gh api --input <file>`. So denying the
   `Read`/`Glob`/`Grep` TOOLS does not deny filesystem reads while `gh` is
   permitted — a tool-scope fix cannot make "no file reads" true, which is what
   made the attempt to confine it by tool scope fail.
3. **`gh` WRITES files to caller-chosen paths**, so "it only comments" was never a
   property the allowlist conferred.
4. **A profile's tool denials are re-enablable per request** via `tool_exceptions`
   unless the tool sits in a protected set.

All four converge on the same unbuilt mechanism: a SUBCOMMAND-level allowlist.
Gating the profile behind an operator lever was built and discarded, because a
lever only moves the decision — its live rung still hands a session that reads
attacker-authored pull-request text the operator's GitHub identity plus file read
and write. A capability whose enabled state cannot be made safe is not made safer
by being switchable.

So: do not re-add a Bash-granting profile that ingests external content without
the subcommand bound. The machinery here is ready for it — the allowlist, the
guard registration, and the per-binary hardening all key on the BINARY, not on any
profile name.

**Still NOT confined — and this is the sentence to read before granting any
scoped shell.** The allowlist is enforced, which is a real improvement over a
restriction nothing applied. It is not a sandbox. The permitted binary writes
files to caller-chosen paths and makes API calls, so `Write`/`Edit` being blocked
describes the TOOLS, not everything that can put bytes on disk or reach the
network.

**And mind the difference between "`gh` holds no credential" and "the session is
unauthenticated" — they are not the same claim, and only the first is this
change's to make.** The credential is gone from the seal and the environment, so
`gh` cannot authenticate. Whether the SESSION can reach a credential is decided by
its TOOL SCOPE: a profile permitting `Read` (or `Glob`/`Grep`), with permission
prompts skipped and any outbound tool available, can be instructed by the external
content it ingests to read an owner-readable credential file and send it onward.
No environment pin touches that, and this change does not close it — a separate
one removes the Bash-granting profile outright, which is what actually ends the
exposure on this repository. Stated in the present tense on purpose: as of THIS
change, a profile permitting `Read` with an outbound tool can still be told by the
content it ingests to read a credential file and send it onward. "We removed the
credential from the environment" is not a substitute, and a future Bash-granting
profile needs the tool-scope treatment regardless of what the environment says.

Two consequences worth stating plainly rather than leaving to be discovered:

- a scoped session can modify files on this host, INCLUDING files that take
  effect on a later run, so "it can only comment on pull requests" is not a
  property the allowlist gives you;
- the profile that has this grant also ingests external, attacker-authored
  content, so treat its capability as "acts with whatever credential it was
  armed with, plus filesystem write", not as "reads and replies". Unarmed,
  `gh` itself holds no GitHub credential; the SESSION can still read the
  operator's credential file through its tool scope. That is the floor, not the
  confinement — and the distinction is the one drawn above, restated here
  because this bullet is the line a reader skims for the verdict.

Bounding this properly needs a SUBCOMMAND-level allowlist rather than a
first-token one. Until that exists, do not write a safety argument that rests
on a scoped shell being unable to do something — `autonomy/audit.py` carried
exactly such an argument and it was wrong.

### Install-local profiles (overlay)

A deployment can register extra profiles — including Bash-scoped ones — without
editing the tracked `direct_session.py`, by adding an optional, gitignored
`genesis/cc/profile_overlay.py` exposing `register(ctx)`. The loader
(`_load_profile_overlays`) is a no-op when that module is absent (the default).
`ctx` is a `ProfileOverlayContext` that hands over the same building-block
disallow lists the built-ins use plus the venv-Python path, and an
`add_profile(name, *, disallow, addendum, bash_allowlist=(), mcp_profile=...,
skills=...)` method. `add_profile` refuses to redefine a built-in profile, so an
overlay can only add. This keeps install-specific session profiles (their names,
prompts, and tool scope) out of the shared repo while the generic mechanism
ships upstream. Note: allowlisting an interpreter (e.g. the venv Python) pins
only the command's first token — `python -c`/`python <file>` still pass — so an
interpreter-scoped overlay profile relies on its addendum for the
behavioural "only run module X" restriction, appropriate only for trusted
(Genesis-internal) sessions, not untrusted input.

## Memory Access Policy

Background sessions have strict memory isolation:

- **Vector store writes (Qdrant) are BLOCKED for ALL profiles.** No background
  session can call `memory_store`, `memory_synthesize`, or `memory_extract`.
  Episodic memory is exclusively for foreground user interactions.
- **Knowledge ingestion is BLOCKED for ALL profiles.** `knowledge_ingest`,
  `knowledge_ingest_batch`, and `knowledge_ingest_source` require explicit user
  authorization in an interactive session.
- **SQLite table writes are profile-gated.** `observation_write`,
  `reference_store`, `procedure_store` are available to research/interact but
  not observe. These write to structured tables, not vector stores.
- **Server-side code is unaffected.** Ego corrections, reflection output, and
  other server-side `MemoryStore.store()` calls bypass tool-level blocking
  because they don't go through MCP.
- **The session output IS the deliverable.** Background session findings belong
  in the final message (session transcript), not in vector stores. The
  foreground user reviews and decides what to persist.

## Key Parameters

- **`timeout_minutes`** — default 120, max 240.
  The clock runs the entire time, including during rate limit waits.
- **`model` / `effort`** — default Sonnet/High. Haiku for cheap bulk tasks.
- **`profile`** — see table above. Choose the minimum profile that covers the task.

## Preserve Partial Progress

The session's terminal output is the research deliverable. For work likely to
exceed one run, ask it to write a bounded artifact under its background-session
directory as it progresses; do not instruct it to use blocked vector-memory
tools. Structured observation/reference writes remain available when the task
specifically calls for those durable records.

## Rate Limits Are Shared

Background sessions share your account's Claude API rate limit with your
foreground session.

- Rate limit hits don't just block the background session — they block you too
- Rate limit wait time counts against `timeout_minutes` — 5 min waiting = 5 min less work
- Sessions that exhaust timeout during a wait fail with a Telegram failure notification
- Memory writes committed before failure are preserved

**Implication:** Don't run heavy background sessions during active foreground
work. Schedule long research sessions for idle periods.

## Failure Recovery

There is no resume path for failed background sessions. If a session fails:
1. Check the session output and any artifact path it reported.
2. Relaunch with the partial output or artifact path and ask it to continue.

Failure modes:
- **Timeout** → Telegram notification + any written artifact preserved
- **Rate limit during wait** → countdown expires → same as timeout
- **Crash** → Telegram notification, same recovery path

## MCP Tool

```
direct_session_run(
    prompt="...",
    profile="research",      # observe | interact | research
    timeout_minutes=120,     # 120 default, up to 240
    model="sonnet",          # sonnet | opus | haiku | fable
    effort="high",
)
```
