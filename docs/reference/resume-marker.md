# /resume done-marker

The done-marker shows a leading "✓ " on finished interactive sessions in Claude
Code's `/resume` picker (#5152). It writes nothing but one appended
`custom-title` entry per change to the session's transcript; the picker shows
`customTitle` over the automatic title.

## Taking the ✓ off (SessionEnd)

`scripts/hooks/resume_mark_strip.py` runs at SessionEnd. When the transcript's
latest custom-title starts with "✓ " and the owner typed at least one prompt
after the start of that run of ✓ titles, it appends the same title without the
✓. A resume that ends with no typed prompt keeps the ✓.

Why at exit, measured on Claude Code 2.1.299:

- A resumed session keeps its custom title in memory and re-appends it after
  every turn and around `/compact`, so a title written while the session is
  open is overwritten within a turn.
- A title written while the session is closed is the one the next resume loads
  and keeps.
- The hook's line lands after Claude Code's last write at `/exit`, and at
  `/clear` for the old session. `/clear` starts a new session whose transcript
  opens with a copy of the ✓ title; that session is stripped by its own exit.
- The picker orders sessions by each transcript's last timestamped entry, and a
  `custom-title` line has no timestamp, so neither marking nor stripping moves a
  session in the list.

While a resumed ✓ session is still open, its ✓ stays visible in the picker
until it exits. The hook never prints, never creates or rewrites a file, and
skips dispatched sessions.

Cost: Claude Code waits for SessionEnd hooks before it exits. It allows them
1500 ms by default, raised to the largest `timeout` a SessionEnd hook declares
(capped at 60 s; read from Claude Code 2.1.299), so 30 s with this repo's
settings; `CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS` overrides both. Closing the
terminal window does not cut the hook short (measured: a 5 s hook finished
after a SIGHUP). An unmarked session, nearly every exit, costs one byte search
for the last title within the transcript's last 8 MB. A resumed session
re-writes its title every turn. Measured over the last 16 MB of each transcript
on a live install, the last title sat at most 30 KB from the end, and the
largest gap between two title lines (about one turn) was 5.5 MB, so the window
holds a live mark even when the session exits mid-way through a large turn. A
mark further back is not taken off at exit; the morning sweep's backstop
searches the whole file. The bound matters when the file is not cached: an
unbounded search of a cold 22.6 MB transcript took 12 s, and the bounded one on
a cold 227 MB copy took 0.6 s (measured). A marked session is read backward and
stops at the owner's last prompt. Only a resume that ends without typing reads
far back, and if that runs out of time the outcome is the same: the ✓ stays.

The morning sweep applies the same rule to every marked session that is not
live, so a crash or a missed SessionEnd is caught the next morning.

## The trade-off is kept (#5641)

An active session still shows the ✓ until it exits, including a `/clear`-born
child: `/clear` in a marked session opens a new session whose transcript begins
with a copy of the parent's ✓ title. Claude Code 2.1.299 also offers dropping
the ✓ at the first prompt: a hook can return
`hookSpecificOutput.sessionTitle` (from `UserPromptSubmit` or `SessionStart`),
and Claude Code adopts it as the in-memory title and keeps re-appending it. That
route is not used. Every title set that way, and every `/rename`, also writes an
`agent-name` line, and the sweep skips any transcript with an `agent-name` (a
named session keeps its name), so a session stripped through `sessionTitle`
would never be marked again. Owner decision (2026-12-12): keep the design, the
strip stays at SessionEnd and named sessions stay skipped. Revisit if the sweep
gains a way to tell a hook-written `agent-name` from a user rename, or if
Claude Code changes either behaviour.

## Marking (the morning sweep)

`cc/resume_marker/sweep.py` runs at 06:00 in the user's timezone on the
learning scheduler (job `resume_marker_sweep`, never twice at once; a late
fire runs within six hours, but a server that was down at 06:00 skips that
morning and the next one catches up). The job starts the sweep as a child
process (`python -m genesis.cc.resume_marker run`) at the lowest CPU priority
and the lowest best-effort I/O class, so reading transcripts never stalls the
server. The I/O class only works on a disk whose scheduler honours it; the
per-run cap below is what bounds a morning's disk load everywhere. In `off`
mode the job starts nothing.

