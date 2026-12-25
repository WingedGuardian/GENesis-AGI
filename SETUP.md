# Genesis v3 — Setup Guide

## Prerequisites

- **OS**: Ubuntu 24.04+ (glibc 2.38 or newer) on x86_64 or aarch64; the graph
  engine's wheels are built for nothing else. Tested on 24.04 and 26.04: CI's default
  runner, now 26.04, runs the full suite and a fresh install, and a pinned 24.04 job runs
  the OS-sensitive tests. The container `host-setup.sh` creates is 24.04, whatever the
  host runs.
- **Python**: 3.12. A host whose only `python3` is 3.13 or 3.14 (Ubuntu 26.04 ships 3.14)
  gets 3.12 from [uv](https://docs.astral.sh/uv/) during setup, with no package
  source added, and each update that applies a change moves it to the latest patch the
  pinned uv knows. An existing venv on a newer Python stays as it is.
- **Node**: 20.x+
- **Claude Code**: Installed globally (`npm i -g @anthropic-ai/claude-code`)

## Quick Start

```bash
git clone https://github.com/YOUR_USER/genesis.git
cd genesis
./scripts/bootstrap.sh
```

The bootstrap script handles: Python venv, pip install, Claude Code config,
hook launchers, runtime state initialization, and plugin checks.

After bootstrap:
1. Edit `secrets.env` with your API keys (at minimum, one LLM provider)
2. Start Claude Code: `claude` in the genesis directory
3. All hooks and MCP servers activate automatically

> **Two install paths.** This bare-metal `bootstrap.sh` quick-start targets
> developers and restores: it configures infrastructure and expects you to add
> keys manually (steps above). For a guided, container-based install that walks
> you through API keys, profile, and channels interactively, use
> `scripts/host-setup.sh` (see the README) — it runs first-run onboarding
> automatically, and you can re-trigger it with `/setup` if it doesn't start.

## Minimum Viable Setup

Genesis needs at least one LLM provider. The cheapest path:

| Provider | What it gives you | Cost |
|----------|-------------------|------|
| **Gemini** | Triage, light reflection, embeddings | Free tier available |
| **Groq** | Fast inference for background tasks | Free tier available |

Add keys to `secrets.env`:
```
GOOGLE_API_KEY=your-key-here
GROQ_API_KEY=your-key-here
```

For full functionality, add keys for: Mistral, OpenRouter, DeepSeek.
See `secrets.env.example` for the complete list with descriptions.

## Claude Code Plugins

Genesis strongly recommends these Claude Code plugins:
- **superpowers** — skills, brainstorming, plans, TDD
- **hookify** — behavioral rule enforcement
- **commit-commands** — git workflow automation

Also helpful: code-review, feature-dev, firecrawl, claude-md-management.

Install via Claude Code's plugin manager.

## Infrastructure (Optional)

For preparation of the pinned Codebase provider, see
[managed Codebase configuration staging](docs/reference/codebase-managed.md).
Staging does not activate a provider or change the indexing queue.

- **Qdrant**: Vector search for memory. Install and run on port 6333.
  ```bash
  docker run -d --name qdrant -p 6333:6333 qdrant/qdrant
  ```
- **Ollama**: Local embeddings. Set `OLLAMA_URL` in secrets.env.
- **FalkorDB graph engine**: see below. It installs with Genesis; there is no
  separate step.

Genesis degrades gracefully without these — it falls back to FTS5 text search
and cloud embeddings.

### Graph engine (FalkorDB)

Optional to use, installed by default. FalkorDB is a Redis module, and the whole
engine (a `redis-server`, `redis-cli` and the FalkorDB module) ships as one pip
wheel, `falkordblite`, installed into Genesis's venv with the rest of its
dependencies. There is no apt repository to add and no system `redis-server` to
install. `install.sh` and `bootstrap.sh` install that wheel first, pinned by
version and by the sha256 of each wheel file
(`scripts/lib/falkordb-requirements.txt`, `pip --require-hashes`). They then
check every engine file in the venv against digests committed in this repo
(`scripts/lib/falkordb-engine-digests.txt`, generated from the pinned wheel
files, never from the installed wheel's own record), copy the engine to
`~/.genesis/deps/falkordb/<version>-<wheel tag>/`, re-check the copy, and write
the `genesis-falkordb` user unit pointing at that copy, then **enable and
start** it (an engine that is already running is left running). The
unit re-checks the copy's digests every time it starts. The engine never runs
from the venv, so a later install into the venv cannot change what it runs, and
a new pin lands in a new directory beside the running one. Copies no unit runs
are removed by the next `bootstrap.sh`. `GENESIS_FALKORDB_PROVISION_DISABLED=1`
skips all of it.

Moving the pin means regenerating the committed digests from the new wheel
files, in the same change (the command is in the file's header).

The wheels are built for glibc 2.38 or newer on x86_64 or aarch64, which is why
Ubuntu 24.04 on one of those machines is the supported floor. On an older OS
(Ubuntu 22.04, Debian 12) or another architecture, `install.sh` and
`bootstrap.sh` refuse in one line before installing anything, and `update.sh`
before fetching. An existing install below the floor gets that refusal from the
update after the one that ships this check: that first update still runs its old
`update.sh`, which merges, then rolls back when the new bootstrap refuses.

The memory graph reads from the engine by default (`config/graphstore.yaml`
ships `mode: falkordb`). Where the unit was never rendered (the engine was not
verified on this machine), reads stay on the in-process NetworkX projection
quietly, with no warning and no health alert. The installers enable and start
the unit; if the start fails they print one `WARNING` line and carry on. Check
it with:

```bash
systemctl --user status genesis-falkordb
```

To keep reads off the engine, set `mode: networkx` in
`~/.genesis/config/graphstore.local.yaml` (or
`settings_update("graphstore", {"mode": "networkx"})`). To stop the installers
from enabling the unit again, add `genesis-falkordb.service` to
`~/.genesis/config/disabled_timers`, then
`systemctl --user disable --now genesis-falkordb`.

**An engine that is already running is never switched by an update.** If yours
runs an older module (for example one an earlier Genesis fetched under
`~/.genesis/deps`, with a `redis-server` from the upstream apt repository), the
update keeps its unit as it is and says so. Switch it to the bundled engine
deliberately, when it suits you. On a running install `bootstrap.sh` refuses
(it will not run under a live server), so go through `update.sh`, which stops
and restarts `genesis-server` around it; `--take-template` makes it re-render
the unit even when the checkout is already up to date, and saves the old unit
under `~/.genesis/deploy-backups/`:

```bash
GENESIS_FALKORDB_SWITCH=1 ./scripts/update.sh --take-template genesis-falkordb.service
systemctl --user restart genesis-falkordb
```

On a stopped or fresh install, `GENESIS_FALKORDB_SWITCH=1 ./scripts/bootstrap.sh`
does the same.

After switching, a `redis-server` you installed only for Genesis is no longer
used by it; removing it, its apt source and its key is your call.

The bundled Redis 8 is tri-licensed (RSALv2 / SSPLv1 / AGPLv3). Running it
unmodified places no obligation on your own code.

Uninstall disables the unit; the engine leaves with the venv, and its copies under
`~/.genesis/deps/falkordb` with the runtime state in `~/.genesis`.

## Post-Install Configuration

### Configure your profile

Edit `src/genesis/identity/USER.md` with your background, expertise, and
preferences. This shapes how Genesis interacts with you.

### Calibrate your voice (optional)

```
/voice calibrate
```

Populates the voice exemplar library with samples of your writing style.

### Set up Telegram (optional)

1. Create a bot via [@BotFather](https://t.me/BotFather)
2. Get your user ID via [@userinfobot](https://t.me/userinfobot)
3. Add to `secrets.env`:
   ```
   TELEGRAM_BOT_TOKEN=your_bot_token
   TELEGRAM_ALLOWED_USERS=your_numeric_user_id   # comma-separated for multiple
   ```

## Configuration Files

| File | Purpose |
|------|---------|
| `secrets.env` | API keys, tokens (chmod 600, gitignored) |
| `config/model_routing.yaml` | Which models handle which tasks |
| `config/outreach.yaml` | Timezone, notification preferences |
| `config/autonomy.yaml` | Autonomy levels and approval gates |
| `config/resilience.yaml` | Circuit breaker thresholds |
| `.claude/settings.json` | Hook configuration (portable, tracked in git) |
| `config/cc-global-settings.yaml` | Recommended Claude Code global settings |

### Customising systemd units

Genesis renders its user units into `~/.config/systemd/user/` from
`scripts/systemd/*.template`, and each rendered unit ends with a
`# genesis-managed` stamp. Put local changes in a drop-in, which updates never
touch:

```bash
mkdir -p ~/.config/systemd/user/genesis-server.service.d
printf '[Service]\nEnvironment=EXAMPLE=1\n' > ~/.config/systemd/user/genesis-server.service.d/override.conf
systemctl --user daemon-reload
```

If you edit a unit file itself, `scripts/update.sh` refuses before stopping
anything (exit 4) and names the unit. Move the change into a drop-in and restore
the unit, or run `scripts/update.sh --take-template <unit>` to install the
template (the old file is saved under `~/.genesis/deploy-backups/`).

To keep one of these user timers (those rendered from
`scripts/systemd/*.timer.template`) switched off across updates, list it in
`~/.genesis/config/disabled_timers` (one unit name per line) and run
`systemctl --user disable --now <timer>`. `systemctl mask` does not work on
units in `~/.config/systemd/user`. The system-level network and Tailscale
watchdogs have their own off switch; see `docs/reference/network-resilience.md`.

## Backups

Backups run every 6 hours via the `genesis-backup.timer` systemd user unit
and split into two tiers:

- **Tier 1** (git → GitHub): Memory files, configs (including every setting you
  change, which lives in `~/.genesis/config/`), secrets and your per-install
  identity files (`USER.md`, and any identity file you customise locally) (~1MB).
  Automatic; everything that can hold personal data is encrypted. Resetting an
  identity file to its template keeps the last backed-up copy; delete the file to
  drop it from later backups (git history in the private backups repo still holds it).
  A restore keeps an identity file you have edited unless you pass `--force`, which
  first copies it to `~/.genesis/restore-displaced/`.
- **Tier 2** (smbclient → NAS/remote): Qdrant snapshots, SQL dumps (~200MB+). Opt-in.

Tier 2 keeps large binary files off GitHub (which has a 100MB file limit).
Without Tier 2 configured, large files are local-only and the dashboard shows
a yellow warning.

To configure Tier 2, add to `secrets.env`:
```
GENESIS_BACKUP_NAS="//your-nas-ip/share-name"
GENESIS_BACKUP_NAS_USER=username
GENESIS_BACKUP_NAS_PASS=password
```

Requires `smbclient` (`sudo apt-get install smbclient`).

Off-site snapshots are written under `<share>/Genesis/<host>/`, where `<host>`
defaults to the machine's hostname. **If you back up two machines that share a
hostname to the same NAS, give each a distinct label** so backups and restores
use separate host directories:
```
GENESIS_BACKUP_NAS_HOST=this-machine-label
```
`restore.sh` uses the same label to find the source snapshot directory.
Use ASCII letters, digits, periods, underscores or hyphens. The labels `.` and
`..` are invalid. For verified publication, start with a letter or digit.

The default transcript writer uses flat dated snapshots. For opt-in verified
all-project capture, first qualify the storage backend, commission its
generation, and seed a frozen copy of the retained captures. Keep the
writable capture directory separate from the read-only seed inputs. Verified
mode captures locally even during storage outages. Preserve that directory
and check the backup log for conflicting transcript versions and omitted
optional settings before relying on a new date. Follow the
[transcript backup and restore procedures](docs/reference/transcript-restore.md#enable-verified-publication).

**Extra directories (optional).** To keep install-local data no other backup
section knows about, list directories under your home directory, separated by
`:`:
```
GENESIS_BACKUP_EXTRA_DIRS=~/.genesis/analytics:~/.genesis/tools/my-tool
GENESIS_BACKUP_EXTRA_EXCLUDES=derived:scratch
```
Each directory becomes one encrypted archive, `extra/<name>.tar.gpg`. It goes to
the off-site tier only, never the git tier. Every run builds these archives from
scratch: a snapshot holds only what that run archived, and nothing is carried
over from an earlier run. Rebuildable caches (`.venv`, `node_modules`,
`__pycache__`, …) are always excluded. For any other Python virtualenv below the
listed directory, whatever it is named (any directory holding `pyvenv.cfg`), only
every absolute symlink in its `bin/` (normally the interpreter links) is left out,
because a restore refuses them. The rest of the venv is kept, and the log names
each link. An absolute link elsewhere in a venv still marks the directory partial.
`GENESIS_BACKUP_EXTRA_EXCLUDES` adds more tar exclude patterns (wildcards
allowed), matched at any depth.

A listed directory is skipped with a warning when it:
- is relative, or outside your home directory;
- is, or runs through, a symlink (list the real directory instead);
- is inside or contains another entry, the backups repo, the backup temp dir, or
  a local off-site root;
- overlaps a path the core backup already restores (for example `~/.genesis`
  itself, or anything inside the repo);
- is missing, or tar cannot read it;
- would be emptied by an exclude pattern;
- could not be extracted by a restore on this machine: restore needs a Python whose
  `tarfile` has the 2025 extraction-filter fixes (CPython 3.12.11 or later, or a
  distribution backport). The machine you restore onto needs one too.

**Linked user configuration in verified mode.** If `~/.genesis/config` is a
symlink, list the actual directory under your home in
`GENESIS_BACKUP_EXTRA_DIRS`. That archive is required for a verified date.
Check the [recovery steps](docs/reference/transcript-restore.md#enable-verified-publication)
before relying on it. Other extra directories remain optional.

A skipped optional directory is simply absent from that snapshot; older snapshots keep it
until retention drops them. None of this fails the backup, but each skip, and
each archive that fails to upload, marks the off-site copy `partial`
(`offsite_confirmed: false`, `extras_complete: false`) and sends the off-site
alert, again whenever the set of missing directories changes. The core snapshot is still marked complete
(`offsite_core_complete: true`), retention still runs, and a later failure of the
core off-site copy still alerts on its own. `scripts/update.sh` reports such an
extras-only gap as `backup:tier2_extras`, distinct from a real off-site failure
(`backup:tier2`). The snapshot's `COMPLETE` marker
lists the extra archives it holds and the listed directories it skipped, so a
restore can tell "none" apart from "could not list them" and can name what a
snapshot is missing; `.extra-manifest` in the backups checkout does the same for a
restore that runs without an off-site pull. Either way, restore only restores
archives that list names: a leftover archive in `extra/` is never restored. Backup
test-extracts each archive the way restore will (file contents left out), so it
knows which members a restore would refuse, such as a symlink that leads outside
the directory or a FIFO. Such a directory is still archived, but recorded as
partial: the off-site copy is reported incomplete and the alert names it. The
status file records each partial directory with its count of refused members by
reason, and the dashboard's backup warning names them to a signed-in operator
(never on the unauthenticated status route). Exclude those members with
`GENESIS_BACKUP_EXTRA_EXCLUDES`. A file that changes while it is being archived (tar exit 1)
is kept but may be torn, and the log says so; stop a writer whose files must be
consistent, or exclude them. Without an off-site tier the archives stay local
only, in the backups checkout, and no off-site alert applies.

`restore.sh` puts each directory back as a whole: it unpacks the archive next to
the destination and renames it into place, so directory permissions and empty
directories come back too. An existing non-empty directory is replaced only with
`--force`, and the old one is kept beside it as `<dir>.pre-restore-<timestamp>`,
never deleted; without `--force` that directory is skipped and recorded as a
failure. Members that use `..`, a special file, or a link pointing outside the
restored directory are refused one by one and the rest restores. A whole archive
is refused when its destination is a symlink, when its path runs through a
symlink that leads outside your home directory, or when it overlaps a core
restore path. Every refusal is recorded. After an off-site pull, restore takes
exactly the archives that snapshot's `COMPLETE` marker lists.

Bootstrap installs the timer's unit files but does **not** enable them —
scheduling a backup that silently leaves your database local-only would give a
false sense of safety. Once `GENESIS_BACKUP_REPO` and
`GENESIS_BACKUP_PASSPHRASE` are set (and Tier 2, if you want off-site copies of
the large payloads), enable it deliberately and verify one run:

```bash
systemctl --user enable --now genesis-backup.timer
systemctl --user start genesis-backup.service   # fire one run now
cat ~/.genesis/backup_status.json               # expect "success":true
```

Every run proves its SQLite copy restores by rebuilding the database from it, in
memory when there is room and on disk otherwise. An on-disk rebuild writes a full
copy of the database in a few minutes, which can stall a shared or spinning disk.
So when memory is short, the scheduled unit (and the dashboard's Run-Now) first
waits for it, re-checking every 10 minutes for up to an hour, and the log says so;
the backup then runs either way. The pre-update backup `update.sh` runs never
waits. The knobs are under "Restore check" in `secrets.env.example`.

The service runs backup.sh at the lowest best-effort I/O priority
(`IOSchedulingClass=best-effort`, `IOSchedulingPriority=7`). The priority is
per process and every tool the script starts inherits it. Only an I/O scheduler
that weighs priority levels (BFQ) can act on it; under `none` or `mq-deadline` the
level within best-effort has no effect. Whether it reaches BFQ when the filesystem sits on
device-mapper volumes (LVM), which have no scheduler of their own, is not
established, so treat any effect on disk contention as unverified. The backup
that `scripts/update.sh` runs before an update calls backup.sh directly, not
through the service, so it keeps normal priority.

The status file is also the machine-readable proof used by `scripts/update.sh`.
Each run records a unique `run_id`, `db_integrity_status`,
`sqlite_backup_verified`, `failure_class`, and `failure_stage`. An update aborts
before pulling code or running migrations unless that exact run proves a healthy
source and a round-trip-verified SQLite artifact. Failures outside SQLite (for
example Qdrant, GitHub push, or an off-site target) do not invalidate that
artifact, so the update may continue, but it prints an untruncated
`BACKUP FAILED — UPDATE CONTINUING IN DEGRADED MODE` banner and records
`backup:<failure_stage>` in update history.

The card vault (`~/.genesis/payment_vault`, if you created one) rides the
encrypted credentials and reports `payment_vault`: `ok`, `absent` (no vault),
`skipped` (not attempted: no passphrase, or the run stopped first), `failed` (no fresh copy written; the previous one is
kept) or `missing` (a backed-up vault is gone). `failed` and `missing` fail the
run (stage `payment_vault`). Restore stages the vault and never places it; see
`docs/reference/recovery-and-portability-workflow.md`.

If SQLite is corrupt, backup preserves the last-known-good artifacts, writes
`~/.genesis/db_quarantine.json`, and stops both long-lived database writers.
New canonical read/write connections and the watchdog honor that quarantine.
Install a verified replacement with `scripts/restore.sh --database-only`; a
healthy replacement inode clears the stale quarantine automatically.

Or manage it from the dashboard **Backup** tab (Settings → Backup): the schedule
toggle + interval (every 3h / 6h / 12h / daily), a **Run Now** button, and both
destinations (GitHub Tier-1 and the off-site Tier-2) with live health. The tab
drives the same `genesis-backup.timer` unit over `systemctl --user` — it does not
use crontab.

> **Migrating from an old crontab-based schedule?** Earlier installs scheduled
> backups with a `crontab` line (`… /scripts/backup.sh …`). The systemd timer and
> a leftover cron line will BOTH fire, running two backups that race on the same
> repo. When you enable the timer, remove any legacy line:
> ```bash
> crontab -l | grep -v 'scripts/backup.sh' | crontab -
> ```

### Backup ↔ restore mutual exclusion

`backup.sh` and `restore.sh` coordinate through a single lock
(`~/.genesis/locks/backup-restore.lock`) so the 6-hourly timer can never
snapshot a database that a restore is mid-way through rebuilding:

- A **backup** that finds the lock held (a restore is running) **skips** that
  run — it logs `SKIPPED: backup-restore lock held …` to the journal and exits
  cleanly. The next scheduled run backs up normally. (The dashboard's Backup
  status keeps showing the prior run until then.)
- An **update-triggered backup** never treats lock contention as a successful
  skip. It writes a `lock_busy` failure for that run and the update aborts.
- A **restore** that finds the lock held (a backup is running) **waits** up to
  `GENESIS_RESTORE_LOCK_WAIT` seconds (default **300**), then aborts naming the
  holder. A first full off-site backup can take longer than 300s, so for an
  unattended disaster-recovery restore during a backup window, raise it:
  ```bash
  GENESIS_RESTORE_LOCK_WAIT=1800 scripts/restore.sh …
  ```

## Verify Installation

```bash
source .venv/bin/activate
ruff check .          # lint
pytest -v             # tests
```

## Troubleshooting

- **Hooks not firing**: Run `python scripts/setup_claude_config.py` and restart CC
- **MCP servers not connecting**: Check `.mcp.json` has correct paths. Regenerate with the setup script.
- **Missing venv**: `python3 -m venv .venv && source .venv/bin/activate && pip install -e .`
- **Services can't find `claude` (nvm users)**: if you change your active Node version under nvm, the systemd units' baked Claude Code path can go stale (`claude: not found` in the service journal is the tell). Repair with `./scripts/bootstrap.sh --force` then `systemctl --user restart genesis-server` (a routine `scripts/update.sh` that pulls new commits also re-renders them). See `docs/reference/cc-compatibility.md`.

## Architecture

See `docs/architecture/` for detailed design documents, or `.claude/docs/architecture-index.md` for a quick reference.
