# Recovery And Portability Workflow

This document is the implementation-side workflow for portability/publicization
work. It is intentionally narrow and does not replace broader architecture
documentation.

## Before Changing Runtime Code

1. Take a VM snapshot or equivalent host-level backup.
2. Run `./scripts/capture_recovery_state.sh`.
3. Record the Genesis and Agent Zero commits being treated as the recovery
   baseline.
4. Confirm whether the Agent Zero tree is dirty before assuming any upstream
   version is compatible.

## Database integrity, quarantine, and backup admission

`scripts/backup.sh` verifies the live SQLite database through
`genesis.db.integrity` before touching the backup clone. There is deliberately
no raw `sqlite3 quick_check` fallback: if the inode-bound checker is unavailable
or the database changes identity throughout the check, integrity is
`indeterminate` and no new backup is admitted. A stable failure writes the
external, mode-0600 `~/.genesis/db_quarantine.json` marker and stops
`genesis-server.service` plus the legacy bridge writer. The marker is external
because a damaged database cannot reliably store its own stop condition.
Only explicit `quick_check` findings or SQLite's `SQLITE_CORRUPT` /
`SQLITE_NOTADB` result families establish corruption. Operational failures such
as lock contention or I/O errors remain indeterminate: backup and update still
fail loudly, but Genesis is not permanently quarantined on that evidence alone.
The same external marker also acts as a non-corruption restart fence when a
restore has installed a candidate whose final verification could not complete;
its `source` records `restore-final-verification-incomplete` for that case.

The encrypted SQL artifact must then decrypt, import into a fresh mode-0600
database, pass full integrity and foreign-key checks, and contain a non-empty
schema. Temporary plaintext, the verification database, and all SQLite sidecars
are trap-cleaned. `backup_status.json` binds the result to a per-run `run_id`
and reports `db_integrity_status`, `sqlite_backup_verified`, `failure_class`,
and `failure_stage`.

`scripts/update.sh` admits only the status written for its exact requested run:

- corrupt, quarantined, indeterminate, stale/malformed status, lock contention,
  or an unverified SQLite artifact aborts before repository or schema changes;
- non-database failures may continue because the verified SQLite recovery point
  exists, but the full backup log and a prominent degraded-mode banner are
  printed, and `backup:<failure_stage>` is persisted in `update_history`;
- the separate pre-migration online snapshot must also pass `quick_check` or the
  update aborts.

Restore acquires locks in the global `update → backup/restore` order. A
database-only recovery is available both as `scripts/restore.sh --database-only`
and `python -m genesis restore --database-only`; the staged replacement is
validated before atomic installation. A healthy replacement inode makes the old
quarantine stale and permits service restart, while the failed original remains
preserved as the pre-restore forensic copy.
When the live database is currently quarantined, database-only recovery may
replace it even if the damaged file has a newer mtime; the newer-destination
guard remains in force for non-quarantined databases.
If restore cannot determine that quarantine state (for example, the integrity
checker cannot start), it aborts instead of treating the database as healthy.

### Restored peer permissions

Full and database-only backup restores disable peer access, clear capability
grants, and renew relationship epochs in the staged database before installation.
Identities and historical records remain; saved jobs and approval consent cannot
be replayed as current authority. Incompatible peer schemas refuse before the
live database is touched. Older databases without peer state remain compatible.
Peer-bearing candidates require SQLite 3.37 or newer to verify that reset targets
are ordinary tables. Reset refuses triggers or foreign-key actions that could
change other rows; the staged transaction rolls back instead of publishing those
effects. Unrelated triggers, foreign keys and full-text tables remain supported.
An owner must explicitly configure peer access and grant capabilities again;
a runtime that started disabled also requires a restart to enable execution.

Update prepares a separate, guarded `.pre-update.peer-restore` candidate before
stopping services or changing code, retaining the original `.pre-update` snapshot.
A rollback restores from the guarded candidate only when the update changed the
database: the candidate and the live database are compared on their schema
(DDL), `user_version` and applied migrations, and any difference, or a
comparison that cannot run, restores it. When nothing differs the database is
kept, with the writes made since the snapshot. Data migrations are not part of
the comparison. The restore itself goes through SQLite's backup API into the
live file, never a file copy: Claude Code MCP servers keep the database open
while services are down, and a copy underneath them leaves a file the restarted
server cannot open for writing. Readers stay attached and see the restored data
on their next transaction; nothing is terminated. It is bounded (600 s,
`GENESIS_UPDATE_DB_RESTORE_TIMEOUT_S`), refuses without enough free disk for a
WAL the size of the database, and a restore stopped before it commits leaves the
live database unchanged. The rollback report says which happened: not restored,
restored, or restored but not verified. An incomplete database rollback does not explicitly restart
services. External watchdog recovery is unchanged.

