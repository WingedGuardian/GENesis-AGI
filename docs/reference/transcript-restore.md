# Snapshot-bound transcript restore

`python -m genesis restore` selects the latest complete off-site snapshot and
pins that selection across retries. To recover an older date, run
`python -m genesis restore --snapshot 20260615T180000Z` with that snapshot's
UTC stamp. If `GENESIS_BACKUP_NAS_HOST` is set, the request uses that host.
A missing or incomplete requested date fails. Use `--refresh-snapshot` with
`--snapshot` to change an existing pin, or use `--refresh-snapshot` alone to
select the latest complete date. Changing the backend also requires refresh.
An explicit-date dry run previews the selection without pinning it or
downloading its payloads.

An existing `--from` directory takes precedence over off-site flags for full,
database-only and dry-run recovery. An empty directory fails. When combined
with `--snapshot`, `--from` requires an existing local directory. Failed
inventory or transfer leaves recovery incomplete and preserves the selected date.

Hook merge-override audit records are a separate, self-contained Tier-1 source.
Off-site recovery uses them only from the recognized backup repository, logs
their separate provenance and adds missing records without overwriting live
ones, including under `--force`. Other state remains bound to the selected
snapshot; audit-looking files in an unrecognized ambient directory are ignored.
Unpublished selection staging is removed on ordinary exceptions. Published
workspaces survive later failures for retry; interrupted-process cleanup remains
part of selection recovery. Every pointer and workspace read validates the
supported version and the backend/snapshot identity encoded by its directory.
Component records must contain a supported state and an explicit mapping of
safe payload basenames; missing entries cannot stand for an empty inventory.
Invalid metadata is refused before cached bytes or inventory can authorize a
restore, including refresh and direct helper commands. Inactive, validated
workspaces are renamed to private `.retired-<selection-id>` tombstones and the
rename is fenced before deletion. A retry resumes partial tombstone deletion
without requiring metadata that deletion may already have removed; cleanup
failure retains the newly published active selection and reports failure.
An older unmarked partial directory without valid metadata is retained and
refused; it is not automatically treated as a tool-owned tombstone. If optional extra-directory separation from core
paths cannot be inspected, backup skips that extra and reports the existing
extras gap while continuing the core backup.

The reader supports explicitly recognized legacy plaintext transcripts,
legacy encrypted transcripts and v2 encrypted archives. All `.gpg` payloads use
the shared authenticated backup decoder. Unencrypted packets disguised as
`.gpg`, failed passphrase decryption and damaged integrity are rejected before
files replace their destinations. Pool manifests are authenticated on each
invocation; ciphertext objects are checked against the selected manifest's
digest and size before reuse. Missing or corrupt objects are fetched atomically.

Archives targeting the same path collapse automatically when all decoded
transcript bytes match. When a matching v2 capture is eligible, restore uses
its authenticated source timestamp to decide whether to replace an existing
file. A flat archive and a v2 archive can still restore independently when
they target different paths.

Where legacy and v2 captures for the same path contain different bytes, choose explicitly with
the repeatable
`--transcript-preference RELATIVE_PATH=legacy|legacy-plain|legacy-encrypted|v2`
option in either entry point. Differing legacy encodings require
`legacy-plain` or `legacy-encrypted`; the existing `legacy` family choice
alone does not choose between different bytes.
All supplied candidates are still validated, so an invalid unchosen copy keeps
the restore incomplete. Explicit encoding choice does not imply `--force`.
For a project name beginning with `-`, pass the Python CLI option with its
value attached, for example `--transcript-preference=-project/session.jsonl=legacy`;
the wrapper forwards it to the shell script as two separate arguments.
Legacy captures do not record a trustworthy source timestamp: an existing
destination is retained unless `--force` is explicit. V2 captures compare the
recorded source timestamp, never the downloaded ciphertext timestamp. The restore reports
missing or rejected requested payloads as incomplete. An unfinished run retains
its private selected workspace for retry.

For verified-generation snapshots, the dated `COMPLETE` marker declares both
`transcript-pool-format 2` and `transcript-pool-generation <id>` alongside
`transcript-pool 1`. The authenticated `transcripts/manifest-v2.json.gpg`
must match that generation, the selected date, and its original host namespace.
Objects come from `Genesis/<host>/transcript-verified/<id>/objects`.
The same bindings apply when the backup tree is copied to a different backend.
The selected workspace stores its verified-format cache by generation.
An unsupported declaration or mismatched manifest reports transcript recovery
incomplete. Other selected components continue through their normal recovery.

