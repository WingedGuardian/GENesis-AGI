# Transcript analytics

The optional local CLI collects Claude Code project and subagent JSONL from
`$CLAUDE_HOME/projects` into `$GENESIS_HOME/analytics/transcripts` (defaulting to
`~/.claude/projects` and `~/.genesis/analytics/transcripts`). Codex logs are outside
v1. It uses the optional `transcript-analytics` package extra and systemd user
scopes; the running Genesis database is not involved.

The shipped `config/transcript_analytics.yaml` defaults to disabled. Opt in through
the existing private `~/.genesis/config/transcript_analytics.local.yaml` overlay:

```yaml
enabled: true
```

The canonical configuration must remain installed even with a private opt-in.
Explicit `projects_dir` and `data_dir` settings, including explicit tilde paths,
override these defaults.
Defaults cap each admitted command at 25% of effective memory and CPU capacity;
`ram_bytes`, `ram_pct` and `cpu_pct` provide explicit overrides. Admission can defer
work with exit 75. Unavailable resource enforcement refuses a launch with exit 69.
Very small CPU caps can exceed the existing 30-second startup deadline.

After saving the opt-in on an existing install, run `scripts/update.sh --post-merge`.
A fresh install with the opt-in already saved also provisions the
`transcript-analytics` extra. Both paths install an hourly systemd user timer
with up to five minutes of randomized delay. They arm it after a fresh config
check and successful imports of DuckDB and PyArrow. Setting `enabled: false`
and rerunning the installer disables and stops the timer.
The existing disabled-timers list also keeps this timer off.

Provisioning compares the source and store paths in the current shell and in a
systemd user service. Two paths to the same existing source directory agree.
When the source directory is absent or invalid, provisioning compares its
configured absolute paths. The configured absolute store paths must always
agree. If shell-only `CLAUDE_HOME` or `GENESIS_HOME` settings cause a mismatch,
save the intended `projects_dir` and `data_dir` in the private overlay and rerun
provisioning.

If provisioning cannot read or validate the configuration, it leaves the timer
state as it found it. An already-armed timer can retry on the next tick, and
each tick checks the config before reading transcripts. After repairing config
on a fresh install, rerun provisioning to arm the timer. Missing or unimportable
dependencies leave the timer stopped and disabled. Repair them by rerunning
`scripts/update.sh --post-merge` after fixing the installation error.

With the optional extra available, manual use follows the existing CLI:

```bash
python -m genesis transcripts status
python -m genesis transcripts ingest
python -m genesis transcripts sql 'SELECT tool,count(*) FROM tool_calls GROUP BY tool' --live --csv
python -m genesis transcripts verify
```

`ingest` refreshes source records and derives a disposable snapshot unless
`--no-derive` is supplied. `derive` builds it separately. Cached SQL uses only a
compatible, current snapshot; a stale, missing or unreadable cache falls back to
live views over the same captured source selection. `verify` requires an available
current cache and compares schemas, counts and row digests with forced live views.
Excluded sources keep verification incomplete.

`evidence --tool-use-id ID` retrieves scrubbed call/result context from accepted
source references. Its default output budget is 64 KiB, with five surrounding
records. Physical JSONL records above 1 MiB report unavailable for a target or
withheld for context; their stored search rows and original files remain intact.
Nonregular originals and unparseable recursive JSON do not produce raw evidence.

Plain `sql` sees the derived views only, whether or not the cache is current; use
`sql --live` for the raw tables and reconciliation intermediates. A query's
`--window` is a provenance label; filter timestamps in SQL for an actual analysis
window. `--since` selects source files during ingestion
and does not filter the records returned by SQL. Use a distinct `--manifest PATH`
for each query so later queries do not overwrite earlier evidence.

`sql --max-rows N` bounds the retained preview, while the footer and manifest
still count the complete result. The command drains the query once, so expensive
SQL can still reach its resource or runtime limit. CSV streams every row using
the existing CSV format; an interrupted export may leave partial output and
exits with an error without publishing a new success manifest. Status reads only
confined snapshot metadata; use `verify` for complete cache/live validation.
Status reports individual source stat/fingerprint failures in `source_errors`
and continues inspecting the remaining sources.

`GENESIS_TRANSCRIPT_ANALYTICS_DISABLED=1` or a `DISABLED` file in the configured
data directory blocks analytics commands while retaining saved opt-in. Status
reports disabled; timer invocations skip without failing. First cancellation asks
for cooperative shutdown; a second cancellation forcibly stops the owned scope.
Finish manual analytics commands before uninstalling. Uninstall stops the
scheduled timer and service, and stops before removing files if it cannot
confirm that analytics worker scopes have exited.

To pause scheduled collection temporarily, set the variable on the systemd
user manager so later ticks inherit it:

```bash
systemctl --user set-environment GENESIS_TRANSCRIPT_ANALYTICS_DISABLED=1
```

This affects future launches. To interrupt an ingest already running, stop the
service and any remaining scope it owns:

```bash
systemctl --user stop genesis-transcript-analytics.service
systemctl --user stop 'genesis-job-transcript-analytics-*.scope'
```

Resume with `systemctl --user unset-environment GENESIS_TRANSCRIPT_ANALYTICS_DISABLED`.
Remove the `DISABLED` file too if you created it.

Accepted revisions remain until explicit maintenance. Stop readers before pruning.
Historical adapters retain original provenance and mark unavailable facts unknown.
Paired tool results keep their raw child IDs searchable, but those IDs alone cannot
establish or contradict an agent relationship because their independent result
context was not retained. Independent companion and scoped unpaired-result proof
remain eligible; unsupported relationships stay unknown.
See the [store and reader contract](../../src/genesis/transcript_analytics/README.md)
for source selection, retention, reconciliation and snapshot details.

`ingest --timer` exits 75 while waiting for the default Claude Code projects
directory to appear on a first run. The analytics store must be absent or
empty and its path must be inspectable. When a root binding or stored data is
present, a missing projects directory remains an error. An inaccessible
directory, dangling link, or missing nondefault projects directory also
reports an error. Manual ingest always reports a missing projects directory.
