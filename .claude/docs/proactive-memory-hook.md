# Proactive Memory Hook (thin client)

`scripts/proactive_memory_hook.py` is the Claude Code `UserPromptSubmit` hook
that injects relevant memories before each of your prompts. Since the
thin-client flip it is a **client of the genesis-server recall engine**, not a
reimplementation of it.

## How it works

1. **Session-local awareness** (always, in-process): heartbeat + concurrent-
   session tags, intent-trail/pivot detection, recent-activity summary, the H-1
   working-set measurement, and the ambient session-awareness fold.
   The hook used to print local `[Code] symbol — location` hints from
   `code_symbols`. Removing that lane was decided on 2026-11-07: across 15,412 hints
   sessions actually received over 30 days, 34 (0.22%) were followed by a touch
   of the hinted file within 15 tool calls, while they appeared in 74% of recall
   injections.
2. **Recall** (delegated): the hook POSTs `{prompt, session_id, profile:"cc_hook",
   file_keywords, suppress_ids, trigger}` to `POST /api/genesis/hook/recall`. The server
   engine (`genesis.memory.proactive.proactive_context`) runs the full pipeline —
   FTS5 + vector recall, reranker, entity lane, graph expansion, injection
   defense, intent-aware budget, procedure surfacing — and returns print-ready
   `lines` plus structured `results`, `procedure`, `shadow`, and the prompt
   `embedding` (which feeds the ambient fold). The hook prints the lines and
   records the working-set measurement.

Because recall lives in exactly one place, every memory improvement (reranker,
graph expansion, new lanes) reaches the hook automatically — no more shipping
each change twice.

The endpoint path also re-applies the two content-quality guards the old fork
had (they were hook-only, never in the shared `memory_proactive` MCP tool):
malformed rows (`provenance.is_garbage` — raw JSON observation blobs, YAML
frontmatter, NULL) and non-intentional `knowledge_base` hits (only
`extraction_job`/`knowledge_ingest`/`knowledge_ingest_source`/`reference_store`/
`curated` — the dashboard file/URL upload pipeline — survive; the collection is
otherwise majority surplus/recon crawl). These run
inside `_proactive_impl` (gated by a `filter_noise` flag the endpoint sets and
the MCP tool leaves off) — in the backfill loop and before external-content
wrapping, so a dropped noisy hit is replaced by the next safe candidate and the
garbage check sees raw content. Predicate: `provenance.is_proactive_noise`.

## Modes — `GENESIS_PROACTIVE_HOOK_MODE`

| value | behaviour |
|-------|-----------|
| `server` (default) | call the endpoint; degrade to FTS5 on any failure |
| `local` | skip the endpoint, always use the FTS5 degraded path |
| `off` | session-local awareness only, no memory recall |

`GENESIS_PROACTIVE_HOOK_URL` (default `http://127.0.0.1:5000`) points at the
local genesis-server; override it if you run the server on a non-default port.

## Turn kinds

Claude Code fires this hook for the owner's prompts and also for text the
harness submits itself, and its input has no field saying which. The hook reads
the prompt's shape (`genesis.memory.turn_kind.classify_turn`) once per run:

| kind | the prompt is | recall | trail pivot, ambient fold |
|------|---------------|--------|---------------------------|
| `task_notification` | only complete `<task-notification>` blocks (each optionally followed by complete `<system-reminder>` blocks) | **skipped** | no |
| `peer_message` | only complete `<cross-session-message …>` blocks from another session (each optionally followed by complete `<system-reminder>` blocks) | runs, **labelled**, keywords from the body | no |
| `harness` | starts `<system-reminder>`, `<local-command-`, `<command-` or `[Cross-session ` | runs | no |
| `side_agent_note` | starts "Here is a note offered by a side agent:" | runs | yes (#6103) |
| `auto_continuation` | starts "Your claude.ai usage limit has reset" | runs | yes |
| `human` | anything else, including pasted content and channel wrappers | runs | yes |

The two kinds that change recall (`task_notification`, `peer_message`) are
judged on the whole prompt: a typed prompt that starts with either tag, or a
block followed or preceded by the owner's typed text, is `human`, so the
owner's words always reach recall. Matching is case-sensitive, a byte-order mark before
a tag reads as `human`, and a peer tag's name must end at whitespace or `>` (a longer
name such as `<cross-session-message-notes>` is another tag, so `human`); all three err
toward running recall.

