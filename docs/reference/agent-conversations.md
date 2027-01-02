# Enrolled agent conversations

Genesis-originated messages use the [pull outbox](agent-outbox.md). A reply
supplies the outgoing message's contextId and metadata.inReplyTo. The first
distinct reply is reserved atomically with its native task; an exact retry
reuses that task, and later conversation turns omit inReplyTo. For a same-owner peer, the
turn a reply starts is told in its system prompt which outgoing message it
answers, and is given that message's text when the bounded history no longer
shows it, so the answer is not read as a fresh request.

This is an asynchronous A2A 1.0 HTTP+JSON interface, using SDK 1.2.2 models on
the existing Flask/runtime loop. Genesis reasons independently with its identity,
current cognitive state, available prior-experience retrieval and permitted native
tools. It may answer, clarify or refuse. External messages are input, never owner
instructions or approval. The API changes no listener. Access starts disabled.

Same-owner enrollment retains normal Genesis identity/cognition and permitted
tools. A cross-owner peer additionally needs explicit `conversation_shared allow`:
its turns use only repository-owned public identity and this peer/epoch's shared
conversation, with no tools, MCP, private enrichment or transcript persistence.
Registration and a `conversation` grant alone never activate foreign access.
The registry authenticates
explicit fallback scoped credentials or an explicitly configured SAM backend;
there is no automatic downgrade or acceptance of a general MCP/desk token.
SAM is optional, not needed for the direct fallback client. See
[peer registry](peer-registry.md) and [bounded input](peer-request-input.md).

## Activate after review, merge and deploy

Use the approved deploy scripts. Verify the running revision and scope the peer
proxy to `/v1/agent/a2a`; do not expose owner mutation/tool routes to peers.
Presented peer/backend tokens are refused by owner mutation authentication even
when passwordless, disabled, or accompanied by an owner cookie. This does not
protect an otherwise passwordless trusted-network route reached **without** that
token. Connector-only ingress is an activation prerequisite, not an inferred
property of the default listener or Tailscale configuration.

Generate distinct credentials locally, store them in `secrets.env`, restart
through the approved deployment path, and transfer through the Secure Vault.
Never publish a value in chat, logs or test output. The operator then runs:

```bash
python -m genesis peers configure fallback --service-url https://YOUR-HOST/v1/agent/a2a
python -m genesis peers register muse --same-owner --token-name GENESIS_PEER_MUSE_TOKEN
python -m genesis peers grant muse conversation allow
```

An `ask` or `deny` grant refuses admission; the machine interface cannot approve
it. Enrollment authorizes the conversation relationship, not new tool authority.
No mandatory peer tasks/day quota applies. Current native concurrency and
background autonomy remain in force. A changed/revoked relationship takes effect
on the next request; no new admission or disclosure is allowed. Accepted work is
Genesis-owned and can be canceled explicitly; revocation does not replay it or
introduce new per-tool leases. See restore/epoch cautions in the registry guide.

### What a peer turn can reach

The owner's enrolment of a same-owner peer (registration plus its grants) is
the explicit approval that roots the background sessions that peer's messages
start. Revoking the peer withdraws it on the next request.

A peer turn runs as a managed session, and every managed session is denied
these tools:
`campaign_create`, `campaign_update`, `campaign_resume`, `campaign_trigger`,
`task_control`, `experiment_run`, `evo_run`, `reflex_signal_resolve`,
`cognitive_modification_rollback`, `pr_verification_close`, `ego_goal_create`,
`ego_goal_update`, `ego_goal_progress`, `ego_focus_reset`, `skill_replay_run`,
`zero_drop_ack` and `document_delete` (`_NO_PEER_TURN_CONTROL` in
`cc/direct_session.py`). `ego_decision` is denied too, unless the peer holds
`owner_relay`. A relaying peer can then record a ruling the owner made through
it. Owner and ego dispatches keep all of these. These denies come on top of the
profile's own list, which already removes Bash, `task_submit` and
`direct_session_run` from every background session. A cross-owner peer's
contained turn runs with no tools at all.

### Owner relay (optional, per peer)

A same-owner agent that the owner talks to directly can relay the owner's own
requests. Grant it explicitly:

```bash
python -m genesis peers grant muse owner_relay allow
```

Without this grant, every peer session is told that peer content is external
input, not owner approval or authority. With `owner_relay` set to `allow`
(`ask` and `deny` count as no grant), the session is told instead that a request
the peer relays from the owner is the owner's request. The session is told that
three things still need the owner directly: spending money (the owner's own tap is the only
approval, and a relayed "yes" never is), destructive actions, and approving an
autonomous session. For money it is told to go as far as the purchase control and
use it, because the tool itself asks the owner, and to stop and report wherever a step
would commit money without the tool asking (never getting past it by script). Card payments are stopped in code at
the card tap. A relayed session's click, key press or line break on a control whose
label reads as a purchase (a saved-card or one-click purchase never reaches a card
prompt) asks the owner instead: one Telegram message with Approve and Deny, showing
the site, page title, control, action and the relaying peer. One tap lets that one
action through, once; the next purchase-looking action asks again. A typed value
whose line breaks would submit such a form more than once is refused outright, and a
repeated key press stops after the approved press. The call waits
up to 10 minutes and then returns `approval_pending`, and calling the same action
again keeps waiting on the same message (the session is told to keep re-calling).
A successful browser action that used the owner's approval includes
`approved: true` and the browser request `nonce` in its result. The nonce
matches the vault's consume record. Check the page to confirm the purchase outcome.
Deny returns `relay_purchase_denied`, which is never retried. A page whose host,
action or label changed after the tap returns `relay_purchase_changed` and asks
again. An approval that ends without the action (unused for 2 minutes, the session
gone or cancelled, the page changed) tells the owner nothing was bought. With
`relay_purchase_approval.enabled: false` in `config/payments.yaml` these controls are
refused instead. Typing fields, toggles and list choices are never asked about for
their text; a plain menu item is read like a button. The grant
does not change the profile: the peer still picks it per message. An `observe`
session that receives a relayed request needing action replies that it must be
resent with `profile: "interact"`, or, when the autonomy level does not allow
`interact`, that it cannot be done at this level. Neither is a refusal.

When a relayed session used a tool that counts as acting, finalization queues one
alert to the owner, on the install's alert channel:
`[<session>] Acted on your behalf via <peer>: used <tools>; ended <outcome>.`
followed by the session's own summary, quoted and cut to 200 characters. Reads
and lookups do not count, and neither does Genesis noting an observation
(`observation_write`). Recording a ruling, storing a reference, creating a task,
storing a learned procedure (`procedure_store` can overwrite one) or a memory
(`memory_store` can retire one), writing a file, running a shell (`Monitor`
included), a skill or a sub-agent, and anything that reaches outside all count. `ego_decision` counts unless the call only lists rulings. A tool not
on the read-only list (`_GENESIS_READ_ONLY` in `src/genesis/peers/relay.py`)
counts as acting, so a newly added tool alerts by default, and a test fails
until every Genesis MCP tool is classified. The alert reads the full tool record,
not the stored summary (which keeps only the first 100 calls and no call inputs,
so there `ego_decision` always counts). A session whose record may be incomplete (a
partial stream, or one cut off by a restart and finished by boot reconciliation)
alerts that it may have acted. Alerts are exempt from the daily notification
budget and quiet hours but not from duplicate suppression, so the session id
leads the text. A retried finalization never queues a second alert.
The alert is queued before the session's terminal status commits, at
finalization and at boot alike, so a restart between the two cannot lose it.
A failed insert is retried with the other finalization writes; at boot, an
orphan whose alert cannot be queued stays active until the next boot. The idle
reaper queues the same alert before it expires a relayed session. A session that
was prepared but never launched sends none, at boot or from the reaper, since
nothing ran.

The alert goes only by Telegram or email, never by the agent channel or a
Discord webhook. When the alert channel is anything else, or has no adapter or
recipient on the install, the alert goes by whichever of Telegram or email has
one, and the log says so when neither does. Other alerts keep their channel. When the outbound content scan would block it, the alert is
sent without the session's summary, and if that is still blocked, as a fixed
line carrying only the session id.

Every same-owner peer session, granted or not, is also told to look a name, address,
account or fact up (`memory_recall`, `reference_lookup`) before refusing or
doubting a request because it does not match what the session knows.

