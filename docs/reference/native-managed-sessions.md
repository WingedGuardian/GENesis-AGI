# Prepared native background sessions

Machine connectors can use `DirectSessionRunner.adopt` to run an already
persisted `cc_sessions` receipt through the existing native invoker and profiles.
This is an execution primitive, not an enabled network connector. Ordinary
`spawn` callers retain their existing defaults and delivery/parking behavior.

## Provider selection before work

Roster-eligible managed invocations check provider readiness before sending the
task prompt. The home model is checked first; a classified provider refusal
advances through credentialed alternatives in the configured CC roster order.
Unusable backup entries are skipped; a misconfigured home or explicit pin fails
without trying another provider. Other failures stop selection. Explicit
provider pins, including native Claude, receive a single-provider readiness
check. Unpinned routing opt-outs retain direct execution. Foreground-only
`gmodel` catalog entries are not added to
the automated roster.

Ordinary checks use a fixed diagnostic prompt, safe mode with OAuth support,
`--tools ""`, and an empty strict MCP configuration. A complete exact response
and an observed empty tools/MCP inventory are required. The check carries no
task content or resume state. Each check receives an invocation timeout of up to
90 seconds within the receipt's existing absolute deadline and runner slot;
there is no separate task budget.
These extra inference calls consume provider quota and may incur provider fees.
Checks disable CLI session persistence, so deleting their scratch directory
does not leave separate probe transcripts in the CLI's project tree. Actual
task transcript persistence is unchanged. Informational limit events and usable
overage do not reject readiness; a final effective refusal does, even alongside
the exact readiness answer. Later allowed state can supersede an earlier refusal.

Ordinary streaming uses the same final effective quota state, with or without
a result event. Informational events do not mark provider health rate-limited
or suppress the ordinary empty-output signal. A final refusal preserves any
nonblank answer while updating provider health; without an answer it raises a
rate-limit error. Missing output after a dropped stream line retains its
non-replayable error instead of authorizing another execution. Actual model
tier downgrades are still reported independently of quota classification.

Once selected, one provider executes the real task through the existing native
profile and approval gates. A successful readiness check cannot guarantee that
the subsequent task will finish: a later limit or failure ends the task without
switching providers, parking, or replaying effects. Cleanup uncertainty retains
capacity and the probe directory. The idle recovery worker also suspends further
probes after uncertain cleanup until runtime recreation. Confirmed readiness
for the current home provider clears its shared unavailable status, even when
no fallback ever succeeded. A matching fallback banner is then retired.
Confirmed refusals from the still-current home update shared rate/quota health;
standby and pinned-other outcomes cannot overwrite it. Restart reconciliation
remains unchanged.

Receipt metadata records `provider_attempts`, `home_provider`,
`execution_provider` and the selected endpoint context without credential
values. The endpoint is pinned from the same roster snapshot as execution.
The neural monitor's **Fallback** entry records actual execution outcomes, not
probe success; a failed or cancelled selection does not replace the last actual
execution observation. Private prompts, results and provider error prose are
omitted. Home refusals remain in the receipt rather than the standby-peer
availability store. The first successful managed fallback in an outage emits
the existing owner switch alert once; later successes do not repeat it.
The existing idle recovery worker uses the same enforced readiness check while
retaining its 30-minute cadence and 300-second per-check bound.

