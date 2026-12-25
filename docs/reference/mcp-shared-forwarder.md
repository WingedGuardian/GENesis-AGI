# Explicit shared-MCP forwarder

`scripts/genesis_mcp_forwarder.py` provides an explicit stdio connection to an
existing shared service. It uses the same four service names and trusted
`config/mcp_shared.json` plus install overlay as shared startup. It starts no
Genesis service, runtime, provider or Qdrant client. Ordinary registrations,
`adapter.argv`, the rollout ceiling and installed units stay unchanged.

This is an explicit shared-only connection. The complete local/shared tool
union, bookmarks, payment ancestry and per-tool stage routing
remain required before it can replace a registration. The shared catalog
deliberately excludes local tools. Native-client/provider qualification and
matched memory measurements remain activation gates.

The ordinary launcher exposes internal `_prepare_health` and `_prepare_memory`
helpers for managed consumers. Its existing `_bootstrap_health` and
`_bootstrap_memory` wrappers immediately run the returned module server with
their original transport options. Preparation is once per process: existing
profile middleware and degraded health setup remain eager; DB-backed resources,
read pools, bookmark policy and cleanup stay in the ordinary lifespan. Missing
memory DB still refuses, while health keeps its degraded mode.

## Ordinary health reads

At the effective `health-reads` stage, the exact ordinary health stdio command
can forward the five health-floor reads. The selected adapter must use that
same command. Selection and endpoint settings come from the same configuration
read. Each unit readiness query has a two-second timeout. The interpreter and
source must qualify. After preparing the ordinary server and before claiming
stdio, the launcher gives an authenticated `HEAD` two seconds to confirm
the catalog and backing paths. Failure leaves the ordinary server in charge.
The shipped ceiling is `off` and
the default adapter is empty. Labelled and external clients select ordinary stdio.

One prepared health server owns discovery, protocol state, local tools and
browser cleanup. It retains the ordinary catalog, context, progress and
lifespan. Eligible reads keep their original request IDs through the shared
service. For callbacks in the opposite direction, both owners use the same
frontend ID allocator. Each owner receives its own reply even if both used
the same ID and the client answers in reverse order. Cancelling a callback
uses only its frontend ID, leaving the other owner's request intact. The explicit forwarder
keeps its single owner's callback IDs. Local work settles before browser
cleanup returns.

Mixed health reads use `/mcp/health/v2` on the existing health service and
session manager. Both ends fingerprint the prepared catalog and the canonical
paths for HOME, the database and the status file. The DB must exist. The
status file can appear later. This compares path names, not file contents,
inodes or process-local tracker state. Restart the service after restoring
the database. Each forwarded read carries the original binding, so a change
of source after a service restart refuses that read before SDK dispatch.

A successful probe reserves no session slot. Legacy initialization has five
seconds to acquire a connection and negotiate. If that first attempt fails,
the local SDK handles initialization and all tools for the rest of the session.
Modern clients can start with a call. Once a handshake succeeds or a read
is sent, connection failures surface to the caller. The frontend never retries
the read locally. A later call can reconnect to a compatible backend. The
five-second connection budget includes queuing, session checks and handshake
replay. The separate legacy `notifications/initialized` step also has five
seconds. The frontend records its arrival in wire order before scheduling
handlers. Later shared reads wait for HTTP acceptance or retirement of that
connection. Local tools do not wait on the backend notification.
A stalled notification retires that connection. Failed negotiation leaves
session cleanup with the connection owner, so a slow DELETE cannot hold up
ordinary startup. The next connection still waits for cleanup within its own
budget. Tool execution has no new timeout. The explicit forwarder continues
to use `/mcp/v1`.

## Explicit invocation

In the qualified environment, with a configured/running service and its existing
forwarder credential:

```bash
python scripts/genesis_mcp_forwarder.py --server health
```

`--server` accepts `health`, `memory`, `outreach` or `recon`. Optional `--url` must
equal that service's validated loopback URL. The script resolves source/config
from its own checkout, preserves the caller's environment/cwd and creates no
credential. All existing explicit service budgets are still required. This CLI
does not accept rollout stages or external-profile flags.

The same exact shared-stack fence applies: FastMCP 4.1.4, MCP 2.3.0 and Uvicorn
0.54.0. Ordinary floating dependencies remain supported by the ordinary stdio
path; an unqualified explicit forwarder refuses before opening its transport.

## Caller files and backend compatibility

The trusted service URL still ends in `/mcp`. The forwarder derives `/mcp/v1`
for every HTTP generation and cleanup request. Both routes use the same server,
SDK session manager and limits. An older backend without the versioned endpoint
refuses the connection before a tool runs; the frontend never downgrades or
resends a tool call after rollback.

Only immediate input-file fields are interpreted in the forwarder's cwd:

