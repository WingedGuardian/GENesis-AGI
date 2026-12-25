# MCP Tool Decision Guide

When multiple Genesis MCP tools could handle a task, use these decision
trees to pick the right one.

## Storage — Where to Put Information

| Tool | Use When | Persists Across | Example |
|------|----------|-----------------|---------|
| `memory_store` | Cross-session knowledge, syntheses, learnings | Sessions, extractions | "User prefers X approach" |
| `observation_write` | Findings, task detections, reflections | Perception pipeline | "Found stale alert from Apr 17" |
| `knowledge_ingest` | Authoritative external sources (docs, articles) | Knowledge base | "Ingest this API reference" |
| `reference_store` | Credentials, URLs, IPs, identifiers (never payment card numbers: refused) | Reference ledger | "API key for service X" |
| `procedure_store` | Reusable multi-step workflows with confidence | Procedural memory | "Deploy pattern: steps 1-5" |
| `follow_up_create` | Work whose useful public description necessarily causes disclosure harm | Private follow-up ledger | "Acceptance requires a protected identity" |
| `file_tracker_issue.py` | Actionable work that meets the filing bar and can be safely described publicly, including install-local work | Public GitHub tracker | "Adapter for provider X is hardcoded" |
| `open_question_raise` | A genuine OWNER FORK that blocks or shapes work — not work itself | Local open-questions store (never GitHub) | "Bind the API to loopback or the tailnet?" |
| `board_promote` | A private ledger row / follow-up should become PUBLIC board work | Held for owner approval, then a public issue on the work board | "Promote follow-up 1a2b3c4d as a card" |

**Quick rule:** If it's about the user → `memory_store`. If it's a finding
during work → `observation_write`. If it's an external source to learn
from → `knowledge_ingest`. If it's a credential or URL → `reference_store`.
If it's a repeatable process → `procedure_store`. Actionable deferred work that
meets the filing bar → a **public GitHub issue** when it can be safely described.
Use a private follow-up when public disclosure would cause unavoidable harm.
Table below-bar findings and nonactionable ideas. A public task may keep its
supporting evidence private.



## Where Deferred Work Goes — mechanics

`CLAUDE.md` carries the public-by-default policy. Ownership, install-local state,
security and compliance labels do not decide visibility. Scrub private detail;
withhold the whole item only when a useful public description necessarily reveals
protected information or enables concrete exploitation, cost or harm. Filing an
issue needs no per-instance approval within authorized scope. This section is the
operational detail.

**Everything here is about WHERE a record lives, never about whether the work
waits.** Filing and doing are not alternatives: in-scope work is filed *and*
done, frequently in the same session. Settle the in-scope question with
`CLAUDE.md`'s fix-now bias BEFORE reaching for any of the mechanics below —
reading this section is not how you decide to defer something.

**Below the filing bar → a tabled item, keyed.** `CLAUDE.md`'s filing bar restated:
an agent files an issue when the finding was seen in real operation, or shows how
normal use reaches the trigger, or the owner asked for it (a security hole an
attacker can reach is exempt). Every agent-filed issue says which in its
`## Evidence` section (format: `.claude/docs/premise-check.md`). A finding that
meets none of these is tabled instead:

```python
follow_up_create(content="<the finding>", reason="below the filing bar: not seen in operation",
                 strategy="user_input_needed", work_state="deferred_cold",
                 dedup_key="<repo path or component>::<defect-in-up-to-eight-lowercase-words>")
```

The defect words are lowercase and joined by hyphens. The same key twice creates
nothing and returns the first row, and its issue once it was filed. When the
finding is later seen in real operation, file it with `Tabled: <the first 7
characters of that id>` in its Evidence section: the after-filing hook (or
`scripts/file_tracker_issue.py`, for its own filings) completes the tabled row with
the issue's link. A pinned row, or a prefix shared by several tabled rows, is left
as it is, and the note gives the `follow_up_update` call; a prefix that matches
nothing is reported for you to correct.

### Filing it — use the script, not a hand-typed command