**Candidates.** A transcript in the main project folder (the folder the
picker lists) that:

- is not a `wt-*` stub;
- was started from the interactive CLI (`entrypoint` `cli`);
- has no `agent-name` entry (a named session keeps its name);
- is not already marked;
- has had no timestamped entry for 24 hours (`idle_hours`);
- has no live process: no heartbeat in the last 10 minutes, and every pid
  recorded for it in `cc_sessions` is provably dead. A liveness check that
  cannot decide counts as live.

**Deciding.** Each candidate goes through the classifier: a veto (a session
ending on a tool call, an error or a wait of its own), two Sonnet judges that must both say DONE with high confidence, and an Opus
auditor that must CONFIRM. Every stage's answer is stored in `resume_marks`.
A failed call is not stored, so that session is judged again next morning. A
session whose transcript size, last-entry timestamp and judge prompts
(`RESUME_JUDGE_A.md`, `RESUME_JUDGE_B.md`, `RESUME_AUDITOR.md`, hashed) are
unchanged since its stored verdict, and whose charter and ledger hash the same,
is not judged again: another session can open or close a ledger row without
touching the transcript, and just before writing the sweep checks that hash
again. Open ledger rows are not a veto: the judges and the auditor count a row
only when it is work the session itself still owes, including a step it is
waiting to take; a row tracking work handed to another session or queue, filed
elsewhere, or dropped by the owner does not keep the session unmarked. At most two sessions
are judged at once and 25 per run (`max_judged_per_run`); the rest wait for
the next run, so the first mornings on an install with a long history work
through the backlog a little at a time. Transcripts are taken in a different
order each day, so a session whose judging keeps failing cannot hold the same
slots every morning. Each judged stage's verdict (never its
reason) is recorded for the neural monitor.

**Writing.** Just before writing, the sweep checks liveness again and that
the transcript's size and last entry still match what was judged. Then it
appends one `custom-title` line, "✓ " plus the title the picker shows now
(the latest custom title, else the automatic title, else the first prompt),
written by the strip hook's own `title_line`. Nothing is rewritten, and the
file's mtime is left alone: the picker orders sessions by their last
timestamped entry, which a title line does not have. Rows whose transcript is
gone are deleted, except when the folder lists nothing at all.

## Modes

`config/resume_marker.yaml`, overridden in
`~/.genesis/config/resume_marker.local.yaml`:

- `off` (shipped default): nothing runs.
- `dry`: judges and stores verdicts, never writes a transcript. It is an off
  switch that logs, not a trial period.
- `live`: also writes marks and strips. Refused, and recorded as a job failure,
  unless `.claude/settings.json` wires `resume_mark_strip.py` at SessionEnd:
  a mark nothing can take off is never written.

`GENESIS_RESUME_MARKER_DISABLED=1` forces `off`. An unknown mode runs as `dry`.

## Undoing a mark

Resume the session and type anything; the ✓ comes off at exit. To clear one
without resuming, append a `custom-title` line holding the title without the
✓ while the session is closed (a title written while it is closed is the one
the next resume keeps, as measured above).
Setting the mode to `off` stops new marks; it does not remove existing ones.

## Backtest (the gate for `live`)

```bash
python -m genesis.cc.resume_marker backtest --sample sample.txt \
  --audit audit.jsonl --labels-a labels_A.jsonl --labels-b labels_B.jsonl \
  [--cutoff ISO] [--done <id-prefix>]... [--out verdicts.jsonl]
```

It runs the production classifier over every session in the sample as it
stood at the cutoff (default: the sample file's mtime): later transcript
entries are dropped, ledger rows created later are left out, and rows resolved
later count as open. The database is opened read-only and nothing is written
to a transcript or `resume_marks`. It prints marks made, wrong marks (a
session the audit found WRONG or AMBIGUOUS, or one both labellers called not
done, unless `--done` rules it finished), precision with its 95% Wilson lower
bound over labelled marks only (weak while they are few; marks with no label
are listed separately and never counted as right), and recall, and exits 1 on
any wrong mark.
It makes model calls through the classifier's own transport.

`python -m genesis.cc.resume_marker run` runs one sweep now in the configured
mode (as the morning job does); `--dry` forces `dry` mode. It prints the
summary as JSON and exits 2 when `live` was refused.