The scheduled backup continues to publish its current format during generation
commissioning. Seed and writer activation are separate steps.
The standalone transcript capture helper accepts an absent directory for an
explicitly selected project as an empty input. Other project inspection errors,
symlinks, and non-directory entries report an incomplete capture. The required
source root must exist as a directory.

Reserved analytics dataset archives are reported unavailable until their
settings-aware decoder is installed. For recovery runtime requirements and
credential handling, see
[recovery and portability](recovery-and-portability-workflow.md).

## Commission a verified generation

Run these commands from the installation using its normal backup credentials.
Commissioning prepares the encrypted authority records and an empty object
directory under the configured backup host on an approved backend.

```sh
bash scripts/transcript_pool_migration.sh status
bash scripts/transcript_pool_migration.sh commission
```

Both commands print the active generation ID on success. `status` exits 3
when the backend confirms that the active locator is absent. An unreadable
record, a binding mismatch, or an unavailable backend produces an error.
`commission` verifies a published generation and returns its existing ID on a
repeat request. If the previous attempt stopped before publishing its locator,
a new commissioning request can reserve a fresh generation while preserving
the earlier directory.

Commissioning uses the backup/restore lock and exits 73 when that lock is
busy. It can create the configured host on an empty share. On a populated
backup namespace it requires the configured host to exist, preserving the
normal restore's host discovery. For a local backup backend, use an absolute
directory in `GENESIS_BACKUP_LOCAL_PATH`.

Each authority record is published under its final name only if that name is
still free, never by an overwriting rename. A local destination publishes with
a hard link, or, where the filesystem refuses hard links (vfat, exfat and some
mounted shares), with a rename that refuses to replace an existing name
(`renameat2` with `RENAME_NOREPLACE`, Linux local filesystems). Before it
reserves a generation, commissioning tries this on the destination and stops
with an error naming the backend when neither works, leaving no generation
behind. The SMB backend publishes with the server's rename without the
replace flag. Before it reserves a generation, commissioning proves that the
server refuses such a rename onto an existing file: it writes two temporary
probe files, renames one onto the other, reads both back and deletes them. It
stops with an error naming the backend when the server replaced the file, and
also when the refusal could not be confirmed.

## Seed and verify a batch

Use the commissioned generation and the same backend, host and backup
passphrase as `status`. Choose a window clear of scheduled backup and update
work. Prepare a private directory of encrypted captures outside the backup
clone. Use the archive tool's `backup` operation for all-project captures and
copy retained flat `.jsonl.gpg` files into that private directory, preserving
their bytes and modification times. The archive command reads the backup
passphrase on standard input. Keep it out of command history and process
arguments.

**Freeze the seed inputs before publishing an inventory.** A later capture
of the same transcript can replace its encrypted file at the same name.
The inventory identifies the original bytes but cannot reconstruct an object
that never uploaded. Stop writes while preparing a private, read-only copy.
Include the hidden capture index. Keep the copy outside the working tree,
backup clone and recursive capture sources. Allow space for a full copy
if the filesystem cannot share unchanged blocks.

For example, with private directories under `/private`, run these steps in
the same Bash shell. Save the printed directory path with each batch ID.
Use a new destination each time you refresh the working captures.

```bash
set -eu
frozen=$(mktemp -d /private/seed-input.XXXXXXXX)
cp -a --reflink=auto -- /private/captures/. "$frozen/"
find "$frozen" -maxdepth 1 -type f -exec chmod 400 -- {} +
chmod 500 -- "$frozen"
printf '%s\n' "$frozen"
bash scripts/transcript_pool_migration.sh seed new "$frozen" 900
```

For a retry, set `frozen` and `batch_id` to the saved values. Use a separate
private output parent for verification.

```bash
bash scripts/transcript_pool_migration.sh seed "$batch_id" "$frozen" 900
bash scripts/transcript_pool_migration.sh export "$batch_id" /private/exports 900
```

Supply a positive time budget in seconds. To start with a subset, append the
exact capture filenames after the budget on `seed new`. With no names it
selects every `.gpg` capture in the directory. Save the printed batch ID. Seed
authenticates the captures and publishes a bound, immutable inventory before
transferring objects. Once that inventory exists, retry by ID. Each retry
reads and checks final ciphertext, stages only missing objects with matching
local bytes, and leaves conflicting final bytes in place. If the inventory
never reached the share, start a new batch from the same frozen inputs.