Update also records the venv's installed packages before it changes anything
(`~/.genesis/update-deps/<rollback tag>.json`, written only when the venv imports
Genesis), with a copy of the helper scripts the restore runs beside it
(`<rollback tag>.lib/`), since by then the checkout is back at the old tag. A rollback restores exactly that set: it removes what the update
added, reinstalls the recorded versions without resolving, repairs any package
whose files the removals deleted, and succeeds only when the installed set
matches the record and Genesis imports. The checkout's own editable install is
recorded by name only and re-pointed at the rolled-back checkout, never pinned
to a version. Without a record it falls back to reinstalling the old checkout,
which must then also import. A version no longer in the package index or pip's
cache cannot be restored offline: the rollback reports itself incomplete, keeps
the record (`disk_hygiene.sh` removes it after 30 days) and re-resolves the old
version ranges as salvage, so the restarted services get the best set
available. The restore waits at most 600 s for a browser provisioning run's
lock, since the services are stopped meanwhile. A `--post-merge` run keeps the
record the conflicted run took before its merge.

Guardian whole-container snapshot rollback is different: its existing second
approval prompt warns that saved peer permissions, jobs and consent return.
Approving that specific action explicitly reauthorizes the saved peers. Both
existing approval gates still apply; failed prompt delivery or denial cannot
authorize rollback.

### Restore preconditions and the holder scan

Database-only recovery refuses unless it can establish that no process still
holds the database. Before replacing anything, `restore.sh` scans
`/proc/<pid>/fd` for open handles on exactly the live database artifacts —
the main file, `-wal`, `-shm`, and `-journal`, matched by their **resolved**
path and including their unlinked-but-still-open `` (deleted)`` forms. A handle on this
script's own `.pre-restore.<epoch>` safety copies does not refuse a restore.

That scan needs visibility the invoking uid may not have: an unreadable
`/proc/<pid>/fd` entry is an **unknown** holder, not an absent one, so the scan
borrows authority — as uid 0, or via non-interactive `sudo` when available.
With neither, the restore **refuses** rather than assuming no holder exists.
Grant non-interactive `sudo` for the scan, run as root, or establish a verified
offline boundary and declare it (below). The privileged scan is invoked as a
`sh -c 'find /proc/[0-9]*/fd ...'` wrapper (the PID glob must expand inside the
privileged shell), so a least-privilege sudoers rule must permit that `sh`
invocation — there is no `sudo true` capability probe, and a rule granting
exactly the scan command is sufficient.

`GENESIS_RESTORE_HOLDER_SCAN` selects the mode:

| value | behaviour |
|---|---|
| `auto` (default) | uid 0, else `sudo -n`, else refuse |
| `plain` | unprivileged scan; refuses when the scan reports an error, and refuses outright where procfs is mounted with any enabled `hidepid` value (numeric or symbolic — anything not `0`/`off`) |
| `sudo` | require `sudo -n`; refuse if unavailable |
| `none` | **skip the scan entirely** — see the warning below |

> **`none` removes the only holder check on this path.** It does not bypass the
> quarantine marker, the staged-candidate validation, or the post-install
> verification — but it *does* drop the check that no process holds the database
> while it is replaced. Use it only when exclusion is established by other means,
> such as a verified offline boundary; it exists so an operator who genuinely has
> that boundary can proceed deliberately rather than being refused. It is not a
> convenience switch for a busy machine.

The scan is a **supplementary guard, never exclusion**: it cannot by itself
prevent a holder appearing between inspection and replacement. Exclusion comes
from whatever keeps holders out — not from this scan.

Script-side hooks and workers (the audit trail, edit sensor, precompact,
procedure advisor, proactive memory, session context/heartbeat/alerts, repo
pulse, snapshot GC) consult a shared admission check before opening the
database (`genesis.db.admission.database_is_fenced`), and every connection
factory in `genesis.db.connection` asserts it at open time. While the database
is quarantined they silently skip it and resume on their own once the
quarantine clears. The check fails closed: if state cannot be established, the
opener skips.

Scope this precisely, because the useful question during a recovery is what is
NOT covered. The check binds the enumerated automatic openers under `scripts/`
and the connection factories. It does **not** yet bind every opener in
`src/genesis/` — several modules open the database directly rather than through
a factory, and the inventory test that would catch them does not reach read-only
opens. Treat the fence as removing the hook-writer class that drove the
2026-09-18 recurrence, not as proof that nothing can touch the file. Exclusion
during a replacement still comes from stopping the services that hold it.


## During Migration Work

1. Keep Genesis changes on a dedicated hardening branch.
2. Keep Agent Zero changes on a separate branch if AZ edits are required.
3. Prefer parameterization over removal for path and service assumptions.
4. Use `GENESIS_ENABLE_OLLAMA=false` when validating the cloud-first path.
5. Run `./scripts/check_portability.sh` before claiming the branch is portable.

## Release Validation

The public repo (`GENesis-AGI`) is the primary repo, so there is no separate
"strip and stage" step. Leak protection is enforced on every PR by the
`leak-detector` job in `.github/workflows/ci.yml` (detect-secrets + gitleaks
with the repo's `.gitleaks.toml` PII/infrastructure rules + portability
+ email scans), and on every push to any non-main branch by
`.github/workflows/branch-leak-scan.yml`, so a branch is scanned the moment it
is published, PR or not. Both run the same steps from `scripts/ci/leak_scan.sh`.