| Tool | Field | Caller interpretation |
|---|---|---|
| `evo_run`, `experiment_run` | `golden_set_path` | Nonempty paths become absolute; empty keeps the managed default |
| `skill_replay_run` | `suite_path` | Nonempty paths become absolute; empty keeps the managed default |
| `task_submit` | `plan_path` | Validate required input first, then strip, expand `~` and make absolute; existing plan-root, content and intake checks remain |
| `document_index` | `path` | Expand `~` and make absolute, including empty cwd input |
| `document_query` | `path_or_doc_id` | Keep `pi-` IDs; otherwise expand `~` and make absolute |
| `knowledge_ingest_source` | `source` | Keep URLs accepted by the existing processor registry; otherwise make the read path absolute |
| `knowledge_ingest_batch` | `directory` | Make absolute, including empty cwd input |
| `resume_review` | `resume_source` | Existing caller paths select file input; other strings select literal text |

The golden/suite, ingestion and resume rules do not expand `~`. Absolute paths
retain symlink spelling; the tool's existing resolver and guards remain in
charge. Non-string arguments reach authoritative schema validation unchanged.
Remote-repository paths, glob patterns, durable strategy/charter references and
browser upload are outside this immediate shared-file mapping.

Rewritten ingestion arguments carry request-local original identity metadata:
cache keys, unit IDs, manifest sources and tree keys retain the supplied source
or directory spelling, while extraction and uploads read the caller's absolute
file. The stored keys and existing records keep their format. Ordinary callers
omit the optional `read_path` and `read_directory` arguments.

Ordinary and shared file ingestion bind each stored key to one canonical file
location before publishing. Re-ingestion from the same location can reuse the
cache or update the artifacts. A different origin, an unreadable claim or a
legacy record without a claim refuses the ingest. Existing records can still
be read. An ambiguous key needs explicit owner reconciliation before it can be
reused. A claim contains a digest of the source key and location and remains
after cancellation or deletion of the last unit. The file and its derived
artifacts may have different lifetimes. The claim covers file-source identity.
URL ingestion and knowledge-unit upserts by concept keep their existing rules.

### Reconcile an existing file key

After upgrading the artifact writers, run the local command as the install
owner. Use the exact stored source spelling, including a relative directory
prefix if the source came from a batch. Identify the original file yourself
and supply its canonical absolute path.

```bash
.venv/bin/python -m genesis.knowledge.reconcile_source \
  --source 'notes/meeting.md' --file /absolute/path/notes/meeting.md
```

The preview reports the key, the selected file, and the evidence in the
existing store. It changes nothing. If you can confirm the pair, repeat the
same command with `--apply`. Apply rechecks both inputs and publishes just the
claim. A matching repeat is idempotent. A conflicting claim stays in place.
The command leaves source files, saved copies, trees, units and manifest entries
intact and makes no provider call.

A retained extracted file, original or complete tree can supply evidence for
a source whose manifest entry was removed. You still need the exact old
spelling. A missing input, a scratch file alone or an unrecognized key leaves
the existing data protected. Retry through the same tool and path spelling
after reconciliation. Explicit document tools use the canonical absolute PDF
path as their key. A different historical ingest spelling is recovered through
ingestion instead. The preview's `document_path_key` field identifies a key the
explicit document tools can use.

Automatic PageIndex indexing stages a private copy of a verified regular PDF
under the configured large-temp root. The existing HOME policy applies to the
opened source. PageIndex receives the staged copy under the original filename,
and the source identity remains the tree key. Explicit document indexing and
query auto-indexing also check the origin and stage a verified copy. Their file
locations remain eligible under their existing policy. A legacy cached tree
remains readable by its path. The submission worker removes the copy when the
SDK call returns or raises. A stalled SDK call can retain its copy.

The reserved `_meta["genesis/callerPath"]` hint is emitted only for rewritten
source/directory arguments. The backend checks its exact shape and binding to
the current argument. A missing optional hint on an absolute call is valid;
missing required request context or a malformed/misbound supplied hint refuses
before the file/provider consumer. Scope resets on success, error and cancellation.

The forwarder also reserves `_meta["genesis/callerFileIntent"]` on `/mcp/v1`.
It carries the caller's file or text decision for resumes and reports a plan home
expansion failure to `task_submit` without resolving the plan on the backend.
If a selected resume file becomes unreadable, the backend returns a file error
before review. Shared text reads check the opened file and run off the event
loop. Shared PDFs get a regular-file check before parsing in the existing
time-limited pool. The forwarder rejects malformed metadata before the SDK
can normalize it.

On the retained `/mcp` route, unambiguous absolute paths, URLs, IDs and managed
defaults remain valid. Relative paths that would reach a file operation and
relative resume strings are rejected. On `/mcp/v1`, unmarked relative resume
strings remain text for compatibility. Marked text stays text even if an
absolute-looking value names a file by the time it reaches the backend.
Ordinary stdio keeps its existing file/text interpretation.

