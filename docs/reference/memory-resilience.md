# Memory Resilience — swap + systemd-oomd, the adaptive way

## The invariant

**A memory spike must degrade into swap pressure and a userspace OOM kill of
the greedy process tree — never into load-100 D-state thrash that wedges the
whole machine.**

Genesis is a process-heavy system: a cognitive server, per-session Claude Code
trees, MCP servers, indexers. On a box with no swap and no userspace OOM
killer, the first component to over-allocate doesn't fail alone — the kernel
enters direct-reclaim thrash, load climbs into the tens or hundreds, SSH stops
answering, and *everything* on the machine dies together. One incident series
(2026-07) produced exactly this failure mode four times from four unrelated
causes; the common factor was the missing relief valve, not any single leak.

The fingerprint, if you're diagnosing it live:

- load average 50–130 with mostly-idle CPUs (processes stuck in `D` state)
- SSH connections drop or hang; `incus exec` hangs from the host
- inside a container: `cat /sys/fs/cgroup/memory.swap.max` shows `0`
- `swapon --show` empty on the host/VM

## What Genesis sets up (and what it only warns about)

`scripts/lib/memory_resilience.sh` runs from `install.sh` and `bootstrap.sh` on
fresh installs and from every `update.sh` (which re-runs bootstrap), so existing
installs retrofit automatically. It is idempotent and **adaptive — every threshold is a
pressure percentage, never an absolute byte value**, so the same config
right-sizes from a small VPS to a large workstation:

**Where oomd watches decides what it may kill.** Only leaf cgroups below a
monitored unit are candidates, one per action, ranked first by preference
(`omit` never, `avoid` last) and then by reclaim rate. The preference marks are
honoured only when the candidate and the monitored cgroup have the same owner
(systemd.resource-control(5), `ManagedOOMPreference=`). So the monitor that
matters is the per-user manager, `user@<uid>.service`, which the user owns:
under it, `genesis-server`'s `avoid` holds. Under the root-owned `user.slice`
every mark is ignored, which is how genesis-server was killed in a 2026-11
incident despite `avoid`.