Releases are cut on a **release branch**, never on `main` — the pre-commit hook
rejects direct commits there and branch discipline requires a PR, so the fold
gets its own branch like any other change:

1. **Branch.** `git checkout -b chore/release-vX.Y`.
2. **Assemble the changelog.** Run `scripts/assemble_changelog.py`. It folds
   every `changelog.d/` fragment into the `[Unreleased]` section and deletes
   the fragments. Skipping this ships a release whose notes are missing every
   entry merged since the last tag — silently, because the section still reads
   as complete. `--dry-run` prints the result without touching anything.
3. **Close the section.** Rename `## [Unreleased]` to `## [vX.Y] - YYYY-MM-DD`
   and add a fresh empty `## [Unreleased]` above it. A tag does not rewrite
   `CHANGELOG.md`, so without this there is no section named after the version
   for step 6 to publish from. Read the section while you are in it — see the
   `union` caveats below.
4. **PR and merge.** This is the one PR that may edit `CHANGELOG.md`: its diff
   there is produced by the assembler and the rename, not hand-written. The
   fragment-validation CI job recognises the pairing — a fragment may only
   disappear in a change whose `CHANGELOG.md` diff actually contains its entry.

   **Merge this last, and if anything else landed while it was open: merge the
   latest `main` into the release branch, re-run step 2, then MOVE the newly
   folded entries out of `[Unreleased]` into the existing `[vX.Y]` section.**
   All three, in that order — each alone is insufficient. Re-running the
   assembler on a stale release branch reassembles the same old tree, because
   the newly merged fragment only exists on `main`, and its arrival there does
   not conflict with this branch's deletions, so nothing forces the sync. And
   re-running step 2 alone is not enough either: the assembler always targets
   `## [Unreleased]`, which step 3 re-created empty above the version section —
   so the late entry folds under the NEXT release while `[vX.Y]` stays
   incomplete, and CI cannot see it because the entry did arrive in the
   changelog, just under the wrong heading. Do NOT run step 3's rename a second
   time — a `[vX.Y]` heading already exists, and renaming the repopulated
   `[Unreleased]` would create a duplicate; moving the entries is the whole
   fix. Other PRs keep merging while the release PR sits in review; git
   carries their fragments forward without touching the version section you
   already generated. Nothing is lost — but misfiled is invisible to every
   check, so: sync, reassemble, move, then merge is what makes the section
   match the tag.
5. **Tag** `vX.Y` on `main` once that PR has merged.
6. **Publish** the GitHub Release from the matching `CHANGELOG.md` section.

**Read the section before you publish it.** `CHANGELOG.md` merges with git's
`union` driver (see `.gitattributes`), which resolves same-position insertions
without a conflict when merging **locally**. GitHub ignores repository
`.gitattributes` server-side, so a PR colliding on this file still shows as
conflicting there and still has to have the base branch merged in locally.
The tradeoff lands hardest here: union cannot express a *move* or a *removal*,
so a release cut, which moves entries beneath a new version heading, can absorb
another branch's later bullet into the section you are about to publish, and can
restore an entry someone pruned. It does this with a zero exit code and no
conflict to stop you. Union also makes no promise about ordering ("tends to
leave the added lines in the resulting file in random order" —
`gitattributes(5)`), so entries may need re-sorting.

The release cut is the most exposed operation but not the only one: union merges
lines, not records, so two entries sharing an identical aligned line can collapse
into one even when both branches only added. Measured at 0 of the 18 real
colliding PRs — it needs identical lines, and entries here are long distinctive
prose — but it is why the check is **confirm every bullet is intact**, not merely
"confirm nothing is missing". Diff the version section against the tag's commit
range and read it.

## Current Recovery Anchors

- Genesis repo state is preserved by git plus captured diffs/untracked-file
  lists from `capture_recovery_state.sh`.
- Agent Zero compatibility must be evaluated against the exact local fork state,
  not a generic upstream release assumption.

## Container-Loss Recovery — Credentials (host-side mirror)

If the whole container is destroyed, its live credentials **and** the Tier-1
backup clone (which lives inside the container filesystem) are gone with it, and
the off-site Tier-2 copy needs the very git/GitHub credentials it would restore.
To survive this, the container mirrors its **already-encrypted** credential
bundle to the guardian shared mount every awareness cycle, and the guardian
keeps a second, host-only copy the container can never reach:

| Layer | Location | Survives container loss? |
|---|---|---|
| Live creds | container `~` | No |
| Tier-1 clone | container `~/backups/genesis-backups/` | No |
| **Shared-mount mirror** | host `…/genesis-guardian/shared/guardian/creds-mirror/` | Yes |
| **Guardian archive** | host `…/genesis-guardian/creds-archive/` | Yes (container cannot write it) |
| Passphrase escrow | host `…/shared/guardian/backup_passphrase.env` (+ archive copy) | Yes |
| Tier-2 off-site | remote backend | Yes (but needs network + creds) |