## Identity and credentials

`caller_credentials.forwarder_headers()` reads only the existing `forwarder`
file in the P3 credential directory (`GENESIS_HOME` applies). It reuses the
existing owner/type/mode/token checks, repairs nothing and provisions nothing.
It validates and sends exactly P3's allowed identity fields from the central
caller accessor. Missing optional session/transcript IDs are not invented.
The server authenticates each request and remains the authority on profiles.

All non-null `CallerContext.profile` values are excluded from this forwarder. The
Codex label/credential-role integration and external-client routing remain
separately qualified work; retain the launcher's existing exclusions. Fixture
identity tests do not establish what every native client inherits or how `/clear`
refreshes its environment. Credential/config changes retain their operator
restart policy; this adds no hot-reload or credential-rotation command.

## Requests, failures and retirement

The qualified SDK owns JSON framing, request correlation and HTTP transport. Raw
admission and strict UTF-8 run before its decoder, preserving the shared edge's
duplicate-field, unsafe-ID and task-augmentation refusals. The forwarder preserves
integer and string request IDs and trusts its configured loopback service to return
reply IDs that correspond to the originating requests. Valid payload values and
nested metadata are forwarded. Optional empty/null fields and trace propagation follow SDK
normalization rather than a byte-identical framing promise.

Legacy initialization uses one completion/outcome gate while the receive loop
continues observing EOF. A failed handshake does not release queued tools.
Modern requests can run without initialize. A later connection repeats only
successful initialization control state. A different negotiated protocol yields
an explicit restart-client error before a tool is sent under it.
The modern protocol has no initialize handshake: an explicit modern initialize
keeps the service's refusal and does not release queued tools. Actual P4
corruption tests cover modern call/list and legacy call/list/initialize;
synthetic HTTP tests also exercise initialization response-error handling.

No `tools/call` is automatically resent, including nominal reads that update
counters. An uncertain transport/parse outcome returns the original request ID
with `Outcome unknown; not resent`. A safe code accompanies that error; parser
input excerpts do not. A native caller deciding whether to repeat a write must
inspect its outcome separately. Ordinary backend refusals remain refusals:
in particular, the service's `-32000` busy response does not close a connection
or cancel neighboring calls merely because SDK closure uses the same code.
Qualified JSON/SSE parser failures on other methods also retain the error code
and use a safe response-error message without the parser's input excerpt.
Request HTTP 202, unexpected content types and unfollowed redirects also produce
safe transport failures, with the same unknown wording for tool calls. Redirects
are disabled through the owned client's public `max_redirects=0` setting: the
qualified SDK otherwise follows some redirects by resending the original POST,
independently of the client's `follow_redirects` setting. Backend JSON-RPC
errors keep their code, message and data except for the qualified SDK's
reserved transport signatures. The SDK exposes the same fields for both error
sources. A backend error matching one of those code/message signatures gets
the same safe diagnostic and drops the original message and data. An
individual SSE response loss does not by itself cancel other requests.

An idle legacy session can first return `Session not found`; that request is
not replayed. A subsequent request can establish a fresh session. After an
uncertain legacy transport result, the next outgoing request first checks for
the canonical missing-session reply without opening another callback stream.
A confirmed missing session is replaced before dispatch. There is no adapter
retry timer or background reconnect loop.

Tool reads have no added HTTP deadline. Connection/write/pool operations use the
SDK's named default. The public SSE event-size limit is disabled to preserve
existing stdio response capability; the shared service's configured request-body,
session and concurrency limits still apply.

Stdin EOF cancels local handlers and retires the connection. The owner also
retires the frontend if blocked stdout prevents queuing a refusal with a valid
request ID. Diagnostic replies to malformed envelopes can be dropped once the
bounded refusal queue fills. The HTTP writer
stays alive during the bounded control-only DELETE attempt, allowing queued
legacy courtesy cancellation to arrive. That attempt reads the existing service
`shutdown_grace_s`; zero gives no delivery confirmation. Failed cleanup does not
claim the remote session was deleted. Remote idle expiry remains server-owned.

For native POSIX pipes, nonblocking I/O lets EOF retire a frontend whose stdout
reader stops consuming. Transport cancellation also retires an idle stdin read
after stdout closes. A partially written final frame may be abandoned after
input ends. Stalled kernel or storage operations remain outside this guarantee.
The pinned SDK supplies the fd0/fd1 claim and diversion helpers. Cleanup restores
the original blocking flags before releasing both descriptors.
Raw refusal writes belong to the existing task group so they cannot stop the
input reader from seeing EOF behind a full output pipe. This bounds their
lifetime; it adds no numeric client task-admission limit.

The owned CLI suppresses SDK protocol/body diagnostics and emits safe adapter
failure categories. Neither credentials, forwarded identities nor parser body
excerpts are intended for stderr. Protocol errors still reach the native wire.