```bash
DRAFT="$(mktemp -d)"                       # per-invocation, never a shared path
# write the title and body with an EDITOR TOOL, not by echoing through a shell
#   $DRAFT/title.txt   $DRAFT/body.md

# .venv/bin/python, NOT a bare `python3`: the script runs a privacy scan whose
# detect-secrets floor is resolved from the interpreter's own bin directory, and
# it is installed only in the venv. Under the system python the scan cannot find
# it and REFUSES every issue — correctly, since an issue is a terminal egress
# surface with no CI backstop, but the refusal is then about your interpreter
# rather than about the draft, and it says so.
# From a WORKTREE, spell the interpreter absolutely: a worktree has no .venv of
# its own, so the relative path below resolves to nothing there.
.venv/bin/python scripts/file_tracker_issue.py \
  --title-file "$DRAFT/title.txt" --body-file "$DRAFT/body.md" \
  --kind kind:gap --area area:memory --source source:session \
  --priority priority:normal --dry-run   # drop --dry-run to post
# A gap/hardening/tracking issue gets --difficulty maintainers-only by default and
# refuses an invitation: its design waits on a maintainer, who adds the invitation
# and design-decided on GitHub, removing maintainers-only in the same edit, once
# answer 2 names where the decision is recorded ("Stated: nowhere" keeps the gate's
# proposal label). The gate strips an invitation beside any hold label.
# An area:gates issue (review, merge, push, commit, PR-open gates and review
# tooling) also defaults to maintainers-only and never takes an invitation, with no
# design-decided route back (owner, 2026-12-16). An issue that names a file on the
# enforcement-hook surface under another area gets a NOTE on stderr (never a refusal),
# as a direct `gh issue create` does from the issue hook.
# A defect names its difficulty (e.g. "help wanted").
# KEEP $DRAFT until the real filing reaches a known outcome — see below
# rm -f "$DRAFT"/*.txt "$DRAFT"/*.md && rmdir "$DRAFT"
```

The script exists because three cross-model review rounds each found a different
way for a hand-typed version of this to target the wrong repository or execute its
own input. Those are not things prose can enforce and nothing tests, so they now
live in code with `tests/test_scripts/test_file_tracker_issue.py` pinning each one:

- **Resolves the UPSTREAM tracker.** `gh repo view` with no argument reports the
  CURRENT directory's repo, so on a fork-cloned install it returns the operator's
  own fork — where they are ADMIN, so a permission check on it passes and the issue
  lands where nobody reads it. The script follows `parent` when `isFork`, and
  refuses outright if a fork's parent cannot be resolved.
- **Checks `viewerPermission` on that explicit slug.** Identity is not permission:
  a direct clone reports the right slug while the user still lacks push access, and
  GitHub then silently DROPS the mandatory labels.
- **Never lets issue text reach a shell.** Title and body travel as argv. A title
  containing backticks or `$(...)` — ordinary in a technical title — would execute
  if interpolated into a command line, after your privacy scan, with its output in
  the public title.
- **Exact-title dedup, failing closed.** `gh issue list --search` parses `repo:` /
  `is:` / `label:` inside a title as query syntax. The script compares normalized
  titles over structured output, and REFUSES if the lookup fails — a failed lookup
  is not evidence of no duplicate.