The mirror/archive carry only GPG-encrypted `*.gpg` files; the decryption
passphrase is escrowed separately. The guardian **refuses to overwrite the
archive from an empty or incomplete mirror**, so a container-side zeroing event
can never propagate into the last-line copy.

GPG's `--passphrase-fd` reads only the first line, so backup and decryption
reject embedded LF; the guardian's byte-oriented decryption also rejects NUL.
Existing single-line keys retain their spaces, quotes, carriage returns and
Unicode bytes. Missing-key handling remains the caller's existing policy.

When the dashboard rotates the backup passphrase, it stages the previous key
in a separate private Guardian escrow file before updating the live setting.
It escrows the new key before releasing the backup lock. If saving the new key
to recovery escrow fails, resubmit the same passphrase in the dashboard to
complete the write. Backup pauses a pending rotation if the live key is missing
or the configured recovery escrow has a different key. If you manage a custom
`GENESIS_PASSPHRASE_ESCROW` file, update it to the new key before resuming backup.
Backup verifies or re-encrypts retained ciphertext even when the original file
is gone. It reuses
verification for unchanged files on later runs. An incomplete generation
keeps the previous key staged and withholds publication of the mixed archive.
Retirement follows successful publication. If Guardian is configured, the
rotation remains pending until its mirror matches the current ciphertext and
the host confirms its archive. The next backup checks that confirmation before
it regenerates ciphertext. The previous key remains staged while Guardian
credential monitoring or the shared mount is unavailable. Guardian verifies mirrored
ciphertext and re-encrypts files held only in its host archive before advancing
the archive escrow. Both keys remain available during an interrupted archive
update. The restore script and Guardian can use the staged key when current-key
authentication fails. Keep the previous key separately for historical dated
snapshots.

After an interrupted change, the next backup can clear a redundant stage
when the same settings file that started the rotation and the active escrow
both still contain the old passphrase. Genesis checks both under the backup
and mirror locks. A stage without that evidence stays available for recovery.

Encrypted backup readers share the standalone `guardian/cred_integrity.py`
decryption boundary, which also runs under system Python during credential
recovery. A `.gpg` suffix or successful GPG exit alone is insufficient: readers
require a single integrity-protected message successfully decrypted using the
supplied passphrase. Unencrypted literal/signed packets, public-key fallback,
unprotected encryption, damaged trailers, and incomplete decryption are rejected.
Protected MDC and AEAD messages remain supported. File restores publish a private
staged result only after authentication, preserving an existing destination on
decryption failure. Historical unencrypted `.gpg` files are reported incomplete;
the explicitly supported legacy plaintext forms remain separate.

Standalone recovery needs the trusted checkout's
`src/genesis/guardian/cred_integrity.py` alongside the scripts; it needs no
installed Genesis package or working virtual environment. The same helper
reads the pending rotation escrow during standalone recovery. A minimal copied
transcript-recovery bundle must preserve that file's checkout-relative path
alongside `scripts/lib/transcript_archive.py`, plus the trusted catalog validator
when restoring catalog-bearing analytics archives. Missing decoder code fails
closed; copying only the archive script is insufficient for encrypted recovery.

Secret-file syntax uses ASCII whitespace outside quotes. The Bash loader uses
literal ASCII trim patterns and runs its `sed` parser under `LC_ALL=C`; guardian
readers split on LF and trim ASCII whitespace. Unicode spaces and separators
remain value bytes. Ordinary `LC_ALL` records still export to the caller, but
cannot change later syntax parsing. This candidate has passed disposable
locale/byte checks; final regression and recovery tests remain required.

**Rebuild runbook (no network required):**

1. Create a fresh container and re-attach the `guardian-shared` incus disk device
   (host source `…/genesis-guardian/shared`), so the mirror + escrow are visible
   at `~/.genesis/shared/guardian/`.
2. Run `scripts/restore.sh`. When the Tier-1 clone payload is absent it
   automatically falls back to the mirror (or, for a host-side run, the
   `creds-archive/`), and reads the escrowed passphrase — no env var needed.
   Override the source explicitly with `GENESIS_CREDS_MIRROR=<dir>` if desired.
3. Credentials are **staged** to `~/.genesis/restore-creds/` (0700), never
   auto-placed. Move each into position (backup.sh §8 is the list):

   | Staged as | Place at |
   |---|---|
   | `ssh/*` | `~/.ssh/` |
   | `gh_hosts.yml` | `~/.config/gh/hosts.yml` |
   | `claude_credentials.json` | `~/.claude/.credentials.json` |
   | `claude.json` | `~/.claude.json` |
   | `claude_settings.json` | `~/.claude/settings.json` |
   | `guardian_remote.yaml` | `~/.genesis/guardian_remote.yaml` |
   | `genesis.yaml` | `~/.genesis/config/genesis.yaml` |
   | `release-fingerprints.txt` | `~/.genesis/release-fingerprints.txt` |
   | `payment_vault/` | `~/.genesis/payment_vault/` (see below) |

   `secrets.env` is not staged: restore §7 writes it to `~/genesis/secrets.env`.
