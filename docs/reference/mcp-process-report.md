# MCP process observations

`scripts/mcp_process_report.py` is a read-only Linux diagnostic. It does not
change client configuration, query session transcripts, or signal processes.
Run it with the standard library Python; Genesis startup is not required.

```bash
python3 scripts/mcp_process_report.py
```

Save output in a new private evidence file outside the repository. Preserve
earlier snapshots. `--cgroup /sys/fs/cgroup/<explicit-scope>` optionally records
that cgroup's current/max/swap/pressure values; the report does not infer that
the cgroup belongs exclusively to the selected processes. `--proc-root` is for
fixtures or explicitly mounted proc views.

The report selects recognized MCP launcher forms and descendants of recognized
Codex app-server processes. This is a bounded discovery heuristic, not an
inventory of every possible MCP executable or wrapper. It omits raw arguments,
environment variables and transcript contents. Linux `/proc` is not an atomic
snapshot: start ticks and parents are rechecked after memory collection;
unstable observations lose both ownership and memory claims. A stable parent
chain means `observed_ancestry`, not proof of a conversation's ownership or
whether a process can be stopped. Boot ID, PID and start ticks identify each
observed process. Parent PID or creation-time similarity alone is insufficient.

RSS, PSS and SwapPss are separate KiB measurements. Totals include only available
measurements and expose measured/selected counts; unavailable values remain
`null`. RSS accounting can be imprecise; PSS is proportional attribution, not a
promise about reclaimed memory. See the kernel's
[/proc documentation](https://docs.kernel.org/filesystems/proc.html).
Discovery errors and memory errors remain visible. A scan without recorded
errors still cannot account for new, hidden or unrecognized processes.

Conversation ownership stays `unknown`. This proc-only command reports thread
inventory as `unavailable`; it does not convert API failure to an empty list or
join threads to children by creation time. If separately collecting a supported
thread API inventory, paginate it and record the API version, collection time,
last cursor and any unavailable/truncated result. Keep that evidence private;
do not publish thread titles or transcripts in a PR. Neither age nor low CPU
establishes a leak or authorizes process cleanup.

## Managed Codex lifecycle inventory

`python -m genesis.sentinel.codex_mcp_inventory` reads the current local
managed daemon through its standard Unix control socket under Codex home.
The collector opens the socket directly and reads the version from the
initialization response, so polling cannot start the CLI's update wrapper.
It initializes as Codex's non-originating backend client to preserve the
active client's process-wide identity. It checks
the peer PID and UID against the process scan, enumerates loaded threads
with pagination, and aggregates metadata by source and activity. It refreshes
the loaded set before accepting the sample. The command prints only the
aggregate and never subscribes to threads or opens a conversation.

The learning scheduler takes one sample per minute. Daily event pruning applies a
72-hour cutoff to `codex.mcp_inventory` events. The evidence
contains only daemon identity and version, counts, held memory (RSS plus
swap), and proportional memory when readable. Group counts and memory cover
the stop-eligible MCP groups. A complete sample reflects a complete read of
that scope. Unavailable, absent and partial outcomes are recorded to make
sample coverage visible. A process scan and a thread report are
separate observations, so a process group cannot be attributed to a
conversation. For a controlled before/after comparison, ensure the client
actually unsubscribes and measure again after its configured unload delay.
Check the terminal and editor clients separately because their transport
can change with Codex versions and startup configuration.
The opt-in native test
`test_unsubscribe_unloads_the_thread_and_reaps_its_stdio_child` exercises a
disposable backend with a one-second unload delay. It verifies that the thread
leaves the loaded inventory and the exact responding MCP child exits while the
backend stays open. It covers the protocol release path for the fixture.

Set `GENESIS_CODEX_MCP_INVENTORY_DISABLED=1` to disable periodic collection.
The supervisor collects no samples while `codex_mcp_stop.mode` is off.

### Shadow paging evidence

The threshold alert and activation rule continue to run while inventory
events record both a legacy threshold comparison and a shadow evidence verdict.
The threshold comparison uses all managed processes in the sample. The shadow
verdict uses the daemon verified through the control socket. Each event
records the configured threshold used for both comparisons. An unavailable
sample is recorded even when its daemon identity cannot be verified.
Observe at least 48 hours of shadow results before considering an enforcement change.
Include normal editor and terminal release, a threshold crossing, incomplete
samples, and an independently firing container-pressure alarm in the assessment.

The shadow verdict requires the sampled daemon's held-memory threshold and
two consecutive growth cycles on the same daemon. Each cycle expands
beyond the earlier loaded-thread set, returns to that set, and retains new
process groups seen during expansion. Genesis waits at least 60 seconds after
that return and confirms the surviving groups in two observations. The
lowest held-memory reading from return through confirmation must meet the
threshold. This comparison detects persistent growth associated with
observed release cycles.
An incomplete sample, an interrupted return, or a gap of more than two minutes
breaks the streak. Groups already seen before expansion do not count as
growth. A later baseline reading below the threshold takes precedence over
an earlier higher confirmation.
The sample can associate growth with a daemon's thread inventory. It cannot
assign a process group to an individual conversation.

## Archiving idle helper chats

A helper chat (one a Codex chat started with its collaboration tools) stays
loaded on its app-server until the terminal that opened it ends. On a
long-lived shared server, finished helpers pile up, and Codex gives its model no
tool to close one. On a live install the tool-server count rose with the number
of loaded chats at each Codex refresh; that link is a timing match, not a direct
measurement, and V-3 of the spec checks it after the job is live.

`sentinel/codex_helper_archive.py` runs every 10 minutes in the Genesis server
and uses Codex's own `thread/archive`. Archiving unloads the chat and moves its
file from `sessions/` to `archived_sessions/` under the Codex home. A later
follow-up from the main chat reloads the helper with its history, and
`codex unarchive <id>` moves it back. Nothing is deleted.

A helper is archived only when all of these hold:

- its status is `idle`, and both its `updatedAt` and its chat file are at least
  `idle_hours` old (default 6);
- its chat file is under `sessions/`;
- its main chat is not running a turn: not loaded, `idle`, or `active` only
  while waiting on the owner (`waitingOnApproval`, `waitingOnUserInput`);
- no loaded chat has it in its parent chain.

The last rule matters because `thread/archive` also archives every chat the
helper spawned, unloading one that is running a turn. The job therefore sends a
call only for a helper with nothing loaded below it, and its parent becomes a
candidate on a later run. Chats below it that are not loaded are archived with
it and are not listed in the job's record; unarchiving the listed chat restores
them. Each candidate is checked again just before its call, and a chat the job
cannot read, or any loaded helper whose main chat it cannot find, stops archiving on
that server for the run.

A helper whose file is already under `archived_sessions/` was archived and then
reloaded by a follow-up. Codex cannot archive it again ("no rollout found") and
refuses to unarchive it while it is loaded, so it is left loaded and named in
the record as woken. It unloads when its terminal ends or the server restarts.

The job identifies the server as the inventory does: the socket peer must be
this user's app-server, matched by process id and start time against the
inventory's last sample when it is under three minutes old and names this peer,
or else against its own process scan. It never starts a scan while the
inventory's is running; that run is skipped.

**Lever.** `codex_helper_archive` in `config/sentinel.yaml`, overridden in
`config/sentinel.local.yaml`: `mode` is `off`, `shadow` (shipped) or `live`, and
`idle_hours` a whole number of at least 1. `shadow` records what it would
archive and archives nothing. A missing section reads as `shadow`; any other
mode, an invalid `idle_hours` or a config that cannot be read reads as `off`.
`GENESIS_CODEX_HELPER_ARCHIVE_DISABLED=1` turns it off.

**Record.** One `codex.helper_archive` event (subsystem health, severity info)
per run that sent an archive call, failed, or saw a would-archive or woken set
different from the last one recorded: the mode, the server (boot id, pid, start
time, socket path), `sent` (each chat an archive call was sent for, written
before the call, so a run cut short still names it), `archived` (those confirmed
gone from the loaded list), and the woken ids. The same ids also go to the
server log, since the event bus drops events when its queue is full. Events are
kept with ordinary event retention.
An archive call answered with an error, or a chat still loaded after it, ends
that run for the server; a chat that fails three runs in a row is skipped until
Genesis restarts, with one observation, and once two chats on one server have
been skipped the job leaves that server alone until Genesis restarts. A server
that answers "method not found" is left alone the same way. Neither of those is a
job failure. The following are recorded as job failures, with their reason as text: a server the job cannot
identify three runs in a row, an exchange longer than 120 seconds, a dropped
connection or a malformed reply, a failed process scan, and more than 256
loaded chats. All of this state is held in memory.

An archive shrinks the loaded-chat set that the shadow paging evidence follows,
which resets that comparison's baseline.

## Stopping a shared Codex daemon's MCP servers

The report observes; it never stops anything. The remedy is a separate tool
that the Sentinel proposes during a container memory alarm, and it runs only
when the owner approves the proposed action:

```bash
python -m genesis.sentinel.codex_mcp_stop            # dry-run: list targets, signal nothing
python -m genesis.sentinel.codex_mcp_stop --execute  # only inside an approved Sentinel action
```

- **Targets are resolved when the tool runs.** A target is a direct child of a
  `codex app-server --listen` (shared daemon) process that leads its own process
  group and talks over pipes on both stdin and stdout.
- **Excluded:** Codex's own helper binaries, a chat command (Codex runs those in
  a terminal or with stdin set to `/dev/null`), systemd-unit members, and
  anything under a Claude Code session. Anything the tool cannot read is skipped
  and counted.
- **How it stops them:** each group gets SIGTERM, then SIGKILL after a 5 s grace.
  Codex does not respawn a killed stdio server, so threads on that daemon lose
  those tools until they are reopened.
- **Where the build-up happens:** the shared daemon, which editor clients such
  as the VS Code extension use. Terminal Codex can run embedded or use the
  daemon depending on its version and launch path. Check observed ancestry
  before attributing held memory to a particular client.
- **Turning it off:** `codex_mcp_stop.mode: off` in `config/sentinel.local.yaml`,
  or `GENESIS_CODEX_MCP_STOP_DISABLED=1`, makes the tool refuse before scanning
  (exit 4), in the dry-run and with `--execute` alike.