Construct a server-owned `DirectSessionRequest(managed=True, notify=False,
source_tag="agent_api", caller_context="agent_api:<receipt>")`. Only `observe`
and `interact` profiles are supported in this mode; tool exceptions and origin
delivery are refused. A managed session is also denied the owner-authority
control tools in `_NO_PEER_TURN_CONTROL`, and `ego_decision` unless the request
carries `owner_relay` (#5502; the list is in `agent-conversations.md`, "What a
peer turn can reach"). `timeout_s` must be an integer from 1 through 7200 seconds.
The normal background autonomy circuit breaker still applies. Effective
background authority must permit observation (L1) or interaction (L3); missing
authority fails closed. The child has external provenance and is unattended.

Use `managed_session.prepared_metadata(request)` and the canonical
`cc_sessions.create(..., commit=False)` inside the connector's private atomic
admission transaction. The row must have `session_type="background_task"`,
`channel="agent"`, and `origin_class="external_untrusted"`. Persist identity,
idempotency and caller attribution in that same transaction. The connector
must prove that its private admission connection and the runtime use the same
database. Commit before calling `adopt`; never enqueue that receipt for replay.

`adopt` verifies the receipt fingerprint and registers it before awaited start
hooks. It refuses foreign, changed, terminal and already-adopted rows. A valid
receipt whose task cannot be constructed becomes failed with `not_started`.
Exact client retries are the connector's responsibility: return the saved
receipt without calling `adopt` again. Ordinary receipt deletion refuses
`source_tag="agent_api"`, retaining the retry anchor.

The supervisor owns the entire wait for start hooks, a runner slot and execution.
The deadline starts when receipt metadata is prepared. `cancel(id)` signals the
supervisor and is safe to repeat. Cancellation before its first step starts no
hooks or subprocess. Subprocess cancellation retains registration until the
leader has exited and its process group is confirmed absent. An OS refusal is
unknown, not confirmation. A stuck drain or failed receipt persistence holds
capacity; it must not be mistaken for a completed cancellation. Runtime shutdown
signals managed supervisors within its existing bounded shutdown grace.

Creation errors without a process handle are also unconfirmed: pipe setup can
fail after the OS child starts. They set `cleanup_unconfirmed=true` and retain
the active receipt, including through repeated cancellation. This mode does
not infer safe pre-exec failure from an exception class. An owner-authorized
service restart ends the supervisor and boot reconciliation records
`outcome_unknown`; it does not confirm cleanup of separately scoped children.
Actual child teardown requires scope/runtime or operator evidence. There is no
automatic replay or recovery endpoint.

Server-owned `contained_peer=True` additionally requires managed observe mode,
an explicit public system prompt and no skills/planning additions. It bypasses
the owner identity/context/MCP builders and uses the tools-free contained CLI
policy for readiness, auth/version helpers and actual work. The whole managed
lifetime, including finalization, cannot update shared provider health, banners
or Fallback observations. Default-false requests keep their existing receipt
fingerprints. Contained work has no transcript pointer; its committed full
artifact remains available. This execution primitive does not authorize foreign
peers by itself. The conversation front door sets the marker only after current
shared-conversation authorization and immutable receipt-trust checks; same-owner
turns retain the default. See [contained peer execution](peer-execution.md) for
the exact execution contract and [agent conversations](agent-conversations.md)
for admission and owner-notice boundaries.

Private invocations withhold raw execution/callback diagnostics and error span
text, including exceptions escaping to ancestor spans and the enumerated tracing
loggers. Child tool tracing is disabled for this mode because the ordinary trace
hook records argument and path previews. Concurrent ordinary sessions retain
their diagnostics. Owner notification and approval paths are not disabled.

Results preserve the existing `output_text` head (20,000 characters), tool
counts, transcript reference and error fields in metadata. Full text is
atomically published as UTF-8 with private file permissions at the existing
`~/.genesis/output/bg-session-<id>.md` convention independently of Telegram.
`native_state` distinguishes `pending`, `running`, `cancelling`, `succeeded`,
`failed` and `cancelled`. Consumers must check both terminal row status and
structured state; a legacy `completed` row alone is not a success receipt.
`result_committed` and `result_path` distinguish available full output from
publication failure. Missing CLI result or truncated background work cannot be
reported as managed success; `result_partial` and `stream_lines_dropped` report
partial output or incomplete telemetry. Provider errors are classified without
persisting their diagnostic text. Managed work never enters automatic parking.

At native runner initialization, remaining active agent receipts from the old
runtime become failed with `outcome_unknown`, before the new runner is exposed.
They are never replayed. A live registered receipt is excluded from the stale
background reaper. Retained receipts survive normal restart, not deliberate
database deletion or rollback. Existing output-file retention is independent:
a connector must verify the artifact exists before promising a full result.

## Partial result at the deadline

A turn cut off at its deadline after its child was spawned commits the answer it
had so far (#5933). `cc/turn_capture.py` keeps, as the stream arrives, the main
agent's text since its last tool call, each helper's latest text or final report
(whichever arrived last), and the files the agents wrote: a write counts once its
result arrives and is not an error, so a refused or failed write, and one still
in flight at the cut-off, are not listed. Finalization builds the result from
them: a header saying the turn stopped at its deadline after N minutes (counted
from the first stream event), the main text, "Findings so far" with the newest
first, the whole section within 64 KiB (the newest is kept whole while the result
is within the result route's size limits, else a line gives its size, and a line
counts any left out), and "Files written" outside the session's own sandbox. The
size is one check, `result_fits` in `peers/disclosure_scan.py`, which applies the
route's two 2 MiB limits: the bytes as stored, and the serialised size after
credential redaction. It is a size check only: the disclosure check's other
refusals still apply when the result is served. The row stays
failed with `deadline_exceeded`; metadata carries `result_partial` and
`deadline_partial`.

The stream carries only finished messages, so a report still being written at
the cut-off is not in it, and a main agent cut off between a tool call and its
next text has none. When nothing had finished, the result is one line saying so,
and a collected turn still posts it rather than running again for another full
deadline. This capture cannot recover that case: a turn has to have written
something before its deadline for there to be anything to return. The main agent's
text is never cut. If the partial cannot be built or written, or is still over
those limits (then also marked `partial_too_large`), the row keeps both flags
with `result_committed` false and `result_unavailable`: a caller polling the
task sees that failure, unmarked, and a collected turn's asker is told the
request was cut off at its deadline and nothing could be returned.
A turn whose child never spawned commits nothing new and keeps the ordinary
failure; the evidence is the runner's own in-memory record of the spawn, so an
unreadable spawn record never makes a partial. A worker that returned its own result after the timeout but before the
cancel took effect keeps that result and its outcome.

## What the session row records

The code: `cc/turn_capture.py` reads the stream as it arrives and the
transcript files, and `cc/turn_record.py` holds the launch write and the run
record finalize writes.

A managed turn records what actually ran (#5933). When the stream's first `init`
event arrives, a background task writes the Claude Code session id to the
`cc_session_id` column and the id and transcript path to metadata, in one
transaction on its own connection, so a restart mid-run still leaves them. A
contained turn runs without a transcript and records the id only. Finalization
waits up to 5 seconds for that write; past it, it cancels the write and records
the same values itself. Finalization writes the metadata and the session-row
columns in one statement: the session id, the model the `init` event reported
(`model_unverified: true` in metadata when it reported none, or when no `init` was
recorded) and the token totals. Only a session id in UUID form reaches the row; the
validated `init` id wins over the run's own. Metadata `model_used` takes the same
model as the column.

**Tokens.** When Claude Code's result event arrives, the token columns take the
input and output tokens of its `modelUsage`, summed over every model: that covers
every agent in the session. The event's own `usage` counts the main agent only,
and measured runs with helpers showed it at a half to three quarters of the
total. A cancel that lands after the result event (during the child's cleanup)
records the same figures.

A run cut off before its result event, or one whose result event lacked a valid
input and output pair, takes its token columns from the session's transcript and
its helpers' transcripts, including Workflow workers' files under
`subagents/workflows/` (latest usage per message id, metadata
`transcript_usage`). A helper's own file can keep its last message's early
usage, so that message takes the final usage the main transcript records on the
helper's Agent tool result. On completed runs these totals matched Claude Code's
own on all four counts when measured. On a cut-off run they are exact for every
finished message and miss any message in flight, and a helper with no result yet
(still running, or started in the background) keeps its file's figure, as does a
Workflow worker's last message, which never gets a tool result there, so
`transcript_usage` always carries `lower_bound: true`. Only regular files are
read, and a count of 2^53 or more is not taken as a count, so no total can
overflow the integer columns; only a UUID `init` session id is recorded, since it
names the transcript file.

A contained turn has no transcript; its token columns are left as they were and
the stream's sums go to metadata `stream_usage` with `lower_bound: true`, because
a streamed line carries the usage from before its message finished and
under-counts output tokens. A same-owner turn whose transcript cannot be read is
recorded the same way, with a warning in the server log.

A turn that was never spawned (no spawn record) and showed no stream made no
model call: it records zero tokens and cost 0.0 as known figures. A spawned turn
whose stream showed nothing is treated like any other started run.

**Cost.** The cost column is written only when Claude Code reported a cost. A run
cut off before its result event, or a result that carried no cost, gets
`cost_unknown: true` in metadata and the column is not written. The column's
default is 0.0, so such a row still reads 0.0 there; metadata is where it says
the cost is unknown (#5964 tracks showing it as unknown where the column is
read). Metadata `usage` holds null, not 0, for any figure that is unknown, and
boot reconciliation never writes an unknown cost or token count to the columns.