4. The guardian control-plane key (`genesis_guardian_ed25519`) is in the bundle,
   so the container↔host gateway is restored in the same step.

**The card vault** (`identity.age`, `recipient.txt`, `cards.db`) is backed up as
one archive: `cards.db` through SQLite's online backup, the three files in one tar,
GPG-encrypted as `creds/payment_vault.tar.gpg` and renamed into place only when
the set passes the same check restore runs. One file means git, the off-site
upload, the host mirror and the restore pull can never hold two files from
different backups. Restore uses the archive only when it comes from the off-site
snapshot it selected (or from Tier-1 when it selected none), refuses an archive
whose members are not exactly the three regular files, and checks the set:
`cards.db` integrity, its format version and card table, and the shape of both key
files. A refused or failing archive is a restore warning, so restore exits
non-zero, and it leaves no decrypted copy behind. The checked set is staged fresh;
an earlier staged copy is moved aside to `payment_vault.pre-restore-<time>.<pid>`.
It is never placed automatically: placing it over a live vault would bring back
retired cards or replace a newer key. Placement, on a box with no vault:

1. confirm `~/.genesis/payment_vault` does not exist;
2. `systemctl --user stop genesis-server`;
3. `mv -T ~/.genesis/restore-creds/payment_vault ~/.genesis/payment_vault`;
4. start the server and run `python -m genesis vault status`: "key loaded"
   proves the key and the cards match. An archive made before the vault's
   migration holds the sealed `identity.age`; such a vault asks for `python -m
   genesis vault migrate` once, with the old vault passphrase (keep it while such
   archives exist).

Backup states (`payment_vault` in `backup_status.json`): `ok`; `absent` (no
vault); `skipped` (not attempted: no backup passphrase, or the run stopped first); `failed` (the vault exists but no fresh
archive was written; the earlier one is kept, since an older vault beats none); and
`missing` (an earlier archive exists but the vault is gone). `failed` and `missing`
fail the run and send the backup-failed alert on every run until fixed. To retire
a vault on purpose, remove its archive from the backups repo:
`git -C ~/backups/genesis-backups rm creds/payment_vault.tar.gpg`, then commit. A box
just restored from a backup that holds a vault is in the `missing` state too, so
its backups fail until the staged vault is placed or retired.

Every version stays in the backups repo's git history. The host mirror holds the
current archive, and the host archive keeps the newest copy of each file name and
never deletes one, so a retired vault's last archive stays on the host; a restore
that falls back to it says so, because it may be a vault since retired. Both sit next to the
escrowed backup passphrase. The vault has no passphrase of its own any more
(owner ruling a4a95392), so its archive is NOT mirrored to the host
(`credential_bridge._is_vault_archive`): it lives only in the backup repo and
the off-site snapshots, gpg-encrypted. After a host-only restore there is no
vault to stage: add the card again with `python -m genesis vault add`. Copies
the host mirror and archive took before this change hold the key still sealed
under the old vault passphrase. The mirror fallback is all-or-nothing: when the Tier-1 clone has
any credential payload, restore reads the clone alone, which is the newer copy.

The guardian also emits a WARNING if the mirror goes stale (its newest
credential older than `cred_integrity.mirror_stale_hours`, default 48h) — an
early signal that backups have stopped landing and a container loss would not be
recoverable from the host.

## Host CC Authentication (Guardian Recovery Brain)

The host Guardian's autonomous diagnosis uses `claude -p` (the "recovery
brain"), authenticated at install by a one-time `claude login`. That login has
no refresh, so if it dies the brain silently goes dark — discovered only
mid-incident.

Three mechanisms make this observable and survivable without host access:

1. **Auth-health signal.** The gateway `version` verb reports `cc_logged_in`
   (a 1h-cached `claude auth status` probe), `cc_token_present`, and
   `cc_token_age_days`. The container-side `GuardianWatchdog._check_cc_auth`
   reconciler alerts (Telegram) when the login is dead with no usable fallback
   (after a 3-tick threshold), and warns ~30 days before a synced fallback
   token expires. No token material or account identity ever crosses the wire —
   only booleans and an age.

2. **Daily auth canary.** Once a day, on a healthy tick, the host Guardian makes
   one minimal real `claude -p` call through the same credential path its
   diagnosis uses (`guardian/cc_canary.py`), and pages once with Claude Code's own
   reason if it fails. The `version` fields above say only that a token exists and
   how old it is; this says whether the brain can actually authenticate.