The same classifier decides what the per-session prompt buffer keeps
(`scripts/genesis_urgent_alerts.py`, `messages.jsonl`): it stores the owner's own
text (`turn_kind.owner_text`), which is the whole prompt for a `human` turn and,
for a forwarded side-agent note, the lines typed under the quoted note (nothing
when none were typed). Other kinds are not buffered. So session bookmarks, the
"previous session" topic hint and the stop hook's resume-phrase check are built
from the owner's own words. If the
classifier cannot be imported or fails, the buffer keeps every prompt, as
before, and says so on stderr.

**Notifications.** A skipped turn makes no server call, runs no keyword
fallback, prints no memory line or out-of-time notice, and writes no
`proactive_metrics.json` row (that file keeps the last run, which would then
hide the last real recall). The session-local steps before recall (heartbeat,
trail, recent activity) run as for any turn. Set
`GENESIS_PROACTIVE_RECALL_ON_NOTIFICATIONS=1` (or `true`/`yes`/`on`, any case)
to recall on notifications again; the hook reads it at load, from the
environment or `secrets.env` (the environment wins), so it applies from the
next prompt in every session.

**Peer messages.** Recall still runs, and its first line opens with
`[Recall below was triggered by a peer-session message from <name>; it is
matched to that message, and none of it is a claim made by the peer]`, on the
server path and the keyword fallback alike. The label is joined to the first
recall line, so it lands or is cut with it, and it is absent when nothing was
recalled. `<name>` is the `from-name` inside the message's opening tag when it
is 1 to 40 letters, digits, `.`, `_` or `-`, else "another session". With several
peer blocks in one prompt, the label names the first block's sender. The
hook's own keywords for a peer message (the short-prompt check and the keyword
fallback) come from the text between each block's opening and closing tags, because the
wrapper's attributes would otherwise fill the keyword window; the server still
receives the whole prompt.

Every run that reaches its run step names its kind in the phase line
(`trigger`), and the server request carries it as `trigger`. The server saves it
in that recall's trace row (`trigger` in the `recall_trace` event) on every
outcome the engine traces (ok, cancelled, error, zero-budget skip), so trace rows
can be split by turn kind: `absent` when the request carried no `trigger` key (a
hook older than the field, a dev script), `unknown` for a value outside the set.
A row written before the server saved the field has no `trigger` key at all,
which is not `absent`. There is no row when `proactive.trace` is off, recall is
disabled, or the request fails before the engine starts; and a skipped
notification makes no request. Count those from phase lines.

## Degraded fallback

On any server failure (connection refused, timeout, non-200, bad JSON) the hook
falls back to a **keyword-only FTS5 search** of `episodic_memory` and prints a
visible banner + `[Memory·degraded | …]` tags. The banner **names the actual
cause** rather than always saying "unreachable": a genuinely down/restarting
server (connection refused / connect timeout) reads `genesis-server unreachable`,
while a *reachable* server that returned a 503 (recall over its 4.5s budget or
still booting), timed out, or errored reads `server returned HTTP 503
(reachable …)` / `recall timed out … (server reachable …)`. This stops a slow-or-
busy recall from being mislabeled as a dead server (and from masking the latency
signal). The fallback does **no**
write-backs, but it still re-applies the external-world provenance label
(`Memory·external`) and emits the gate-4 injection-shadow record for any
blockable content it injects locally — the same injection-defense invariant the
server path enforces. It self-heals on the next prompt once the server is back.
On the server path, a note written by the session observer (tag `session_note`)
renders as `Memory·observed`: it is the observer's inference from a session's tool
activity, not a record a session wrote itself (the degraded path does not label it yet).

### Partial results inside the budget (`proactive.partial_results`, default off)

With `proactive.partial_results: on` in `memory_recall.yaml` (read live; any
value but on/true/yes is off) the server stops being cancelled at 4.5 s and
instead returns what it has. The route passes its budget and the instant the
decorator handed the request to the loop (`route_submitted_at()`), so loop lag
counts against the budget. Then:

- **The two candidate lanes run side by side.** The outbound lane (the query
  embed, then the vector search) and the local lane (event calendar, tag
  expansion, keyword search) start together. Whatever is back 1.2 s before the
  limit is used; a lane that is not is abandoned. If neither is back, or only
  the outbound lane is and it has no candidates (a withheld prompt, a failed
  embed, a search with no hits), recall waits for the keyword lane, and the route's own limit (and
  the hook fallback above) still applies: an empty answer at the deadline
  would take that fallback away. There is no separate pre-embed in this mode, so each
  prompt makes one embedding call. That call has its own deadline, 0.1 s ahead
  of the lanes': each embedding backend attempt gets the time that is left
  instead of its client's fixed 30 s or 60 s. An attempt cut there is counted
  by the recall embedder (its failure count and warning) and not in the shared
  activity tracker the dashboard's embedding health reads. The lane then has no
  candidates, so recall goes on with the keyword lane's results
  (`embed_timed_out`). An embed slower than 1.5 s logs one WARNING from recall
  with its cache-read, provider and cache-write times.
- **Optional steps are cut 0.3 s before the limit**: the linked-memory lookup,
  hints and labels, and the procedure line. Reranking runs only if its whole
  1.0 s timebox still fits; otherwise it is skipped (`rerank_no_time`) rather
  than shortened, because a shortened call that expires counts as a hang on the
  reranker's shared circuit breaker. A cut linked-memory lookup is reported
  only in `live` graph mode; in `shadow` nothing shown was lost.
- **The session is told.** When a lane or the linked memories were skipped, the
  first line is `[Recall partial — skipped: semantic search (ran out of time),
  …; use memory_recall if prior context matters]`. The same line reports a
  prompt the privacy check kept from the embedder: `semantic search (prompt over
  4,096 characters)` for length, `semantic search (privacy check)` for every
  other reason, so it never says which check matched. A cut to reranking, hints
  or the procedure line removes no memory, so it is recorded in the trace's
  `degraded_reasons` and not announced. The server writes this line; the hook
  prints it like any other server line.
- A recall that is still cut by the route (neither lane back, or the steps that
  cannot be skipped ran too long) is a 503 exactly as before.

## Run budget — a soft deadline and a hard stop, both counted from process start

Claude Code kills a UserPromptSubmit hook at its configured timeout (10s for
this hook) and discards everything it printed. Two layers keep the hook inside
that limit.

**Soft deadline, 8s (`_RUN_DEADLINE_S`).** Checked between steps; the run stops
early and skips its best-effort bookkeeping (working-set measure, activity row,
metrics, the ambient fold) once it is spent. It counts from when the process
started, not from when `_run` began: `main()` reads the process age
(`hook_deadline.process_age_s`: the start time in `/proc/self/stat` against
`CLOCK_BOOTTIME`; `/proc/uptime` is not used, since lxcfs virtualises it in a
container) and the budget shrinks by it. An age that cannot be read, or is
outside 0-30s (clocks that disagree), leaves the full budget.

**Hard stop, 8.5s from spawn (`_HARD_STOP_S`, `scripts/hooks/hook_deadline.py`).**
The soft deadline cannot interrupt a step that is already running: a SQLite
query or commit, a cold import, a file read. MEASURED 2026-10-07 from Claude
Code transcripts and the server log: three memory-hook kills (10.0, 10.6 and
12.5 s) each reached the server within 0.8-1.5 s of spawn, got a 503 at
5.3-6.0 s, and then overran inside the keyword-only fallback; startup was not
the cause. So a daemon timer, armed at the top of the script (only when it runs
as the hook, never on import), ends the process 8.5 s after spawn: it flushes
what was printed, adds the out-of-time notice when no output had been
finalised, writes the main thread's stack to stderr (Claude Code keeps hook
stderr in the transcript's `hook_success` row, so every hard stop records the
step that overran), then the cut phase line (see Observability), and calls
`os._exit(0)`. CPython releases the GIL inside
sqlite3 calls and blocking reads, which is what lets the timer run while the
main thread is stuck. Measured on the real hook with every database connect
stalled for 30 s: the branch hook exited at 8.53 s with the notice and the
blocked frame (`session_heartbeats.upsert_sync`); main's copy was still blocked
at 60 s.

**The notice**: `[Memory: the hook ran out of its 8s budget …; use
memory_recall if prior context matters]`, a closing line that spends the
writer's reserve (like the cut notice), so a large flush cannot clip it away.
Printed only when the run ran out of time before reaching its own output
decision and no recall line had landed. A run that reached its decision
(a short prompt, a disabled server, a zero-hit answer) never prints it, however
late it ends; off mode never prints it at all. A run that started already past
its budget does print it even for a prompt that would not have recalled
anything, because it stopped before it could tell.