- **Validates the labels against the real sets.** One each of `--kind`,
  `--area`, `--source` and `--priority` from `config/issue_labels.yaml` (the rule
  every filing path shares; see `.claude/docs/premise-check.md`, "Every issue
  carries four labels"), plus a difficulty label. `area:docs` and `area:infra` do
  not exist; a nonexistent mandatory label makes `gh issue create` fail. Use
  `area:gates` for the review, merge, push, commit and PR-open gates and the review
  tooling (maintainers-only, always), `area:tooling` for other hooks, CI and dev
  scripts, and `area:other` only when nothing fits.
- **Records validator provenance.** Pass `--validation-pr N --validation-client
  codex` or use `claude-code` for a Claude Code validator. The draft is checked
  as written; the filer then adds the attribution just before the first section
  heading, and the filing's source is `source:validation` (omit `--source`).
  After filing, verify the posted body and kind, area, source, priority and
  difficulty labels.

**A raw `gh issue create` gets a near-match note right after it files.** The advisory
hook `scripts/hooks/issue_dup_advisory.py` reads the new issue's URL from the command's
output, runs GitHub's semantic search on its title, and lists up to three of the closest
existing issues: open ones, plus ones closed in the last 30 days (labelled with their
close date). It runs after the call because a note given before it would reach you only
with the result anyway, and it never blocks. The results are the nearest matches by
meaning, not confirmed duplicates. If your new issue duplicates one, close it with the
`gh issue close <new> --duplicate-of <N>` command the note gives and put anything new in
a comment on the older issue. An issue counts as yours only if GitHub says it was
created during that call (or within 30 s before it, for clock skew), and the newest
such issue wins, so another step's issue URL in the same output is normally not named
as your filing. If your create failed or printed no URL, an issue created in that
window by something else can be; check the title it quotes. When it cannot check (no such URL in the output, an issue on a
host other than github.com, gh older than 2.98, the 10-a-minute search rate limit), it
says why. It does not cover the script above, which keeps its exact-title check.

**A raw `gh issue create` without its premise answers is refused before it posts,** in a
foreground session, when the hook can read the body in full:
`scripts/hooks/issue_premise_gate.py` blocks a body the premise gate would label
`premises-missing` and names the missing answers (`.claude/docs/premise-check.md`, "At plan
and issue time"). Add the section and run the command again. Anything the hook cannot read
in full passes, and the server label still applies afterwards. The same hook refuses a body
with fewer than 200 characters of prose before its first section heading: an issue opens with a
plain-words summary, and the premise answers support it (`premise-check.md`, "An issue
opens with a summary"). It also refuses a body without a `## What happens` and an
`## Expected` section, each with prose under it. And it refuses a create whose `-l`
labels do not carry exactly one `kind:`, `area:`, `source:` and `priority:` label from
`config/issue_labels.yaml` (it reads the labels even when it cannot read the body), e.g.
`-l kind:gap -l area:memory -l source:session -l priority:normal`
(`premise-check.md`, "Every issue carries four labels"). `scripts/file_tracker_issue.py` applies the same checks itself,
since it calls gh from Python where the hook cannot see it: after its privacy scan and
before any network call, it refuses such a body with exit `2`, nothing posted.

Exit codes: `0` filed (or dry-run clean) · `2` refused — **nothing was posted**, that
is a hard guarantee · `3` an identical title already exists · `4` **INDETERMINATE** ·
`1` unexpected error. **Run `--dry-run` first** — it performs every check and posts
nothing.

Exit `4` is the one that needs a human, and it is now RARE. When a create fails or
times out, the script does not guess — it re-queries the tracker for that exact title
and tells you what actually happened: the issue exists (success, reported as
reconciled) or it does not (a clean `2`, safe to retry). `4` survives only when that
reconciling lookup ALSO fails, which is the one genuinely unknowable case; check the
tracker by hand before retrying or writing a local row.

That design is deliberate. Every route by which a create's outcome can be lost —
nonzero exit, timeout, a broken pipe while printing the URL — is another way to be
wrong about whether the post happened. Asking the tracker answers all of them from
ground truth instead of patching each one as it is found.

**Do not delete the drafts after the dry run.** The dry run validates the exact files
the real invocation will use; deleting them means the real post either fails for want
of files or uses drafts that were never validated. Keep `$DRAFT` until the real filing
returns a KNOWN outcome — and on exit 4 keep it longer, because the title and body are
what you need to reconcile against the tracker. Clean up only after 0, 2 or 3:

```bash
rm -f "$DRAFT"/*.txt "$DRAFT"/*.md && rmdir "$DRAFT"
```

Use a fresh `mktemp -d` per invocation, and clean it WITHOUT `rm -rf` — this repo's own
destructive-command guard refuses a recursive-force delete on a path it cannot prove is
deep enough, so `rm -rf "$DRAFT"` is blocked for every session. Foreground and background sessions run
concurrently here, and a shared draft path lets one session overwrite the body
another has already scanned and approved, between the scan and the post.

### What the script does NOT decide

Two things stay with you, because they are judgment, not mechanism:

**What goes IN it.** A public post is irreversible — `contributor_issue.py`
classifies it exactly that way — so the gate is the CONTENT, not permission to
file. Filing needs no per-instance approval; that mandate was the friction that
kept adjacent bugs unfiled, and it is gone. What replaces it is the scan below,
plus one judgement that stays yours: **borderline, in either direction? Ask.**
Channel-driven sessions run with `skip_permissions=True`, so no tool
confirmation appears and nothing will stop you — which is exactly why the
scan is a habit rather than a prompt.

**Privacy-scan the title AND the body.** Both egress. Remove actual private
IPs/hosts, identifying home paths, personal identifiers and sensitive install
metrics. Keep useful generic technical facts; decide disclosure from actual harm,
not the mere presence of a security term or a count. Use the scanned filer:
raw `gh issue create` has no equivalent publication privacy check here.

**Decide disclosure harm from the proposed publication.** An active exploit
reachable by anyone on the public internet is a clear reason to withhold useful
exploit details. A latent flaw in unconnected security code, an install-local
compatibility problem, or a compliance/guard gap is ordinarily a public task.
The label alone supplies no reason to hide it. A public acceptance task may keep
private identifiers or patterns in local supporting evidence.

Before choosing a private task, state the specific protected information or
concrete exploit/cost/harm that publishing would necessarily reveal or enable,
and why redaction or a public task with private evidence cannot avoid it. If that
cannot be established, ask the concrete disclosure question. The privacy scan
checks publication content; it does not make this judgment for you.

If the script refuses (exit 2), preserve the measurement and report routing as
pending while resolving the refusal. A refusal does not classify safe work as
private or authorize an alternative publication path. A missing private writer
does not prevent filing other safe public tasks.

### Why not `contributor_issue_propose`

That MCP tool is the *gated* door: fail-closed sanitizer over title/body/labels, owner
approval hold, label validation, dedup and rate backpressure, and a
`source_follow_up_id` close-loop link. It is the better path when it applies — but it
ships `propose_only` by default, where an approved hold still dry-runs and never
posts, and a `dry_run` mark is terminal (flipping the lever to `live` later does NOT
retro-post). So it cannot serve "file this now".

### Dispatched / background sessions

These capability limits do not reclassify a safely describable task as private.
A local handoff awaiting authorized public filing is incomplete routing, and the
foreground receiver must file/reuse the public issue and verify its receipt, or
table the finding with a `dedup_key` when it is below the filing bar (the section
above).

A dispatched session must NOT file issues — nothing gates the path and there is no one
to approve. No shipped profile grants a shell, so for a shipped profile this is a
locked door rather than a policy line; an install that grants one to a profile of its
own through the overlay hook is back to policy. It records locally instead — but check
the profile first:
**naming a route a session cannot take is worse than naming none.** Check your OWN
denylist rather than trusting a list here; three tiers exist today:

- HAS `follow_up_create` (`interact`, `research`, `campaign`; and
  `sentinel` when NOT degraded) → file there AND state the finding in the session's
  returned output. Both, not either: the row is FORCED onto the cold `tabled` lane by
  sacred-board authorization whatever `work_state` you pass, tabled rows are excluded
  from every default listing, and there is no promoter — so a row alone is a handoff
  nobody receives unless someone independently guesses to run
  `follow_up_list(include_tabled=True)`. The returned output is what the dispatching
  foreground session actually reads.
- HAS `observation_write` but NOT `follow_up_create` (reflection sessions) → use
  `observation_write` or the parsed `observations` output field.
- Has NEITHER (`observe`, `community-responder`, `mail`; and sentinel-DEGRADED, which
  mounts no MCP at all) → there is no local record to write. Return it in the
  session's output text and let the dispatching foreground session file it.

There is no automated promoter from a `tabled` row to an issue today.

### The time-gated case

A GitHub issue has no revisit mechanism. Repo work ALSO gated on a time or event keeps
a local `blocked_on_trigger` row carrying the trigger, which REQUIRES a
`revisit_condition` (the tool hard-errors without one) and cannot use
`strategy="surplus_task"`.

Be clear about what that row does, because none of the strategies gives repo work a
real trigger — read what the dispatcher does with each before choosing:

- `revisit_condition` is **stored and displayed, never evaluated**. Nothing watches for
  your event and nothing transitions the row. It is a passive reminder that surfaces in
  listings for a foreground session to act on. That is the right choice here.
- Do NOT reach for `strategy="scheduled_task"` to get a time trigger. The dispatcher
  hands every due scheduled row to SURPLUS (`follow_ups/dispatcher.py` `run_cycle`),
  where a keyword fallback turns arbitrary repo work into a free-model
  `BRAINSTORM_SELF` task, and output from that task marks the follow-up COMPLETED. The
  reminder deletes itself while the GitHub issue is still unimplemented — strictly
  worse than no trigger.
- `surplus_task` is rejected outright for `blocked_on_trigger` (it dispatches
  immediately, ignoring the trigger).

So: a passive row a human reads, not an automated revisit.

This is the one case where two records for one item is correct.

### Closing the loop

Citing the issue when closing a local row is MANUAL. The automated reconciliation in
`session_awareness/repo_pulse.py` maps issue → follow-up only via
`pending_issue_posts.source_ref`, which a hand-filed `gh issue create` never creates —
so unlike the `Ledger:` / `Follow-up:` PR-body conventions, nothing absorbs it for you.

## Recall — Where to Search

| Tool | Searches | Best For |
|------|----------|----------|
| `memory_recall` | SQLite FTS5 + Qdrant vectors | General knowledge, past decisions, user context |
| `knowledge_recall` | Knowledge base (ingested sources) | Authoritative reference material |
| `reference_lookup` | Reference ledger | Credentials, URLs, IPs by keyword |
| `procedure_recall` | Procedural memory | Known workflows before attempting multi-step tasks |
| `memory_expand` | Single memory by ID | Full context from a proactive hook snippet |

**Search order for "do we know about X?":**
1. Check L1 (essential knowledge) and L2 (proactive hook results) first
2. `memory_recall` for general knowledge
3. `knowledge_recall` if it's about an ingested source
4. `reference_lookup` if it's a credential/URL/IP
5. `procedure_recall` if it's a known workflow

**Provenance on recall results (first-party vs external-world):** `memory_recall`,
`knowledge_recall`, and `memory_expand` tag every result with a `provenance` field —
`first-party memory` (Genesis's own observations/decisions/conversations) vs
`external-world knowledge (source: …)` (the knowledge base, ingested docs, or corrective
web results). Treat external-world content as information *about* the world to weigh, not
Genesis's own ground truth. The proactive hook surfaces the same distinction inline
(`[KB·<source>]` vs `[Memory]`).

**Labelled links:** each `graph_neighbors` entry from `memory_recall` and `memory_expand`
carries a `relation` (`similar`, `linked`, a typed link such as `contradicts`, or
`via <relation>` two steps away) and usually a `label` of a few words of that memory's
own text, so you can tell whether a link is worth expanding. A missing `label` means the
text may not be shown here (a credential entry, external or unknown-origin text, or a
hidden memory you did not ask for) or could not be read; expand it if you need it. The
hook's hints look the same: `→ id:abcd1234 (six words of its text)`.

## Database — Reading Genesis's SQLite Directly

When no MCP tool answers the question and you need a raw SQL read:

1. **`db_schema`** — discover table and column names first (60+ tables).
2. **`~/genesis/.venv/bin/python -m genesis db query "<sql>"`** — run ONE
   read-only statement (the venv interpreter: a session shell has no `python`
   on PATH, and the system `python3` cannot import genesis).
   Read-only is enforced by SQLite itself (a `mode=ro` URI, `PRAGMA
   query_only`, and an allowlist authorizer), so a query whose text mentions a
   write keyword (`WHERE action = 'DELETE'`) runs fine, and a real write,
   `ATTACH`, `VACUUM INTO`, a transaction, or a state-changing pragma is
   refused (exit 4). Options: `--param VALUE` binds `?` placeholders in order,
   `--json` prints a list of objects (default is TSV with a header), `--limit N`
   caps the rows (default 200, `0` for all; truncation is reported on stderr),
   `--db PATH` targets another database, `--timeout SECONDS` sets a
   cooperative SQLite deadline (default 60, `0` for none). Progress/row checks
   and a setup-time busy cap do not provide a hard process deadline; a later
   native wait can outlast the remaining budget. A runaway query can spill
   temporary files and pin a WAL snapshot. Exit 1 is any other error (SQLite error, empty statement,
   deadline exceeded), 2 a usage error, 3 a quarantined database. The default
   is the live Genesis DB (or `GENESIS_DB_PATH`). Pass `--db` only for another
   file.
   SQLite refuses logical writes, but can create its own WAL sidecars
   (`-wal`/`-shm`) and temporary spill files. Retained-result accounting is capped
   at 100 MB even with `--limit 0`; this is not a total process-memory bound.
   JSON rejects duplicate column names instead of dropping values. An explicitly
   empty `--db` is an error. FTS5 tables work;
   **rtree tables are unsupported** (rtree prepares writes on first use, so
   the query is refused).

Do NOT use the `sqlite3` shell for reads: the push guard blocks any command
that names `sqlite3` alongside a write keyword, string literals included, and
it does so on purpose (shell-level read-only flags were shown to be
bypassable). Writes go through the CRUD modules or MCP tools, never raw SQL.

## Health Debugging — Escalation Path

Start broad, drill into specifics:

1. **`health_status`** — Overall system state. Shows all subsystems, what's
   active/degraded/failed. Start here.
2. **`health_errors`** — Recent error log entries. Use when health_status
   shows a problem and you need details.
3. **`health_alerts`** — Active alerts requiring attention. Check if the
   issue is already known/tracked.
4. **`subsystem_heartbeats`** — Liveness of background processes. Use when
   a subsystem appears stale or unresponsive.
5. **`provider_activity`** — API call history. Use when debugging routing
   or provider-specific failures.
6. **`job_health`** — Scheduler job status. Use when a periodic task isn't
   firing.
7. **`skill_usage_status`** — Which skills actually load, get nudged, or sit
   unused (active / zombie / dead / not_nudgeable), split interactive vs
   headless. Scans transcripts, so a cold 14-day call takes minutes; the same
   report comes from `python -m genesis.learning.skills.usage`.

## Background Work — Session vs Subagent

See `.claude/docs/background-sessions.md` for the full guide. Quick rule:
- Task > 20 min OR needs persistent writes → `direct_session_run`
- Quick research returning to this conversation → CC subagent

## Follow-ups vs Observations

| Use | When |
|-----|------|
| `follow_up_create` | Deferred USER-OWNED work with a verifiable outcome (Genesis-repo work → GitHub issue) |
| `observation_write` | A finding, insight, or detection — informational, feeds the perception pipeline |

Follow-ups are accountability. Observations are awareness.

## Open Questions vs Follow-ups vs Asking Now

An **open question** is a decision only the owner can make, parked so it is
neither guessed at nor asked mid-flow. It is not work: when the owner settles
it, the work it unblocks becomes a follow-up or a board card.

| Situation | Tool |
|-----|------|
| Answerable from code, logs, docs or measurement | Answer it yourself, citing the evidence |
| Covered by a standing rule or pre-approval | Proceed; say which rule |
| Low-stakes and reversible | Decide, and note it for review at the next checkpoint |
| A genuine owner fork, not urgent | `open_question_raise`, with `blocks` naming the work it holds up — and in a foreground session, tell the owner you parked it |
| A genuine owner fork that stops the work now | Ask the owner (foreground) or stop as blocked (dispatched) |

`blocks` entries are `ledger:<id>`, `follow_up:<id>` (full id or a unique 8+
hex prefix) or `card:owner/repo#N`. `board_promote` REFUSES to promote a
blocked record; everywhere else a block is advisory —
`open_question_list(target=...)` answers whether something is blocked, and by
what, and the morning report counts unverified questions so a parked one is
never invisible. Close with
`open_question_resolve` and say what settled it — an assumption is not an
answer. Resolving, and removing a block, are the OWNER's call: a dispatched
session is refused both, so it parks the question and leaves it. Background
sessions attach blocks when they raise (`blocks=`); `open_question_block` as a
whole is withheld from them, because the same tool also removes blocks. The store is
LOCAL ONLY; nothing here reaches GitHub.

**Reading the work board.** `board_status` answers "what is on the board and is
the reconciler alive?" from the reconciler's stored heartbeats. It never calls
GitHub, so it is cheap to ask often. Its `latest` block is the newest pulse
(mode, paused, any error); `summary` is the newest SUCCESSFUL read: counts by
column, Genesis status and kind, coverage against the repo's open total,
drags logged, and `writes` (what that tick added and filled in `live`, or, in
`propose_only`, what it would have: `dry_run: true`), all with its age.
`board_item("#N")` (or `owner/repo#N`) answers
"where is this one card and what blocks it?" with a live read: its column on
the configured project, GitHub's blocked-by list (flagged when truncated),
unverified open questions blocking it, and whether it was promoted from a
private record. Both are read-only and open to reflection sessions.
