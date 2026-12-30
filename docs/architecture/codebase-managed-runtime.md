# Managed Codebase runtime: implementation and acceptance gates

Status: **the six implementation concerns have landed; follow-up fixes and
production acceptance remain pending**.
This plan does not authorize deployment or re-enabling Codebase MCP.

## Current delivery and operational plan (2026-10-22)

The accepted replacement for the broker investigation below uses the pinned
v0.11.0 native executable, immutable schema-2 settings, and the existing durable
index queue. It introduces neither a broker nor a second queue. The operator
commands and exact containment settings are documented in
[the managed Codebase guide](../reference/codebase-managed.md).

The six concerns landed through configuration publication (#2909), native runtime
(#3000), guarded uninstall (#3209, replacing #3006), lifecycle (#3007), frontend
(#3011), and queued-worker integration (#3012). The worker contribution merged on
October 20 as `76a531718`. Runtime provider-path guards (#3463) merged on
October 22 as `fbb0b6f19`. Read-only availability/access repairs (#3464) remain
an open follow-up. Reconcile that contribution against actual main, preserving its supported Python 3.10
streamed binary hashing and the existing worker/queue contract. An older local
worker branch is not evidence that another worker implementation PR is needed.

Merged implementation does not establish deployment, current production capacity
or permission to lift the freeze. Verify every remaining fix at its actual head
and base, then complete the separately authorized operational acceptance below.

The query daemon has a 2 GiB, zero-swap service cap. Readers have individual
256 MiB caps and a shared 2 GiB, zero-swap slice. The worker requires the full
8 GiB, zero-swap scope and verifies physical placement before native execution.
These ceilings do not establish production capacity: host and effective ancestor
headroom must still fit the worker plus reader, query, sibling and cache reserves.
The worker coordinator retains its inherited nonmaximum OOM adjustment; only
its accepted native exec child is promoted to1000. That preference does not
guarantee immunity or change group-kill policy. A failed canonical lock namespace
refuses managed work even if a temporary fallback opens.

Queue prerequisite #2023 [merged on September 15](https://github.com/WingedGuardian/GENesis-AGI/pull/2023).
Its existing generation and attempt accounting is retained. Partial success
requeues the unfinished leg through the ordinary request writer, so a fresh
pending row starts at zero rather than inheriting the inflight attempt count.
Resource/OOM quarantine across new commit generations and partial-success
splits remains a separate work package;
successful fixture acceptance does not establish unattended indexing readiness.

### One supervised production acceptance, after separate merge/deploy approval

1. Check for an existing deployment; deploy only through the approved scripts
   and verify the serving commit. Preserve other sessions' checkout work.
2. Stop the indexing timer before releasing the freeze. Inspect existing writers
   first: starting the freeze can terminate index scopes. Prove the current
   freeze invocation owns both locks and no writer remains.
3. Preserve queue state, prior graph and artifacts, settings, the disable sentinel
   and incident stub. Record host swap activity, PSI, OOM counters and dashboard
   and query latency. Treat a forced full rebuild as possible.
4. Require stable capacity for the full worker cap and reserves using reclaimable
   cache-aware accounting; uncertainty leaves the freeze armed.
5. Keep the timer stopped while releasing the freeze for exactly one invocation
   of the existing queued runner. Never manually reset attempts or use a raw
   provider command. Preserve the original and resulting queue counts, including
   the existing partial-success split behavior. Verify physical containment and
   the durable queue outcome.
6. Verify publication, representative queries from fresh readers, old-index
   recoverability, and no new OOM kills or sustained pressure/dashboard failures.
   Preserve evidence on refusal or failure. Restore Codebase disablement and the
   recorded freeze/timer posture, proving current ownership of both freeze locks.

Existing readers are recorded rather than killed for publication. The fixture
E2E verifies wiring and recovery; production-corpus acceptance remains distinct.
This is one run, not permission for unattended indexing.

### Remaining resource work

- Persist resource-failure quarantine across commit generations and partial-
  success splits; resolve whether retry liability belongs to requests or provider
  legs before claiming continuity of the failure cap.
- Measure a representative rebuild alongside ordinary sessions and authorized
  deployment peaks; audit refusal reasons and effective ancestor limits before
  proposing RAM or reserve changes.
- Retain the assessed host swap policy unless new measurements justify a proposal
  with tested rollback.
- Prove OOM selection and exclusions in disposable systemd-255 infrastructure
  before changing live monitoring topology.
- Keep unknown-process discovery observation-only; broader process termination
  requires its own explicit policy.

## Historical investigation through September 26 (superseded design)

The sections below record the earlier broker proposal, provisional limits and
test receipts. Their next steps and unmerged-queue status are historical, not
the current implementation or operational authorization. The current plan above
and operator guide supersede them.

## Why a larger per-client limit is insufficient

Upstream v0.10.8 uses a shared daemon, including for ordinary CLI indexing.
A capped CLI can attach to a daemon outside that cap. Native MCP also starts a
daemon automatically when none is available; checking status before launch
does not close the daemon-exit race.

The intended ownership boundary is one bounded service whose broker starts
every native MCP client and indexing submitter. Session shims only connect to
the broker. The daemon and workers then inherit that service's cgroup even
after daemonization. Dedicated `CBM_RUNTIME_DIR` and `CBM_CACHE_DIR` prevent
attachment to legacy endpoints. Private upstream process-role flags are not an
integration API. In UI-enabled
v0.10.8 builds, public `daemon start` enables the UI even if the persisted
`ui_enabled` setting is false (`src/main.c`, fresh-start branch). A broker-owned
analysis-only keeper passed an isolated startup/read/shutdown smoke test as an
alternative; full lifecycle and indexing acceptance remain pending. Before any
bootstrap, the broker must verify an explicitly UI-disabled cache configuration:
an embedded-UI daemon defaults to enabling the UI if that file cannot be opened.

The native analysis profile supplies read/navigation tools; the managed queue
owns explicit index requests. Automatic watchers/indexing must be disabled.
The service must refuse unverified executable, endpoint, cache, or containment
identity. A missing manager or invalid limit must not fall back to an uncapped
process or address-space-only limit.

## Delivery stages

1. **Queue prerequisites (locally verified, not merged):** keep pending, inflight,
   terminal outcome, retry budget, and full-index clocks in one transactional
   SQLite authority; preserve active ownership; bound orphan recovery; refuse
   database/runner lock failures. Preserve request coalescing and freeze semantics.
2. **Managed lifecycle:** broker and local shim, dedicated runtime/cache,
   disabled-state persistence through install/update, pinned executable,
   service-owned native children, bounded client count, verified shutdown.
3. **Managed indexing:** one global active job across tools/repos, asynchronous
   request/status interface, pressure admission and active cancellation, durable
   resource-failure quarantine that new commits cannot reset. Do not release
   ownership until the actual worker is terminal. Preserve the last valid graph.
4. **Existing PR reconciliation:** #1923 must cap daemon-owned work, #1915 must
   apply OOM priority to actual workers, and #1802 must distinguish deferred,
   paused, failed-refresh, unavailable, and healthy index states. Rebase claims
   of readiness on the final diff and fresh required reviews/CI, not old results.
5. **Observability:** verify deployed Guardian behavior, OOM deltas rather than
   lifetime counts, repeated short-stall warnings independent of recovery
   approval, and actual Telegram receipt during rollout.
6. **Post-review acceptance:** isolated lifecycle and tool E2E, staged production
   canary, then explicit re-enablement. Finish remaining GitNexus/Serena update
   validation separately; do not treat intentional partial FalkorDB integration
   as an outage or silently expand its scope.

## Queue prerequisite semantics

Queue state lives in `index-requests/queue.sqlite3`. Each mutation uses
`BEGIN IMMEDIATE` and commits pending/inflight/failed transitions atomically.
The database uses rollback journaling plus `synchronous=FULL`: both Python
runtimes exercised here embed SQLite versions in the documented WAL-reset
bug range, so WAL is intentionally forbidden until the runtimes receive the
upstream fix. No indexing occurs while holding a short database transaction.
The queue publication barrier `.queue.lock` coordinates cooperating
publishers, legacy import and native-evidence settlement. Supervised strict
cutover holds it exclusively together with the initialization lock while it
converts the queue and commits protocol readiness. The freeze continues to
own the separate indexing locks. Follow the operator checks and recovery
procedure in the [strict cutover runbook](../reference/codebase-managed.md#supervised-strict-queue-cutover).
Because an already-running pre-SQLite writer does not honor that lock, migration
first atomically renames each replaceable legacy path into a unique, recoverable
claim, then imports it idempotently. A later old-process replacement recreates
the original pathname and survives retirement of the claimed file. Neither lock
replaces the runner's execution lock or proves daemon workers terminated.
Unreadable claimed artifacts are recorded by hash and retired individually so
one privileged legacy file cannot wedge the batch. Writer `.tmp` paths use a
non-discoverable prefix and are also excluded by suffix before legacy matching.

Normal SQLite acquisition gives up after 0.5 seconds. Enqueues then write a
unique, file-and-directory-fsynced spool entry rather than dropping the request
or waiting in a commit-sensitive caller. Terminal outcomes use the same durable
event inbox after their bounded five-second SQLite wait, but each event carries
the exact claim nonce. The importer coalesces enqueue events and applies an
outcome only to its matching inflight generation. Duplicate identical outcomes
are idempotent; conflicting outcomes fail closed to one bounded retry rather
than choosing a winner by file order. Database corruption and non-contention I/O
errors still propagate instead of being mislabeled as lock pressure. The
GitNexus scheduling job has been retired. The runner reconciles prior work
and leaves GitNexus requests pending unless the operator explicitly enables
[rollback](../reference/codebase-managed.md#gitnexus-retirement-and-rollback).
Last-resort disk reclamation preserves the GitNexus store and establishes a
durable SQLite or spool rebuild request before deleting an index cache;
installation reports queue failure instead of claiming success if neither can
be recorded. It preflights target safety and nonzero size before queueing, so an
empty index directory cannot schedule a needless rebuild.

A second claim cannot replace an existing inflight row. A new request written
while indexing remains a separate pending row and therefore survives consume.
If the older inflight generation exhausts its attempt budget, only that
generation becomes failed; the newer pending request remains runnable. Orphan
recovery counts an unknown runner outcome against the existing five-attempt budget;
normal frozen/missing-tool deferrals still do not consume that budget. This is
only the prerequisite policy: immediate quarantine of resource failures and
deliberate retry are still pending managed-runtime work.
The full-escalation query has a three-way shell contract: exit 0 means due,
exit 1 means not due, and any other status restores the claimed request and
stops the tick. An operational queue error therefore cannot silently downgrade
an overdue full build to fast and then consume it.
Once the index entrypoint returns, the runner first persists the terminal
action on the owned inflight row, then applies the queue transition. A later
tick imports and replays either the SQLite row or its claim-bound durable event
before generic orphan recovery.
This prevents a successful index whose consume step lost queue access from
being rerun or charged as a crash, while a stale action cannot affect a newer
claim. Direct consume, restore, and terminal-outcome operations also require
the matching claim nonce, so no public mutation path bypasses ownership. Imported
numeric fields are normalized before binding and values outside the queue's
declared attempt range are quarantined. Schema checks make invalid new queue rows
unrepresentable. Malformed or stale legacy files are retained in bounded
failed/failed-outcome tables and
cannot block a separately valid pending request. Missing read/list state remains
empty, while an ownership mutation without its live claim fails loudly. Database
corruption, permission, and I/O errors propagate instead of being reported as an
empty queue.

## Resource and verification contract

The separate `code_intel_index.sh` batch prerequisite requests a 4 GiB
Codebase scope by default. Each tool probes its own cap independently; only
Codebase requests inherited-slice placement, while GitNexus retains its
pre-existing default-slice launch policy. The
Codebase pre-exec check runs inside its scope, verifies the effective (possibly
page-aligned) memory and zero-swap limits, and checks full effective-cap headroom
at visible shared ancestors and on the host. Unknown placement or capacity
defers the queued request. The check reads kernel-owned `/proc` paths and uses
pinned system executables; inherited `PATH` and fixture paths cannot replace its
scope or capacity evidence. An explicit cap remains a ceiling and does not skip
the check. This batch policy does not size or contain the planned shared v0.11
daemon; the service ceiling and acceptance gates below remain independent.

The provisional test ceiling is **5 GiB for the aggregate Codebase service**,
not per session, with zero swap allowance. It is a test setting, not a measured
production requirement or permission to grow automatically. Validate visible
ancestor limits and dynamic headroom with a reserve; unknown capacity defers
work. Stop indexing on rising pressure without automatic resource-crash retry.

Use a tiny repository and private runtime/cache/queue in a bounded test service
before any production-repository rebuild. Inspect actual daemon and worker
cgroup membership, including concurrent startup and daemon-death races. Check
shutdown leaves no descendants and requests remain paused after resource failure.

Test coalescing, concurrency, freeze, cancellation, restart, malformed state,
headroom boundaries, cache preservation and freshness after successful rebuild.
Exercise all eleven native analysis tools and managed request/status operations.
Run targeted tests during implementation, full required CI before merge, and
repeat E2E after code review. Record production OOM counter baselines; require no
new production OOM kills and no dashboard probe failures (target p95 below 1s).

Rollout is disabled → one query client → one managed refresh → multiple clients
→ 24-hour canary → re-enabled. Passing unit tests or a service-manager property
probe alone cannot satisfy this gate.

## Confidence and remaining uncertainty

Confidence is high in the daemon-ownership requirement, based on v0.10.8 source,
and in queue defects reproduced by regression tests. Runtime readiness remains
unproven until actual membership, cancellation, freshness and pressure E2E tests
pass. No claim of zero regression risk is justified; retain the disabled
fallback and stop rollout on material deviations.

### Current verification record

- Initial regressions reproduced lost concurrent updates, overwritten inflight
  ownership, unbounded orphan retries, and fail-open runner locking.
- Review found an unbounded-lock/event-loop regression. Both held-lock and
  heartbeat tests failed before the bounded-wait/off-thread fixes. Later
  adversarial rounds reproduced malformed-state wedging, queue/delete races,
  lost post-index outcomes, and a retry-cap partial-transition escape. Later
  review found that file replacement still lacked crash-durability syncs and
  leaked temporary JSON could be consumed as work. Because the defects were
  concentrated in the same growing file state machine, the queue was replaced
  with SQLite rather than further expanding the multi-file protocol.
- Current affected run: **137 passed**, including rollback-journal/integrity
  assertions, independent CLI concurrency, transaction rollback injection,
  claim-output-to-terminal-spool cross-process contention, conflicting-outcome
  fail-closed behavior, every runner result path, disk reclamation and critical
  failure propagation, legacy migration, async responsiveness and job
  integration. Targeted Ruff and shell-syntax checks pass; whole-tree gates are
  rerun before each push.
- A harmless capped-service property probe passed. A separate native lifecycle
  probe used private runtime/cache directories and a 512 MiB/no-swap service,
  but its eight-second `daemon start` deadline expired before MCP checks. Upstream
  allows 30 seconds for startup, so this is NOT proof of an upstream startup bug.
  The isolated service was cleaned up and no probe processes remained.
- A subsequent isolated analysis-keeper probe passed initialization, the exact
  eleven-tool analysis allowlist, `list_projects`, actual keeper/daemon cgroup
  membership and absence of a daemon-owned TCP listener. Closing the keeper
  ended the session-managed daemon; the later public stop call found none left.
  The service peak was 22,859,776 bytes with zero OOM events. This is an empty-cache
  read-only smoke measurement, NOT a production indexing memory requirement.
- No worker-containment, managed-runtime E2E, full CI, merge, production deployment
  or canary success is claimed. The next gate is implementing and testing the
  broker and queue integration, including keeper-death and worker-cancellation
  races, before any production-repository refresh.