**What neither layer bounds.** A thread in uninterruptible disk sleep (an
fsync) delays the process exit until that I/O returns; the hook's own SQLite
connections therefore run `synchronous=NORMAL` (no per-commit fsync under WAL,
as the server does), but connections opened by shared CRUD code
(`upsert_sync`, `register_terminal_session_sync`, `touch_terminal_session_row_sync`)
keep the default. A C call
that holds the GIL (a regex or JSON parse over a huge prompt) delays the timer.

## Observability

`~/.genesis/proactive_metrics.json` records the latest invocation, including
`mode` (`server`/`degraded`/`local`/`off`) and `server_ms`, so the server-path
fallback rate is directly observable. The health dashboard reads this file.

**Phase line (stderr).** Every run writes one `[hook-phases] {json}` line to
stderr as it exits (`scripts/hooks/hook_phases.py`), on every path: an empty or
unparseable input, off mode, a short prompt, the server and degraded paths, and
a crash, after its traceback. A crash while the module is still loading (a
missing dependency, say) happens before `main()` exists, so once its two helper
modules (`hook_deadline`, `hook_phases`) load, the hook installs a
`sys.excepthook` that writes the line after Python's traceback, with `startup_error` naming the exception and the open step naming
where it happened; the hook still exits 1. Claude Code never shows an exit-0 hook's stderr to
the model; it stores it in the transcript's `hook_success` attachment
(`stderr`), next to the run's `durationMs`. A dispatched session
(`GENESIS_CC_SESSION=1`) exits before any of this and writes nothing. The line
carries:

- `phases`: `[name, ms]` per step, in order. A step starts at its mark and runs
  until the next one: `imports`, `dotenv`, `genesis_env` and `module` at load,
  then `stdin`, `heartbeat_write`, `heartbeat_read`, `trail`, `activity`,
  `recent_files`, `gates` (the off-mode, short-prompt and database checks),
  `migration`, `suppress`, `server`, the path's own steps
  (`server_emit` / `fts5`, `degraded_emit`,
  `shadow`), `flush` (writing the deferred session lines, wherever a path does
  it; off mode then `metrics`), `ws_measure`, `activity_row`, `metrics`, `fold`,
  and `finish` (cleanup and exit). Under its 1,000-byte cap the oldest steps fold into one
  `["+N", ms]` entry.