3. **Fallback setup-token (optional, lazy).** Mint a 1-year token from ANY
   machine with `claude setup-token` and give it to `scripts/store_cc_token.sh`
   in the container — pipe it on stdin, or (the interactive `setup-token` makes
   piping awkward) write it to a file and pass `--file /path/to/token`, never a
   bare argument. Create that file `0600` — e.g. `(umask 077; claude setup-token
   > tok)` — and `rm` it after storing; it holds the raw token in plaintext (the
   script warns if the source is group/other-readable). The credential-bridge awareness tick
   syncs it to the host shared mount
   (`~/.local/state/genesis-guardian/shared/guardian/cc_oauth_token.env`). It is
   a **shared fallback** read by several consumers, each of which injects it via
   `CLAUDE_CODE_OAUTH_TOKEN` **only** when its own login is confirmed dead, with
   one exception: the **host** Guardian recovery brain (`diagnosis.py`) injects it
   unless a pre-flight `claude auth status` CONFIRMS its login works, so a probe
   that times out or answers unclearly (as after a host reboot) still gets a
   usable credential. The other consumers are the **container's own** CC sessions
   (`cc/login_health.py`, wired at `cc/invoker.py`) and **interactive slots**
   (`cc/login_gate.py`, wired at `scripts/cc-slot.sh`). A healthy login is never
   overridden — except the interactive-slot `GENESIS_CC_SLOT_OAUTH=always` lever,
   which deliberately injects over a live login (losing Remote Control / claude.ai
   connectors until it is set back to `conditional` and the slot restarts). Remove
   it with `scripts/store_cc_token.sh --remove`. The
   authoritative consumer list is CI-enforced in
   `docs/architecture/shared-artifacts.md`.

   The token lives in a **dedicated** file, never `secrets.env` (which is
   `load_dotenv`'d with `override=True` and would *unconditionally* set
   `CLAUDE_CODE_OAUTH_TOKEN` for every process that loads it, hijacking a
   *healthy* container login; the dedicated file is injected conditionally
   instead). It is a subscription-OAuth token, **not** an `ANTHROPIC_API_KEY` —
   the no-API-key posture is unchanged.

You can mint the token proactively at install, or defer it entirely: the first
auth-health alert is the cue, and the response becomes "mint + store from
anywhere" instead of "SSH to the host and re-run `claude login`."

## Git-Metadata Corruption Recovery (`scripts/git_repair.py`)

A storage fault (the 2026-07-03 thin-pool outage) can leave the repo's *own*
git metadata silently corrupt: an ext4 `data=ordered` journal replay preserves
file **structure** while zeroing **unflushed data blocks**, so `.git/config`,
`packed-refs`, and any loose objects being written read back as NUL — with **no
git-level error**. This silently disables the guardian's `REVERT_CODE` recovery
lever (it needs healthy local git). The F.1 detectors
(`genesis.observability.git_health` on the container tick + the guardian's
`git_watch` live probe) surface it and both alerts say **"run
`scripts/git_repair.py`."** This is that tool.

**Properties.** Stdlib-only, targets **system `python3`** (survives a broken
venv), **dry-run by default** — `--apply` gates every mutation. It never touches
the working tree or index in the automated rungs, and it **never swaps `.git`
automatically** (the last resort only prints steps for a human).

```bash
# 1. See what's wrong + what it WOULD do — mutates nothing:
python3 scripts/git_repair.py
# 2. Repair (captures a recovery baseline first, then walks the ladder):
python3 scripts/git_repair.py --apply
# 3. If a-d cannot fix it, enable the guided last-resort re-clone (prints the
#    .git-swap steps for you to run by hand; still never swaps automatically):
python3 scripts/git_repair.py --apply --allow-reclone
# Override the origin URL when .git/config is unrecoverable:
python3 scripts/git_repair.py --apply --remote-url https://github.com/<owner>/<repo>.git
```

**Repair ladder** (re-diagnoses after each rung; stops when `fsck --full` is
clean): (a) regenerate `.git/config` + a zeroed `.git/HEAD` from a template
(origin URL resolved from existing config → `--remote-url` → `GENESIS_REPO_URL`
→ the capture — never from a backup, which is circular); (b) **move** corrupt
loose objects to `.git/RECOVERY-corrupt-objects/<ts>/` (they are mode 0444 — the
tool moves, never overwrites); (c) `git fetch --refetch origin` (a *plain* fetch
does **not** backfill a quarantined object — only `--refetch` does) + reflog tip
repair; (d) `git repack -a -d` (only once the store is complete — repack
hard-fails on a missing reachable object); (e) guided re-clone.

**Re-clone caveat (the last resort).** Swapping `.git` orphans **every linked
worktree** — their gitdir pointers reference `<main>/.git/worktrees/<name>`,
which the fresh `.git` does not contain. The tool therefore refuses to swap
automatically: with `--allow-reclone` it clones + `fsck`-verifies a fresh copy,
enumerates the linked worktrees at risk, and prints the exact `mv`/`git reset
--mixed HEAD`/`git worktree prune`+re-add steps for you to run after review. Your
working tree is preserved (the swap + `git reset --mixed HEAD` leaves tracked
edits and untracked files byte-identical); the old database is set aside as
`.git-broken-<ts>` (moved *outside* the repo) so nothing is destroyed.

