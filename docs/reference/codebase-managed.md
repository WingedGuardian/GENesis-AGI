# Managed Codebase configuration staging

`scripts/codebase_managed.py` provides configuration and native unit entry points: `configure` stages
a pinned provider and publishes immutable settings; `status` diagnoses settings
and native service state. The ordinary install/bootstrap loops render disabled
query service/client slice templates on every install and do not automatically
install, upgrade or version-probe a PATH Codebase binary. They leave the
managed backend separate from client startup. Use the managed launcher
`.claude/mcp/run-codebase-memory` for an explicit investigation. The existing
index queue now uses managed admission and the contained native worker described
under "Queued indexing" below.
Staging and rendering alone do not make Codebase available.

Existing symlinks at either managed query unit destination, including `/dev/null`
masks and dangling links, are kept during install and bootstrap without writing
through them. Bootstrap lists the kept unit in its update summary and continues
to reload units and process timers. Only an explicitly named
`--take-template genesis-cbm-query.service` (or the client slice's exact name)
lets bootstrap back up and replace that link; `--take-templates` keeps masks.
Install always keeps existing links. Directories and FIFOs at these two
destinations remain errors. Use the configured disablement sentinel for the
runtime off-switch; masking may refuse when a local regular unit already exists.

## Retire legacy graph clients

Fresh installations omit Codebase Memory and GitNexus from Claude startup.
Repeated setup removes the formerly template-owned `codebase-memory-mcp`
entry from the checkout's `.mcp.json` with the normal deploy backup. Codex's
project GitNexus profile is disabled. No graph binary or database is deleted.

Account and project-local overrides can still launch clients. The installer
checks `~/.claude.json` for Claude user and project-local entries and warns
about them even when `claude` is missing from the installer's `PATH`.
Bootstrap includes those warnings in the update summary. Operators migrating
an existing account should back up its configuration privately, then review
each scope.

1. Check `~/.claude.json` for both user and per-project `mcpServers`. Remove
   stale `gitnexus` and `codebase-memory-mcp` entries, including direct
   commands and proxy wrappers. Inspect other projects' `.mcp.json` files too.
2. Inspect user, project and local Claude settings. Remove legacy GitNexus
   search augmentation and Codebase reminder and discovery hooks. Preserve
   unrelated hook commands in mixed groups.
3. Disable the same servers in Codex user and trusted project configurations.
   Restart clients in fresh sessions and verify no graph tools connect or
   reader processes start, including after another bootstrap.
4. Keep the managed Codebase service and its index in place. For rollback,
   restore only the selected, reviewed settings from backup and reconnect.
   Use the [pinned GitNexus launcher](codex-gitnexus.md) and the managed
   Codebase launcher. A raw binary can bypass managed resource controls.

## If you see the 'registered but unconfigured' alert

The health alert `codebase_mcp_registered_unconfigured`, and the matching
`Codebase: NOT SET UP` line that bootstrap, install and update print, mean that
`codebase-memory-mcp` is registered (the checkout's `.mcp.json` or the
user-scope `~/.claude.json`) but its launcher will refuse. Either
`~/.genesis/config/codebase-managed.json` is missing, it fails validation (the
`status` command below names the error), or `genesis-cbm-query.service` is not
persistently enabled. Every Claude Code session then shows the server as failed
to connect.

To set it up, obtain the pinned binary, then run from the primary checkout (see
[Configure](#configure) for what each argument must be):

```bash
.venv/bin/python -I scripts/codebase_managed.py configure \
  --main "$PWD" \
  --binary "$HOME/tmp/codebase-memory-mcp" \
  --state "$HOME/.genesis/cbm" \
  --sentinel "$HOME/.genesis/codebase-memory-mcp.disabled"
python3 -I scripts/codebase_managed.py enable
```

If a valid settings file already exists, run only `enable`; for an invalid one,
follow "Diagnose and recover" below. To opt out instead, create the kill-switch
file. If a settings file exists, that is its configured `sentinel` path;
otherwise it is `~/.genesis/codebase-memory-mcp.disabled`, or the path
`CODEBASE_MEMORY_MCP_DISABLE_FILE` names:

```bash
touch "$HOME/.genesis/codebase-memory-mcp.disabled"
```

The alert reads the infrastructure profile, which refreshes at boot and daily.
After either fix, run `infrastructure_profile(refresh=true)` and the alert
clears at the next hourly posture check. Both the alert and the installer line
come from `genesis.infra_profile.codebase_mcp`, so they always agree.

## Native lifecycle

After staging and ordinary template rendering, deliberately use:

```bash
python3 -I scripts/codebase_managed.py enable
python3 -I scripts/codebase_managed.py disable
python3 -I scripts/codebase_managed.py remove
```

`enable` uses the fixed installed settings path and validates the pin/cache/sentinel.
Before native mutation it requires exact current rendered service and slice sources (raw or carrying the shared renderer stamp)
in the supported installed namespaces, with no competing fragments or override
namespaces anywhere in the manager's lookup paths. This includes `.d`, `.wants`,
`.requires` and `.upholds` at the full-name, dash-prefix and unit-type scopes;
even empty directories or dangling namespace links are unsupported and retained.
Extra directives, comments,
whitespace changes, masks, generated/transient sources and final fragment symlinks
refuse; selected directory aliases and literal installation paths remain supported.
It explicitly refreshes accepted sources, verifies their loaded identities, commands
and limits, enables through the same manager's native installation API without
starting, rechecks and refreshes accepted sources again, then starts and verifies
native readiness. Backend argv must match
the installed positional bridge, including its `no-env-expand` flag; auxiliary
execution commands refuse. A custom installation must supply the same absolute
`VENV_PATH` used by `install.sh` when invoking `enable` or `available`; otherwise
the configured main checkout's `.venv` is expected. The rendered indexing runner
exports that same literal selection to its child processes.
Disable/remove do not require that variable.
Missing typed manager properties, unsupported native namespace layouts or unavailable
`busctl` refuse activation. Installation calls cannot fall back to a client-side
reader. Current canonical templates are the authority, not a partial directive
allowlist or `NeedDaemonReload` flag.
Enable also requires an initially inactive or failed backend with no main PID or
populated cgroup. An already running backend refuses before reload or retirement;
this prevents rollback from executing newly reloaded incompatible stop commands.
It never removes the
sentinel. Failed startup uses the same canonical retirement contract; startup and
incomplete rollback errors remain visible. A command timeout does not prevent the
remaining independently authorized retirement attempts.
Persistent and runtime enablement links are disabled independently before final
native state proof, including installations with both kinds of link.

`disable` retires supported canonical native units without reading settings, including
missing, malformed, old-schema or stale-build settings. It verifies service PID,
native enablement and recursive empty cgroups; slices/scopes do not expose the
service-only MainPID property. Inert parameters from both typed startup commands
allow retirement without the current virtualenv selection, interpreter existence,
pin or sentinel. Unknown/customized/stale unit contracts refuse with files,
settings and processes preserved for operator-directed native intervention. Because
refresh is global, an unsupported source for either fixed unit blocks refresh and
automated stopping of the pair; both units' state proofs and errors are reported.
Manager uncertainty or failed stop refuses success. Accepted sources and quiescence
are rechecked before refreshing cached installation state for final disablement.
Native disable removes fixed-name and target-associated enablement links in its
persistent/runtime namespaces, including aliases to the managed target; it never
deletes their target files or recursively disables an independent auxiliary unit.
`remove` first performs the same retirement, then unlinks only the fixed service,
client slice and known persistent/runtime enablement artifacts and reloads the
manager. All eight fixed candidates are validated before the first unlink;
directories, FIFOs, lookup errors and observed replacements refuse. Selected unit
and membership directory aliases are supported and remain intact. Final artifact
links are unlinked without following their targets. Unrelated names, settings and
provider state are preserved. A later unlink failure reports partial removal and
still reloads after successful deletions; no artifacts are recreated as rollback.
Partial removal refresh requires this invocation's prior successful retirement,
both units quiescent and remaining sources canonical or intentionally removed.
No new template ownership or repair mechanism is introduced; the existing managed-unit stamp is accepted only over the exact current canonical render.

All three hold the exclusive nonblocking lifecycle lock through completion or
rollback. Busy frontend/worker admission refuses; a worker already admitted is
left to its existing watchdog. Daemon startup/readiness does not take a shared
lock that could deadlock with this exclusive enable operation. The commands do
not change immutable settings bytes. None starts the indexing queue.
These checks coordinate cooperating tools; validation followed by native start or
unlink is not atomic against a noncooperating operator replacing files or parents.
The user manager's environment, global defaults and unrelated native dependency
owners remain trusted; canonical matching is not a sandbox for the whole manager.

## Managed MCP frontend

`.claude/mcp/run-codebase-memory` invokes the managed `launch` command. Missing
or invalid settings, disabled native backend, armed sentinel, wrong pin/cache
or unavailable manager refuse clearly. There is no raw/PATH binary, address-space
fallback or legacy binary/memory/sentinel environment override. The immutable
configuration selects these paths. Extra provider arguments are refused; the
native tool profile is fixed to `analysis`.

Install/bootstrap register this launcher on every install and heal stale raw
registrations through the existing registration helper. Registration does not
enable or start a provider. Worktree launchers use the configured physical main
helper in the actual child, with `/` as its neutral native working directory.
The launcher selects the literal absolute `VENV_PATH`, or the primary checkout
`.venv`, and refuses an unavailable interpreter without a system-Python fallback.
An absent or empty HOME is normalized to the passwd home before path selection;
a nonempty HOME must be absolute and is retained.

Each frontend is a unique transient user service with 256 MiB memory, zero swap,
TasksMax32 and OOMScoreAdjust500, inside the 2 GiB/zero-swap/TasksMax512 aggregate
client slice. Requisite/After/StopPropagatedFrom bind it to the already running
backend without activating that backend. Native collection, wait and pipe preserve
MCP stdio. A fixed shell bridge transports paths in environment values and
escapes systemd expansion with `$$`; it uses options available in systemd 249.
This preserves literal paths without the newer `--expand-environment` option.

Inside the actual capped child, shared nonblocking lifecycle admission precedes
a fresh settings read and kernel leaf/aggregate/ancestor checks. Cache, pinned
binary and native permanent-daemon RPC PID are verified again. The shared lock
is released by CLOEXEC at the accepted binary exec; admitted readers do not hold
up disable, which stops their dependency and aggregate slice. Inherited CBM_*
values are scrubbed and explicit cache/runtime/root paths supplied. No graph
indexing or runtime unit repair is performed by a frontend.

The stock pinned MCP bootstrap can start a session daemon if its endpoint
disappears after admission. Native StopPropagatedFrom also propagates unexpected
backend death, and KillMode=control-group retires the reader and any descendants.
A short spawn before the manager processes that transition remains possible;
it stays inside the reader's 256MiB/zero-swap cgroup and aggregate. This is an
accepted bounded timing residue, not a strict connect-only/no-fork guarantee.
No alternate executable or uncapped execution path is provided by the launcher.


## Configure

Run from the primary Genesis checkout, using an accepted Linux x86_64 portable
binary: [v0.11.0](https://github.com/DeusData/codebase-memory-mcp/releases/tag/v0.11.0)
or [v0.12.1](https://github.com/DeusData/codebase-memory-mcp/releases/tag/v0.12.1).
v0.12.1 indexes with the discovery limits in its record (21,200 files, 300 MiB of
source, about four times a measured eligible corpus); the provider enforces them.
In qualification a repository over either limit was refused at discovery, its
serving index was kept and the request stayed pending. Other builds/platforms require native
acceptance and a reviewed release record before use.
The binary must be a regular executable file, rather than a symlink.

```bash
.venv/bin/python -I scripts/codebase_managed.py configure \
  --main "$PWD" \
  --binary "$HOME/tmp/codebase-memory-mcp" \
  --state "$HOME/.genesis/cbm" \
  --sentinel "$HOME/.genesis/codebase-memory-mcp.disabled"
```

The binary argument names an already obtained executable. This command does
not download or run an installer. Its digest must match a record in the captured
stock worker's immutable `RELEASES` table. It never executes a binary found on PATH.
Configure discovers the selected build from the retained source descriptor,
copies that same inode and verifies the copy against the selected digest before
running native configuration. Schema 2 retains that exact digest as `build`.

Every executing role requires the configured digest, even if a different binary
at that path is another qualified release. The same identity selects the queue's
provider label and native worker build argument. Captured runner source includes
the release table; updating live code does not change an existing capsule's policy
or authorize reuse of old source-bound retry consent. There is no version-range,
latest-release or PATH fallback, and no queue/settings migration for this selection.

Future compatible releases add small reviewed records after isolated native
qualification of configuration, daemon/frontend, worker containment and indexing.
Each record declares its worker index policy. Legacy workers use their original
request. The v0.12.1 worker receives exactly `index_max_files` and
`index_max_source_mb` from the immutable record, in upstream's string format.
The [v0.13.0 worker](https://github.com/DeusData/codebase-memory-mcp/blob/v0.13.0/src/mcp/mcp.c)
requires two more fields even for disabled limits. The adapter validates
`index_max_rss_mb` (64 through 1,048,576) and `index_max_duration_seconds`
(1 through 86,400), or the literal `off`, against the
[release contract](https://github.com/DeusData/codebase-memory-mcp/blob/v0.13.0/src/foundation/index_policy.h).
Support for serializing a candidate policy grants no permission to run it.
Keep the executable out of the release table until native acceptance.
Measure the eligible corpus and qualify the proposed discovery limits on the
same build. These limits complement the separate worker memory cap.
An upgrade uses fresh state and preserves the old binary/settings/cache bundle.
Rollback restores that bundle after quiescing the candidate; do not open a cache
written by a newer format with an older binary. Adding support does not upgrade
existing settings, activate services or remove the disablement sentinel.

Choose a new, short state path outside the repository and settings directory.
The provider's native runtime uses Unix sockets and refuses overlong endpoint
paths. The limit applies to the complete endpoint, including provider-added
directory/socket names, and to bytes rather than characters. A normal deep
pytest fixture can exceed it. Do not work around a refusal with another IPC
namespace or raw execution: choose a shorter state path.

Configure creates private `bin`, `cache` and `runtime` directories under that
state path. It verifies the source executable, copies and re-verifies it, sets
the provider's `auto_index`, `auto_watch` and `watcher_enabled` settings to false,
disables its UI and verifies the resulting cache before publishing settings.
The validation database handle is closed, every staged file is synchronized,
and staging directories are synchronized from children through the first
existing ancestor. Newly created settings-parent entries are made durable
before publication; the final settings-directory synchronization follows the
no-clobber link. These separate file and directory barriers follow
[fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html).
These native `config set` calls initialize only the selected cache/runtime;
they do not index the repository or start a query daemon.

Settings are published at `~/.genesis/config/codebase-managed.json` last, without
overwriting any existing destination—including dangling links or nonregular
files. Configure refuses linked worktrees and a settings-path override that
differs from the installed service's default. Absolute paths retain whitespace.
Resolved paths must satisfy the same validation as the published settings:
newline and carriage-return characters introduced by symlink ancestors are
refused before staging. The final settings filename remains unresolved.

The pinned provider rewrites literal backslashes as path separators on Linux.
Repository and cache paths containing backslashes, including their resolved
physical identities, therefore refuse before staging or native execution. This
prevents native configuration writes from selecting a different cache directory.
A configure argument's symlink alias may contain a backslash if it resolves to a
supported physical main/state path. Binary, interpreter, runtime, sentinel and
settings paths retain their existing literal-path handling; this restriction
applies to provider-consumed repository/cache identities.

Runtime entry points validate those identities before cache checks, readiness
retries or provider execution. An incompatible path therefore refuses promptly
when enabling, launching, serving or checking readiness. Structural settings
reads remain available for diagnosis and retirement.

No service is enabled, no unit is rendered and no sentinel is removed.
Configuration uses schema 2: paths and build identity, with no mutable `enabled`
flag. Native systemd enablement owns operational state. The lifecycle lock coordinates cooperating same-user tools;
it is not protection against deliberate same-user filesystem interference.

## Native query unit entry points

`genesis-cbm-query.service` invokes `serve` and `ready` using the installed
settings path. These are unit entry points alongside the operator lifecycle and
managed MCP launcher. They require immutable accepted
settings, the configured primary checkout, persistent native enablement and a
definitely absent sentinel. Runtime-only enablement and all other unit file
states refuse. Nothing automatically enables the service or removes the sentinel.

The query daemon runs in its own cgroup v2 service with exactly 2 GiB memory,
zero swap, TasksMax 128, CPUQuota 200%, OOMScoreAdjust 500 and control-group
cleanup. Restart is disabled. Every visible finite ancestor must admit the full
query budget. Startup checks current charged memory using the existing clean-file
cache discount and 2 GiB cache reserve, and checks host available memory. It
conservatively includes the small staging Python process without subtracting its
leaf charge. This is a capacity observation, not an allocation reservation.
Unreadable or malformed limits/current usage refuse; invalid cache statistics use
the full charge. Recurring readiness verifies containment without repeating
startup admission when siblings allocate memory. The aggregate client slice
has 2 GiB memory, zero swap and TasksMax 512.

Startup verifies cache flags and the executable inode, uses the pinned native
local configuration read to repair a stale endpoint generation, then execs the
stock permanent daemon. It holds no shared lifecycle lock while readiness is
pending, avoiding a deadlock with the exclusive enable operation. Readiness
requires a native connect-only status RPC that names the permanent service PID,
the correct executable and actual kernel memory, swap, CPU and task ceilings.
Missing or unlimited CPU/task controls refuse, even if unit properties name caps.
Socket existence is insufficient. Readiness uses an overall 120-second clock
including its binary hash and startup polling. The first accepted native PID
starts a 60-second RPC window clipped to that original deadline; a late native
appearance can receive less than 60 seconds. Status and manager calls use the
remaining window. The pinned CLI
hashes its executable at startup, so a healthy status call can exceed three
seconds. No status call starts once that window has expired. The unit's
TimeoutStartSec remains the outer enforcement; ordinary file reads cannot be
interrupted by the Python clock, so direct callers need their own timeout.

Both ordinary renderer loops substitute quoted Exec paths using separate systemd
and sed escaping, including the installed venv interpreter. Install uses its
selected VENV_PATH; bootstrap uses the checkout's .venv. Operator commands below
assume that standard path; use the selected interpreter on a custom install.
The fixed `/bin/sh -c 'exec "$@"' --` bridge passes that absolute interpreter path
as a literal positional argument, because systemd's executable-name grammar
rejects some characters that its argument grammar accepts. The fixed script
never interpolates path data into shell code or performs PATH lookup.
Whitespace, quote, backslash, dollar, percent, ampersand, pipe
and Unicode paths retain their literal meaning. Existing symlinks at either
managed template destination follow the preservation and explicit takeover
policy above; directories and FIFOs are refused before writing. Unrelated unit
and FalkorDB rendering retain their existing behavior. Install preserves existing
regular units; bootstrap follows the shared managed-unit ownership policy.

## Diagnose and recover

The read-only `available --repo /absolute/main --persistence true|false` command
checks configured main identity, cache and completed query-service startup, plus writer
prerequisites in the caller's filesystem namespace. It creates no probe files or
queue rows and does not index repositories. It validates the loaded startup
contract, accepted executable and active constrained backend without invoking the
native CLI. Current RPC responsiveness is checked again by final worker admission.
Persistence checks include the artifact destination
and the pinned provider's fixed snapshot scratch directory; false omits both.
The immutable `_config.db` stays a reader surface, while index databases and their
WAL/SHM and rollback-journal sidecars require read/write access, as does the
mutable queue database and its sidecars. Cache and queue directories require
read access for enumeration. The append-only runner log and non-enumerated
runtime/lock directories do not require read access. The accepted executable
must also be executable by the caller in this namespace. Existing writable
descendants can remain usable under a read-only parent.

Availability is advisory: a runner with filesystem restrictions must perform its
own checks. Custom state roots need an operator-owned `ReadWritePaths` allowlist;
persistent snapshot scratch can use an operator-owned disk `BindPaths` mapping.
Genesis does not install a policy drop-in or broaden the runner sandbox. Preserve
paths masked by a mapping and assess its capacity before using it. The separate
worker/queue integration performs final admission; this command grants no right
to index and does not activate providers.

```bash
.venv/bin/python -I scripts/codebase_managed.py status
.venv/bin/python -I scripts/codebase_managed.py --config /absolute/settings.json status
```

`CODEBASE_MEMORY_MCP_MANAGED_CONFIG` supplies the default diagnostic override;
it applies only to `status`. An explicit `--config` wins; an empty override uses
the standard path. `configure` always uses the installed default unless an
explicit argument names it, and refuses an explicit nondefault path.
Status does not execute the provider
or mutate settings. It returns JSON with separate settings and manager errors,
including when settings are missing, malformed, old, or unresolvable. A zero
status exit means the diagnostic completed, not that execution is ready.
Diagnostic settings include only known scalar metadata; unknown fields and
deeply nested invalid values cannot prevent reporting manager state.
An incompatible build populates `settings_error` while retaining its metadata
and independently reporting systemd status.
Unsupported repository/cache identities and symlink-resolution failures also
populate `settings_error` without suppressing metadata or the systemd check.
Structural settings reads remain available for retained-state diagnosis; no
incompatible cache is repaired or deleted automatically.

The separate `queue_initialization` object observes
`$GENESIS_HOME/index-requests/.queue-db-init.lock` (defaulting to
`$HOME/.genesis`). Its `required_when` is `queue initialization or schema upgrade`:
a current-schema queue can remain usable when this append-only lock is not
writable. `state` reports `absent`, `observed_writable`, or `unavailable`, with
the selected `path`, observed lexical `exists`, and any `error`. Unknown
existence is `null` when lookup fails. An absent lock also checks its first
existing parent's write/search prerequisites without creating anything. This
advisory neither inspects the database schema nor acquires a lock, and does not
change availability or readiness. Observed writability does not guarantee a
future open or an uncontended lock. Settings and manager diagnostics remain
independent of this observation.

Existing settings and state are never refreshed in place. Schema 1 and other
builds remain diagnosable, but are not valid schema-2 execution configurations.
Before reconfiguration, stop any existing managed native processes, preserve
old settings and state at a backup location you select, then configure a fresh
state path. This staging command does not perform the stop or backup itself.

If an attempt fails after creating its staging directory, inspect the reported
state path. It is retained for diagnosis;
settings remain unpublished unless their final link was already created before
a directory-sync failure. In that case the published settings are retained too
and the command reports failure. Do not blindly rerun: an existing state/settings
destination refuses. Preserve or remove only artifacts you have identified as
belonging to that failed attempt.
Source-executable refusal before staging creation does not report a retained
staging directory.

Failed staging is not an exemption from whole-install uninstall. Existing
documented deletion roots can still contain it. State outside those roots is
not automatically deleted merely because a settings file names it.

### Indexing runner filesystem sandbox notice

Install, bootstrap, and update warn that the indexing runner's filesystem
sandbox may be ineffective if systemd logged a user namespace setup failure.
The check uses the observed `genesis-code-intel.service` invocation in this
boot. Run the same diagnostic from the deployed checkout.

```bash
.venv/bin/python -m genesis.infra_profile.codebase_mcp --repo "$PWD"
```

With `ProtectSystem=strict` and no usable invocation ID, the installer reports
that the sandbox is unverified. Rerun the diagnostic after the next timer tick.
Verify filesystem protection with a disposable write probe under the same unit
settings.

## Whole-install removal

Run the ordinary `scripts/uninstall.sh` entry point. Real container cleanup
enters the managed guard before changing monitoring or state. It acquires the
existing runner lock, physical repository index lock, then lifecycle lock without
waiting; a busy writer or freeze refuses removal. It also refuses surviving
index scopes, including workers whose queue parent has gone away.
It also observes same-account fallback GitNexus entrypoints/analyze processes
for this checkout, using kernel argv/cwd and stable process start identity.
Observed writers or uncertain identity refuse removal; discovery sends no signals.
The snapshot cannot prohibit a new unlocked process launched afterward.
Retirement precedes the direct script's backup/confirmation prompts. Cancelling
keeps the repository and state, but leaves the query service stopped and disabled,
as the entry point explicitly reports; deliberate native enablement is required
to resume it. Make any desired backup before entering removal.

The guard retires the fixed query service and client slice using native systemd
commands and verifies inactive/failed state, zero MainPID and empty cgroups,
including descendants. Missing, malformed or stale settings cannot bypass this
proof. Unsupported unit contracts abort before deleting the installation; inspect
the preserved definitions and use operator-directed native recovery. A native
implicit slice can remain loaded without a fragment: it counts as absent only
with empty source/override/enablement metadata, no transient identity, and proven
inactive state and empty descendant groups. Manager failures, failed stop or
uncertain state abort cleanup.
Final enablement is checked even when the native disable call succeeds: surviving
global/runtime enablement still refuses removal.

The helper executes its fixed sibling uninstall script with the real lock
descriptors inherited and checked on entry. Those descriptors remain held through
removal of the repository, runtime contents, database and Qdrant roots. Existing
`~/.genesis/locks` and its original inodes remain as coordination state; settings,
queue and provider contents elsewhere within the fixed deletion roots are removed. This prevents a
stalled entrypoint from recreating a different lock inode during teardown.
Plain default locks and nonoverlapping external `GENESIS_HOME` are supported.
Direct container cleanup uses its process's `GENESIS_HOME`. Host cleanup defaults
to the container user's `HOME/.genesis`, independently of the host's environment.
For an external namespace, pass `--container-genesis-home /absolute/container/path`
to `scripts/uninstall.sh` on the host. It must match the namespace used by every
cooperating container runner, freeze and manual index entrypoint. The override
travels as literal arguments and is assigned after login initialization. Duplicate,
missing, empty, relative and CR/LF-containing values refuse before monitoring
changes. The option is invalid inside the container, with `--guardian-only`, or
with `--full`; it does not change direct cleanup or full-container deletion.
Custom lock layouts intersecting the four deletion roots, or default namespace
symlinks that cleanup would unlink, refuse before retirement. No lock relocation
is performed. The lifecycle lock's systemd-directory namespace must also remain
outside all four roots in both lexical and resolved paths, including through
symlink ancestors; aliasing it into the retained runner locks is unsupported.
Safe external systemd-directory aliases remain supported. No broad native-state
retention mode is introduced. Assess conflicting layouts
with all writers stopped; do not move live locks to bypass refusal. Host cleanup
delegates once to this same container transaction after its normal backup and
confirmation; a missing/older guard or failed container command refuses cleanup
without falling back to separate deletion commands. Default host cleanup finishes
before Guardian artifacts are removed. On refusal, its installation remains;
the earlier monitoring pause is not automatically undone. Full container deletion
keeps its existing inner-cleanup skip and separate confirmation behavior.

Only the fixed CBM service/slice fragments and their known persistent/runtime
enablement locations are removed. Symlinks are unlinked without deleting foreign
targets; unrelated slices survive. Valid settings can report external retained
binary/cache/runtime paths, but cannot expand the documented deletion roots.
Retirement requires the backend to be loaded and disabled, or exactly absent;
masked, generated, transient and static backend definitions refuse cleanup.
Retention diagnostics distinguish recursive removal of real roots from unlinking
a final root symlink, and account for the exact retained runtime `locks` child.
Unclassifiable diagnostic paths are reported and do not alter deletion authority.
Both Qdrant binary locations and dangling known unit links are handled; foreign
symlink targets remain untouched. Failed runtime inventory aborts before deleting
install roots and retains the inventory for inspection.
Dry-run does not acquire locks, stop managed units or delete state. An internal
reentry marker alone is insufficient: it requires verified inherited descriptors.
The teardown helper retains its system Python entry point and uses only standard
library operations available on the supported Python 3.10 platform. It does not
perform the native binary hash/launch acceptance used by the installed query
runtime. Current-install tests are not a separate Python 3.10 runtime qualification.

## Queued indexing

### GitNexus retirement and rollback

Installation, Claude setup, post-commit, code-only deploys that advance
the checkout and last-resort cache reclaim request only Codebase Memory.
The surplus scheduler no longer requests GitNexus reindexes. The hourly
and startup marker cleanup remains available for older installations and
does not invoke GitNexus. Last-resort cache reclaim preserves the GitNexus
database because the runner no longer rebuilds it automatically.

The runner reconciles previous executions and validates the entire queue
before skipping pending GitNexus legs. A mixed request can still run its
Codebase leg. Pending GitNexus work stays visible in `list-legs`, with no
new attempt, completion or provider-held alert from the skip. An already
running worker can finish. Inspect `status-recovery` before rollback.

For supervised rollback, the exact setting `GENESIS_GITNEXUS_INDEXING=1`
in the runner environment permits claiming **all** eligible retained
GitNexus requests during that run. Review the backlog and provider pin
first. The setting does not enqueue work, lift safety holds, bypass
resource checks or change client startup. Leave it unset in normal
operation. Older deployed runner versions lack this filter, so stop the
timer before reverting to one and review retained requests before resuming.

### Queue protocol

Schema 3 stores Codebase and GitNexus requests as separate provider legs in the
existing SQLite queue. A `both` enqueue creates both legs in one transaction.
Coalescing keeps each leg's strongest requested mode, earliest request time and
higher debt. Claiming one leg leaves its sibling pending; only one claim per
repository can be inflight. A completed older claim cannot delete a newer
pending request. A failure charges only its claimed provider and is applied once.

Automatic consumption is paused while the queue protocol is incomplete. The
runner holds its ordinary lock, then observes readiness before reconciliation,
listing, claiming or invoking a provider. Missing queues and supported
incomplete readiness results defer with exit 0. An existing schema-0 queue
can be converted explicitly, and its readiness check reports an observation
error before conversion. Observation errors, unsupported metadata and a
crashed readiness helper stop with exit 76. Positive readiness
requires the committed schema-5 completion record and flag from the supervised
strict cutover. It permits the captured runner to reach typed reconciliation,
claims and provider admission under their existing gates.

`python3 scripts/lib/index_marker.py automatic-ready` reads readiness without
changing the queue. It returns 0 for complete, 10 for incomplete, 75 for queue
contention, and 2 for an observation error. The runner discards the JSON and
logs the outcome. At owner settlement, a confirmed busy response with no
outcome frame defers the tick and preserves durable state for reconciliation.
Other owner failures stop the tick. `import-status` lists receipts for schemas
2 through 5 and refuses a newer schema. Provider enablement, freeze release
and production testing require their separate operational gates.

### Prolonged queue contention

The runner retains a small observation clock at
`$GENESIS_HOME/code-intel-runner-busy.json` (default `~/.genesis/`). Consecutive
observed queue-busy ticks spanning two hours queue a warning through the existing
guardian alert transport. This measures the span of observed ticks, not continuous
sampling. A nonbusy/error tick ends the clock; a new boot starts timing again.
An explicit busy return from owner-loss reconciliation counts toward the clock.
Overlapping ticks and startup failures before queue observation leave it alone.
An already-due notice survives failed enqueue, nonbusy ticks and reboot. Further
due intervals coalesce under the oldest pending key with a count and first/latest
intervals in one timing record. A grown notice has its own delivery key so an
older queued alert can acknowledge only the version it contains. Retrying the
same aggregate reuses its delivery key, even as the holder snapshot changes.

Warnings include an enqueue-attempt timestamp and available kernel lock-holder
PIDs/command names for the queue files. They avoid full process arguments.
Layered filesystems can expose different devices in `stat` and `/proc/locks`;
the fallback requires a matching descriptor identity **and** its exact kernel
lock record. An open descriptor alone never establishes a holder. Exited,
unreadable, namespace-hidden and unidentified open-file-description owners stay
explicitly unknown. These are contemporaneous diagnostics, not stable process
identities or permission to terminate anything.

The source-only observer uses captured helper bytes and the existing runner lock.
Its worker/notification process group has a five-second observation budget;
timeouts and uncertain completion preserve the original tick status and retain
actual pending state for retry. Non-interruptible kernel I/O remains a limit;
the observer cannot promise that a signal instantly releases such a task's locks.
The bound also assumes its coordinator remains alive and scheduled: killing only
that process can leave its child running. The rendered service retains systemd's
default control-group stop behavior; effective native unit behavior is separately
qualified. This is not a supervisor-death or SIGKILL recovery guarantee.
The notifier inherits neither the runner lock nor the source capsule. Its queue
root follows the actual runtime's `GENESIS_HOME` resolver; an unrelated ambient
`GENESIS_ALERT_QUEUE_ROOT` does not redirect it. Custom locations outside HOME
still require the operator-owned systemd allowlist described above.

The timing record uses file and directory synchronization. Canonical alert enqueue
is atomic and best-effort; it does not prove delivery or power-loss survival.
Unknown future/nonregular or oversized timing records are left untouched and
diagnosed. Malformed current timing starts a fresh clock with an error notice;
valid pending debt is retained where readable. A failed state write can leave
older timing, so continuity across that write is uncertain. Only this observer's
owned regular temporary files are pruned by its next publication. None of this
changes provider evidence, attempts, quarantine, retry grants or readiness.
The current opaque owner/apply error remains an error; the later cutover needs
its separate typed busy distinction before enabling consumption.

When timing cannot be read or written, its fallback diagnostic uses one stable
identity per health root and boot. Queued repeats coalesce and the existing
outreach window controls redelivery. Separate failure episodes cannot be proved
without a usable timing record, so faults in that scope/window can coalesce;
the notice still labels its actual enqueue-attempt snapshot.

No ordinary command converts an existing queue. Converting on connect is unsafe
across code rollbacks: a failed update restores older code but not the queue,
and older code refuses a newer schema. On an older queue (schema 1, 2 or 3, or an
unversioned file that already has tables), `write` durably spools the request
in the plain format schema-2 code writes and imports, so a rolled-back install
still consumes it; `automatic-ready` and `import-status` read schemas 1 and 2
as before, and report an unversioned file that has tables as an observation
error (so the runner stops with 76 until the cutover); other operations that
require a current-schema connection exit 2 with one line naming the schema
and the cutover. A busy queue whose schema was not yet confirmed also spools
the plain format. A missing queue is created at schema 4, unless an update is known to be running before creation
(`locks/update.lock` held exclusively, or `update_state.json` present under the
state directory), in which case `write` spools and nothing is created. Only the
explicit strict cutover converts an older queue and imports those spools.

`write --repo ... --tools cbm|gitnexus|both --mode fast|moderate|full` and `hash`
retain their interfaces. `list-legs` emits one JSON object per leg. `claim`
requires `--hash` and `--provider` and returns a JSON snapshot with a `context`
object. Settlement commands require that whole object as `--context`, including
canonical repository, hash, provider, protocol, execution sequence and nonce.
JSON preserves whitespace and Unicode paths; duplicate context fields are
rejected. An ordinary no-eligible claim returns 1. Queue-operation exceptions
raised from `main()` return 2 with diagnostics; a busy queue returns 75. At readiness,
reconciliation, listing, claim and escalation the runner logs a busy queue and
exits 0, as for an overlapping tick, so routine contention never fails the unit. Earlier startup failures remain
visible and can still return 1. The checked consumer requires a complete matching
machine acknowledgement before accepting no eligibility. No hash-only settlement alias selects a new provider claim.

`list-legs`, `claim` and `should-escalate` also accept `--nul`. Every machine
field ends in NUL, preserving literal whitespace and trailing newlines. Lists
contain six-field `1,pending,hash,repo,provider,age` records; claims contain
seven-field `1,claim,hash,repo,provider,mode,context_json` records. No eligibility
is a four-field `1,unclaimed,hash,provider` record with status 1. Escalation is
`1,escalation,hash,0|1` with status 0 for either answer. Wire version 1 is
independent of queue schema 4 and claim protocols 2/3. The scalar `claim`
interface still returns protocol 2; explicit `claim-native` returns protocol 3
with the same framing. Neither operation enables automatic indexing.
Listed and claimed repository spellings are validated as stored, never
re-resolved against the live filesystem, so a queued repository that later moves
(or gains a symlink) cannot stop the list. A request spooled while the queue was
busy is still resolved when it is imported.

The consumer checks transport status, framing and every listed row before
claiming anything. It dispatches only the claimed provider, using that claim's
mode and opaque context, and rechecks Codebase disablement after claiming.
It uses `claim-native`; disabled-after-claim and escalation-observation refusals
reconcile only structurally unstarted typed claims. The captured original owner
returns six NUL-terminated fields: `1,native-outcome,hash,provider,context,state`,
where state is `consumed`, `pending` or `failed` after journal application. Every
field and the original context must match. Missing/failed transport stops the
tick without scalar settlement; an exit code never consumes or charges work.
GitNexus full requests do not change Codebase full-index clocks. A malformed
or failed queue observation stops the tick with 76. The headerless list trusts
the same-install producer to include the complete population; it cannot detect
a successful response shortened exactly at a record boundary.

The entrypoint and freeze use the same checked physical repository path before
lock hashing, including trailing newlines and relative leading-dash spellings.
Failed resolution stops before taking a repository lock; the freeze's default
repository selection follows the same normalization.
Leading slash aliases also collapse to the queue's Python-canonical Linux
spelling, so `/repo` and `//repo` cannot select different repository locks.

Terminal scalar decisions are retained before application. A busy database can
leave a durable outcome spool; a later tick replays a retained decision before
claiming work. This prevents resending a known completed execution. Completion
with no durable terminal decision has no such guarantee here: native intent,
uncertainty reconciliation and scope cleanup remain prerequisites for activation.
The ephemeral transport file is private, removed on ordinary exit and never
used as recovery evidence. Production readiness remains unqualified by owned
future-capability simulations with a harmless provider.

Migrated shared debt retains its original values and explicit legacy provenance,
separately from the effective per-leg count. Old combined inflight work keeps one
protocol-1 history record and is never represented as two proven native runs.
Old inflight work and conflicting scalar evidence remain for supervised
reconciliation. A retained failed-row snapshot preserves original fields and
failure time after the latest failure is replaced; exact raw bytes stay separate. Protocol-2 claims have no automatic native-intent path; explicit
reconciliation can neutrally restore an unstarted claim, or apply its remembered
scalar outcome. Neither is proof about a legacy or future native scope. Operators
must not reset attempts or erase history to force retries. Persistent resource
quarantine across commit generations remains a separate work package.

The adapter executes the accepted native inode inside the admitted 8 GiB,
zero-swap scope with a 6 GiB native budget. Its supervisor retains a nonmaximum
OOM adjustment; only the native child receives 1000. The validated physical main
path supplies both the native payload and working directory. Final admission
rechecks managed settings, cache, native readiness and enablement under the
lifecycle lock, which closes after child creation. Repository/runner locks and
the scope watchdog retain foreground execution ownership. The current watchdog
does not verify scope quiescence after that foreground exits. Missing canonical repository
locks refuse Codebase; GitNexus retains its independent handling.

This wiring merged in #3012. Read-only availability/access repairs merged
in #3464. Neither fixture acceptance nor a successful probe grants permission to
clear the sentinel, release the freeze or retry unattended after resource failures.
Follow the supervised production acceptance and resource gates in
`../architecture/codebase-managed-runtime.md`.

### Supervised strict queue cutover

The cutover is an explicit metadata operation. Before running it on an install,
deploy compatible code through the approved deployment path, stop the indexing
timer, and confirm there is no active writer before arming the freeze. Verify
that its **current invocation** owns both the runner and physical repository
locks. Preserve a consistent SQLite backup and the owned spool files, and
verify restoration in disposable storage. Keep the freeze and provider
disablement in place during this operation.

From the deployed checkout, run the sequence below. It carries the same
freeze invocation ID from the preflight into the check immediately after
cutover. The check observes the timer, runner and native index writers,
then checks the freeze process and both lock descriptors in the returned
`lock_directory`. Confirm beforehand that the runner, freeze and manual
index entrypoints use the same lock directory, including any systemd or shell
`GENESIS_HOME` overrides. Keep the timer stopped and the freeze armed throughout.

```bash
(
    freeze_receipt=$(python3 scripts/code_intel_freeze_check.py) || exit $?
    invocation_id=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["invocation_id"])' <<<"$freeze_receipt") || exit $?
    cutover_status=0
    python3 scripts/lib/index_marker.py strict-cutover || cutover_status=$?
    python3 scripts/code_intel_freeze_check.py --expect-invocation "$invocation_id" || exit $?
    [ "$cutover_status" -eq 0 ] || exit "$cutover_status"
    python3 scripts/lib/index_marker.py automatic-ready
)
```

The second freeze check still runs if cutover exits with an error. If either
command refuses, keep the timer stopped. Inspect readiness, import status and
the retained evidence before deciding whether further cutover action is needed.

`strict-cutover` takes the queue initialization and publication locks. It uses
one SQLite write transaction to prepare older schemas, convert to schema 5,
drain retained evidence, and commit the protocol-3 completion record with the
readiness flag. It never takes the indexing locks held by the freeze. The
operator verifies and maintains those locks. A prior schema-5 conversion can
publish readiness without rerunning the initial legacy projection.

The command reports `converted` or `already_converted` on success. If artifact
retirement fails after commit, it reports the committed conversion and exits 2.
Rerun under the freeze to retry remaining cleanup. On refusal or an interrupted
reply, keep the timer stopped and the freeze held. Inspect the read-only readiness
and import status before retrying. Replay uses retained identities. Preserve the
backup and do not overwrite a queue that accepted newer writes.

#### Queue backup and restore rehearsal

Keep the runner, index writers and enqueue producers quiescent for the entire
capture. This includes scheduled jobs, hooks and manual enqueues. The freeze
alone does not stop enqueue producers. Use a private storage parent and new
absolute paths for the bundle and rehearsal directory.

```bash
python3 scripts/index_queue_restore.py capture "${GENESIS_HOME:-$HOME/.genesis}/index-requests" "$bundle"
python3 scripts/index_queue_restore.py restore "$bundle" "$scratch"
```

Capture from the intact queue directory before moving any sidecar. The
manifest records the exact filenames, nanosecond timestamps and digests of
the database and its rollback journal when present. Use the same bundle for
restore so any sidecar removed after capture is detected.
A matching digest cannot prove that a copied journal held every rollback
segment, and SQLite integrity passes after a partial replay. So when the live
queue holds a rollback journal, capture first opens the live queue through the
queue's own connection, as the indexer's next open would. SQLite rolls back a
hot journal and discards one beside an empty database. One commit that rewrites
the unchanged schema version removes a cold journal left by a crash before its
first sync, as the queue's next write would. Before SQLite opens the live
queue, capture holds the queue's initialization lock and refuses a database or
journal that is not an ordinary single-link file on the queue's mount, or a
database without a rollback-journal header, so replay refuses a link to a file
outside the queue that exists when capture runs. SQLite reopens the files by
path, so a link or a path swapped in after those checks is not caught; capture
relies on the queue being quiesced for that. The capture
then copies a queue with no journal and reports `replayed_journal`. Capture
refuses, without copying, a live journal with a short segment, a failed page
checksum or a page record outside the database's original size, a queue that
fails SQLite integrity after replay, and a journal that survives replay. That
journal check is a best-effort alarm, not a proof: the bytes cannot show a cut
at a segment boundary, a segment whose count reads zero, a wrong page number
within range, or a journal zeroed after its pages were written. The
header-only cold journal beside a zero-byte database of an
interrupted initialization is kept as is. Restore checks a clean SQLite copy
read-only and refuses any other journal in a bundle, so a certified bundle never
holds a hot journal. Certification then runs the production `strict-cutover` and
`automatic-ready` commands on a second throwaway copy, removed afterwards, and
writes `restore-verified` only when both exit 0. The production commands
check the keys used for queue writes and deduplication. A successful rehearsal returns
the schema version and the cutover state and leaves `restore-verified` next to
`index-requests`. A failure
keeps the available copy for diagnosis. Keep the bundle intact and treat both
locations as private queue data. Production replacement requires its own
recovery decision.

`automatic-ready` checks the required queue columns and write keys on the same
read-only snapshot as the completion record. It exits 0 for validated completion,
10 for an incomplete protocol, 75 for queue contention, and 2 for an
observation error. Older
captured readers refuse the positive flag. A ready result permits the
compatible captured runner to proceed to its existing queue gates. Provider
enablement, retry authority, resource preflight, native qualification and
supervised production acceptance have their own requirements.

### Legacy queue import evidence

Strict cutover converts existing schemas 0 through 4 to schema 5.
Ordinary commands leave older queues unchanged:
request writers spool the plain rollback-readable request; other mutations defer.
Fresh queues initialize at schema 4 unless an update is in progress.
Schema 3's
provider-leg conversion and schema 4's execution rebuild retain old evidence.
When converting old rows, a path that neither matches its stored hash nor
resolves to that hash is skipped with a diagnostic. Preserve the pre-cutover
backup for those rows. Legacy files with a mismatched identity are retained
as quarantined import receipts. Incompatible identities already stored as
legacy pending work remain visible in JSON listings and are skipped by the
automatic runner's machine listing so unrelated valid work can proceed.
Each legacy
artifact is isolated by a savepoint: malformed content produces a retained
receipt containing its exact raw bytes and a reason, while unrelated valid
requests continue. These diagnostics do not replace a repository's genuine
failed request or conflicting-outcome state. Stale, unowned outcome artifacts
also appear in import receipts. Conflicting outcomes retain the first action and
conflict evidence against their exact execution; they do not trigger an automatic
failure retry. Filesystem and SQLite failures remain errors, with claimed
files retained until the import transaction commits. A failure after commit is
recoverable from the receipt even if a later directory sync fails after unlink.

Inspect receipts without importing work or initializing the queue:

```bash
python3 scripts/lib/index_marker.py import-status --limit 20
```

The JSON reports actual totals, imported/quarantined counts, the display limit
and truncation. Source names use lossless hexadecimal filesystem bytes. Schema 3
retains exact raw bytes for every newly imported artifact, including valid and
duplicate old claims; raw payloads remain private and are not printed.
An absent queue is explicit; schema 1 reports that receipt diagnostics are
unavailable. Unsupported schema/journal mode, read and lock failures exit 2.
The reader uses read-only/query-only SQLite against the supported rollback
journal format; it never ignores recovery journals with `immutable=1`.
Converted schema-1 metadata is labeled `legacy-metadata-only`: it proves prior
processing, not historical content validity. No rejected payload is invented.

Receipt identity includes source bytes, raw digest and exact decimal mtime.
Prior identities remain retained so a commit-before-unlink replay cannot import
work twice. Do not clear this history to retry a request. Older queue binaries
refuse a newer schema; rolling back code must not restore an old queue snapshot over
new writes. Receipt and execution history are retained for idempotence and
reconciliation; no implicit history prune or new backup service is installed.
Before a supervised live upgrade, stop automatic consumption, verify no writer,
preserve a consistent SQLite backup with its owned spool inventory, and verify
restoration in disposable storage. Do not assume the install's optional backup
configuration covers this queue. The migration does not enable indexing, add
resource quarantine, or implement the checked consumer's list/claim propagation
tracked in #2043.

### Explicit execution-evidence primitive

`scripts/lib/code_intel_execution.py` is an internal stdlib helper with no
automatic queue caller. It receives a private report-pipe descriptor, expected
workload unit, exact cap, existing run bound and an argv vector. It does not
enable a provider, change admission/limits, stop a scope or settle queue work.
The caller must supply the existing native/supervisor launcher so maximum OOM
preference remains confined to its native child. The reporter itself refuses
maximum OOM preference. Its zero exit status means report delivery only. The
run bound ends observation, not the payload: a payload still running at the
deadline is neither signalled nor reaped, so the caller's launcher must stop and
clean it up, and should pass an absolute executable path.

The helper requires validated cgroup v2 routing, the requested finite memory
cap, zero swap, hierarchical memory events and same-subtree task accounting.
Unsupported v1/local-only events or unavailable proof refuse before payload.
After launch, lost proof or an expired run bound yields uncertainty. It waits
past foreground exit until only verified reporter tasks remain, including
recursive descendant checks and the aggregate `pids.current` count, then samples
and rechecks identity/counters. Owned `oom_kill` counts identify workload victims;
they do not establish which cap caused the OOM. `high`/`max` and ancestor events
remain diagnostic, with unavailable ancestor counters explicitly labeled. A final
sample whose identity, counter population, ancestor availability or reporter
thread count differs from the first is not retained, and the run stays uncertain:
the pre-launch report-size bound assumes that shape.

Reports use one bounded atomic JSON pipe write, separate from provider stdout
and closed in the payload. Standard-descriptor aliases are rejected. Identical
scope/ancestor identities are encoded once with an explicit shared reference;
the reader restores all sampled facts. Oversized records refuse rather than
truncate. The reader accumulates through EOF and rejects malformed, duplicate
or trailing records. A received record and the reporter's later exit status are
separate facts; a raw signal is not OOM proof.

Future strict queue wiring must retain ownership through an actual bounded
stop/quiescence/reap barrier and preserve an unresolved claim if cleanup cannot
be proved. The existing foreground watchdog is insufficient for that contract.
The explicit native journal below stores intent and interprets retained reports;
its automatic native producer, scope-lifetime integration and supervised recovery
remain separate work. This standalone observer does not implement them.
Local synthetic cgroup and
real descriptor/subprocess fixtures do not establish native kernel OOM behavior
or production capacity. Keep existing disablement and supervised acceptance
requirements in force.

### Explicit native journal

Schema 4 retains launch permission, scope registration, native intent, the first
typed terminal and conflict, stop observations and independent cleanup evidence
on the existing execution row. Migration preserves foreign keys, execution
identities, raw legacy bytes and the AUTOINCREMENT high-water, including a
deleted highest row. It publishes the new version in the same transaction.

These are trusted same-install producer APIs, not an operator authorization
boundary or permission to launch a provider. The explicit CLI commands are
`claim-native`, `reserve-launch`, `register-scope`, `begin-native`, `cancel-launch`,
`remember-native-event`, `apply-native`, `reconcile-native` and `execution-status`.
Every execution operation takes its complete protocol-3 context. Reservation
binds source/configuration hashes, effective mode, owner boot/PID/start identity,
the unique expected scope, the full 8 GiB cap and the selected existing routing
profile. Registration binds actual scope facts and invocation before provider
preparation. Intent rechecks registration, source and fresh counters; an owned
preparation OOM refuses indexing and retains resource evidence.

Reservation and intent must commit to SQLite. Only the first winning call
returns the launch-authorizing result (`reserved` / `started`, CLI status 0).
An identical repeat returns `already_reserved` / `already_started`, CLI status 1;
it never grants another launch. A lost acknowledgment cannot authorize a resend.
Cancellation cannot undo spent intent. Protocol-2 scalar settlement refuses
protocol-3 contexts.
Replaying `reserve-launch` after cancellation returns `cancelled` with CLI
status 1; only `cancel-launch` treats that result as command success.

All modern enqueue and outcome publishers hold the shared side of the existing
`.queue.lock` through database commit or file-plus-directory synchronization.
Deferred requests retain this barrier through legacy-body spool synchronization.
Busy scalar/native outcome publication requires a connection or header proving
the current schema; older or unknown state refuses without an outcome spool.
The CLI retains busy status 75. The runner's existing persistence-acknowledgement
failure remains 76; it defers busy application only after durable retention.
Native admission and application take its exclusive side across legacy and
typed spool replay and the decision transaction. Busy terminal/diagnostic writes
can create immutable `.execution-spool-*.spool` files; admission cannot rely on
a database-only snapshot that overlooks them. Duplicate evidence ignores its
receipt timestamp, while original retained facts remain unchanged. Further
distinct conflicts stay in their spools if the first conflict slot is occupied.
Filesystem, SQLite, malformed-record and synchronization failures remain visible.
If a reader blocks SQLite commit, the rolled-back native event is synchronized
to a spool before acknowledgement. An in-memory record result is not retention;
a failed spool synchronization reports failure and preserves the artifact.
Never unlink the lock or discard those spools to force work through.
An exact-context event missing its required reservation, registration or intent
is retained as an explicit `unbound` conflict. It cannot establish completion,
neutral no-start recovery or replacement-writer eligibility. Gate replay first
publishes representable records, then interprets all still-retained hazards
against that snapshot in the same transaction. Receipt/filename order cannot
hide a newer nonempty observation behind an older cleanup proof.

Completion, resource safety and cleanup remain separate. A complete report also
requires explicit provider response validation before success; exit zero alone
cannot override an owned OOM. Stop ordering uses same-boot monotonic observations.
Application charges or consumes the exact execution once, preserves newer pending
work and the healthy sibling, and retains the repo writer pointer until bound
cleanup is proved. A later cleanup proof retires only that pointer. Original-root
removal or a changed boot can establish cleanup, never successful completion.
Once uncertainty has been settled, later cleanup or terminal evidence cannot
clear its provider hold; approved supervised release remains separate work.
Late OOM/conflict evidence cannot refund or repeat a completed execution. Historical
cleanup disproof remains sticky. Every scalar/native claim, reservation,
registration, native intent and current-pointer reconciliation checks the
original kernel subtree afresh before releasing its physical hold. This never
clears provider safety or rewrites completed accounting. Missing counters,
changed identity or unreadable original roots keep that execution held while
reconciliation continues for unrelated repositories. Only the collector's
`OSError`/`ValueError` becomes a hold; decoding and digest failures before
collection, returned-event validation and durable publication/write errors
retain their transaction-failure behavior. A newly observed
owned OOM is durably retained before release, including when the first cleanup
proof is already occupied; an unchanged counter does not generate repeated
resource facts. A preparation OOM observed before an admission refusal remains
resource evidence even when no native intent was recorded; the capacity refusal
itself defers without a hold (see below).
The collector samples recursive population before the owned counters, so an OOM
at the last descendant's exit is retained before physical release. A populated
sample remains unresolved for that observation even if tasks exit afterward.

Manager registration additionally matches the typed positive `ControlGroupId`
to the captured leaf inode on 64-bit Linux and requires the leaf's cgroup
filesystem device to match the original root. An enclosing unit lookup and
matching scope/slice names alone cannot authorize a deeper delegated leaf.
Missing or incompatible native identity refuses; there is no basename fallback.
When the leaf is absent, cleanup checks original ancestor identities from the
root down. A genuinely deleted branch under an unchanged ancestor can prove
removal; replaced or unreadable visible ancestors cannot.

The queued observer reports an intent callback's `RuntimeError` as refusal
before child creation, preserving its type/message in the caller's private
diagnostics. Errors elsewhere retain their existing behavior. Producers must
independently bind the actual owner identity and selected slice, use the
accepted executable descriptor for the invocation, and close their creation and
migration paths before cleanup. Descriptor transport alone is not executable
acceptance; the queue lock does not prevent arbitrary external cgroup migration.

`execution-status --context ...` uses the existing read-only/query-only opener;
it neither initializes nor imports work. `evidence_pending` reports retained
typed spools and makes a database-only observation explicitly incomplete.
Unreserved claims recover neutrally; reserved/may-start work without trustworthy
completion remains held. The original-subtree collector reads actual boot,
mount/root/leaf identity, hierarchical/local counters and recursive population.
Quiescence also requires retained owned-wait proof; original-subtree removal or
a changed boot provides a distinct lifetime proof. The typed manager helper
reads existing unit identities and actual stop policy with a remaining overall
deadline. These helpers do not create or stop scopes or authorize recovery.
The queued native producer, actual scope-lifetime barrier and final readiness
cutover were tracked separately from this evidence primitive. Existing
production disablement stays in force until supervised acceptance. Isolated
CLI/report fixtures exercise source behavior and leave native qualification open.

### Provider safety and control completion

Normal initialization still targets schema 4. An explicit transaction-only
schema-5 converter adds provider safety coverage and retained control-completion
witnesses; startup and enqueue do not invoke that converter. Compatible enqueue
and read-only diagnostics recognize complete schema 5. A busy supported schema-4
or schema-5 queue retains a modern enqueue envelope, so transport contention does
not turn a new request into legacy uncertainty. Missing schema-5 fields
refuse. Native claim, reservation, registration and intent require schema 5.
Follow the supervised strict cutover procedure before automatic consumption.

A reserved execution with no control-completion witness retains repository-wide
ownership independently of cancellation, native completion and kernel cleanup,
including after an older pointer was retired. The original live owner publishes
its boot/PID/start-bound witness. A clean launched witness requires known
foreground status and a successful monitor wait; an unlaunched cancelled
reservation uses the separate no-registration/no-intent case. Generic publication
cannot manufacture an orphan witness. Controller uncertainty holds the affected
provider even when native success is known, without charging or repeating that
completed work.

An uncertain closure is allowed only after all possible old output producers
have ended. Lost raw child wait status still prevents clean acceptance, but does
not itself mean a producer survives: the authenticated original-owner closure
and independent physical release can end temporary repository exclusion while
the affected provider remains held. A missing closure retains that exclusion.

A launched process that ends before startup is acknowledged retains its actual
child waits as `uncertain/startup_incomplete`, including an exit status of zero.
This requires cancelled future launch permission and no native intent; it does
not create a missing registration or claim native success. An optional startup
observation retains the original scope and its actual counters. A confirmed
owned-leaf OOM kill, including one in the first sample, remains a resource hold
even after successful native completion or a conflicting control receipt.
Ancestor counters remain diagnostic. Missing startup facts do not mean zero OOM.
The native journal retains its existing registration-relative counter contract
for trusted same-install producers. The queued owner/reporter must reject a
positive first sample before startup acknowledgement or registration and retain
that original observation through the optional startup witness; supplying an
arbitrary positive registration baseline directly is not that startup protocol.
This contribution does not reinterpret historical native baselines or accounting.

A Codebase capacity shortfall never becomes startup uncertainty. On the queued
path the reporter checks scope identity, containment and its OOM adjustment
before registration, as before, and checks memory headroom (`assess_headroom`)
only after registering its scope, the order GitNexus already uses. A headroom
refusal there, or at the second admission check just before native intent, is
recorded as a preparation refusal: the request stays pending, no attempt is
charged, no provider hold is placed, and the next tick retries it. The runner
log names the check and its numbers in MiB (never a path). A misconfigured cap,
OOM adjustment or scope identity still refuses before registration and keeps
its existing uncertainty hold; once the scope is registered, every preparation
refusal (this re-check included) is a preparation refusal, as it already was. When a claim is refused (held, in flight or no
longer pending) the runner logs one line per tick instead of skipping silently.
A request whose indexing attempts keep ending pending queues a health alert
once that has lasted 2 hours, counted from its first still-unresolved attempt
(time spent waiting for an idle host does not count; a consumed or failed
attempt resets it). The alert is per request, and the alert queue's 24-hour
dedup repeats it daily while the condition lasts.
When a claim is refused because the provider holds a recorded safety hold (the
claim's own predicate, which `status-recovery` reports as
`recorded_provider_hold`), the runner also queues a health alert right away,
keyed per request and provider (`code-intel-held:<hash>:<provider>`) and
repeated daily by the same dedup. It names `status-recovery` and the supervised
recovery verbs, and says that an `unbound` possible writer, which `request-retry`
refuses, cannot be cleared that way and needs investigation first. It repeats
while a retry grant is open but not yet claimed
(`status-recovery` shows the grant), pauses while no request is pending (a
claimed trial removes it), and stops for good once `accept-retry` accepts the
hold. Only the provider hold alerts: a claim refused for a control obligation,
which the queue reconciles itself, logs the line above without an alert (#2798
tracks a broader queue health check). A request refused for another reason (in
flight, no longer pending) does not alert, nor does a held request while CBM is disabled or the
host is not idle (the runner skips those before claiming). A hold check that
fails logs `hold state unavailable` and the tick continues.

Provider safety persists across ordinary enqueue and commit generations. The
reader recognizes coverage only from the exact selected trial's clean terminal,
control and source identities; ordinary success cannot write that acceptance.
Newer incidents and a changed or conflicted accepted trial hold the provider.
Older covered incidents remain retained. Original physical/control obligations
are never discharged by a provider acceptance watermark. Explicit supervised
retry and completed-trial acceptance use the captured runner described below.

Retained cleanup/population/OOM bodies keep their existing safety interpretation
and fresh original-kernel checks. Their presence alone does not hold a healthy
sibling after physical/control release. Additional unresolved terminal, stop or
control conflicts fence their affected repository/provider; malformed, missing
or unreadable evidence still refuses. Duplicate event identity excludes receipt
timestamps, and a later pressure stop retains resource safety even after a prior
wall stop.

Legacy conversion preserves raw evidence, shared debt, settlement and clocks.
Unknown or conflicting old work gains uncertainty, never an inferred OOM or
no-start result. Consumed combined history is compared with pending work only at
initial cutover; a later normal enqueue cannot reclassify that history. Pending
legacy snapshots and contradictory reused claim identities are observations with
no claim ID, inflight ownership or accounting effect. Canonical semantic origins
make repeat projection idempotent. A conflicting claim candidate retains its raw
body and the union of original/incoming provider attribution without rebinding
the queue's canonical repository.

This storage and admission contract does not run either indexer, lift production
disablement or qualify the unfinished runner/recovery paths. Disposable native
and production acceptance remain separate gates.

## Captured startup and source diagnostics

`python3 -I scripts/lib/code_intel_source.py describe runner` captures the finite
Python and shell source closure from the primary checkout, checks those bytes
against one immutable Git commit, and describes its commit and SHA-256 file map.
Use `entry` for the direct entrypoint closure, which does not execute the runner.
Dirty or missing source, unsupported tree entries and foreign cached local
modules refuse. The helper compiles its captured Python buffers with their
original canonical origins; it does not load local bytecode caches. The managed
settings reader can retain the exact bounded JSON buffer alongside its existing
validation, without changing the primary-checkout or provider-path restrictions.

The process-private sealed handoff binds the complete capsule digest in the
caller's fixed bootstrap command before compiling its entry. It can retain the
same code/file identities after a deploy removes their original paths; its
standard input is replaced with `/dev/null` before helper assembly. A sealed
descriptor preserves bytes and does not authenticate a producer or authorize a
provider launch. No captured source is persisted as recovery permission.

The `describe` command neither opens the queue nor activates or runs either
indexer. Run it from the deployed primary checkout after its source has landed;
a linked development worktree does not establish production identity or resource
capacity.

The service now enters captured `shell runner runner` startup, whose queue, availability
and entry helpers use the held source buffers. Captured Bash ignores inherited
startup files, shell functions and shell options. The runner-to-entry handoff
preserves only its canonical runner-lock descriptor; missing, foreign or
competing lock identity refuses. Scope/watchdog definitions are included in the
source closure. Typed queue dispatch uses the original owner before that owner
takes the repository lock. This startup path observes the strict-cutover
readiness record and preserves provider admission checks.

Existing units that invoke `scripts/code_intel_runner.sh` remain supported.
When readiness permits consumption, that shell restarts through captured
startup before reconciliation or claiming, releasing its raw runner lock so
the captured child acquires the canonical lock itself. Incomplete readiness
still defers before that handoff.
An authorized full update through `scripts/update.sh` rerenders the unit with
the new source entry and explicit runner role. A code-only deployment does not
install those new unit arguments.

Service startup uses `/` as its working directory and locates the checkout from
the absolute source entry path. Native indexers retain their explicit repository
working directories. Both ordinary renderers quote the complete PATH assignment
and preserve literal home, venv and Node-tool paths, including spaces, quotes,
backslashes, dollar signs and percent signs. This does not add write access for
custom locations outside the existing sandbox allowlist.

The queued-worker API can receive an immutable native environment. It freezes
values without replacing the process environment; only `INVOCATION_ID` is
resolved from the actual registered scope and must match the reporter's control
environment. Current settings, managed paths, native pin, lifecycle and resource
admission checks still apply before readiness and native execution. Standalone
callers retain their existing environment behavior. The optional private runtime
capsule transports closed top-level objects but supplies no launch or recovery
authority: source-only queue/shell/availability roles refuse runtime-bearing
capsules, and diagnostics never print their values. The private owner/monitor
endpoint below supplies typed provider dispatch; supervised recovery remains
separate.

#### Native environment and policy source

A typed native indexer (Codebase or GitNexus) runs with, and its source identity
is computed over, a fixed list of environment values. None comes from the process
that asks for the run: the timer, `request-retry`, `claim-selected` and
`accept-retry` run in different processes, so an ambient value such as `TERM`,
`PWD` or a shell `PATH` would make a grant, its claim and its acceptance
disagree. The values come from the environment the user manager gives the
installed `genesis-code-intel.service`: the manager environment overlaid by the
unit's merged `Environment=` (unit file plus drop-ins), with the unit's
`UnsetEnvironment=` applied last, as systemd applies it. Contents of an
`EnvironmentFile=` or `PassEnvironment=` are not visible on the bus, so a runner
unit that declares either refuses, and the runner log names the cause (set those
values with `Environment=`); the
shipped unit uses neither. An unloaded unit or an unreadable bus refuses.

| Key | Value |
|---|---|
| `PATH` | the runner unit's; GitNexus prepends the directory of an explicitly selected Node |
| `HOME` | the runner unit's, else the account's home directory |
| `XDG_RUNTIME_DIR` | the runner unit's, else `/run/user/<uid>` |
| `GENESIS_HOME` | the runner unit's, else `HOME/.genesis` |
| `GITNEXUS_*` | GitNexus only: those the runner unit sets |
| `CODE_INTEL_CHILD_REQUIRE_WORKLOAD_SLICE`, `_CAP_BYTES`, `_SCOPE_UNIT`, `_RESERVE_BYTES`, `CODE_INTEL_FILE_CACHE_RESERVE_BYTES` | derived from the reservation and policy (any other `CODE_INTEL_CHILD_*` is dropped) |
| `CBM_CACHE_DIR`, `CBM_RUNTIME_DIR`, `CBM_ALLOWED_ROOT` | the managed settings (Codebase only) |
| `INVOCATION_ID` | the registered scope, at launch only |

Everything else is dropped, including `TMPDIR`, `LANG`/`LC_*` and API keys. The
resource policy (`CODE_INTEL_INDEX_*`, `CODE_INTEL_WORKLOAD_SLICE`,
`CODE_INTEL_*_MEMORY_MAX`, `CODE_INTEL_SIBLING_RESERVE_BYTES`,
`CODE_INTEL_FILE_CACHE_RESERVE_BYTES`, `CODE_INTEL_WATCHDOG_*`) and
`CODE_INTEL_INDEX_PERSISTENCE` are read from the same runner-unit environment,
and from one read of it per decision: a grant, a claim or an owner run reads it
once, and acceptance takes one read per observation for the policy and inputs
it compares (its deadline comes from a read taken when it starts), so a drop-in
edited mid-request is never half applied.
GitNexus selection resolves from `/`, the runner's working directory, not the
caller's.
To change any of them for typed runs, set it on the runner unit (a drop-in under
`~/.config/systemd/user/genesis-code-intel.service.d/`, then
`systemctl --user daemon-reload`), not in the calling shell. A grant issued
before such a change refuses acceptance afterwards, as any other changed input
does. The Codebase `inherit` route takes its slice from the runner unit's
`Slice=`, read in the same service read as these switches (#5507). The calling
process's `GENESIS_HOME` still selects which queue and lock files it uses; it
does not enter the native environment.

The private reporter role checks the complete runtime source, provider
pin, effective policy and environment recipe. It consumes a bounded atomic
startup ACK before entering the worker, then brackets its own identity, its live
original parent, manager invocation and original kernel facts. Registration
retains the owner's first counter baseline; fresh ownership is checked again
before registration and native intent. Fresh owned OOM facts are relayed on the
existing private output before preparation is refused. Provider output goes to
the log rather than the control channel, and the private output descriptor is
excluded from native subprocess inheritance.

The shared policy identity includes watchdog, CPU and I/O settings; a partial
full-policy value cannot silently become the earlier five-field recipe. These
reporter checks do not enable automatic readiness or qualify native containment.

On Incus/LXC, the runner uses pressure stall information (PSI) at the visible
container cgroup root. Host load can include unrelated jobs. The runner
defers above 10% CPU `some` or I/O `full` avg10, with a 20% threshold for
starved requests. Memory `full` avg10 above 10% defers in both cases. The
watchdog uses I/O `full` avg10 above 25% and memory `full` avg10 above 10% in
a worker scope. A worker's own quota can increase ancestor CPU PSI. The
scoped watchdog handles CPU-only contention through CPUQuota when the
scope's `cpu.max` proves a quota at or below both the requested quota and two
cores, and its effective CPU set and every visible ancestor's quota leave
at least one additional core. The scope can inherit its effective CPU set
when the intervening parents are verified to have left cpuset disabled for
their children. The watchdog also pauses above 25% CPU `some` avg10
when it cannot prove these bounds or uses the isolated process-group
fallback. A missing or malformed sample defers a
new tick, blocks typed worker startup, or counts as a bad sample in an
active watchdog. Host and VM paths retain the existing load and iowait
settings. The Incus starting thresholds require busy-host, local stalls,
healthy quota-throttled worker and CPU-starved sibling controls during
native acceptance.

The captured runner exposes a private initial-owner endpoint for both providers. It
validates the inherited canonical runner lock, takes the existing repository
flock itself, and commits its actual process identity before creating workload
children. Only the first acknowledged reservation releases its sealed runtime.
For the typed Codebase `inherit` route, the installed indexing runner service
supplies the slice. Grant, claim, accept, and timer policy read that service
property in the same service read as the runner's switches, and launch
explicitly targets the reserved slice. The
boot/PID/start identity remains bound through reservation. The child and
reporter independently verify their original parent, route and scope before
preparation.
The owner installs its monitor and output handling, samples the original scope,
then checks both children again before sending the one startup ACK. A manager
read cannot turn an earlier alive check into permission for a dead monitor.
Pressure requests received during a transient startup observation keep the
latest desired pause state; the validated owner applies it before ACK. Every
first stop cause uses the same transition: control the original observed scope,
or cancel only the actual unacknowledged child when no scope is established.
Buffered pause requests cannot revive stopping work or replace its first stop.
The first stop reason is intent, separate from a resolved physical action.
Failed validation or stop dispatch remains pending in the same child/output
draining loop and retries within the original final deadline. Accepted stops
are not resent when journal publication fails; the retained stop fact travels
with closure. Original quiescence resolves the request without inventing a stop.
An unreaped child's zombie identity can retain its original birth for a raw
wait; default scope/reporter proof still requires a live subject. A terminal
birth is not native completion, scope registration or cleanup proof.

Before a startup header exists, first stop intent fixes a two-second local
drain grace, clipped to the original work deadline. Accepted TERM does not
certify exit, and repeated attempts do not extend that grace. Late wait or group
absence cannot close it. Unknown lifetime remains open on bounded return.
After registration, cleanup file-read errors retry within the same final
budget; every read invalidates cached proof. Only fresh resolved cleanup can
close control. Structural identity failures retain their existing refusal.

The initial scope requests the frozen wall through `RuntimeMaxSec`, zero
`RuntimeRandomizedExtraSec` and `FinalKillSignal=SIGKILL`. Its actual owner
validates the corresponding typed effective properties before ACK, alongside
the existing memory, swap, identity and stop policy. Generic scope readers keep
their prior default contract. The manager's runtime begins at scope activation
and initiates stop/escalation independently after the finite owner returns or
dies. It does not prove physical absence at the wall, extend cleanup's original
deadline or authorize retry. Manager/kernel failure, unkillable tasks and
deliberate trusted-manager abandonment remain limits; evidence stays open.
Native platform, frozen-scope escalation and owner-loss qualification are still
required before activation; scratch fixtures establish wiring and refusal only.

This canonical launcher reuses the captured literal-argument helper, probing
the exact `/usr/bin/systemd-run` it will execute with the launch environment
basis. It omits the expansion option only on the existing definite-refusal
or absent-binary outcomes; unknown probe failures retain it. Older systemd
scope arguments remain literal without accepting a PATH substitute for this
canonical binary. The shared helper's ordinary default callers are unchanged.

The owner performs original-scope control before blocking journal publication.
Its monitor only requests actions; retirement closes the owner's sole private
stdin-pipe writer, without a signal trap. Policy and retirement interval waits
wake on that EOF without changing standalone watchdog intervals. A stalled
sampler can still exhaust the fixed cleanup budget and leave control open; the owner fences
late action requests. Original kernel and reporter samples keep separate ordered
histories. Work expiry enters the existing stop transition before an exhausted
final cleanup budget can return with an open obligation. Separate observations
and delayed delivery cannot replace the first baseline or erase stronger
owned OOM evidence. Clean control requires actual owned waits, output EOF,
monitor-group absence and original-scope cleanup. An unresolved lifetime leaves
the control obligation open. A launched child without registration remains
uncertain even when it exits zero. A transport success is not indexing success.
Freeze/thaw client waits observe owner cancellation before work expiry, then
enter the original-scope stop transition. The stop client ignores an already
pending cancellation flag. Actual manager-client waits also constrain closure;
an unavailable wait cannot be replaced by a successful process status. Existing
bounded manager observations can still delay signal handling.
Manager replies must be observed within their original operation deadline;
physical closure proof must arrive within the established final cleanup budget.
A late reply or proof cannot extend that budget or certify closure.
Validation and subsequent name-based manager action are not an atomic
compare-and-act on InvocationID. The user manager remains trusted: deliberate
same-name replacement by an administrator between those operations is outside
this guarantee. Observed invocation, object or original-subtree changes still
refuse control. Reserved claim-derived names differ from standalone PID names.

The standalone manual index entrypoint keeps its existing locking policy and
does not consult the new queue hold. This endpoint does not establish global
physical exclusion; that remains a separate series qualification gate.

Sample selection preserves one actual snapshot, prioritizing hierarchical kill
evidence, then local kills and observation time; the original baseline never
changes. A late local-only kill that historical resource accounting does not
represent leaves existing startup/controller uncertainty, even after successful
waits. Retiring the monitor forbids late physical actions; it does not clear
this safety hold. Native completion accounting remains independent.

This endpoint is exercised through the actual queued factory and accepted
harmless executable descriptor with real locks, processes, pipes and scratch
SQL, including successful and failed native completion. The fixture substitutes
its manager, kernel, resource-admission input and provider. It does not
qualify native containment. Typed timer dispatch and the GitNexus adapter use
this owner; positive supervised retry remains separate, and automatic
readiness stays fenced.

Owner admission also observes the complete known managed-scope namespace before
reservation. It checks stable terminal identity, no queued job and recursive
kernel absence across the matching providers and repositories. Failed manager
state alone does not prove tasks ended. Unknown names, unreadable population
and identity drift refuse; the check never stops a process. This census is a
point-in-time observation, not atomic physical exclusion or a RAM reservation.
Global physical exclusion and production capacity remain separate gates.

Existing standalone indexing policy remains unchanged.

### Owner-loss reconciliation

The captured runner's queue endpoint accepts `reconcile-native --context` with
the complete original protocol-3 context. Its supervisory caller must supply the
existing canonical runner lock on descriptor8; the endpoint takes the canonical
repository lock on descriptor9 itself. Raw queue invocation, the entry profile,
stale source and missing or occupied coordination descriptors refuse. The
ordinary no-argument timer reconciliation keeps its previous behavior.

`scripts/lib/code_intel_supervisor.py` collects the witness itself. An original
owner's changed boot, absent PID or validated changed birth identity can prove
the original recorded lifetime ended. Matching terminal leader states stay
unproved because other threads can still run. Unreadable or malformed process
data cannot prove end; a process in uninterruptible sleep is still alive. Registered work also needs the original
reporter's lifetime end and actual original kernel release. An existing empty
group without an original owned wait remains unresolved. A previously retained
valid original wait can be reused only with a fresh qualified physical
observation. Unregistered work without native intent has the structural exception:
cancel future permission and retain orphaned uncertainty, without inventing a
registration, wait or kernel proof.

The same admitted transaction records orphaned control, retains physical evidence
and settles that exact execution through the existing reducers. Known success is
not resent; applied unknown accounting and its debt remain immutable even if a
late success arrives. Replaying a lost reply uses the original witness and cannot
replace a newer inflight pointer. Reconciliation does not issue a grant, accept a
trial, clear the provider hold or enable automatic work.

Once strict cutover permits automatic consumption, the captured runner also
calls its internal owner-loss sweep before listing pending work. It looks for
protocol-3 reservations that still lack control closure, including already
accounted work. Each eligible execution uses the same reconciliation and lock
order. The sweep opens an existing schema-5 queue without initializing it.
Busy locks or database contention defer the tick before claims. Other operational
errors stop the tick. An unresolved execution keeps its hold while the sweep
can reconcile independent work.

Automatic proof requires a stable boot change or an absent PID in the installed
runner's full, shared producer PID namespace. Same-boot PID reuse, filtered proc
views, unreadable observations, and uncertainty about a reporter or worker
scope retain the hold. A queue must not be concurrently shared across PID
namespaces or moved between them on the same boot. Native qualification must
verify the installed producer and observer view before enablement.

Recovery decisions can perform one final typed drain on that same connection and
exclusive publication barrier after fresh-cleanup callbacks. Remaining bodies
have sorted unique semantic identities; filenames and delivery timestamps do not
define new incidents. This sees callback-created evidence even when the provider
revision did not change. Represented artifacts retire only after commit; retained
conflicts remain available. The ordinary admission prefilter is unchanged.

Scoped admission shares its cache-aware headroom calculation and visible
cgroup mapping without changing the full worker cap or existing reserves.
These observations reserve no RAM and do not qualify hidden host limits,
sustained pressure, deployment peaks or production corpus behavior.

### Explicit supervised retry

The queue endpoint provides `request-retry`, `status-recovery` and `revoke-retry`.
All take `--repo PATH --provider PROVIDER`.
`request-retry` additionally requires `--origin pending|failed`, `--mode
fast|moderate|full`, `--not-after-wall-ns INTEGER` and `--evidence-reference TEXT`.
Request also accepts `--managed-config PATH`. Revoke requires exactly one of
`--nonce NONCE` or `--grant-sha256 DIGEST`. Mutating operations require the current captured runner
and its canonical lock on descriptor8, then take the canonical repository lock
on descriptor9 internally. A raw queue process cannot substitute for that caller;
observational `status-recovery` also works without it.
An explicit schema-5 cutover is a prerequisite, never an implicit side effect.

A retry request names one existing pending or failed provider request, its
requested mode, a wall-clock deadline and an opaque evidence reference. It does
not manufacture zero-debt work. The grant binds the actual request snapshot,
provider evidence and frontier, provider startup and runner/watchdog source,
policy, original boot and both wall and monotonic deadlines. The explicit
issue-to-expiry interval must be positive and at most four hours. Evidence
references must be nonempty, NUL-free valid UTF8, at most4096encoded bytes;
oversized values are rejected rather than truncated. Issuance checks global
managed-scope absence and capacity for the full 8 GiB worker plus sibling and
cache reserves, each at least2GiB; larger explicit reserves remain supported.
These checks reserve no RAM. Codebase still requires
enabled managed configuration and its existing lease. No command removes its
disablement sentinel or changes a service, timer or freeze.

`claim-selected --repo PATH --provider PROVIDER --nonce NONCE` consumes only
the current unused grant through that same captured runner and both canonical
locks. It also accepts `--managed-config PATH`. In one admitted transaction it
freezes the trial, spends the grant and validates the reservation/runtime. The
original actual-owner identity survives policy, census, preparation and the final
evidence drain. Only the first successful commit reply reaches the shared
contained owner in that same process. A spent grant or lost commit reply cannot
reconstruct a runtime or authorize a resend; status reports the retained trial
for supervised reconciliation. An older source grant refuses until the operator
explicitly issues a replacement against the current captured inputs. Ordinary
admission still rejects selected provenance.

Selected reservation, registration and native intent independently recheck the
spent binding, source, granted request/debt, deadlines, physical exclusion and
final evidence. Managed CBM still requires enabled configuration, its lifecycle
lease during preparation/consumption and its unchanged disablement-sentinel
checks. The reporter reacquires its native protections before provider work;
preparation does not hold that lease for the entire physical run.
Existing selected history remains cancellable, observable and settleable.
The final drain also rechecks independent physical/control holds from either
provider. A fresh check of an invalidated historical scope remains usable only
within that same transaction, for the unchanged scope and covered raw cleanup
evidence. New cleanup evidence aborts publication and remains retained for the
next explicit supervised reconciliation; it never becomes a persistent override.
Failed-origin clean success retires only the exact frozen failure snapshot;
other outcomes retain the original failed request and independent pending work.
Missing, corrupt or mismatched spent bindings preserve both work tables, record
uncertainty unless stronger safety is already retained, and never guess origin
or reset known debt. Replay does not charge again. Physical and control closure
remain separate obligations. Grant expiry does not prevent truthful settlement.

Nonce revocation changes only the current unused grant; a healthy spent trial
remains unchanged. Status returns an invalid-grant descriptor for malformed
metadata: storage type, byte size and SHA256 of the storage-type ASCII bytes,
a NUL separator and the raw BLOB bytes. It exposes no corrupt payload and grants
no launch authority. Exact digest revocation rereads that malformed value under
the admitted transaction and clears only its grant field. A changed digest or
healthy grant refuses; a replay after removal reports absent. Accepted receipts,
hazard revisions, work, execution evidence and independent holds are preserved.
Database/IO failures remain errors. Storage uses the existing provider-state
row and transaction-only `scripts/lib/index_marker_retry.py`; the facade remains
the sole opener.

A zero acceptance watermark with any non-NULL receipt component is malformed;
recovery admission refuses it just as ordinary admission does. Grant revocation
does not repair that independent receipt. Invalid positive-watermark receipts
remain explicit safety evidence for supervised recovery.
Changes to retained retry code participate in the existing server restart and
deployment-validation inventory.

Strict cutover and native/production qualification remain separate gates.
Issuing, consuming or accepting consent leaves automatic readiness as recorded by
the cutover. Metadata and selected-CLI scratch tests exercise real
locks, SQL, commit refusal and lost replies with substituted manager/kernel
observations and an inert owner. Separate sealed GitNexus tests exercise harmless
provider-child success/failure and late-origin refusal. Retained-row compatibility
tests construct prior execution facts and prove settlement/replay. These checks
do not establish native containment or production indexing capacity.

### Accept a completed supervised trial

Through the captured runner's existing `queue` entry point, use
`accept-retry --repo <canonical-main> --provider cbm --nonce <spent-nonce>
--managed-config <settings> --evidence-reference <verification-reference>`
after the exact selected trial has completed successfully and its separate
settlement has retired the inflight pointer. GitNexus uses the same operation
with `--provider gitnexus`. The reference must be nonempty, NUL-free and at most
4096 UTF-8 bytes. This is an explicit metadata operation; it runs no provider.

Acceptance rechecks the spent grant, original source, run mode and attempt debt,
clean terminal/control/cleanup witnesses, current policy and current captured
source. If the configured runner slice changes, use a fresh supervised grant
bound to the new policy. CBM configuration and executable observations remain
inside the shared lifecycle lease. The observer becomes unusable when that
lease closes. GitNexus
reobserves its selected bytes and environment without acquiring a CBM lease.
All original physical/control obligations are checked separately before the
final evidence cutoff. No live collector runs after that cutoff.

The operation publishes only the existing five acceptance fields. It neither
settles accounting nor retires owners, edits pending/failed work, refunds debt
or grants launch authority. Clean but unapplied trials and consumed trials with
an inflight pointer refuse; run the separate existing reconciliation before
retrying acceptance. Grant expiry or a boot change alone does not require a
clean, settled trial to run again.

An identical replay returns `already_accepted`; a first publication returns
`accepted`. Both return `launch_authority=false`. Equal-watermark receipts are
immutable, and a later acceptance cannot lower the watermark. A lost reply can
therefore be recovered through the same metadata operation without resending
work. Publication failure preserves the previous receipt and retained evidence.

The watermark covers older known same-provider retained non-cleanup evidence.
It does not erase that history or cover waiting, unknown, foreign, unbound,
trial or newer evidence. Ordinary claim/reservation/registration/native-intent
readers use the current drain's context annotations. Changed or conflicted trial
evidence and later hazards re-hold admission while the receipt remains retained.
Physical/control exclusion remains independent of provider coverage. This
operation does not lift disablement or make automatic readiness positive.

### Pinned GitNexus typed adapter

This adapter remains for supervised rollback and recovery.

After the GitNexus native process exits successfully and the reporter records
the terminal outcome, the reporter compares the worker cgroup's peak memory
with its verified cap. A peak at or above 85%
writes one warning to the indexing runner log
(`~/.genesis/code-intelligence-runner.log` for timer runs). It includes the
peak, cap, remaining bytes and invocation ID. A missing or invalid reading
logs that headroom is unavailable. Queue settlement uses the recorded terminal
outcome.

Before reservation, selection reads metadata only: the selected Node inode and
one packaged GitNexus entry must be identifiable without running Node, npm or
provider version commands. After startup ACK and durable registration, the
captured stock resolver and Node compatibility gates confirm that same choice.
The accepted pin remains GitNexus 1.6.12 and Node `^22.18.0 || >=24.11.0`.
An implicit unknown npm prefix, several distinct installations, a wrapper or an
unpackaged executable may refuse even when the standalone resolver could run it.
Use the existing explicit `GITNEXUS_BIN` and `GITNEXUS_NODE_BIN` selections when
needed, set on the runner unit (see "Native environment and policy source"); the
typed adapter does not rewrite npm configuration or install tools.

The source identity binds Node's executable digest, the exact package/ESM-entry
metadata and bytes, resolution directory (`/`), environment, resource policy
and exact invocation arguments: ordinary generated work uses `analyze`;
an explicitly selected recovery uses `analyze --force --no-parse-cache`.
The adapter compares those arguments with the retained execution origin before
constructing the physical owner and again during source recapture before native
intent. Unsupported or changed origins refuse; the argument list cannot grant
itself recovery authority. Only the registered invocation fills its reserved
environment slot. The initial Node executable is held through descriptor-based
spawn; the native working directory is the claimed physical repository. Imported
vendor files and provider-created respawns remain trusted installed inputs;
entry/package hashing does not seal the whole dependency tree or pin every
descendant executable. Selected recovery's forced rebuild is included in its
frozen source and resource preflight; no quiet or heap setting is added.
Full 8 GiB/zero-swap containment and existing reserves,
watchdog and cleanup obligations remain unchanged. This integration neither
enables automatic readiness nor establishes production resource capacity.

## Verification

The transitional SQLite contention fixture explicitly drives real claim,
fake-provider, outcome-spool and CLI reconciliation paths. After the fixture
locker releases the ordinary runner lock, reconciliation must retire pending,
inflight, failure and spool state, retain the completed execution, and show
only one provider call. Actual automatic ticks separately prove refusal without
changing queue bytes. Explicit CLI replay is not automatic-dispatch acceptance.
An empty pending list or a successful lock-busy no-op does not prove completion.
The fixture bounds its locker readiness wait. These tests use an isolated home
and fake provider; they do not qualify production indexing or explain a separate
first-tick timeout.

Permission-denial fixtures first verify the specific denied role with effective
IDs. If privilege defeats that premise, only that case skips with its role in
the reason; ordinary refusal assertions and writable positive controls still
run. The restore tests use a real interrupted initialization, replay real hot
and cold journals before capture, refuse damaged live journals unread, and
confirm a bundle holding a hot journal is never certified. Copy-source
configuration retains its mode-bit contract independently of effective execute
access, so its positive case also runs when privilege permits execution.

The configuration test suite uses synthetic paths and fixtures. Native staging
acceptance explicitly opts in to the independently pinned release binary:
```bash
GENESIS_TEST_CBM_PINNED_BINARY="$HOME/tmp/codebase-memory-mcp" \
  .venv/bin/pytest tests/test_scripts/test_codebase_managed_config.py
```

The native fixture uses its own short temporary home/repository/cache/runtime
below `~/tmp`. It verifies publication, disabled provider options, preserved
sentinel, repeat-configure refusal and retained failure for an overlong runtime
path. It does not run the full Genesis runtime or write the live code graph.