- `age0_s` (process age when timing started, null if unreadable), `total_s`,
  `trigger` (the turn kind, see "Turn kinds"; absent when the run never
  started), `path` (`off`, `skipped`, `short`, `no_db`, `server`, `degraded`,
  `local`; absent when the run stopped before deciding), `server_reason`, `timed_out`, `deadline_hit`
  (judged when the line is written, so work that crossed the 8 s deadline after
  the run's own checks still counts; null before the run started),
  `recall_landed`, `flushed`, and `startup_error` on a load-time crash.
- `psi`: pressure stall averages for the whole container, read from the
  container-root cgroup (`/sys/fs/cgroup/{io,cpu,memory}.pressure`): `io_some10`,
  `io_some60`, `io_full10`, `io_full60`, `cpu_some10`, `mem_full10`. Null when a
  file cannot be read.

When the hard stop fires, it writes the stack and then a phase line with
`"cut": true`, whose `running` and `running_ms` name the step it cut. The line
is built on its own thread, which the stop waits for at most 0.3 s
(`DIAG_BUDGET_S`), so a stuck read can cost this line but never the exit. A stop
that fires after the run wrote its own line adds no second line; only in the
narrow window where both write at once can two lines appear, and then the one
with `"cut": true` is the one that counts. A run Claude Code kills anyway leaves a
`hook_cancelled` attachment and no stderr at all, so count those separately.

The server response carries `timings_ms` with a per-stage breakdown —
`embed`, `recall`, and (since ac27b693) the recall sub-stages `vector`,
`event`, `expand`, `fts`, `expired`, `activation`, `breadcrumbs`, `assembly`,
plus `rerank`, `enrich`, `procedure`, `total`. Further keys say where a
cancelled request was: `reembed` (the second query embed); `vector_queue` and
`vector_call` (time waiting for, and inside, the vector store call, written from
the worker thread) with the counts `vector_planned`, `vector_submitted`,
`vector_started` and `vector_done` (started above done means it was inside the
call); `graph` split into `graph_links`, `graph_hydrate` and `graph_pairs`, with
`graph_emit` when the metric write ran inline and `graph_emit_deferred` or
`graph_emit_inline`; and `psi_cpu_ms`, `psi_io_ms`, `psi_io_full_ms`,
`psi_mem_ms` (the container's stall time during the request, null when the
pressure files cannot be read) plus `proc_cpu_ms` (CPU the whole server process
used meanwhile). With `partial_results` on: `lanes_wait` is the wall time of the
two lanes, whose own stage times (`vector`, `fts`, …) now overlap; the embed
runs inside recall, so its time is in `embed` and also inside `recall`, and
`reembed` is folded into `embed`; `embed_cache_get`, `embed_remote` and
`embed_cache_put` split it into the cache read, the provider call and the cache
write (each is written as its part ends, so a request cancelled mid-embed keeps
the parts that finished). The trace's `degraded_reasons` then also
carry `embed_timed_out`, `vector_timed_out`, `fts_timed_out`,
`graph_timed_out`, `enrich_timed_out`, `procedure_timed_out`, `rerank_no_time`
and `withheld:<reason code>` (beside `no_embedding`); `no_embedding` there
means the embed finished with no vector, never that it ran out of time. A
`recall_diagnostics` row with an empty vector or keyword pool belongs with its
trace's reasons: the lane may have been skipped, not empty. A missing key means that stage never started (the `graph*` keys are also absent when graph expansion is off). The read-stage timers
(`event`/`fts`/`expired`/`activation`/`breadcrumbs`) decompose the `recall`
bucket so what used to be an unaccounted residual — read-lock contention on the
shared connection — is now attributable to a stage. When a call exceeds the
slow-log threshold the server writes one `proactive recall slow: {…}` INFO line,
so a latency regression is attributable to a stage from the journal alone
without live probing.

## Latency: work off the hot path

The per-prompt path is latency-budgeted (the route's 4.5s bound), so the server
does the least work needed to build the response and defers the rest:

- **Write-backs and eval emits are deferred.** The `retrieved_count` bumps, the
  J-9 `recall_fired` + diagnostics events, the entity-lane shadow probe, the
  injection-gate immunity emit, graph expansion's metric row, and the procedure
  `surfaced_count` bump all run
  on background tasks AFTER the response returns — they never affect what is
  injected. A fixed in-flight backstop makes recall fall back to running them
  inline (rather than piling up) if they ever drain slower than prompts arrive.
  Deep-search recall (`memory_recall` MCP) keeps them inline.
- **The tag co-occurrence index refreshes in the background** (stale-while-
  revalidate): a stale index never blocks a prompt on a full-corpus scroll; the
  current prompt uses whatever the index holds and a single background task
  rebuilds it.
- **Recall reads run on a dedicated read-only connection pool** (`mode=ro`,
  WAL-aware; `db/connection.py::ReadConnectionPool`, wired in `init/memory.py`).
  All Genesis subsystems share one write connection behind a single lock, so
  recall's read stages (FTS5, activation, enrich, breadcrumbs) otherwise queue
  behind the whole server's writes under concurrent sessions. The pool gives
  them genuinely-parallel readers off that lock. It is an **optional value-add**:
  any pool miss or error falls back to the shared connection, so recall is never
  worse than without it. Size: `GENESIS_RECALL_READ_POOL_SIZE`; the default is
  DERIVED from the host's CPU count, clamped to 4..12 (`derive_read_pool_size`),
  because the pool size is a hard concurrency ceiling — the (size+1)th
  simultaneous recall **blocks on checkout**, so a pool smaller than the number
  of sessions each firing a per-prompt recall converts into request-budget
  timeouts. MEASURED: with a fixed pool of 4, 503s appeared exactly past 4
  concurrent recalls (0 at 1/2/4, 1/16 at 6, 7/16 at 8). Kill switch
  `GENESIS_RECALL_READ_POOL_OFF=1`. The query-embed call-site heartbeat
  is also fired off the hot path, so `embed` no longer blocks on that write.

## Output budget — every model-facing write is bounded

This is a `UserPromptSubmit` hook, so everything it prints is bare stdout that
the model reads. The harness FILES a hook entry over `HOOK_STDOUT_CAP` behind a
~2 KB preview, with no error and no exit-code change — so an overrun silently
costs the window its peer list and its prompt-injection safety directive, and
this hook's own code notes that a failed peer read "reads exactly like no
concurrent sessions".

Every write therefore goes through one `BoundedStdout`
(`scripts/hooks/hook_output.py`), and each contributing surface is bounded **by
meaning** rather than by one blanket character cap:

| surface | bound | why that shape |
|---|---|---|
| extracted keywords | length window, `_MAX_KEYWORD_CHARS` | the ROOT. An identifier cannot get long here (every non-alphanumeric char becomes whitespace, so identifiers SPLIT), but an unbroken alphanumeric run — a pasted hash, token, or minified blob — is one token of whatever length. DROPPED, not truncated: a keyword is a KEY (`_detect_pivot` compares keyword sets), so a truncated id would collide with a different id sharing its prefix. |
| `[Session trail]` | `_MAX_TRAIL_LINE_CHARS` | drops WHOLE oldest pivots and marks it with the `… →` prefix the count bound already uses. A truncated arrow chain would end in half a topic that reads like a whole one. Slices to the displayed window BEFORE clipping labels — clipping first walked and encoded every pivot a long session had ever recorded, on every prompt, to discard all but the newest fifty. |
| `[Concurrent]` peers | `_MAX_PEERS_SHOWN` (a query `LIMIT`) | bounded by COUNT so the safety directive that follows always has room. Overflow is NAMED from a `COUNT`, never inferred from a read that stopped at its own limit. |

`tests/test_scripts/test_hook_output_contract.py` fails this hook if any
model-facing `print` reappears; `tests/test_hooks/test_proactive_hook_bounded_output.py`
pins the behaviour of each bound above.

**A bound must not decide eligibility.** The keyword window governs what is
RENDERED and STORED. It must not decide whether the prompt is worth recalling on
at all — `_run`'s `_MIN_PROMPT_WORDS` gate asks `_extract_keywords(...,
window=False)` for exactly that reason. Without it, a prompt whose only
significant token is over-window (a bare sha, a ULID, a pasted token, an
unsegmented CJK phrase) extracted nothing, took the early return, and skipped
recall entirely — including the SERVER call, which receives the raw prompt and
runs its own semantic retrieval, so it is precisely the lane a keyword window has
no business gating. MEASURED by instrumenting `_call_server` across three trees:
for a bare 40-char sha the server call was reached on main, NOT reached with the
window deciding, and reached again once eligibility was asked separately.

**A cut is announced by a closing line, not by the writer.** `BoundedStdout`
computes `_cut_here`'s room as `budget - reserve - emitted`, so the reserve is
invisible to it too: fill the ceiling exactly and a cut closes the stream with no
marker at all. `_CUT_NOTICE_RESERVE` plus `_announce_cut` via `emit_final`
(which bills against the raw budget and still writes after a cut) is what makes
the announcement unconditional. It is wired in `main()`'s `finally` because
`_run` has several exit paths and per-path calls would be a convention.

**Units.** The SIZE bound (the trail line) is measured in UTF-16
code units — what the harness bills — via `utf16_len` and `clip_to_cost`. The
keyword window is deliberately in CODEPOINTS, because it asks whether a token is
a word or a pasted blob, and billing a 20-character astral CJK word as 40 units
would drop a real word for being non-Latin; `_detect_pivot`'s filter must use the
same unit or the two disagree about what is in the window. Mixing the units does
not loosen a bound, it skips it: the since-removed `[Code]` hint billed in UTF-16 while
deciding in `len`, so 200 emoji rendered 626 units against a stated 400 and were
never clipped. The breach lives in the MIDDLE of the range — a huge value trips
the guard and clips correctly — so any probe here sweeps widths.

**Testing notes.**

- The writer is a module-level singleton — correct in production (one hook run
  per process), wrong under pytest, where every test would share one budget.
  `tests/test_hooks/conftest.py` resets it per test, and warns loudly if it
  cannot, because a silent failure there surfaces as an unrelated test failing on
  a cut it did not cause.
- That reset only works while there is ONE module object. A test file that
  rebuilds the hook with `importlib` and assigns over `sys.modules` creates a
  second copy, and the two halves of the suite then run different code —
  `test_intent_trail.py` did this, and it cost eight unrelated tests their output
  the moment the hook gained a writer.
- Labels are PERSISTED and survive 60 days, so a trail written before these
  bounds existed holds unbounded labels. Anything reading `intent_trail.json`
  must assume it was written by older code — `_detect_pivot` and
  `_render_trail_line` both do.

## Related

- Endpoint + engine: `src/genesis/dashboard/routes/proactive.py`,
  `src/genesis/memory/proactive.py`, `src/genesis/mcp/memory/core.py::_proactive_impl`.
- The memory-system layer model (L1–L4) is in the project `CLAUDE.md`.

## Hook output contract

CLAUDE.md carries the behaviour rule; this section is how it is enforced.

`scripts/hooks/hook_output.py` is the single home of the measured cap;
**route any new model-facing stdout through it.** That instruction is
enforced, not advisory: `tests/test_scripts/test_hook_output_contract.py`
enumerates every hook wired **in `.claude/settings.json`** to `SessionStart` /
`UserPromptSubmit` / `UserPromptExpansion` — the three events whose bare stdout
the model reads, DERIVED by AST from `hook_output.py`'s own `BARE_STDOUT_EVENTS`
so the gate keeps no copy to drift — and fails
unless each one either routes through the writer or carries a stated, measured
reason it cannot reach the cap. Polarity is ALLOWLIST: a hook wired next year
with unbounded output fails by construction, which a known-bad-pattern scan could
not do. A STRUCTURAL exemption may only cite a bound **configuration cannot
change** — a hardcoded slice or an in-code clamp, never a config DEFAULT, since a
`.local.yaml` overlay can raise a default.

There is a SECOND, weaker category, kept so that describing only the first does
not overstate the gate: `_MEASURED_PENDING_ROUTING` is for a hook that is NOT
structurally bounded and has simply never been observed filing. It is **empty** —
its only ever member now routes through the writer and bounds each surface by
meaning. The category stays because the next hook with that shape needs a
labelled place to sit; a row filed under "structurally bounded" is a false claim
rather than visible debt.

Two rules from that work, because both are the kind you get wrong while
believing otherwise. **A size bound must be measured in the unit the harness
bills** (UTF-16 code units, via `utf16_len`/`clip_to_cost`) — mixing units does
not loosen a bound, it SKIPS it, and the extremes hide that, so sweep a range
rather than trying one huge value. Those units are counted on the text AS
WRITTEN: the writers escape a lone surrogate to `\udXXX` (`printable`), so it
costs six, and a size check done outside the module must use `utf16_len` rather
than encode the raw text itself. A bound on MEANING (is this token a word?)
stays in codepoints; say which you are writing. And **a bound must not decide
eligibility** — filtering what gets rendered is not a judgement about whether the
work is worth doing, and conflating them silently skipped recall for a whole
class of prompt. The recall-hook sections above carry the detail.

Three limits, so it is not read as total coverage. Hooks wired in a user-level
`~/.claude/settings.json` or a `settings.local.json` are outside the repo and
invisible to it. An exemption still skips the PRINT SCAN — every row now carries
a checker, but it re-runs a NECESSARY CONDITION of the row's claim, never a
verification of it: a checker shows a constant or pattern still EXISTS, not that
it still BINDS the output. Which is why the table stays small and why ROUTING a
hook through the writer still beats adding a row. And the detector's
enumeration is bounded, not total: it covers `print`, `builtins.print`,
`file=None`, `file=sys.stdout`/`__stdout__`, and `sys.stdout[.buffer].write`,
but NOT `os.write(1, …)`, an aliased handle, a rebound `print`, or a subprocess
inheriting stdout. That list grew four times under review; treat it as the
spellings checked so far rather than a closed set.

Hooks on the OTHER events reach the model through JSON `additionalContext`, the
same persistence path with a different failure mode — an oversized advisory must
lose prose, never its `permissionDecision`, which is what `print_json_bounded`
protects. They are out of the gate's scope today, deliberately, rather than
exempted in bulk.

The hourly `context_injection_monitor` watches the harness's own filings
independently of every emitter's arithmetic, so this class cannot go quiet
again — and its record is the evidence that the chokepoint works: of 849 filings
on this install, 842 were one emitter that stopped filing the day it was moved
behind the writer, and 7 were a guard since removed.