Exit codes: `0` healthy · `1` residual issues remain (escalate) · `2` aborted
(no writable capture, or no origin URL resolvable for a config restore).

## Durable Alert Queue (F.3)

Alerts used to die silently when their transport was down: the host
`AlertDispatcher` logged to journald and returned False, and
`scripts/backup.sh`'s `_send_telegram` dropped the message if `curl` failed.
F.3 adds a **store-and-forward queue** so an alert raised while Telegram is
unreachable is persisted and delivered on the next drain.

**Per-side topology — each side drains its OWN queue** (never a shared mount,
which would invert reliability and race on delivery):

| Side | Queue dir | Enqueue | Drain |
|---|---|---|---|
| Host guardian | `<state_path>/alerts/queue/` | `AlertDispatcher.send` when ALL channels fail | top of `run_check` (the 30s tick) |
| Container | `~/.genesis/alerts/queue/` | shell (`scripts/lib/alert_queue.sh`) + any Python caller | awareness tick (`runtime/init/alert_drain.py`) |

The queue (`genesis.guardian.alert.queue`) is one schema-v1 JSON file per alert
(`{schema, ts, severity, source, title, body, dedupe_key, meta}`), written
atomically at 0600. It is deliberately dependency-free so shell scripts write the
same format via `queue_alert <severity> <source> <title> <body> [dedupe]`. The
container queue lives in a `queue/` **subdir** so it never collides with
`tmp_watchgod`'s `tmp_warning` / `tmp_emergency` flag files in
`~/.genesis/alerts/`.

**Delivery contract.** `drain(root, send)` calls `send(entry)` oldest-first:
`True` = terminal (delivered OR intentionally deduped → unlink); `False` =
transient failure (channel still down → keep the entry and stop the batch, retry
next tick). The container drainer maps the outreach result: `DELIVERED`/
`REJECTED` → terminal (a `REJECTED` dedup is redundant, not a failure to retry —
treating it otherwise would wedge the entry forever); `FAILED`/`HELD`/`PENDING`
→ keep. `prune()` bounds the queue (200 files / 14 days).

**A file no reader can use is quarantined, never read.** `list_queued` checks every
file with `v1_entry_problem`: `schema` is the int 1, `ts` a finite number (not a
bool), `title`/`body`/`severity`/`source` strings, at least one of `title`/`body`
non-empty, `dedupe_key` a string or null, `meta` an object, null or absent, and its
`likely_cause`/`proposed_action`/`approval_url` strings or null. A file that fails
is renamed `<name>.corrupt` with a WARNING naming the field (a file that cannot be
read at the moment, say a permission or I/O error, is kept for the next pass), so drain, prune and
the enqueue-time dedupe scan all see only usable entries. (Before this check, one
file with a non-numeric `ts` made every drain raise and every prune fail, and every
keyed Python `enqueue_alert` returned False: the queue stopped draining, the file
was never pruned, and keyed Python alerts were dropped while it sat there.) `prune()` deletes `*.corrupt` files older than 14 days. The shell writer's
dedupe scan applies the same check, so a same-key file the drainer would
quarantine never suppresses a new alert.

**What pages vs. what stays quiet.** `tmp_watchgod` pages only the **emergency
(red)** tier, transition-only (once per red episode, gated on the shared
`tmp_emergency` flag). The **warning (orange)** tier stays dashboard-only — it is
already surfaced via `~/.genesis/watchgod_state.json` →
`service_status.collect_cc_tmp_usage()` → the dashboard `cc_tmp` tile — so it
never touches the queue. `backup.sh` failures page (a backup that did not run is
an emergency).

## Offline Repo Bundle (F.4)

`REVERT_CODE` needs a healthy local `.git`; snapshot rollback needs a healthy
pool; `claude -p` and a GitHub re-clone need the network. The thin-pool outage
could have taken all of those at once. F.4 adds the **offline lifeline**: a
verified `git bundle` of the main repo, kept on the host outside the container's
blast radius, so the repo can be re-cloned with zero network from a snapshot of
its own history.

**Per-side topology.**

| Side | What runs | Where |
|---|---|---|
| Container | `guardian/repo_bundle.py` — daily publish (awareness tick, monotonic-guard) | writes `~/.genesis/shared/guardian/repo-bundle/genesis-<head>.bundle` + `BUNDLE_STAMP` |
| Host guardian | `guardian/bundle_watch.py` — archive + freshness (`run_check` tick) | copies newest bundle → host-only `<state_path>/repo-archive/` (keep 3), WARNs when stale |

**Publish is gated twice.** It runs only when `git_health.check_git_cheap` reports
the repo healthy (never overwrite the last good bundle with an attempt from a
degraded repo — run `scripts/git_repair.py` first) and only ships a bundle that
passes `git bundle verify`. When `HEAD` is unchanged since the last publish it
rewrites just the tiny stamp's `last_verified_at` (not the bundle), so a
quiet-commit period stays "fresh". Freshness alerts key on `last_verified_at`, so
a stale WARN means the awareness loop is not publishing OR the repo has been
unhealthy for `stale_days` (3) — the latter complements `git_watch`'s direct
corruption alert.