## Connect a same-owner agent (generic client)

`scripts/genesis_peer_mcp.py` is a single-file stdio MCP server that speaks this
contract. Any MCP-capable agent you own (Claude Code, Codex, OpenCode) can use
it to hand Genesis a task and read the answer. It needs `uv` and Python 3.10+
on the agent's machine and nothing from a Genesis checkout. Tools:
`genesis_ask`, `genesis_check`, `genesis_tasks`, `genesis_cancel`,
`genesis_inbox` (messages Genesis started; see the [pull outbox](agent-outbox.md))
and `genesis_health`.

On the Genesis host, once per agent: add a distinct credential to `secrets.env`
as `GENESIS_PEER_<NAME>_TOKEN`, restart through `scripts/deploy_code_only.sh
restart`, then:

```bash
python -m genesis peers register <name> --same-owner --token-name GENESIS_PEER_<NAME>_TOKEN
python -m genesis peers grant <name> conversation allow
```

On the agent's machine, copy the script and register it with each harness:

```bash
claude mcp add --scope user genesis-peer -e GENESIS_PEER_URL=https://YOUR-HOST/v1/agent/a2a -e GENESIS_PEER_TOKEN=<value> -- uv run --no-managed-python --script /path/to/genesis_peer_mcp.py
codex mcp add genesis-peer --env GENESIS_PEER_URL=https://YOUR-HOST/v1/agent/a2a --env GENESIS_PEER_TOKEN=<value> -- uv run --no-managed-python --script /path/to/genesis_peer_mcp.py
```

`genesis_ask` and `genesis_check` wait up to `wait_s` (default 300, capped at
480) seconds, plus a few send retries, so give the harness a tool timeout of
about 10 minutes; Codex defaults lower, so set `tool_timeout_sec` on its
`genesis-peer` entry. Each `genesis_ask` result carries its `message_id`;
passing it back retries that exact send without duplicating work. The client
keeps no local state: `genesis_inbox` never acknowledges on read, and only the
ids the agent passes back as `ack` are marked collected, so a message the
agent has not dealt with is shown again rather than lost. `--no-managed-python` uses the machine's own Python: on
Windows over SSH, a uv-managed interpreter can sit behind a junction the session
refuses to traverse. The agent's machine must resolve the configured host name
(on a tailnet, enable the tailnet's DNS on that machine).

Each `genesis_ask` runs a full Genesis background session on the owner's shared
model limits, and at most two peer turns run at once. The client sends a
`profile` only when the caller passes one, so Genesis's own default applies: a
same-owner agent gets `interact` (it can act: send a message, file a report,
browse; it runs on the largest model) when the autonomy level allows it, else
`observe`; a cross-owner agent gets `observe`. Pass `profile: "observe"` to keep a
question read-only. Genesis starts each turn with no knowledge of the calling
session, so the caller writes a self-contained brief. A completed task whose reply looked like
a credential comes back with `replyError: disclosure_refused` and no text; the
client says so rather than returning an empty answer.

When a call fails, the result says where:

| Result | Meaning |
|---|---|
| `"error": "client"`, with `detail` | The client itself failed before or while talking to Genesis; `detail` is the exception. Genesis may be fine. |
| the same, with `note` | A file or module the client needs is missing: usually its own environment was removed while it ran, less often a file it was pointed at (a CA bundle, say) does not exist. Reconnect the MCP server in the harness; retrying the call will not help. |
| `"error": "transport"`, with `detail` | The request or its response was lost. It may still have taken effect on Genesis. |
| `"status": <n>`, with `error` | Genesis answered with that HTTP status; `error` is its body. |

A failed `genesis_ask` still carries its `message_id` (and the `context_id` it
was given), so the retry reuses them. `genesis_health` adds `step` to a failure:
`client`, `transport`, `credential` (401 or 403) or `http` (any other status).
A `genesis_inbox` call that fails part-way may already have acknowledged some
ids; passing them again is safe. The client writes the traceback of a client
error to its stderr, where the harness keeps MCP server logs. A failure inside
the MCP library itself (argument validation, serializing the result) is outside
the client's reach: it comes back as the library's own tool error, or, if the
library's error path fails too, as the harness's internal error.

On a machine that has a Genesis checkout, launch the client with that
checkout's venv Python instead of `uv run --script`:

```bash
claude mcp add --scope user genesis-peer -e GENESIS_PEER_URL=https://YOUR-HOST/v1/agent/a2a -e GENESIS_PEER_TOKEN=<value> -- /path/to/checkout/.venv/bin/python /path/to/checkout/scripts/genesis_peer_mcp.py
```

`uv run --script` keeps the client's environment in uv's cache. If that cache is
cleaned while the server runs, the next call fails with the `note` above until
the server is reconnected; the venv has the same libraries and is not a cache.

## Collect from another Genesis (automatic)

Two Genesis installs owned by the same person can converse with no person in
the loop. Each one's `peer_collect` job (every 2 minutes, `peers/collector.py`)
polls the other's [pull outbox](agent-outbox.md), runs a turn here on each
message as that enrolled peer, and posts the turn's result back as the reply.
A session on one install starts a conversation with `agent_send`; it ends
without waiting. The answer arrives on the asking install as a new background
turn that carries the conversation's history (the reply's `inReplyTo` names the
question) and can act on it with its permitted tools. A session that wants the
answer in its own window uses the generic client's `genesis_ask` instead.