Keep the directory and selected files read-only through successful seed and
verified export of every batch that uses them. A timeout, interruption, or
unresolved row means the copy is still needed. Never point a capture producer
or a scheduled writer at it. Refresh only the writable working directory.
For changed captures, freeze a new copy and give the new bytes a separate
batch. If the original copy is lost before upload, recover the exact original
ciphertext from another copy or leave the row unresolved. Preserve all seed
data through cutover.

With the Local backend, seed flushes staged files before promotion and flushes
the inventory, objects and their directory entries before reporting success.
An unsuccessful flush leaves the batch unconfirmed. Retry the same ID to check
the existing bytes and finish the flush without replacing them.

Export authenticates the selected inventory and verifies both the ciphertext
and its decoded capture before installing the encrypted copy. It prints the
path of a new private directory under the supplied output parent and preserves
capture modification times. Publishing a capture requires a hard link or
a filesystem that supports Linux's atomic no-replace rename. Success requires
flushing the files and directory entries. A partial export leaves its verified
files available and reports unresolved rows. A batch exits 1 for incomplete work,
73 for contention, or 124 when its deadline expires. Each Local or SMB
operation, including the first probe and each retry, gets at most the time
left in the batch. A shorter configured operation timeout still applies.
Disabling an operation timeout with zero leaves the batch limit in force.
On cancellation or deadline the supervisor terminates the worker group,
with two seconds for orderly shutdown. A GNU timeout also fences the worker group if the supervisor
is forcibly stopped. An abrupt stop can leave private scratch or remote
staging. Retry the published batch to verify the final objects.

Seed batches are separate from dated backups. Continue ordinary backups during
the migration and leave previously recoverable dates available. A successfully
exported batch can recover its verified captures after local staging is lost.

## Enable verified publication

If you plan to enable the guarded writer, use a writable directory such as
`$HOME/transcript-captures` in place of `/private/captures` in the seed
example above. Keep each frozen copy separate and read-only.

After commissioning and seeding, use the normal backup entry. Set
`GENESIS_BACKUP_TRANSCRIPT_POOL=verified` and set
`GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR` to the absolute path of the writable
working directory from which you prepared the frozen seed inputs. Use a
dedicated directory under the home directory, outside the backup clone,
the off-site root, and the
directories included by backup producers such as `.claude` and `.genesis`.
The directory must be owned by the backup account and use mode 0700.
Transient writer files, including decrypted work, stay in a private
subdirectory there. Allow room on that filesystem for transfer and
verification scratch. The default `flat` setting remains available for
rollback. Both modes refuse to reuse an existing snapshot date. During
flat rollback, failure to initialize storage, create a payload directory
or allocate the receipt leaves the off-site attempt partial. The private
Git push can still succeed.

Check the host label before the first backup. Flat publication now requires
the same label that explicit dated restore accepts. Use ASCII letters, digits,
periods, underscores or hyphens, excluding `.` and `..`. Verified mode also
requires a leading letter or digit. An invalid label in either mode logs a
warning and sets `tier2_status` to `not_configured`. Local collection and
the private Git attempt still run. Each label names a separate snapshot
history. To switch hosts on a pinned restore, set the original host label
and use `--refresh-snapshot` with the requested date.

With a valid passphrase and private working directory, each verified run
captures all projects locally before checking SQLite, Qdrant or off-site
availability. This also runs with the backend set to `none`. Keep the working
directory intact through outages. The next successful publication includes
retained captures even if the live transcripts have since expired. Local
capture alone provides no off-site confirmation. Database checks still apply
to the backup and the private Git attempt precedes off-site transfer.
If local capture itself fails, check the working directory and backup log.
The run reports a local failure and withholds the verified date. A storage
outage alone leaves the local result independent.

Before publication the writer compares retained flat transcripts with v2
captures that map to the same path under the original main project. When
their decoded bytes differ, backup warns and keeps both versions. A complete
date can therefore require a choice during recovery. Rehearse a restore on
an isolated machine with its own home directory, database and Qdrant instance.
Use the original project path on that machine. Retry the pinned date
with `--transcript-preference` for each reported conflict as described above.
Off-site dry runs stop before comparing the transcript payloads.
Include the local decryption time for matching pairs in capacity tests.

An unverified capture, mismatched retained flat copy, unavailable
generation or same-date collision leaves the off-site attempt unconfirmed.
Existing dated snapshots stay in place. A new date is complete only after the
writer verifies required payloads and reads every referenced final pool object
back from storage. An unchanged repeat still verifies the referenced objects
and uploads no new transcript objects when their bytes match.