**On-demand:** `python -m genesis.guardian.repo_bundle --force` (bypasses the
HEAD-unchanged skip; the health + verify gates still apply). **Inspect from the
container:** the read-only `bundle-status` gateway verb
(`GuardianRemote.bundle_status()`) lists the archived bundles + newest stamp.

**Rebuilding the repo from the host bundle** (on the host, if the container's git
is unrecoverable):

```bash
# 1. Find the newest archived bundle:
ls -t <state_path>/repo-archive/genesis-*.bundle | head -1
# 2. Verify then clone it (no network needed):
git bundle verify <bundle>
git clone <bundle> genesis-recovered
# 3. Re-point origin at the real remote to resume fetch/push:
cd genesis-recovered
git remote set-url origin <your public GENesis-AGI URL>
```

The clone checks out the exact `HEAD` the bundle captured (`--all` records HEAD +
every branch/tag), so the working tree matches the container at publish time.

## cc-tmp Blast-Radius Volume (`scripts/lib/cc_tmp_volume.sh`)

`~/.genesis/cc-tmp` is the TMPDIR for every Claude Code session and for
genesis-server. On a shared rootfs it is a two-way hazard: a runaway temp write
can fill the container root (killing every CC session), and unrelated rootfs
growth can starve cc-tmp below the watchdog's ~150 MiB sacred-ground floor. The
split moves cc-tmp onto a dedicated, size-capped incus custom storage volume so
neither can happen.

**Pool requirement.** The isolation and the size cap only hold on a
block/CoW-backed pool (lvm/zfs/btrfs/ceph) — the default install uses LVM-thin.
On a `dir`-backed pool the custom volume shares the container root's filesystem
and `size=` is not enforced without fs-level project quotas, so the guarantee
would be cosmetic; `cc_tmp_volume_apply` detects this and skips with a note
rather than reporting a false isolation.

**Topology.** A thin custom volume in the container's own pool
(`<container>-cc-tmp`), attached as a disk device named `cc-tmp` mounted at
`~/.genesis/cc-tmp`, made writable by the container user via a `chown` from
container-root (no `security.shifted` — a fresh volume mounts owned by
container-root, and chown maps to the correct unprivileged host uid). Root's
`limits.read`/`limits.write` IO caps are mirrored onto the device (they take
effect only where the storage pool sits on a physical block device; the
infrastructure posture check reports which). Size defaults
to 2 GiB (`CCTMPVOL_SIZE_GIB`).

**How installs get it.** Fresh installs: `scripts/host-setup.sh` applies it at
container creation. Existing installs: the guardian gateway `redeploy` verb runs
`cc_tmp_volume_apply` on every update — but it **skips while a CC session is
live** (attaching over cc-tmp would shadow that session's open temp files), so
an always-busy install converges on a later quiet window. To apply immediately,
during a quiet moment (no `claude` processes) run on the host:
`bash -c '. <install-dir>/scripts/lib/cc_tmp_volume.sh && cc_tmp_volume_apply'`,
then inside the container `systemctl --user restart genesis-server` to drop any
shadowed temp fds.

**Monitoring.** The infra-profile `storage` section carries an effective-state
`cc_tmp_isolated` fact; the awareness posture check raises a standing
`cc_tmp_shared_fs` alert on any lxc install where it is still `false` (gated on
`virt.container == "lxc"` — never nags a non-container topology). The watchgod
state file gains `fs_free_mb`/`fs_total_mb` describing the volume's headroom.
Pool-level exhaustion is already covered by the guardian's `measure_storage_pool`
tiers (a thin volume counts toward the pool's `data%`).

**Snapshots.** incus container snapshots do NOT include custom volumes — so the
guardian healthy-snapshot rollback lifeline never churns scratch data (desirable
for temp). The volume is disposable: `cc_tmp_volume_remove` (host-side, during a
quiet window) detaches and deletes it, reverting cc-tmp to the rootfs.

**Rollback.** `bash -c '. <install-dir>/scripts/lib/cc_tmp_volume.sh && cc_tmp_volume_remove'`.

**Seams** (defaults work on any single-container install; override only for
non-standard topologies): `CCTMPVOL_SIZE_GIB` (2), `CCTMPVOL_CONTAINER` (resolved
from guardian.yaml, else `genesis`), `CCTMPVOL_POOL` (root device's pool),
`CCTMPVOL_VOLUME_NAME` (`<container>-cc-tmp`), `CCTMPVOL_USER` (`ubuntu`),
`CCTMPVOL_DISABLE` (opt out).

Pooled transcript recovery over SMB uses the same temporary credential file for
snapshot selection, manifest/object downloads and later extra payloads. Restore
loads library definitions before creating that credential lease; function-return
cleanup retires it when the pull returns; the script EXIT handler provides a
fallback for early exit. An existing status-write failure can interrupt that EXIT
handler before credential cleanup, so that fallback is not unconditional.