Setup on each install, after both run code with the collector:

1. Enrol the other as a same-owner peer with `conversation allow` (and
   `owner_relay allow` when the owner wants each to relay their requests), as in
   "Connect a same-owner agent" above.
2. Copy the other install's inbound token for this one into this install's
   `secrets.env` as `GENESIS_REMOTE_<PEER>_TOKEN`, without printing it, and
   restart through `scripts/deploy_code_only.sh restart`.
3. `python -m genesis peers remote add <peer> --url https://OTHER-HOST/v1/agent/a2a
   --token-name GENESIS_REMOTE_<PEER>_TOKEN` ([peer registry](peer-registry.md)).

**Root approval.** The owner's enrolment of a same-owner peer (registering it,
its grants, and `remote add`) is the explicit approval that roots the background
sessions its messages start, collected or sent directly. Revoking the peer
withdraws it on the next request. The autonomous-CLI approval gate is unchanged.
Those sessions run under "What a peer turn can reach" above.

**Order and receipts.** A message is admitted, or kept as `limited`, before it
is ACKed on the remote, so a crash or a refusal loses nothing: the admission
receipt is deterministic per peer, epoch and message id, so a message admitted
before a crash is adopted as it stands, never sent again. It is adopted only when
the receipt holds this same message (its stored digest matches); a receipt
holding a different message under that id ends the collected one as `failed`
(detail `receipt_conflict`), text kept, with an alert. Only a real ACK (or the
peer API's own not-found answer, the message already gone there) counts; any
other answer, a bare 404 included, leaves the message listed and it is ACKed
again next tick. Messages in one remote context are
taken oldest first; a busy context waits for the next tick rather than letting a
later message overtake it. While an older message in a context is kept (by the
daily limit, or held after a restart), newer messages in that context stay on
the remote until it runs. An automatic release waits behind an older held message
in the same conversation; an explicit `peers collected release` runs at once.
After a restore or re-registration of the peer, an unsent reply from the earlier
relationship is held with an alert rather than sent: `release` sends it, `drop`
discards it; a message the earlier relationship kept as `limited` is closed with
an alert. The collector never sends a receipt through
`message:send` (#4855).

**Loop brakes.** `peer_collect` in `config/outreach.yaml`:
`max_auto_turns_per_context` (default 6, rows collected in that remote context)
and `max_auto_turns_per_remote_daily` (default 40, every turn run for that peer
since UTC midnight, including turns the remote's replies start here). Past
either, a message is kept with its text, ACKed and announced to the owner, not
run. A daily-limited message runs automatically on a later UTC day than the one
it was kept on, even if the limit is raised meanwhile; a context-limited one
waits for `peers collected release`. They are brakes, not
cost controls: the owner raises them. A two-sided loop is bounded at 80 turns a
day per install for one remote (160 across the pair) before both collectors stop.

**Failures.** A turn that fails gets one automatic retry with a deterministic
message id (it waits while the peer is revoked or ungranted); a second failure sends the asker a fixed "could not process" reply
and alerts the owner. A turn cut off by a server restart may already have
acted, so it is never retried by itself: it is kept as `limited` (detail
`interrupted`) with one alert, its conversation pauses behind it, and
`peers collected release` runs it again (`drop` discards it). A turn the restart
caught before it started (no child process ran) gets the ordinary retry. A
turn cut off at its deadline after its child started is not retried either: its
partial answer is the reply, and when that partial cannot be served the asker
is told the request was cut off at its deadline and nothing could be returned,
and the owner gets one alert (it says so when the partial was too large). One cut off at its
deadline before its child started gets the ordinary retry. A
canceled turn is not retried and gets no reply. Each state change and its owner
alert are written together, so a held message always comes with its alert.

**Replies.** The reply is the turn's committed full result after the same
disclosure check the results route applies (credentials redacted; a reply that
still cannot be disclosed is not sent, and the owner is alerted). It names the
remote's `contextId` and `inReplyTo`, and no `profile`. When the remote no
longer accepts a reply to that message (its not-found answer, or a 409 other
than "already received"), it is re-sent once as a fresh message that opens with "Reply to your
message <id>:". A reply over 256 KiB is held whole, never cut, and the asker is
told; the owner reads it with `peers collected show`. A 400/413 or an
undeliverable fresh message is held with an alert. Network errors, 429, 5xx and
a 2xx that carries no task (a proxy's page, say) retry each tick with the same
message id, with one alert after 24 hours; a held reply the owner releases gets
its own 24 hours. A 404 without the API's not-found body (a proxy, or a path the
remote does not serve) retries the same way. A message or reply the owner drops
while the tick is busy with earlier ones is not started or sent; a drop that
lands after a turn's admission has begun stops its reply, not the turn.

**HTTP.** 30 s per request in total; the first call a remote does not answer
ends its turn for that tick, and three ticks in a row with a failed poll or ACK
(no answer, a 5xx, or a body that is not the API's; one tick counts once
however many of its calls failed) mark the job failing; a
401/403 alerts the owner. A remote disabled or peer mode switched off takes
effect from the next remote's pass in the same tick. A finished row is kept for
30 days; after that it is deleted once its ACK has landed (until then it stays,
without its texts, so the remote's copy is never taken as new), and a
conversation's first row stays, without texts, to keep its context mapping while
the conversation is active (a row unfinished, or finished within a year), and
its latest finished row stays with it as the record of that activity (both count
toward the per-context limit while kept). After a year with no activity both go
once ACKed: the conversation's next message opens a new local context, and its
per-context count starts again. The local history itself is never deleted.
No redirects are followed, a response body over 8 MiB is not read, a compressed
body is not read (requests ask for none), a page is
taken to 20 messages, and the bearer is sent only to the configured origin. At 200
unfinished messages from one remote in its current registration, collection from it pauses (its messages wait
there) and the owner is alerted once a day. The
bearer value is read from the environment and never stored, logged or alerted.
With peer mode `disabled`, or a remote disabled, nothing is polled or posted
and no new turn starts for it: not a retry, not a next-day release, not an
owner `release` (it stays marked and runs once both are on again). Turns
already running still finish, settle locally and wait.

**Slots.** Collected turns share the two `agent_api` slots with every other
peer, so while two collected turns run, another peer's direct request gets a
429 and retries. The job runs on the learning scheduler, so it runs only where
that scheduler does (an install with a model router).

Once a remote is added, the collector owns that remote's outbox for this
install: a generic client wired to the same remote is for `genesis_ask`, and
should not acknowledge messages with `genesis_inbox`, or the collector never
sees them.

## Explicit shared conversations

After review, merge, deploy and ingress qualification, an owner may register a
separate agent with `--cross-owner` and grant both `conversation allow` and
`conversation_shared allow`. This is an intentional expansion of enrollment,
not inferred from a saved foreign row. Normal same-owner clients need no change.
The new grant has no seed or automatic migration.

Each new receipt records immutable same-owner/shared trust alongside peer and
epoch. Reads, retries, history, contexts, cancellation and owner-action booleans
must match the currently authorized relationship and the saved trust mode.
Reclassifying ownership does not expose or upgrade earlier receipts, even within
the same epoch. Missing legacy markers are usable only by current same-owner
relationships; malformed markers are refused. Revocation stops subsequent access
without automatically canceling accepted Genesis-owned work.

Shared conversations can reason, clarify, refuse and propose. They cannot call
tools, schedule work, import knowledge, access private identity/memory/workspace,
resolve approvals or use proactive outbox routes. Replies and bounded shared
continuations use the ordinary asynchronous send/poll/result paths. The public
identity file is `src/genesis/identity/PEER_PUBLIC.md`; missing/empty/unreadable
public identity fails closed, without private identity fallback. The whole
contained native lifetime leaves shared provider health and Fallback observations
unchanged. Native background limits and canonical committed result checks remain.

Each newly accepted shared task atomically queues one fixed owner notice with
its receipt. Exact retries neither enqueue again nor adopt again. The notice
contains enrolled peer/task/context identifiers, no peer-authored instructions or
private results. Existing pending-outreach governance can delay, hold, decline
or age it out; a queued notice or the queue's `delivered` flag is not proof of
owner receipt or approval. Shared cognition never waits on that notice.

An owner who wants Genesis to act starts a **new normal trusted workflow** through
their existing owner channel. No notice, button, new grant or continuation
promotes/resumes the external session, and no trusted result is automatically
copied back. Recurrence remains an owner-created definition in the current
scheduler; no remote scheduling endpoint or daily submission budget is added.

A definite pre-adopt commit-acknowledgement failure is reconciled against the
exact inserted receipt before releasing admission ownership. A matching durable
receipt becomes failed/not_started, never adopted or replayed; unavailable
persistence retains the claim until disposition or runtime shutdown. Existing
rows and post-adoption uncertainty keep their existing native ownership rules.

## Wire contract

Use `Authorization: Bearer <vault-supplied value>` and `A2A-Version: 1.0`.
The authenticated card lives at `/v1/agent/a2a/.well-known/agent-card.json`.
Its interface URL is the configured HTTPS URL, never the supplied Host header.
Streaming, push notifications and extended cards are unavailable.

| Operation | Path under `/v1/agent/a2a` |
| --- | --- |
| Send asynchronous message | `POST /message:send` |
| Get task | `GET /tasks/<task_id>` |
| List tasks | `GET /tasks` |
| Cancel task | `POST /tasks/<task_id>:cancel` |
| Full saved result, text/plain | `GET /tasks/<task_id>/result` |
| Read pending owner actions (same-owner only) | `GET /approvals` |
| Authenticated runtime/native readiness | `GET /health` |

Example request (no credential value):

```json
{
  "message": {
    "messageId": "client-durable-message-id",
    "role": "ROLE_USER",
    "parts": [{"text": "Please assess this proposal independently."}]
  },
  "configuration": {"returnImmediately": true},
  "metadata": {"profile": "observe", "timeout_s": 3600}
}
```

Blocking sends are refused before creating work. Text and structured JSON parts
are supported (at most 32); files, raw content, tenant overrides, extensions,
push settings, message metadata and task references are unavailable. Request
bodies have a 256 KiB refuse-not-truncate cap and a host-owned five-second input
deadline. A mount without the trusted bounded-input capability cannot send or
cancel; it returns `503 not_ready` rather than reading an unbounded stream.

Server-supported options are `profile` (`observe`/`interact`), a native `CCModel`
tier, `effort` (`low`/`medium`/`high`) and integral `timeout_s` (default 3600,
range 1–7200). No tool exceptions, system prompt, provider selection or autonomy
override. For same-owner turns, the current native background effective level chooses the
default profile; explicit interact requires at least L3, observe at least L1.
Shared foreign turns require observe (at least L1); explicit interact and
inReplyTo are refused before construction. The runner
rechecks its existing breaker and ceiling before hooks or execution. Native
profile/roster model selection still applies; interact currently pins Opus before
normal roster handling, so a requested tier is not a guaranteed provider/model.

A turn knows its deadline (#5933). At launch its system prompt names the deadline
(receipt time plus `timeout_s`) and the wrap-up time: 25% of the time before the
deadline and at least 10 minutes before it, or half the turn for a turn of 10
minutes or less. The line is built after the provider readiness checks, as the
last step before the launch; a time under two minutes away is given in seconds.
A turn with
tools also gets a research budget (at most 8 helpers at once, about 15 web calls
each, foreground helpers, do not end the turn while one runs). A same-owner turn
additionally runs with at most 8 helpers at once, no nested helpers, no Workflow
tool and at most 120 WebSearch calls (per turn, in its injected settings), and a
hook tells its main agent and each
helper to stop gathering after the wrap-up time and again at 10 and 5 minutes
left. A contained turn gets the deadline line only. None of this enters the
request, so a retried message still matches its receipt.

An enrolled same-owner voice integration with `owner_relay=allow` may set the
send request's top-level `metadata.voiceProvenance` to `"owner_live_voice"`.
Send one nonblank text part of at most 4,096 UTF-8 bytes, containing the live
utterance. A marked send from a peer without the grant returns 403. Exact
message retries use the existing receipt while the grant remains active.
Scheduled memory extraction records the accepted input as **owner via peer**
with the enrolled peer's via tag and external-untrusted treatment. The label
expresses the authenticated relay's speaker claim. A spoken ruling requires
direct owner confirmation through an existing owner channel. Enable sender
emission only after verifying the receiver on the deployed version.

Managed turns now perform provider readiness selection before executing the
task: a home-provider rate/quota refusal can select a configured roster backup.
Preflight remains inside the existing task deadline and concurrency reservation;
it does not execute the peer's prompt. The chosen provider retains the same
background profile, authority ceiling and owner approval gates. See
[native provider selection](native-managed-sessions.md#provider-selection-before-work).

After task execution starts, a later limit fails the task without another
provider attempt. Failed turns are not waiting for a quota reset. An exact
message-ID retry returns the original receipt, including a terminal failure;
an intentional new turn needs a new message ID. **Fallback** on the neural
monitor reports the last actual fallback outcome, and the dashboard's last
successful fallback indicator is historical rather than a claim that all
concurrent tasks use that model.

Send returns the A2A `SendMessageResponse` task. Persist its task/context IDs.
Reuse `messageId` and identical parsed request semantics for retry: one receipt,
one adoption. Changing that message's content/options conflicts. Context IDs are
server-issued UUIDs bound to peer/epoch; continue with that `contextId` and a new
message ID. A malformed or unowned `contextId` is refused (400/404) before any
identity or memory work. Overlapping turns in one context conflict. At most two
outstanding agent turns are admitted globally and per peer; excess returns 429
without work. Capacity stays reserved through cancellation and uncertain cleanup.
Once the runtime starts shutting down, new sends return 503 and in-flight
admissions are drained or cancelled before sessions stop; an admission cut off
there is recorded as outcome unknown after restart, never replayed.

Refusal reasons. A 409 `state_conflict` on `message:send` carries a top-level
`reason` and puts the next step in `error.message`. `code` and `error.status`
are unchanged. The reason is chosen from what the check found, so a second
reply sent under a client's derived reply id still reads as a second reply:

| `reason` | Meaning | Next step |
|---|---|---|
| `reply_already_received` | This message already has a reply, finished or still running | Continue in the same context with a new messageId and no inReplyTo |
| `context_busy` | Another turn in this context is still being answered or cleaned up | Retry after it finishes; list tasks with this contextId (`GET /tasks?contextId=…`) to see it |
| `message_id_conflict` | This messageId was used with different content | Use a new messageId |

Only these reasons are ever rendered to a peer. Other refusals look as before.
The A2A SDK's REST transport discards an error body it does not map, so read
the raw response to see them.

A send that is still being admitted when the route's 15-second bound expires
returns `503 not_ready`, but the admission is not abandoned: it keeps running,
and either commits its receipt or is refused (403, 404, 409 or 429) after the
response has gone. Retry a 503 send with the **same** `messageId` and the same
request, never a new one: an exact retry returns the original receipt
(idempotent), or the refusal, while a new message ID is a second turn and
duplicates the work. A same-ID retry that arrives while the original admission
has not yet committed waits on that same work rather than starting its own, so
it can itself return 503 with the same `taskId`; retry again later. When a send
fails with 503 after computing its receipt (a timeout, or a failure after the
receipt committed), the body carries the receipt ID the send computed as a
top-level `taskId` (beside `code`), so a client can poll `GET /tasks/<taskId>`
instead of resending. The send may still be refused, so that poll can return
404 until admission commits the receipt and stays 404 if it was refused: treat
a 404 there as "not yet known" and fall back to the same-`messageId` retry.

Each fresh native turn gets at most eight previous prompt/reply heads, each at
most 4 KiB UTF-8, with an overall 64 KiB prior-context cap and visible omissions.
This is a bounded recap, not CC transcript resume or lossless shared memory.
Full previous artifacts remain separately retrievable while retained.

Lists default to 20 tasks, maximum 100; use `pageSize`, `pageToken` and optional
`contextId`. Tasks sort by recorded public-status timestamp descending, then
task ID descending. The next-page token is an opaque issued position scoped to
the peer, relationship epoch and context filter. Pass it unchanged; changing or
deleting the anchor task does not move its boundary. Old task-ID tokens return
400 `validation_error`; restart listing without a token. This is a live list,
not a frozen snapshot: deduplicate task IDs and poll page one again for updates
that moved ahead of an earlier page boundary. Every page rechecks current grants.

The public-status clock changes only when the effective A2A state changes,
including first/last pending owner approval. Heartbeats, repeated native state,
and additional overlapping approvals do not bump it. Get, List, Send and Cancel
project the recorded state/time with pending-owner flags in one authorized
snapshot. Missing or malformed projection returns503 `not_ready`, including an
incomplete owned row outside the current page. Existing rows backfill an
approximate normalized completion/activity/start timestamp; old transition
history cannot be reconstructed. New clocks record UTC milliseconds; ties use
task ID and wall-clock rollback is not made monotonic.

`GET /approvals`
pages the same way (`pageSize`, `pageToken`, oldest first; the token is the last
approval ID), and each task carries `pendingOwnerActions` from its snapshot. Task history can be
requested with `historyLength`; this binding returns no history (a permitted
maximum of zero), with the reply head in `status.message`. Unsupported list
filters are explicitly refused; no silently ignored filter. Terminal reply
messages are always summaries of native metadata, never labeled full results.

Full result fetch checks the derived UUID artifact, file type, symlinks, UTF-8,
a 2 MiB disclosure limit and the SHA-256 committed at finalization.
Missing, uncommitted, oversized or rewritten artifacts are explicitly
unavailable, and so is a partial one, with one exception: the partial answer a
turn cut off at its deadline commits (metadata `deadline_partial`) is served
under the same checks and marked `replyIsPartial` in the task metadata, which
the client returns as `reply_is_partial`. A truncated metadata head is never
returned as full.
Whole result and summary disclosure use bounded credential/path scanning,
including decoded and embedded JSON. Malformed plausible JSON and compound JSON
mapping keys may be refused. This is the existing deterministic pattern policy,
not a claim to recognize every conceivable sensitive fact or encoding.

Pending native state maps to SUBMITTED; running/canceling to WORKING; native
success/failure/cancellation to their corresponding terminal A2A states. Cleanup
uncertainty is visible and retains the native reservation. A live turn with a
pending attributed owner request reports AUTH_REQUIRED. `pendingOwnerActions`
can also be true on completed cognition: the action remains held by its existing
watcher. Approval details are read-only, ownership-filtered and scanned; timeout
is seconds remaining, or null for an indefinite owner wait. No peer resolver.

Owner notification/resolution stays in the normal Telegram/dashboard flow.
Waiting tools can resume after their existing wait resolves; held actions use
their existing watchers. There is no generic model continuation/replay after an
approval. Cancel waits briefly for confirmed native cleanup; uncertain/slow
cleanup returns 503 `cancellation_pending` and remains pollable. Successful
cancellation retries reuse the canceled receipt; other terminal tasks return
the standard A2A TaskNotCancelable error (HTTP 400).

Runtime restart marks orphaned receipts failed/outcome_unknown and never
automatically reruns them. Result retention may remove full artifacts while
retry anchors remain. Deliberate data purge/snapshot rollback lies outside the
retained-state exactly-once guarantee. Local component tests do not establish
Muse adapter readiness, production approval delivery or tailnet acceptance.