- `/etc/systemd/system/user@.service.d/genesis-oomd.conf`: `kill` at **60%**
  for the per-user manager, reported by PID 1. Never removed: after a boot it
  is the monitor until the first user reload. It overrides the distro's own
  50% for that unit (Ubuntu's `10-oomd-user-service-defaults.conf`).
- `~/.config/systemd/user/-.slice.d/genesis-oomd.conf`: the same policy on the
  user manager's own root slice. This is what keeps the per-user monitor alive.
  The root slice has the same cgroup path as `user@<uid>.service`, and on every
  `systemctl --user daemon-reload` the user manager reports it; left at the
  default `auto`, that report silently erases PID 1's `kill` (systemd issue
  #43174). Reporting `kill` itself, with the same limit, makes the monitor
  survive reloads. Genesis reloads the user manager on every bootstrap and
  deploy, so without this the per-user monitor was effectively never on.
- `~/.config/systemd/user/init.scope.d/` and `dbus.service.d/`
  `genesis-oomd.conf`: the user manager itself is `omit` and its D-Bus is
  `avoid`. Killing either would take every session and unit with it.
- `/etc/systemd/system/user.slice.d/genesis-oomd.conf`: the backstop, `kill`
  at **80%**, never switched off. The per-user monitor at 60% acts first and
  honours `avoid`; the backstop acts only once pressure passes 80%, i.e. on
  pressure the first monitor could not relieve. Under it `avoid` is ignored and
  the victim is chosen by reclaim rate, which favours the hog itself. Because
  the backstop is always on, no state of this setup leaves oomd monitoring
  nothing.
- **What the thresholds measure, and how sure they are.** oomd compares the
  cgroup's PSI `full` 10-second average: the share of time in which every task
  in it was stalled on memory, not a share of RAM. 60% held for 20s means the
  tree made almost no progress for 12 of every 20 seconds. A share of time
  self-calibrates across box sizes. 60% is upstream systemd's
  `DefaultMemoryPressureLimit`; 80% sits above it so the monitor that honours
  `avoid` always acts first. Neither is validated against this workload yet:
  Genesis records no pressure history, so both are to be re-set from sampled
  data.
- **Known residuals.** Each of these lets the 60% monitor kill sessions or
  background runs that are not the cause:
  - a hog outside the user manager: a command run in an SSH login scope, a
    system service (Qdrant runs in `system.slice`), another user. Global
    pressure stalls tasks under the user manager too, so its leaves are killed
    while the hog is out of reach until the backstop (login scope, other users)
    or neither monitor (`system.slice`);
  - a runaway genesis-server: `avoid` ranks it last, so every other leaf under
    the user manager goes first before it is chosen; the backstop chooses by
    reclaim rate, but only above 80%.
  - **one action can kill several cgroups (systemd 255).** After killing a
    cgroup, oomd makes a second pass over `cgroup.threads`; on this systemd it
    opens a pidfd for each thread id, which fails with EINVAL for any
    non-leader thread, so oomd counts the kill as failed and moves on to the
    next candidate until one kill returns cleanly (a single-threaded or
    fast-exiting cgroup). Under the 60% monitor `omit` cgroups are excluded
    before ranking and small single-threaded services sit between the
    sessions and the `avoid` units, so the cascade stops early. Under the 80%
    backstop marks are ignored, and the first clean kill can be the tmux
    server or `init.scope` (both single-threaded). systemd 256 fixed this
    (`CGROUP_NO_PIDFD` in `cg_kill`); #3874 tracks it here. The per-session
    memory cap (the slot scope's `MemoryMax`) keeps a runaway session on the
    kernel's single-victim path, away from oomd.
  Attributing pressure to its source, so the cause and not a bystander is acted
  on, is planned work beyond this policy.
- Every run verifies the per-user monitor live before saying so: all three
  user drop-ins are the Genesis ones, the user manager reports `kill` at 60%
  for its root slice, `omit` for `init.scope` and `avoid` for `dbus.service`,
  and `oomctl` lists its cgroup on two reads. The summary line names only what
  those reads confirmed: the backstop as PID 1 reports `user.slice` now (so a
  reload that failed on an earlier run is not reported as in force), and
  neither monitor when systemd-oomd is not running. The infra profile's
  `oomd_active` and `oomd_user_manager_monitored` facts carry it to the
  awareness posture check.
- Uninstall removes the three user drop-ins, which sit on non-Genesis unit
  names; left behind, oomd would keep monitoring the user's other services.
- `/etc/systemd/oomd.conf.d/genesis.conf`: swap-use limit 90%, default
  pressure limit 60%, 20s duration.
- `genesis-server.service` carries `ManagedOOMPreference=avoid`: oomd chooses
  it only when no other candidate is left. The shared Serena units and the
  disk guardian carry `avoid` too; a shared service killed for one session's
  pressure would hurt every session.
- The user half needs no sudo and runs as the Genesis user; run as root (the
  manual `sudo bash -c …` path) it is skipped and says so, and `user.slice`
  then stays monitored.
- Its kernel-side `OOMScoreAdjust` is **`100`, not a negative value**, and that
  is a constraint rather than a preference. A user manager cannot lower
  `oom_score_adj` below the `oom_score_adj_min` of 0 it inherits from init;
  doing so needs `CAP_SYS_RESOURCE`, which the manager does not hold, and the
  write fails **silently**. MEASURED 2026-09-08: the unit declared `-500` while
  the live process ran at `100`, and had since the line was written. Raising
  always works; lowering works down to the inherited `oom_score_adj_min` and
  is refused only below that floor without `CAP_SYS_RESOURCE` (measured on an
  owned CapEff-zero child, Linux 6.8: 0 -> 500 -> 100 -> 0 accepted, -1 refused
  with EACCES and left unchanged). So protection below the inherited floor is
  unavailable to a user manager, and the kill order is built by pushing
  sacrificial processes UP (CC subprocesses to 500), never by protecting the
  server DOWN below that floor. Deleting the declaration would be worse than a
  wrong value: unset units report systemd's default of **200**, which is more
  killable than 100.

Graceful degradation: no systemd, no `systemd-oomd`, no kernel PSI, or no
non-interactive sudo each produce a one-line skip note, never a failure.

**Swap itself is verified, not created.** The setup warns — with the exact
remediation for the detected vantage — because the knob is never local:

- **Inside a container** (LXC/Incus): swap capability is granted by the host.
  Fix on the host: `incus config set <container> limits.memory.swap true`,
  and make sure the host itself has swap. `host-setup.sh` does both for
  managed installs (and warns if the host is swapless). On guardian-managed
  hosts the invariant is also **self-healing**: the guardian's swap
  reconciler (`guardian/swap_watch.py`) re-asserts the config knob *and*
  live-activates the cgroup (`memory.swap.max`) each tick — covering installs
  that advance via bare `git pull` and never re-run host-setup. A heal pages
  an INFO alert; opt a host out with `swap_reconcile_enabled: false` in the
  guardian config (an explicitly-false knob is otherwise reconciled back to
  true — swap-on is the install invariant). A configured ceiling change also
  pages its own INFO alert naming `swap_ceiling_pct`.
  **Opt-in ceiling**: `swap_ceiling_pct` (install-local only — set it in the
  deployed `guardian.yaml`, never in this repo's shipped template) caps the
  container's swap at that percentage of the HOST's `SwapTotal`, so the cap
  tracks the pool if it is resized. The reconciler asserts it through Incus's
  own native `limits.memory.swap=<bytes>` key when this container has a hard
  `limits.memory` cap (the normal case; Incus ignores the key under
  `limits.memory.enforce: soft`), or via a direct cgroup write otherwise. A
  tick that can't compute the target this round (host `SwapTotal`
  unreadable, or the `limits.memory` / `limits.memory.enforce` probe fails)
  HOLDS — it never falls back to resetting the key to `true`, since that
  would be a boolean value and Incus resets a boolean key's live cgroup to 0
  on every update. To remove a ceiling, set `swap_ceiling_pct: off`: the key
  goes back to `true` and a finite live cap is lifted to `max`. Deleting the
  setting is different: the reconciler stops managing a ceiling and leaves
  whatever value is set alone. `swap_reconcile_enabled: false` disables the
  ceiling too.
- **Bare metal / VM**: create a swapfile or LV sized to taste. Even a few
  GiB turns the OOM cliff into a ramp. **On guardian hosts this is now
  mechanical** — see the zram layer below.

## Each interactive session in its own scope (the slot door)

systemd-oomd kills a whole cgroup, so what shares a cgroup dies together. Every
interactive Claude Code session therefore starts in a systemd user scope of its
own, `genesis-slot-<slot>-<hex>.scope` under `genesis-slots.slice`, through
`scripts/slot_exec.sh`. The scope holds claude and everything it spawns (its MCP
servers, subagents, tool commands). Two things follow:

- **A per-session memory cap.** A slot scope carries `MemoryMax=55%` of what
  systemd sees as the machine (its container limit when there is one; for
  example about 17.6 GiB on a 32 GiB machine) and `MemorySwapMax=5%` of the
  same, with `OOMPolicy=continue`. A session whose tree outgrows both loses
  its largest process to the kernel's OOM killer, inside that scope only, and
  the next largest if it is still over; the scope and its claude keep running
  unless claude itself is chosen. No `MemoryHigh` is set: near the cap it would
  throttle the session instead of ending the runaway. The swap cap is what makes the
  memory cap bite: measured, with swap uncapped a scope over `MemoryMax`
  swaps and nothing is killed, so a runaway would thrash the shared swap.
  `SLOT_EXEC_MEMORY_MAX` and `SLOT_EXEC_SWAP_MAX` override the values (`20G`,
  `40%`, `infinity`); a malformed value falls back to the default, never to
  no cap. This is the containment a runaway session meets first. The value is
  set so that one runaway session, with the rest of a typical workload, stays
  below the box-wide pressure line where oomd acts; two runaway sessions at
  once can still reach it. If systemd refuses the cap (older versions lack
  `OOMPolicy=` on scopes, which is then dropped silently; a manager that
  refuses the memory properties gets a scope without them, said aloud), the
  session still gets its scope. It is an interim value, set ahead
  of measured per-session footprints; the learned per-slot limit replaces it.
- **A smaller oomd action.** An oomd kill no longer takes every slot at once.
  It is not one session per action on systemd 255, though: after killing a
  cgroup, oomd's second pass over `cgroup.threads` fails with EINVAL for any
  non-leader thread (pidfd_open without `PIDFD_THREAD`), oomd counts the kill
  as failed and moves on to the next candidate, until one kill returns
  cleanly (a single-threaded or fast-exiting cgroup). So one action takes the
  top candidate plus every cgroup ranked above the first clean kill. systemd
  256 fixed this (`CGROUP_NO_PIDFD` in `cg_kill`); Ubuntu 24.04's 255 does not
  have it (#3874).

Why a wrapper is needed: a pane's claude used to inherit the cgroup of the tmux
SERVER, and the server lives wherever its first client ran (a login session
scope from SSH, or `genesis-server.service` when the dashboard terminal started
it). tmux 3.4 does move each pane into a `tmux-spawn-*.scope`, but it sends the
request without waiting for the move, so the pane shell has usually forked
claude already and claude stays behind. Measured on a live install: every
foreground slot's claude sat in one login scope, so the smallest thing oomd
could kill there was every slot at once.

How it works and what it changes:

- `slot_exec.sh` probes that systemd will create a scope (one throwaway
  `systemd-run --scope … true`, about 40 ms), then `exec`s `systemd-run
  --scope`, which registers the scope and execs the command in place. The pid,
  the terminal, the process group and the exit status are claude's own, so the
  slot's exit capture is unchanged. The environment is unchanged too: the
  wrapper removes the `INVOCATION_ID` systemd adds (a caller's own is kept), and supplies
  `XDG_RUNTIME_DIR` to `systemd-run` alone when the caller lacks it.
- If no scope can be made (no systemd user manager, no `systemd-run`, a refused
  property), it prints one line saying so and runs the command unscoped,
  which is the behaviour before the wrapper.
- Launch paths that use it: every `cc-slot.sh` slot (SSH slot hostnames, manual
  SSH, the dashboard terminal); the bashrc `claude()` wrapper when claude runs
  interactively without taking a slot (inside tmux, or with
  `GENESIS_NO_TMUX_WRAP=1`); an interactive `gmodel` launch; and the
  `genesis` command a fresh `install.sh` writes to `/usr/local/bin` (written
  once, so an existing install keeps its old copy until it is regenerated; #2116). A non-tty
  `claude` call (a session's Bash tool running `claude mcp …`), `-p` and
  headless runs are not wrapped: they stay in their caller's scope.
  Background `claude -p` runs started by the server already get their own scope
  from the invoker.
- When `cc-slot.sh` or `lobby-door.sh` starts the tmux server (no server was
  running), the server
  gets `genesis-tmux-server-<hex>.scope` in `app.slice`, marked
  `ManagedOOMPreference=omit`. Every slot's terminal belongs to the server, so
  killing it would end every slot. A server restart can no longer end it, since
  it is out of `genesis-server.service`'s cgroup. The omit mark takes effect
  only once oomd monitors a cgroup the user owns (the user manager): oomd
  ignores the mark under a root-owned monitor such as `user.slice`, per
  systemd.resource-control(5). A running server is joined
  as before. Panes then get tmux's own scopes in `app.slice`. A process forked
  before tmux's late move (the pane shell's first child) lands in the server's
  scope and shares its omit mark; that is why the slot door wraps claude even
  when it starts in that scope.
- Check a session: `cat /proc/<claude pid>/cgroup` ends in
  `genesis-slots.slice/genesis-slot-<slot>-<hex>.scope`. A slot started before
  this change keeps its old cgroup until it is relaunched.
- The scope sets no `TasksMax` of its own and inherits the user manager's
  `DefaultTasksMax` (15% unless changed; 600 on a 4000-task box). A percentage is
  never passed: systemd v244 through v259 stores a percent `TasksMax` in the
  transient unit file as a tenth of itself (systemd issue 41009, fixed in v260),
  so the next daemon-reload cut live sessions from 599 tasks to 60.
  `bootstrap.sh`, `update.sh` and the update rollback pin any running scope that
  still carries one (`scripts/lib/scope_tasks_pin.sh`) before they reload, and
  restore a Genesis session a reload already cut to `DefaultTasksMax`; each pin
  writes a journal line (`journalctl -t genesis-scope-pin`). Only a full update
  runs that pin: a code-only deploy fixes new sessions but leaves older ones
  exposed until they end or the next full update pins them. The scope sits
  under `genesis.slice`'s shared session cap (see the PID budget section). Its
  systemd description is the slot label, never the command line. The memory cap
  above is the interim value; learned per-slot throttle and ceiling values arm
  only after measured per-session footprints exist. A cap kill shows up as a
  "cgroup OOM kill(s) detected" alert from the disk guardian, on purpose: a
  session lost work.
- The tmux server's scope has no memory cap: it holds only the server.

## The zram layer (guardian hosts)

`scripts/lib/host_swap.sh` gives guardian host VMs a **compressed-RAM-first
swap tier**: a zram device at swap priority 100, so memory pressure compresses
into fast RAM before touching disk swap (which stays as the lower-priority
fallback). On a host with *no* swap at all, this closes the wedge-defect gap
mechanically instead of leaving the warning above as the only output.

- **Size**: `min(MemTotal/2, 4 GiB)` — zram-generator's own upstream default
  formula, computed per machine at apply time (a 2 GiB VPS gets 1 GiB, big
  hosts cap at 4 GiB). Raise the cap per install with a `cap_gib=<N>` line in
  `/etc/genesis/host-swap.conf` (whole GiB, 1 to 1024; read, never sourced, and
  kept across redeploys), or for one run with `HOSTSWAP_CAP_GIB`, which wins.
  A changed size is written to the unit but not applied to a swapping device
  live (the one exception is the one-time migration of a legacy /etc unit): a restart would swapoff it, pulling everything it holds back into RAM in
  one burst, so it takes effect at the next boot.
- **Unit**: a self-contained root-level `zram-swap.service` (oneshot,
  `RemainAfterExit`) written to `/usr/local/lib/systemd/system/` (NOT /etc —
  `systemctl mask` needs the /etc path free to plant its /dev/null symlink,
  so the documented opt-out actually works) — fixed `/dev/zram0`,
  zstd compression with automatic fallback to the kernel default, no
  genesis-path dependencies. Idempotent: an unchanged unit produces no
  systemd churn; a RAM change re-renders it.
- **Applied from**: `install_guardian.sh` Step 9c (fresh installs) and the
  gateway `redeploy` verb (existing installs retrofit on their next update).
- **Degrades to a one-line skip** when the machine can't or shouldn't:
  not-systemd, container vantage (zram needs the real host kernel), no
  `zramctl`/`zram.ko`, no non-interactive sudo, `HOSTSWAP_DISABLE=1`, an
  external zram setup already active (never shadows zram-generator or an
  operator's own device), or a masked unit.
- **Opt out permanently**: `sudo systemctl mask zram-swap.service` — apply
  skips masked units. Remove cleanly with
  `sudo bash -c 'source scripts/lib/host_swap.sh && host_swap_remove'`.
- The host-plane `swap_total_kb` fact (table above) picks the device up
  automatically, and `_memres_swap_check` stops warning once it's active.

## The PID/task budget (fork-exhaustion guard)

Memory isn't the only slice-level budget that wedges. systemd's stock
`user-.slice.d/10-defaults.conf` caps every per-user slice at **`TasksMax=33%`**
— a conservative multi-user-server default. On a single-user Genesis appliance
running many concurrent Claude Code sessions (each spawns MCP subprocess trees:
codebase-memory, serena, gitnexus, the codex broker), 33% of the box's PID
budget is exhausted well before memory/CPU/disk, so new processes fail with
**`Cannot fork`** while every other axis reads green.

`pid_budget_apply` (in `scripts/lib/memory_resilience.sh`, run from
`install.sh`/`bootstrap.sh`/`update.sh` alongside the oomd setup) lays down
`/etc/systemd/system/user-.slice.d/90-genesis-tasksmax.conf` →
**`TasksMax=80%`**. Like the pressure thresholds it is a **percentage, not an
absolute count**, so it self-calibrates to each box's own budget. **80%, not
unlimited, is deliberate:** reserving ~20% (about 2.8 times `system.slice`'s
measured peak of 287 of 4000) keeps `system.slice`
(sshd/systemd/dbus/init) alive so a runaway in the user slice can never wedge
the whole container — it stays recoverable. `90-` sorts after systemd's `10-`
default so last-assignment-wins makes 80% the effective cap (an older unstamped
60% file is upgraded).

Inside that share the budget is split so sessions cannot starve the server:

| Cgroup | Cap | Set by |
|---|---|---|
| `genesis.slice` (interactive slot sessions, indexing batches, and the codebase-memory readers any session starts) | 45% | `scripts/systemd/genesis.slice.template` |
| each session scope | the user manager's `DefaultTasksMax` (15% by default) | inherited: `scripts/slot_exec.sh` and `cc/invoker.py` set none |
| each login `session-N.scope` (agents started by hand) | 12% | `session-.scope.d/90-genesis-tasksmax.conf` |
| everything else in the user slice: `app.slice` (the server, graph engine, services and the background sessions the server launches), login scopes, tmux panes | the remainder, about 35%, shared | — |

When the slot sessions fill their 45% they get `Cannot fork` themselves while
the server keeps the remaining 35%; the awareness loop records that as a
dashboard note, not a page. For that, the PID-budget alert judges the user
slice by the lower of two readings: the slice's own fill, and the fill of the
share the sessions' cap leaves for everything else (`_outside_child_cap`). So a
slice the sessions filled does not page while that outside share has room, a
squeezed outside share still pages, and a slice filling while the sessions have
room to spare is judged on its own fill as before. The adjusted reading takes
part in the same ranking as every other level on the server's cgroup chain, so
another level that is short of room (the server's own unit, the container) still alerts.
The alert says which share it measured. The sessions' own note stays open,
with its expiry and text refreshed hourly, until they fall below 80% of their
cap.

`scripts/uninstall.sh` removes the two `/etc` task-budget drop-ins only when
Genesis wrote them (the managed-file stamp, or a body Genesis shipped before
files were stamped). One an operator edited is kept and named, as
`pid_budget_apply` keeps it on install.

The server is only partly protected so far. It shares that 35% (1400 of 4000)
with the background sessions it launches, which do not yet run under the 45%
cap, and with login shells and tmux panes. MEASURED on a live install over
127 snapshots, that group held at most 1319 tasks at once (median 875). If a
full 45% ever coincided with a larger peak on the server's side, the server
could still hit `Cannot fork`. While the 45% is full, a background session's
codebase-memory reader can fail to start (it runs under `genesis.slice`); the
session itself keeps running. Same graceful
degradation as the oomd setup (no systemd / no non-interactive sudo → one-line
skip); when it can't apply, the posture check below surfaces the un-raised
ceiling rather than letting the box run silently capped.

**Raising or lowering it.** 80% is the shipped default; adjust in consultation
with your own Genesis if your box's resources or session count differ — drop a
higher-numbered override (e.g. `/etc/systemd/system/user-.slice.d/95-local.conf`
with a different `TasksMax=`), or `sudo systemctl set-property user-<uid>.slice
TasksMax=<number>` for a runtime change. Give `set-property` an absolute number,
never a percentage: it stores a percentage as a tenth of itself, and the next
daemon-reload would then cut the whole user slice, the server included. The live PID budget is on the dashboard
Container panel (amber ≥ 80%, red ≥ 90%), and the awareness loop raises an
explanatory alert on approach.

**Who holds it.** On every 5-minute awareness tick while the binding level is
at or above 80%, the loop also records which processes hold the tasks
(`observability/pid_breakdown.py`), whether or not the alert itself is in its
hourly cooldown. It reads only `/proc` and the cgroup filesystem (no fork) and
writes a best-effort JSON sample to `~/.genesis/logs/pid_snapshots/`: sampled cgroups
under the binding level with their task counts, and observed process candidates grouped
into trees (one per Claude Code session, and one per service or session scope
otherwise), each with its thread total and its five largest members. A process
is named by its program, plus the module or script for an interpreter, never
its other arguments. The alert text carries the top five trees and cgroups and
the file's path when retained; collection limits are reported as a partial sample.
Files older than 7 days are pruned, and the directory is kept
under 20 MB. `GENESIS_PID_BREAKDOWN_DISABLED=1` in the server's environment
turns the recording off.

## How the body schema surfaces it

The infrastructure profile (`INFRASTRUCTURE.md`, `infra_profile` package)
records the invariant as facts, so drift is observed and the annotation layer
flags unprotected installs:

| Fact | Plane | Healthy | Wedge-defect |
|---|---|---|---|
| `cgroup_memory_swap_max` | container | `"max"` (or an int) | `0` |
| `oomd_user_slice_kill` | container | `true` | `false` |
| `oomd_active` | container | `true` (`systemd-oomd.service` running: its cgroup is populated) | `false`: oomd is not running, so nothing monitors whatever is configured. `null` when it cannot be read: not booted with systemd, no unified hierarchy, or systemd's cgroup root not locatable |
| `oomd_user_manager_monitored` | container | `true` (live `oomctl` listing) | `false`: oomd runs and does not list it (degraded to the backstop, where `avoid` is ignored). `null` when oomd is not running, `oomctl` is absent, or this process is barred from the system bus; any other failing `oomctl` keeps the prior value |
| `pid_ceiling_effective_ok` | container | `true` | `false` |
| `swap_total_kb` | host | > 0 | `0` |
| `container_limits["limits.memory.swap"]` | host_virt | `"true"`/absent | `"false"` |

**The posture alert (active signal).** Facts and annotations alone proved
insufficient — `infra_profile` only emits `infrastructure_drift` on a fact
*change*, so a box that was *always* unprotected produced no signal at all
(observed live: a sibling install ran for weeks with swap disabled and no
systemd-oomd until a memory spike wedged it). The awareness loop's hourly
`_check_infra_protection_posture` (`awareness/loop.py`) closes that: any
wedge-defect value in the table above raises one non-paging `high`
`infrastructure_alert` (dashboard + morning report) naming the missing
protections and their remediation, auto-resolving when the profile shows them
restored. Only *explicit* defect values alert — absent/`None` facts stay
silent (no guardian host plane, cgroup v1, fresh install), so partial installs
never false-alarm. The `pid_ceiling_unprovisioned` rule rides the same check:
`pid_ceiling_effective_ok` reflects the *effective* slice `pids.max` (so a
runtime `set-property` override is judged correctly, not just the drop-in file),
and `false` — the ceiling still on systemd's 33% default — raises the alert with
the remedy above. A profile older than 3 days raises a distinct
"posture UNKNOWN — refresh broken" alert instead of asserting from dead facts.
The same check also covers the **network plane** (KeepConfiguration + the
networkd watchdog), gated so it only fires on networkd-managed boxes — see
`docs/reference/network-resilience.md` → "The posture alert (active signal)".

## Notes

- This userspace layer is complementary to the **kernel-side** OOM tuning
  Genesis already applies on guardian hosts
  (`/etc/sysctl.d/99-genesis-oom-tuning.conf` via `install_guardian.sh` /
  `host-setup.sh`: `vm.min_free_kbytes`, `vm.watermark_scale_factor`,
  `vm.oom_kill_allocating_task`). The sysctls shape *kernel reclaim and the
  kernel OOM killer*; systemd-oomd acts *earlier*, on pressure, in userspace.
  Tune them as two layers of one defense, not competing knobs.
- Inside a container, systemd-oomd's swap-based kills are inert (the
  container can't see swap devices); the **pressure** path is the active
  mechanism. The swap limit line matters on bare/VM installs.
- These kills are a last line of defense, not a workload manager. If oomd
  ever kills `genesis-server` itself, the pressure limit is mis-tuned for
  that machine — raise the percentage or investigate what drove sustained
  PSI, and file the incident.

## What a live fire drill proved (2026-07)

The full stack was drilled on a production install (16 GiB container, 7.3 GiB
host swap) with deliberate memory balloons. Findings worth knowing before you
tune anything:

- **The swap layer is what absorbs almost everything.** An idle 7.6 GiB
  balloon was absorbed silently; a single 12 GiB *churning* balloon ran for
  hours without wedging the machine — the exact stimulus class that
  previously took the box down in minutes.
- **At hard exhaustion, the KERNEL OOM killer fires first, and that's fine.**
  A four-process churn storm (~13 GiB hot working set) exceeded RAM + swap
  and was killed by the kernel within ~2 minutes (`memory.events` `oom_kill`
  is the counter to check — inside a container you cannot see the host's
  dmesg, and `journalctl -u systemd-oomd` staying empty does NOT mean nothing
  fired). `genesis-server` survived that episode — but NOT because of
  `OOMScoreAdjust=-500`, which this note originally credited. That value never
  applied (see above); the server was running at an effective `100` throughout,
  which still outranked the session tree the kernel chose instead. The outcome
  was right; the stated reason was not.
- **systemd-oomd thresholds against the *full* PSI metric** — the fraction of
  time ALL tasks in the cgroup were stalled simultaneously (see
  systemd.oomd(5)) — not the `some` line most dashboards show. A single
  greedy process can push `some` past 60% while `full` stays in single
  digits: oomd correctly stays quiet because everything else is still making
  progress off swap. Its unique window — sustained all-tasks stall *without*
  hard memory.max exhaustion — is narrow by design. Don't lower its
  percentages chasing kills the kernel layer already delivers; that only buys
  collateral kills during legitimate heavy bursts.
- Net: the wedge fingerprint at the top of this doc is covered twice over —
  swap turns the cliff into a ramp, and whichever of kernel-OOM (hard
  exhaustion) or oomd (sustained all-stall) triggers first takes the greedy
  tree while the server survives.
- Quality-over-cost still applies: nothing here throttles or degrades
  Genesis under pressure; it only decides *what dies first* when the machine
  is already out of headroom.