Direct overlap with a configured storage path or overlap with a protected
local source stops collection before Git staging. For a mounted backend,
the initial storage path comparison is lexical so a stalled drive cannot
prevent local capture. Confirm the physical separation at setup. The writer
resolves the mounted root before publication and withholds the date if
resolution fails or exposes an alias. Local files may already have been
written in the private working directory by then.

A verified
date also remains unconfirmed if a required core file cannot be produced,
opened with the current backup passphrase where applicable, or listed by the
backend under the name the restore reader selects. The payment vault's
last-good copy retains its existing explicit gap reporting.

If `~/.genesis/config` is a symlink, list its real directory under your
home in `GENESIS_BACKUP_EXTRA_DIRS`, for example `~/cfg-real`. Check that
your archive exclusions leave the settings you need. The verified writer
requires this run's archive of that exact directory to pass readback,
transfer and listing checks. A skipped, partial or changing archive blocks
the date. Unrelated optional archives still report their own gaps.

On a fresh restore, check the files at the original home-relative target
before reconnecting the link. Restore does not recreate that symlink.
Review any existing default configuration before changing it. A verified
date using this archive leaves earlier flat user config copies in Git and
on earlier dates so they cannot populate the default path on that restore.

When a named optional credential or settings source is missing or no longer
a regular file, the verified writer omits its retained ciphertext from the
new date. Check the backup log for the affected names and
`omitted_named_credentials` in `backup_status.json` for the count. Each
`omitted creds/<name>.gpg` entry in the selected date's `COMPLETE` record
also produces an informational warning during off-site restore. These
warnings alone leave a successful exit unchanged.

For SSH, a verified date includes only files encrypted from the current
collection. If older encrypted files remain in the clone after removal of
individual sources or the whole SSH directory, the backup log and the
selected date's `omitted ssh <count>` record report how many were left out.
Restore reports the count without printing the omitted filenames. It does
not remove files already in the recovery staging directory. Use a fresh
private staging directory when comparing dates. A source inspection error,
a missing newly collected file or an unrecognized top-level credential
prevents confirmation. Restore reserves the vault archive names at every
depth. A current SSH file named `payment_vault.tar` or
`payment_vault.last-good.tar` therefore prevents a verified date from
completing. The top-level vault retains its separate last-good rule.

A date can complete with intentional omissions. Earlier dates and the private Git copy
remain available. An inspection error, such as permission denied, or a
failure to encrypt a present file still blocks publication. Retained core
files must pass the same authentication check used by restore.

Qualify both scheduled and pre-update backup work before enabling verified mode
on a live install. Confirm the first verified date with a fresh restore, and
check that an earlier date remains recoverable.

### Resume verified backups after a flat refresh

The flat writer can refresh a transcript after seed preparation or during
rollback. If a file in the clone differs from the same flat name in the
verified directory, publication stops even when the decoded contents might
match. This protects the earlier copy. A restore preference resolves a
different case, where a flat file and a v2 file share a destination.

Keep the prior directory and every frozen seed input intact. Check that the
earlier flat versions can be recovered from their original dates or verified
seed exports. Check the replacement versions against the rollback date.
If any version lacks verified coverage, preserve its private copy and
reconcile it before switching. Work with backup, seed and update jobs idle.

In Bash, set `GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR` to the previous private
working directory. Use a fresh location outside all backup sources and the
off-site root. This example copies the hidden index and every retained
capture, then replaces flat files only in the new directory.

```bash
set -eu
prior=${GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR:?}
clone="$HOME/backups/genesis-backups/transcripts"
next=$(mktemp -d "$HOME/verified-reentry.XXXXXXXX")
cp -a --reflink=auto -- "$prior/." "$next/"
for src in "$clone"/*.jsonl.gpg "$clone"/.*.jsonl.gpg; do
    [ -e "$src" ] || continue
    [ -f "$src" ] && [ ! -L "$src" ] || exit 1
    staged=$(mktemp -p "$next" .replacement.XXXXXXXX)
    cp -pT -- "$src" "$staged"
    cmp -- "$src" "$staged"
    mv -T -- "$staged" "$next/${src##*/}"
done
printf 'New working copy: %s\n' "$next"
```

Point a single verified run at the printed directory using the same host,
generation and passphrase. The writer authenticates changed files before
publication. Check the new date and rehearse recovery of it and the older
dates before making the new path persistent. On failure, keep both
directories and the earlier dates for investigation.

## Historical snapshot retention

Backup retains existing dated off-site snapshots while historical transcript
coverage is being verified. An older date may hold the only backup of a
transcript. Off-site storage can grow during this period. Successful core
backups report zero pruned snapshots and report the complete snapshot count
when the inventory scan succeeds within its time budget.
