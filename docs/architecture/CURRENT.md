# Genesis — Current Architecture (the Subsystem Map)

This is the **canonical judgment-layer map** of Genesis: what each subsystem is
FOR, the mechanisms auditors keep forgetting exist, what is LIVE vs shadow vs
dark, and the do-not-touch edges. It answers "does Genesis have X?" — consult
it FIRST (via the `subsystem-map` skill) before any capability claim, audit, or
competitive comparison. The package-level structural companion is
`.claude/skills/genesis-development/references/codebase-map.md`; the
philosophical "why" is `docs/architecture/genesis-v3-vision.md`.

**This is a MAP, not the territory — and the test for what goes on it is RATE OF
CHANGE, not importance.** A map earns its keep by staying true without constant
maintenance, so it carries only what changes rarely: that a subsystem exists and
is LIVE / shadow / dark / gated; that a store moved from SQLite to Postgres; a
trap that costs a session if forgotten; a do-not-touch edge. **If a fact would
change in an ordinary PR, it does not belong here** — a function refactored, a
constant retuned, a parameter renamed, a value re-measured. Those are true, and
they rot, and each one added makes the whole file less trustworthy because a
reader cannot tell the rotted lines from the sound ones.

**For detail, go to the ground.** This file tells you WHERE to look and what to
watch out for; it is not where you learn how something currently works. Use
Serena / `codebase_navigate` for symbols and callers, the docstring for
behaviour, the code for truth. Answering a detail question FROM this file
instead of from the code is using it wrong — and adding that detail here "to
help" is exactly how the map rots. When a family is too big to name — the
awareness `_check_*` monitors, the signal collectors — describe the FAMILY and
point at the module holding the list; never enumerate members, because a stale
member list still READS as complete. (Measured 2026-08-31: that check family had
grown to 16 with 6 unnamed here, and nothing marked the list partial.)

**Absence from this file is never absence in Genesis.** The map is deliberately
incomplete. Verify by enumeration before any "Genesis lacks X" claim — the
audit-by-enumeration protocol in
`.claude/skills/spec-session/references/existing-capabilities.md`.

**How this file stays honest.** Every entry claims its top-level
`src/genesis` modules in a fenced `yaml subsystem-map` block and carries a
`verified: <short-sha> <date>` stamp. CI (`subsystem-map-check`, backed by
`scripts/check_subsystem_map.py`) fails the build if a module is unmapped,
claimed twice, or vanished; stale stamps only warn. After changing a
subsystem's capabilities, update its entry and bump its stamp (PR-template
checkbox).

**Stamp a commit that SURVIVES THE MERGE — a default-branch commit, never your
feature-branch HEAD.** Squash-merge discards branch commits, so a branch-head
sha is unresolvable forever the moment the PR lands. That is not hypothetical:
two stamps already name dead feature-branch heads, and because
`check_subsystem_map.check_staleness` returns on the FIRST sha it cannot
resolve, those two silently disabled the freshness check for ALL fourteen
entries — reporting it as "shallow or incomplete git history", a cause that is
not the cause. Stamp the `origin/main` tip you verified against.
And bump ONLY when you re-verified: the stamp asserts "verified at this
commit", so bumping on faith writes a false claim into permanent record.

**Naming trap.** The `capability_map` DB table and `ego/capability_aggregator.py`
are the ego's per-domain *self-confidence model* — completely unrelated to this
document. Everything here is "subsystem map".

Maturity vocabulary: **LIVE** = wired into the runtime path and running;
**shadow** = running but observe/log-only; **dark** = built, no live caller
(usually `# GROUNDWORK(id)` — intentional, never delete as dead code);
**gated** = present but off until an env var / config / user grant enables it.

---

## 1. Memory — retrieval, consolidation, vector store

The scheduled extraction runner projects marked peer voice admissions into
episodic memory. Each admitted receipt supplies one bounded input and a stable
memory ID. A private SQLite transaction commits the keyword record, its
server-authored peer attribution, the pending embedding, and receipt completion.
The existing embedding worker mirrors it to Qdrant. Recall uses SQLite peer
attribution and preserves `external_untrusted` treatment. The ordinary
transcript harvester continues to exclude peer transcripts. Relayed observations
retain their individual attribution outside dream synthesis and ordinary
content-based deduplication. See the
[peer conversation reference](../reference/agent-conversations.md).

The embedding cache keeps a loop-owned in-memory tier and a shared disk tier.
One worker thread per process opens the disk cache on first use and owns one
connection per cache directory. It also handles reads, writes, eviction, and
sampling the entry count. The disk tier expires entries after seven days and
defaults to a 1 GB size target via `memory.embedding_cache_size_bytes`. Restart
every cache-opening process after a deployment or size change. Older processes
can continue evicting using their previous limit until they exit.
The server runtime waits up to two seconds per cache lease during shutdown.
The cache worker retains the queued close if the runtime continues teardown.

Persistent hybrid memory: FTS5 + Qdrant episodic/knowledge retrieval on the
read side, extraction and dream-cycle consolidation on the write/maintenance
side.

```yaml subsystem-map
entry: memory
modules: [memory, qdrant]
verified: 17c18b6cb 2026-12-28
```

The 2026-12-28 verification covers the turn kind saved in recall traces. The 2026-12-27 verification covers the prompt buffer's use of the turn kind. The 2026-12-25 verification covers the proactive hook's turn kinds. The 2026-11-28 verification covers ruling candidates. The 2026-11-25 verification covers labelled graph neighbours. The 2026-11-22
verifications cover weekly dream centrality and weekly worklist publication. The 2026-11-07
verification covers the request-owned memory thread boundaries below.
Other memory descriptions retain their individually cited verification dates.

Linker and connection-pass Qdrant reads run off the event loop. The linker
admits one search at a time per linker instance, retaining its slot through
physical completion. Embedding recovery publishes its Qdrant point and SQLite
status under the memory ID lock, which fresh-store supersession also takes for
the old ID. Dream synthesis, entity retirement and rollback use the same
locks through their SQLite and Qdrant updates. Rollback clears a removed
synthesis's pending embedding after the vector delete succeeds. Its completed
delete record lets delayed link searches recognize the removed synthesis.
The late link insert checks retirement at both endpoints. An entity retirement
that exits before its update leaves pending shared SQLite writes alone.
The guarded hard delete uses its own SQLite transaction on file-backed stores.
Rollback reports completed deletions and stops opening writers if cleanup fails.
The memory locks coordinate writers within one process.

**Shared-owner prerequisite (not activated):** nine thread boundaries in
`memory/store.py`, `retrieval.py`, `intent.py` and `proactive.py` retain actual
physical completion through their RequestDatabase unit. Legacy callers keep
ordinary thread cancellation by default and can opt in to settlement while
holding a lock. The retriever forwards the facade to tag expansion;
tag scans run in independently admitted background units, with accepted-task
completion as the single-flight release. Pressure or draining serves the stale
query. The explicit shared factory additionally owns the builtin embedding
clients and cache handles while retaining separate storage/recall providers.
Other maintenance threads retain their existing lifetime. This is not a
shared-service activation; factory qualification is scoped separately.

**Cross-store integrity is detect + repair.** SQLite (`memory_metadata`/
`memory_fts`) and Qdrant share no transaction, so drift (orphaned "ghost"
points; "lying mirror" rows claiming a vector that's gone) is structurally
possible. `memory/integrity.py` (Phase 0) detects nightly via set algebra and
persists reports; `memory/integrity_repair.py` (Phase 1, `memory_reconcile`
job 04:40, `integrity_config` mode `active` — the default) repairs aged
offenders nightly: open delete-intent tombstones drained first (deferred
deletes re-attempted through the full store cascade; attempted ids excluded
from that run's ghost/mirror sets), ghosts deleted (payload exported to a
date-stamped JSONL under `~/.genesis/output/` first), mirrors re-queued
through `pending_embeddings.requeue_for_reembed` so `EmbeddingRecoveryWorker`
rebuilds the real vector. Repair is serialized against deletes from EVERY
process: in-process via the per-memory-id lock (`memory/_locks.py`);
cross-process via DB-backed tombstones (`memory/delete_tombstones.py`, rows on
`deferred_work_queue`, written by `MemoryStore.delete()` when Qdrant is down)
plus an atomic metadata/tombstone guard inside `requeue_for_reembed` (single
SQL statement — SQLite's cross-process write lock makes it atomic vs a delete
in any process, e.g. the genesis-memory MCP server's `reference_delete`). The
irreducible floor (documented, self-healing): the recovery worker's
SQLite-check→Qdrant-upsert micro-window vs a concurrent full delete can still
strand a ghost until the next nightly sweep. Truncation asymmetry is
load-bearing: a truncated point scroll keeps ghost classification sound
(metadata read is complete) but makes mirror classification unsound (can't
prove absence) — mirrors are skipped under truncation. Repair never consumes
Phase 0's (possibly sampled) report — it re-enumerates exactly. Audit rows:
`memory_reconcile_runs` (migration 0074). One-time historical cleanup was
d0008; `MemoryStore.delete()` is point-first + fail-closed (defers, returning
`{"deferred": True}` and recording a tombstone, when Qdrant is unavailable —
callers must honor it).

**Retrieval is TIERED — the hottest auto-fired paths carry the thinnest
stack.** Deep path: `memory/retrieval.py` `HybridRetriever.recall` (bitemporal
`invalid_at` filter, entrenchment, activation/decay, graph boost, diversity
penalty). The diversity penalty only shapes ORDERING —
`RetrievalResult.retrieval_score` carries the pre-penalty score and is what
J-9 quality logging reads (the MCP MEM-003 enrichment reads it too).
Easy-to-forget mechanisms:

- **CRAG** lives in the MCP-wrapper only (`memory/corrective.py`
  `maybe_correct_recall`; `top_score >= 0.75` skips grading) — not in
  `retrieval.py`.
- **Recall is read-MOSTLY, not read-only**: every hit bumps
  `retrieved_count`/`last_retrieved_at` in Qdrant + SQLite (retrieval stage
  11, the MCP drift fallback, `memory_core_facts`). Eval harnesses reading a
  frozen snapshot suppress this via `GENESIS_MEMORY_WRITEBACKS_OFF`
  (`env.memory_writebacks_off()`); any NEW write inside a read path must
  honor the same seam.
- **VoyageReranker** (`memory/reranker.py`, rerank-2.5) is API_KEY_VOYAGE-gated
  and wired into BOTH retriever stacks: the runtime context stack (long-standing)
  and — since the MCP `init()` had passed no reranker, so it silently never ran —
  the MCP recall tools. `recall()` defaults `rerank=True`; the recall tools
  (`memory_recall` / `knowledge_recall` / `reference_lookup`) rerank subject to
  `reranker.mode` in `config/memory_recall.yaml` (off|live, live default) plus the
  `GENESIS_MEMORY_RERANK_OFF` kill, read live via
  `graph_expansion.reranker_enabled()`. The gate is applied at the MCP tool
  boundary — the three recall tools plus the CRAG corrective-augmentation path
  (`memory/corrective.py`), which runs inside those tools — so the internal
  runtime stack and the hermetic LongMemEval harness (both pass explicit
  `rerank` kwargs) are unaffected.
- **A credential reference's value and description are held out of its own
  indexes** (#2426). For `reference.credentials`, `ingest_knowledge_unit` (the
  one chokepoint every reference writer passes) indexes only the header (the
  identifier), `[description held in the reference secret store]`,
  `Value: [held in the reference secret store; read it with reference_lookup]`
  and one Tags line (`reference_ops.split_secret`), so the unit's
  knowledge_units and knowledge_fts rows, its memory_fts row, the Qdrant payload
  and the embedding never see the value or the free-text description (no
  scrub of free text: owner ruling, every spelling was another way through).
  The value is
  probed whole and by its fragments: percent-decoded, NFKC-normalised, split on
  whitespace and `: / @ ? & = # ; , | \ < > " ' ( ) { } [ ]` (so a URL, DSN,
  key=value, XML or pipe-separated password is a fragment of its own), leaving out host names, URL schemes and ports, and keeping each
  secret-shaped fragment; matching is normalised (NFKC, format characters
  removed, casefolded) and percent-decoded. Nothing is refused to keep a
  secret out of the index. The caller's other fields (authority, provenance,
  purpose, ingestion source, relationships, caveats, and the identifier and tags
  as given) are held with the value in `reference_secrets.meta`, never indexed,
  and returned by a reveal (`reference_ops.reveal_meta`). The chokepoint BUILDS
  the indexed body (header, placeholders, one Tags line); no caller text after
  the header is indexed. The identifier and the tags, the only indexed fields,
  have every span of the value masked as `[held]` before they are capped
  (`reference_masks.ValueMask`), with probes from the value, the value it
  replaces, and every value and recorded masked span of the entries the name
  resolves to. A term-shaped probe is skipped only when every source it comes
  from was free prose (an upload's or a distilled unit's text, recorded as
  `value_is_prose`); a known held value or a recorded span is always masked. A
  missing identifier is named `credential` and always makes a new entry. Stated limits: a
  secret that reads as a plain word (all letters, or under four characters) is
  matched only as the whole value, and so is a fragment that is all digits or
  shaped like a host name (dotted labels ending in letters). A credential's memory class becomes an
  indexed tag, so one that is not a known class (`classification.CLASS_WEIGHTS`) is stored as `fact`.
  The value and the description (`detail`)
  go to one insert-only `reference_secrets` row under a fresh random id, and ONE statement
  then writes the unit naming it in `knowledge_units.secret_ref`, so a body and
  the secret it names are always one writer's pair on a connection that
  serializes statements, not transactions. The `knowledge_units_secret_ref_*`
  triggers refuse a credential unit naming no stored secret and delete the
  secret a unit stops naming (repointed or deleted);
  `knowledge_crud.sweep_orphan_secrets` (after every delete, and at boot)
  removes secrets older than an hour that an interrupted upsert left unnamed.
  **A credential's key is opaque and its identity is the hash of its name.**
  A new credential is stored under `concept = cred-<12 hex>`
  (`secrets.token_hex(6)`, checked absent), never derived from the name or the
  value. The full name is held in `reference_secrets.meta` (`identifier`);
  the body's header line carries it masked and capped (512 characters), and a
  name that differs from the identifier given is returned as
  ` (stored as: <name>)`. `knowledge_units.name_hash`
  (`reference_ops.name_hash`: card-redacted, NFKC, format characters removed,
  casefolded, whitespace collapsed, sha256) and `name_origin` (`trusted`,
  `untrusted`, `carded`) are written by the INSERT and never changed by an
  update. A trusted write by name updates the earliest trusted entry with that
  hash, else an entry with no hash yet whose recorded name matches (the
  identifier its meta records, else a legacy plain key by its exact text), which that write gives
  the hash; else it mints a new key. A partial unique index
  (`idx_knowledge_units_name_hash`, trusted rows with a 64-character hash) makes
  concurrent first saves of a name one entry. `entry_key=` (trusted callers,
  credentials only; `reference_store(entry_key=...)`) writes to an existing
  entry by key and keeps its recorded name; an unknown key is refused with
  nothing written, and text that reads like a key passed as an identifier is a
  name. Any update keeps the full name the entry records in its meta. An
  insert-only write (uploads and distillation, through
  `ingest_untrusted_credential`) returns an untrusted entry under that hash with
  the same name, value and description (`knowledge_crud.same_untrusted`), else
  adds a new entry; it never updates one, and a trusted write never adopts one. A card-redacted name
  reuses an entry only when it holds the same value. Migration
  `20261115060803_credential_name_hash` backfills existing credentials; of
  legacy names differing only in case the earliest keeps the hash, and each
  later one gets one the index leaves out (still stored, revealable,
  deletable). The dashboard list and `reference_lookup` show the name
  (`reference_ops.display_name`); lookup results carry the key as `concept`.
  Two `knowledge_units` triggers refuse a
  credential body without exactly one placeholder line, whichever process
  writes it (text on a later line only the Python check sees).
  A re-ingest carrying a placeholder keeps what the key already holds for it:
  both placeholders keep the secret row; a new description with the value
  placeholder writes a new row with the stored value; a new value with the
  description placeholder keeps the stored description. A credential write never shares a vector point
  (`MemoryStore.store(..., dedup=False)`), and a point it created that no unit
  names when the write ends (refused, failed or cancelled) is deleted, so no
  stale-point cleanup can delete a point a unit names. The credential upsert
  is a compare-and-swap against the ingest's own earlier read of the key
  (`knowledge_crud.KeyObservation`: absent, or the secret and point it named),
  checked inside the one statement that writes the unit, so a same-key writer
  in another process that commits in between makes it write nothing
  (`CredentialKeyChanged`); the ingest then re-reads and runs again, up to five
  times, so every writer in a race lands, and a sixth change reaches the caller.
  The write's plan (its masks, target entry, sameness and a new entry's
  candidates) is built from a read of the name's entries before the knowledge
  writer lock, a file lock every ingest takes, and read again under it; when
  those entries or the key changed, the plan is built again under the lock
  (`_credential_plan`), so the value of a same-name write that committed in
  between is masked in this write's name and tags.
  The post-boot backfill (#5482) migrates legacy credential references to held
  storage. It preserves unit identity and authorized updates, publishes the
  held row and retirement record in one transaction, and uses the standard
  delete cascade after a retired point loses its final reference. Verification
  stays pending while any conversion or retirement remains.
  `reference_ops` reads the secret row for disclosure. `compose_body` puts the
  value and the description back for `reference_lookup` (behind its audit log),
  `reveal_reference` returns both for the dashboard's reveal, and
  `resolve_value` the value alone. When a unit was repointed after its row was
  read, they re-read the unit's current body, value and description with one
  statement (`knowledge_crud.get_reference_pair`), so a body never comes back
  beside another write's secret. Each hybrid, proactive, DRIFT or MCP recall
  request decides once (`query_embedding.prepare_recall_query`) what of its
  query may leave the box: it checks the query against a committed credential
  snapshot and scrubs it. The embedding cache and backend, the reranker, and
  corrective grading and web search receive only that decision's text, and each
  skips its call when the query is withheld; recall then uses local keyword
  retrieval. The `recall_fired` eval event stores only that outbound text (a
  withheld query stores `query_withheld` and no text), and the J-9 relevance
  judge decides again on every stored query before sending it. A stored value
  is matched by its key-like strings: runs of 6+ characters mixing letters and
  digits or of 8+ digits, plus joins of its runs: within one chunk, and across
  consecutive runs that each hold a digit (a key, PIN, phone, card or IBAN
  written with separators; a label word ends the group however it is
  attached, so `pin:4821 3907` gives `48213907`). Not matched: digits split
  by a word (`PIN 1234 and 5678` queried as `12345678`; joining all of a
  value's digit runs withheld 12 more of 7,923 real recall queries, measured
  2026-12-13), and a key queried without an adjacent run that holds a digit
  (`v2 4821 3907`, `2fa 4821 3907`, `4821 3907 exp1`, `4821 3907 12/27`,
  `key1 Zq7m Wk3p`), since that run joins the group and sub-joins are not
  needles; and a key whose groups span a `.` between runs (`ab1 c2.d3 e4`
  queried as `ab1c2d3e4`), since a group ends at such a dot (grouping across
  dotted numbers withheld 15 more of 7,931 real queries); it is caught only as
  a whole chunk or written whole. These are found anywhere in the query's letters and digits, so
  quoting, escaping, separators and joined literals do not hide them; a long
  one also matches by any 12-character slice. Every value also matches as all
  its runs in order; a value of plain words matches only that way, so part of
  it is not caught. Old-format bodies ignore the formatters' own Tags and Captured
  lines. Not decoded: base64, hex, octal and `\N{}` escapes, percent-encoded
  non-ASCII, and look-alike characters from other scripts. The lookup index
  contains normalized classification keys and unit IDs. Each decision
  reads the named database through its own read-only connection. The ambient
  worker also opens its DRIFT database with a quoted read-only URI. An
  unavailable check uses keyword retrieval. A credential is found by its name and tags only. The dashboard
  list shows the description placeholder. Identifier kinds (url, network,
  account, fact) keep their value in the body, because it is what their lookups
  search for. NOT covered yet: the episodic memory the extraction job stores
  for the same conversation text, which still carries an auto-captured value.
  Credentials stored before this change keep their value inline until the
  follow-up migration rewrites them; both readers parse those as before.
- **`drift_recall`** (`memory/drift.py`) is the degraded-mode fallback; its
  FTS drilldown searches every collection in `source_collections`,
  rank-merged across collections.
- The proactive per-prompt path is `scripts/proactive_memory_hook.py` — since
  #1169 a **thin HTTP client** of `POST /api/genesis/hook/recall`
  (`dashboard/routes/proactive.py` → `memory/proactive.py::proactive_context`
  → the shared `_proactive_impl` engine), with a keyword-only FTS5 fallback
  when the server can't answer. With `proactive.partial_results` on (default
  off; P9) the server runs recall's embed-and-vector lane beside its keyword
  lane under a deadline taken from the route's clock and returns what finished,
  with a `[Recall partial — skipped: …]` notice line, instead of being cancelled
  at the limit; the embedding chain then gets the time left to that deadline
  per attempt rather than each backend's fixed timeout (#1753). Latency budget: 4.5s server / 4.75s client
  (sized to the production engine's measured cold path — embed + a 1.0s
  rerank timebox + retrieval under load; see the #1169 timeout
  investigation), inside the hook wrapper's 10s ceiling. The hook keeps to
  that ceiling with an 8s soft deadline counted from process start and a
  process-level hard stop at 8.5s (`scripts/hooks/hook_deadline.py`) that
  ends a run stuck inside one step, with a one-line out-of-time notice and the
  blocked frame on stderr, instead of being killed silently. Every run also
  writes one `[hook-phases]` stderr line (`scripts/hooks/hook_phases.py`): the
  milliseconds each step took, the container's pressure stall averages, and,
  on a hard stop, the step that was cut. On the server side every recall's
  `timings_ms` (log line and `recall_trace` row) names where a cancelled request
  was: the second query embed, each vector search's queue and call time with
  planned/submitted/started/done counts written from the worker thread, graph
  expansion split into its link, point and pair reads, and the container's CPU,
  I/O and memory stall time during the request (`psi_*_ms`, null when
  unreadable). The `recall_trace` row also records the turn kind the hook sent
  (`trigger`: `absent` when the request carried none, `unknown` for a value
  outside the set; rows written before this have no such key), so traces split
  by turn kind. Graph expansion's metric
  row is written after the response on
  this path, through the same capped deferral as recall's own write-backs. The
  `memory_proactive` MCP tool shares the engine but stays unfiltered/
  un-reranked. The hook classifies each prompt's turn kind
  (`memory/turn_kind.py`): a prompt that is only background-task notification
  blocks gets no recall (`GENESIS_PROACTIVE_RECALL_ON_NOTIFICATIONS=1` restores
  it), recall fired by a peer session's message opens with a line saying so,
  peer messages no longer become trail pivots or ambient folds, and the kind is
  sent to the server as `trigger` and written to the phase line. The per-session
  prompt buffer (`scripts/genesis_urgent_alerts.py`) uses the same classifier and
  keeps the owner's own text (`turn_kind.owner_text`: a `human` turn whole, and
  the lines typed under a forwarded side-agent note), so session bookmarks and
  the previous-session topic hint are built from the owner's own words; the
  stop hook reads the buffer's
  last line as this turn's prompt only when its timestamp is this turn's (with
  no readable stamp it reads the line as before).
- **FTS term counts are bounded** (`db/crud/_fts.py` `bounded_terms`,
  `FTS_MAX_TERMS`): the expanded query (`intent.expand_query`), the raw prompt
  when it becomes the file-keyword lane's base (`_expand_fts_query`), and the
  AND→OR retry (`or_fallback`) keep at most that many FTS5 tokens (32), counted
  over every operand (repeats included) in the `porter ascii` tokenizer's units
  (`fts5_tokens`: a snake_case word is one token per piece), filled with the
  most frequent terms in the prompt. A query within the budget is unchanged. Without it
  a long paste ORed every word, scored most of `memory_fts`, timed recall out and
  spilled 60-190 MiB temp sorts. The strict AND first pass is de-duplicated when over the budget (`and_pass`): it
  matches the same rows, and a repeated-word paste no longer costs seconds per
  recall (measured 2026-10-09 on a synthetic 20k-row in-memory table: 400 repeated
  operands 12.7 s, de-duplicated 0.04 s). Accepted cost: on
  long prompts the top results shift (median 29% overlap with the unbounded
  ranking, measured 2026-10-08). The tag co-occurrence index also skips the
  `session_note` tag (on ~59% of rows), which otherwise widened every expansion.
- **Session observer** (`memory/session_observer.py`, fed by the PostToolUse hook
  `scripts/hooks/session_observer_hook.py`, one file per session under
  `~/.genesis/sessions/<id>/`): each awareness tick sends sessions' observations,
  oldest session first and never mixing sessions in one model call, in batches of
  15 up to 50 per run within a 240 s budget (call site `21_session_observer`). A
  batch counts as sent only when its model call succeeded and its reply is the
  asked-for JSON (`{"notes": []}` is a valid empty answer); a session whose batch
  failed goes after the others on later runs, so it cannot starve them, and a run
  stops after two failed sessions (provider down). Every unsent line goes
  to the session's `tool_observations.backlog.jsonl` (only the observer writes it,
  so the hook's 500 KB gate on its own file never counts it), and lines a hook
  appended after the snapshot are re-read under the hook's flock. That backlog is
  the only retry path: the call asks the router not to dead-letter an exhausted
  chain. Each provider attempt is cut off after the `session_observer` settings
  domain's `attempt_timeout_s` (default 60 s, 10 to 70;
  `memory/session_observer_config.py`, read at the start of each run), or after
  half of what is left of the run when that is less. When a run settles, a waiting
  line whose hook timestamp is older than `backlog_max_age_days` (same domain;
  a whole number, default 14, 0 = no limit) is dropped; a line with no usable
  timestamp is kept, and settings that exist but cannot be read turn the limit
  off for the run. Observations of `mcp__genesis-memory__*` tools are removed
  when a session's lines are loaded and never sent. Notes are
  stored with their `source_session_id`, `assertion_provenance=self_inference` and
  class `fact`, tagged `session_note` plus one `obs_tool:<class>` per tool class in
  the batch (the tool's name; an MCP tool's server). Those tool-class tags stay
  on the memory's payload for counting but are kept out of the keyword index,
  the embedding text, query expansion and wing classification
  (`memory/tag_policy.py`); every run logs
  read/sent/kept/invalid/aged-out/memory-lookups-skipped counts.
- `procedure_recall` deliberately uses Jaccard tag-overlap
  (`learning/procedural/matcher.py find_relevant`), not hybrid retrieval.
- External-world recall results are provenance-wrapped (`wrap_external_recall`)
  — first-party memory vs knowledge-base is a load-bearing distinction.
- **Entity layer (WS-H Pillar 2)** — typed entity nodes with identity:
  `entities`/`entity_mentions`/`entity_links` tables (migration 0051),
  `db/crud/entities.py` (Python frontier BFS — one flat `IN`-list query per
  depth level, NOT a recursive CTE — bi-temporal edge validity,
  EXTRACTED/INFERRED/AMBIGUOUS provenance, `merge_entity` tombstone-with-
  redirect), `memory/entity_registry.py` (string→ID resolution tiering; fuzzy
  matches queue `entity_adjudication`), `memory/entity_seed.py` (curated spine
  incl. the repo-split rule). **Aliases** (`~/.genesis/config/entity_aliases.yaml`,
  `entity_resolution.normalize_content`) shape entity name keys and session
  keywords only, and expand an alias only where it stands as a prose word, so
  paths and identifiers (`src/genesis/cc/x.py`, `~/.genesis/cc-tmp`, `--cc`, `cc:x`) keep their text;
  stored memory text is kept as written (`MemoryStore` no longer rewrites it; until
  the stored-text repair, dedup also checks the old rewritten form). Editing the
  alias file re-keys nothing: existing `norm_name`s keep the old key until a
  re-key migration runs (as d20261209155417 did for the prose-only rule).
  **Stored-text repair** (data migration d20261215064530, planner
  `memory/alias_repair.py`, rows and planning shared with the read-only
  `scripts/alias_text_repair_dry_run.py` through `memory/alias_repair_rows.py`):
  puts back each path or identifier token the old rule rewrote, only where one
  original spelling is proven (linked knowledge unit, source transcript lines,
  install reference set, repo source text, slot names) and only in rows written
  before the fix reached disk (`fix_cutoff`, computed once and kept in
  `~/.genesis/backups/alias-text-repair-state.json`). It waits (retrying at boot)
  while a memory MCP server that started before the fix's arrival (the later of the
  delivering update's completion and the HEAD reflog move, plus 1 s) is alive, while the
  process table cannot be fully read, while a candidate memory still has a pending
  embedding the recovery worker has not embedded, or while a read it needs fails
  now (Qdrant, the embedder, a git or database read behind the cutoff), and
  reports any wait past 7 days as a health observation. Each attempt first appends the old
  text, payload content and vector of every copy it will change to its own 0600
  backup (`alias-text-repair-<ts>-<attempt>.jsonl`), then updates existing Qdrant
  points only (`update_vectors` + `set_payload`, never an upsert), then SQLite
  guarded on the old text, then records the repaired memories' anchors, then
  appends an `applied` marker for the chunk (verify judges only applied copies).
  Each attempt first puts any backed-up point that is out of step with its text
  back in step.
  `scripts/revert_alias_text_repair.py` restores each copy's earliest recorded
  state, and refuses until the migration has completed unless `--force`. The HEAD reflog it dates the fix from is read through
  `observability/head_reflog.py`, the one seam onto `scripts/lib/serving_commit.py`
  (also used by the graph census).
  **Adjudication drainer**
  (`memory/entity_adjudication.py`, migration 0065 `entity_adjudications`
  ledger): the hourly consumer of the `entity_adjudication` queue — a mechanical
  digit-guard rules out numeric-suffix pairs, then a two-model LLM judgment
  (`entity_adjudication` + flipped-provider `entity_adjudication_challenge`, both
  must agree) decides merge-vs-distinct. `propose_only` by default (records, does
  not apply); `live` would apply new-pair merges via `merge_entity` unattended,
  but is FENCED (runs as `propose_only`, settings lever refuses it) until
  issue #2742 adds a merge-time check on durable pair state. A cursor-managed reconcile sweep
  rediscovers historical fuzzy pairs. Both fuzzy scans (the sweep and resolution's
  `_closest`) go through `entity_registry.fuzzy_ratio_at_least`, which skips pairs
  whose cheap difflib bounds cannot reach the threshold (same matches, about 8x less
  CPU). The sweep's scan runs in a fresh single-worker spawn process per run (a
  thread held the GIL and slowed the server's other sqlite queries about 100x, #4877);
  a crash or a 2-hour timeout fails the job and leaves the cursor, so the slice
  retries next hour. The child imports the module from disk, so it runs pulled code
  before the server restarts. `_closest` still runs in a thread. Settings lever `entity_adjudication`
  (off/propose_only/live) + `GENESIS_ENTITY_ADJUDICATION_DISABLED`. Distinct from
  `memory/entity_resolution.py`, which is near-duplicate memory-PAIR dedup.
  **Human-approval apply gate** (`entity_adjudication_approve`/`_apply`/`_reject`
  MCP tools + `approved_at`): a `proposed_merge` applies only after a human
  approves. Apply runs per-row on an owned `get_raw_db()` `BEGIN IMMEDIATE`
  transaction — re-checks identity/direction/norm staleness inside the lock,
  atomically claims (`proposed_merge`→`merge`) so concurrent appliers can't
  double-merge, and marks stale *conditionally* (only while still
  `proposed_merge`) so a losing applier can't clobber an applied merge or a human
  `distinct`. Approval is invalidated at the write boundary when a re-adjudication
  changes the approved direction/identity/norms (`record_verdict`), and the three
  write tools refuse in a dispatched/unsupervised session
  (`is_dispatched_session_env`) so no autonomous path can self-approve an
  irreversible merge. Bitemporal timestamps are canonicalized at the write gate
  (`db/timeutil.canonical_iso`, migration 0050).

**Topic store (topic-lookup spec, PRs 1a and 1b)** — six tables (`topics`,
`topic_names`, `topic_members`, `topic_lines`, `topic_rejections`,
`topic_meta`), written through `db/crud/topics.py` only. Rows are never
deleted: retiring sets `retired_at`, and partial unique indexes over live rows
let a retired name, member or configuration topic be added again. A topic, name
or member write is insert-or-get (`Written(id, created)`); a card line is always
inserted; the retire helpers check the stored class in their own UPDATE. A call
that writes a row bumps `topic_meta.version` once, and a helper that owns its
commit ends its transaction on every path it returns through (found row,
constraint refusal, retire that matched nothing). Names are
keyed by `memory/topic_names.normalize` (NFKC, casefold, whitespace collapse,
edge punctuation and symbols stripped; a digits-only name normalises to empty
and is skipped). The data migration `d20261213182358_seed_topics` seeds, once
and in batched commits, one topic per active named entity (product, device,
repo, subsystem, person, org, host, install, project) and per active concept
mentioned at least 5 times on at least 3 distinct days; entities of one type
whose names match after NFKC, casefold and whitespace share a topic. The
configuration topics (peers, with an optional `names:` list in
`config/peers.yaml`, the model roster, and enrolled agent peers) are reconciled
by `memory/topic_config.ensure_config_topics` in a background task at every
runtime bootstrap (server, bridge and any other bootstrapping process), on its
own connection as one `BEGIN IMMEDIATE` transaction: a removed entry retires
its topic and a re-added one restores it, an unreadable source changes nothing,
and a concept named exactly like a configured model joins that model's topic.
Nothing reads the store yet; the `topic` tool arrives in the next PR.

**Consolidation (dream cycle)** — `memory/dream_cycle.py` (~1480 LOC):
weekly clustering (Sun 4am) persists a value-ranked worklist to
`deferred_work_queue` (`work_type="dream_synthesis_slice"`); a daily drain
(8am) processes a budgeted top-value slice. Destructive merges are gated on
`GENESIS_DREAM_CYCLE_LIVE` (env var, NOT a config key) and the drain is
**shadow-hardwired** (`dry_run=True`) — the live flip is a separate user-gated
change (#892). `_CapacityBreaker` aborts on consecutive provider exhaustion.
`_cross_wing_scan` writes `memory_links` even under dry_run — intentional
additive layer, not a leak. Weekly betweenness scoring also runs in dry runs.
The weekly run holds the runtime's `heavy_workload` flag (the watchdog and
Sentinel defer while it is set) and renews it after each clustering or
entity-resolution chunk in which more searches answered than failed, for at
most 6 h from the start (#6092): a stuck or mostly failing run loses it 2 h
after its last good chunk.
`dream_centrality_worker.py` snapshots the primary database in one admitted
read-only transaction, closes it, then builds and scores the NetworkX graph
in a separate user scope. The worker budget is 5% of effective memory and
half the effective CPU capacity, up to one core and 80% of the configured
resource-budget CPU allowance. A two-hour deadline bounds a hung worker.
The worker verifies its own kernel limits before reading the database. The
parent publishes the full nonzero ranking in an owned transaction after
validating the complete result. Failure before commit leaves the last good
cache available to the importance shield. `GENESIS_DREAM_CENTRALITY_DISABLED=1`
skips the worker and records the phase as unavailable.

The scheduled weekly report distinguishes complete, partial and aborted runs.
Only a complete run advances job health's last success. A failed phase or
preflight records a bounded problem summary. A discovery exception continues
through the scheduler's typed failure and reflex path, even after a semantic
partial result. A clustering or cross-wing failure makes the scan
incomplete. That includes a missing vector for a point a search uses as its
query; the cross-wing scan fetches vectors only for the wings it queries
with, not for the last wing, which is only searched. After an incomplete
scan, the previous worklist is kept only while it still has pending slices.
Otherwise the fresh value-ranked list is published, and the run and its
weekly report stay partial. A shield failure always keeps the previous
worklist, because a fresh list would be unshielded. If the pending-slice
count itself fails, the previous worklist is kept and the failure is
recorded. The count is read before the replacement transaction; the daily
drain is scheduled hours after the weekly scan. A published list replaces prior unclaimed slices in one SQLite
transaction, including when it has zero eligible slices. The commit publishes
the entire batch even if the caller is cancelled while SQLite is processing
it. Pre-commit write failures roll back the replacement and are reported as a
publication error. A writer close failure after the commit is reported
separately, with the batch counted as enqueued. Either marks the run partial.
The daily drain claims still-pending slices before rehydrating them.
Already-claimed slices can finish or retry. Failures in the later
maintenance phases affect weekly job health independently of publication.

**Importance shield (Phase 2c)** — `memory/dream_shield.py` +
`memory/dream_shield_config.py` (config: `config/dream_shield.yaml` + local
overlay; env kill-switch `GENESIS_DREAM_SHIELD_DISABLED`). Before enqueue, the
weekly pass removes high-salience members from clusters (skip-member) so the
merge path never consolidates them away: shielded if activation ≥ collection
percentile (production `compute_activation`), OR raw confidence ≥ a floor
(default 0.98, above the 0.95 extraction-default spike), OR betweenness
centrality ≥ the nonzero percentile. Thresholds freeze into each slice; the
drain re-checks live members via `shield_filter_live` (catches salience that
rose mid-week) and counts `shield_missing_thresholds` — which must be 0 before
any live flip. Centrality persistence widened from top-500 to all-nonzero
(`dream_centrality.py`) so the shield has
a real bridge-node population; `centrality_cache` gains its first reader.

**Graph backend is a SEAM (`memory/graphstore.py`)** — interactive traversal and
centrality run through a `GraphStore` protocol with two implementations: the default
`NetworkxGraphStore` (the in-process MultiDiGraph projection of `memory_links`)
and `FalkorGraphStore` (below);
opt-in `RequestDatabase` traversal declines NetworkX before projection and uses
the existing SQL tier on its owning connection, including pending writes. Healthy
selected FalkorDB retains projected-data semantics; its scoped fallback uses SQL.
Legacy NetworkX and centrality behavior are unchanged. The shared SQL traversal
uses exact delimited hex-ID cycle membership, so substrings, LIKE wildcards,
empty IDs and NULs cannot hide distinct TEXT nodes.
`memory/graph.py` is a facade that owns the single production instance and the
backend choice. The contract, and the reason the seam exists: a read that cannot
REACH its store RAISES `GraphUnavailableError` and never returns empty — empty
means genuinely empty. Collapsing the two is how a missing NetworkX import once
disarmed the shield above (an empty result read as "no bridges", wiping
`centrality_cache`). CI runs no type checker, so conformance is asserted by a
test rather than the annotation. Cache freshness is cross-process: besides the
`invalidate_graph_cache()` flag that every `memory_links` writer flips (13 call
sites, 9 modules), the store compares SQLite's `PRAGMA data_version`, so a write
committed by ANOTHER process is observed — previously the server served a
projection predating any dream-job write until it happened to write a link
itself. The token is stamped BEFORE the load on purpose: in WAL the read
snapshot is fixed at the first SELECT step, so stamping afterwards can pin a
projection that is missing a mid-load commit (MEASURED 2026-09-06). That preparation is now
used: `graphstore_falkor.FalkorGraphStore` is the second implementation, a
long-lived FalkorDB server reached over a unix socket, selected by
`config/graphstore.yaml` (`mode: networkx|falkordb`, shipped default
**falkordb** since the cutover bar was met: 14 days on a live install with zero
fallbacks). The default applies **where present only**:
`graphstore_config.selection()` keeps reads on NetworkX QUIETLY when `falkordb`
comes from the shipped file alone (no overlay sets `mode`) and no
`genesis-falkordb.service` unit is rendered and enabled (its `default.target.wants` link), publishing the selection with
`quiet_reason="engine_not_provisioned"` and no error, so the telemetry row is
neither a fallback nor a clock break (`graph_cutover.is_quiet_row`; a row only
partly quiet still breaks). An overlay `mode: falkordb`, and a unit that exists
but is stopped or failed, stay loud. `probe_falkordb` joins the steady-state
critical-failure probes when the unit is enabled or the selection says
falkordb, an overlay choice included (`runtime/init/learning.py`, decided at
server start). Bootstrap and install
arm the unit after rendering it from a verified engine (`falkordb_enable_unit`):
`enable --now` when it is inactive or failed, a plain `enable` when it is
running and disabled (a running engine is never started or restarted), nothing
when masked or listed in `~/.genesis/config/disabled_timers`; a failed start is
one WARNING line, never a failed bootstrap. The graphstore dashboard save
writes only the keys that changed, so an unrelated save never pins `mode`
into the overlay: the editor sends back what it showed (`__shown`) and a key
is written when it differs from that, type included; a client with no
snapshot is compared against the merged config (`routes/settings.py`
`_changed_keys`). It carries its own projection of
`memory_links` and applies the SAME visibility predicate — but at QUERY time,
over mirrored `invalid_epoch`/`deprecated` node properties, which closes the
future-`invalid_at` gap the NetworkX store states below. That closes the TIME
half only, and the other half runs the other way: `deprecated` is a
projection-time snapshot, so a memory deprecated after the last projection stays
visible here until the next one, where NetworkX hides it on its next rebuild.
Fresher on elapsed time, staler on every write — the write half bounded only by
how often the projector runs. Traversal follows the
lever and degrades falkordb → networkx → CTE; **centrality does NOT follow it**
and is pinned to NetworkX, because FalkorDB cannot compute betweenness and
`centrality_scores` has no fallback by design, so routing it through the lever
would turn a mode flip into a silent shutdown of the importance shield.
Three dialect facts were MEASURED against the live engine rather than read from
docs (2026-09-07): only the NAMED-PATH form works for hop-wise filtering, the
engine has NO temporal types despite its own documentation listing them, and a
loading engine answers `BusyLoadingError` — which is unavailable, never empty.
Acceptance: 400 live roots replayed through both stores, 0 node-set differences.
The engine itself (redis-server, redis-cli and the FalkorDB module) is the
hash-pinned `falkordblite` wheel, installed into Genesis's venv by
`scripts/lib/falkordb_install.sh` before the editable install. The unit never
runs it from the venv: `scripts/lib/falkordb_engine_check.py` checks every
engine file against digests COMMITTED in `scripts/lib/falkordb-engine-digests.txt`
(generated from the pinned wheel files and regenerated on every pin bump; the
installed wheel's RECORD is not trusted, since pip does not re-verify an
installed wheel), copies them to `~/.genesis/deps/falkordb/<version>-<wheel
tag>/`, re-checks the copy and writes its `engine.sha256`, which the unit
re-checks on every start (a drift check; the sandbox is best-effort, so the
provision-time re-verify is the integrity check that holds). The
version-tag directory means a pin bump never replaces a running engine's files;
`bootstrap.sh` removes copies no unit loads (none while the unit has a drop-in),
and a copy another account could write is rebuilt, never reused. If the
hash-pinned package does not install, `bootstrap.sh` stops before the package
install and `install.sh` skips it, so the engine is never fetched without its
hashes. It needs glibc 2.38+ (Ubuntu 24.04)
on x86_64 or aarch64, and `install.sh` and `bootstrap.sh` refuse anything else
before installing it; `update.sh` refuses before fetching once it runs code that
carries this check (the first update to it runs the old `update.sh`, which merges,
then rolls back when bootstrap refuses). The unit is `Type=simple` with a PING readiness
poll, because the wheel's redis has no libsystemd to notify with, and a deploy
moves an engine onto a different module only when systemd reports it inactive
or failed (a running engine, or one whose state cannot be read, keeps its unit)
or `GENESIS_FALKORDB_SWITCH=1` asks for it (on a running install through
`update.sh --take-template genesis-falkordb.service`, since bootstrap refuses
under a live server; then restart the unit).
The FalkorDB projection is rebuilt hourly by `genesis-graph-project.timer`
(`memory/graphstore_project.py`); that schedule is its staleness bound. Because
`install.sh` starts the engine before genesis-server has created the database
(bootstrap seeds it first), `install.sh` projects once after it starts the
server, when the engine is active: it waits up to 120 s for the two tables
the projector reads, then starts `genesis-graph-project.service`; a timeout
leaves it to the hourly run. The graph-engine probe membership is decided at
server start, so a
`mode` change made live joins or leaves the critical-failure probes at the
next restart. The
engine keeps no data on disk, so its unit also (re)starts the projector on
every start, restarts included; a projection already running against the
engine that just died is stopped and run again (`ExecStartPost`, issue #3035): a restarted engine is
re-projected at once instead of serving fallbacks until the next hourly run.
After a restart each process's next read finds its pooled connection closed;
`graphstore_falkor._read` retries that one READ once inside the same deadline
(MEASURED: the failure takes about 1 ms and the retry answers), and the row
records `retried`, which breaks the cutover clock like any other failure. Before the swap, the projector runs the callers' own traversal and
marker queries on the new graph (`graphstore_falkor._WARM_TRAVERSALS`) and prints
the outcome (`warm-up: ...`) in the unit's journal. Engine time for the first
read of a freshly projected graph was 52-358 ms where later reads took 1-3.5 ms,
and each read timeout recorded from 2026-10-21 to 2026-10-26 was that first read
during a container I/O stall; with the warm-up the first read took 1.2-2.9 ms in
15 of 15 test runs. A warm-up that fails logs a warning and publishes the graph
cold.

 At runtime only `graph.traverse()` READS the engine (the projector
writes it, the health probe pings it): its callers are `memory_recall`
enrichment (MCP, and genesis-server's tool API), `memory_expand`, and
`drift_recall` (MCP drift mode and the ambient worker). Recall's own graph step (`graph_expansion.py`) reads
`memory_links` through SQL and never touches it.
**Every traversal outcome is recorded** for the default-on cutover (owner gate:
14 days in falkordb mode with zero fallbacks): `eval_events` rows
(`event_type="graph_traverse"`, `dimension="system"`) built by
`memory/graph_telemetry.py`, one per caller call, with the configured mode, the
store that answered, and the exception class of any fallback, selection failure
or error. Each such event also names the process at that moment (pid, start
ticks, age) and, for a read that timed out, the store's own account
(`GraphUnavailableError.diag` from `graphstore_falkor._bounded`): its budget,
how far past the deadline it fired (`late_ms` — large means the caller's event
loop was held, about zero means the engine did not answer), the function names
and lines of the 16 innermost awaits it cancelled, the connection the client's
pool was about to hand out (`conn`: `no_client`, `new`, `idle_open` or
`idle_closed`, read before the read; `in_use`: reads already in flight), and the
container's PSI stall time across the wait. The report names the phase those
frames put the wait in (`construct`, `connect` or `reply`; a row from before the
connection reading prints `unknown` unless its frames alone name the leg). Rows carry `primary_ms`, a latency spread of answered traversals per store, and
the report prints each reset's cause. The engine unit keeps its own record of
slow moments (`--slowlog-max-len 4096`, `--latency-monitor-threshold 100`).
A call's first fallback, retry, selection failure or error is also written as
its own row the moment it happens, so a process killed mid-request cannot lose the
evidence that the clock broke. A row that fails to write is carried as
`prior_write_failures` on the next row and appended to
`~/.genesis/telemetry/graph_traverse_lost_writes.jsonl`, which outlives the
process. `graph_traverse_prune` deletes rows, and file lines, older than 30 days;
kill switch `GENESIS_GRAPH_TELEMETRY_DISABLED=1`.
The fallback WARNINGs alone could never answer this: MCP servers log to stderr,
which never reaches the journal.
A memory server started before that code was deployed traverses without writing
anything, so genesis-server also runs an **hourly census** (`graph_traverse_census`
job, `:45`, `memory/graph_census.py`): one `eval_events` row
(`event_type="graph_traverse_census"`) listing each live
`genesis_mcp_server.py --server memory` process with its start time, every
commit the main checkout has held since it started (read by
`scripts/lib/serving_commit.py`, the reader the deploy scripts use, which refuses
on a reflog gap, a move in the start second, a clock step back or git's expiry
cutoff), whether ALL of them contain the telemetry module (a module imported
after start loads whatever is on disk then), plus whether HEAD has the module
and whether the graph-read path is dirty (`graph_census._RUNTIME_PATHS`: the
graph and graph-store modules, their callers, direct pressure/DB telemetry
helpers, the environment and config
loaders, `config/graphstore.yaml` and the two entry scripts; owner ruling
47bd37e025174c66 narrowed it from all of `src/`, so an early local run of
unrelated code does not cost the clock). Git runs with `--no-optional-locks`,
so the hourly read never takes the index lock a deploy needs. Since schema 2
("conservative unknowns", rules in `memory/graph_census_proof.py`) a server's row
is clean only when three more things are PROVEN, each derived the way that
server derives it, never from the census process's own state: its code source
(its `argv[0]` is in main's `.venv/bin` and the `pyvenv.cfg` CPython finds from
that raw path is main's, it runs main's own server script, no
`PYTHONEXECUTABLE` or dotted `-W`/`PYTHONWARNINGS` category is set, and nothing
that venv's site-packages, the directories its `.pth` files add (main's `src`
included, searched for customize modules), `PYTHONPATH`, the script's directory
or the system `sitecustomize` can load replaces main's `genesis` or any module
the server imports at runtime), its kill switch (what
it runs with: the memory lifespan's router reloads its secrets file with
`override=True`, so a key the file carries beats the exec-time value; the file
counts only if it and every symlink met resolving it, including links inside a
link's own target, are unchanged by ctime since the server started, and a
missing or changed file is unknown, except that a file changed only in keys the
census does not read is carried: each row records `secrets_digest`, a hash of
the six keys it reads, and the next census proves a changed file whose current
values hash the same for the same pid and start (`carried: true`; the latest
census row only; never when the file names `SECRETS_PATH` or
`GENESIS_REPO_ROOT`); the file is the one the resolver picks now, and a
fallback past an absent `~/.config/genesis/secrets.env` counts only when that
directory and every symlink on its path are unchanged by ctime since the server
started, since a changed one may have held the file it loaded (#4278), and a
fallback from another checkout's file to `~/genesis/secrets.env` is unknown;
nothing else in `~/.config` is read),
and its database
scope (the primary database is fixed at import from the exec env or the root
default, and a path in the file becomes a second one; `foreign` only when every
one of them differs from the live database by `(st_dev, st_ino)`, no symlink on
those paths changed since the server started, and none of its open descriptors
is the live database, since the open handle is what a long-lived connection
uses; unreadable descriptors are never foreign; and only for a server whose
code is proven). The census host must also hold the live database it names
open (`live_db_moved` otherwise). The threat model is accidental drift (owner
ruling): deliberately constructed inputs, such as a swapped ancestor directory
or forged bytecode, are documented residuals in the module docstring. Anything unproven
lands in `unknown_reasons` or `telemetry_off: null`, and the verdict reads the
row as not clean, so the clock waits for that server to restart. Since schema 3
the census covers the other traversal producers it can see in `/proc`, not
only memory servers:
- ambient workers: the same source proof against main's worker script, with the
  switch and database taken from the launch environment, since the worker loads
  no secrets file;
- the census host's own row, proven from where its genesis modules actually
  loaded;
- any other python process on main's venv (found by its absolute interpreter
  path, or by resolving a bare `python` through its own PATH): history and
  database scope only (owner ruling). One that is unprovable only because it
  runs under another Genesis home or its interpreter cannot be resolved
  (another session's test run or one-off job) does not hold the clock while
  its reported start is at least 2s inside the 2h30m history lookback (owner ruling
  9931626424ee4c6c); an older one still does;
- replay, listed as excluded because it is not live traffic (owner ruling);
- another bridge or server beside the host, always dirty.

A census-level `head_history_telemetry` checks every commit HEAD held in the
last 2h30m, so the CODE HISTORY of a process that lived and died between two
censuses is still covered; its source and switch are not. Every producer row
uses the memory servers' database rule above. The cutover clock can only start
at a census with no producer that could be running older code; a row of an older schema reads dirty
("predates the current census contract"). Pruned with the telemetry rows.
**The verdict** is `scripts/graph_cutover_report.py` over the pure
`memory/graph_cutover.py`: PASS needs 14 days on the clock, at least 100
falkordb-served traversals and falkordb traffic on at least 10 UTC days in the
last 14. Outcomes are an allowlist (`primary` counts, `cancelled` is neutral but
reported, anything else restarts the clock, as do a non-falkordb `configured` or
`served`, a dirty census row and a census gap over 2h15m). Lost writes, an
unreadable row, a stale or missing census, or telemetry switched off make it
INCONCLUSIVE. Exit 0/1/2 = PASS/NOT_YET/INCONCLUSIVE, 3 = the report failed.

Freshness has one stated boundary: all 13 `invalidate_graph_cache()` sites are
`memory_links` writers, while the visibility predicate below reads
`memory_metadata`. Deprecation is covered incidentally (its writers rewire
links); TIME-DRIVEN expiry is not — a future `invalid_at` arrives with no write
event, so a quiet process serves the memory until an unrelated rebuild
(measured exposure: 114 memories, 4 with edges).

**Traversal is visibility-filtered (2026-09-06)** — every graph backend, and the
recursive-CTE fallback, apply the SAME predicate normal recall applies:
bitemporally-expired (`invalid_at <= now`) or `deprecated != 0` memories are
absent from the graph, root and neighbours alike. Previously `traverse()`
applied neither, and its consumer (`mcp/memory/core.py`) emits raw memory_ids
into `graph_neighbors` with no hydration — so the model was shown, as live
context, memories `search_ranked` and `graph_expansion` deliberately hide.
MEASURED on the live graph: 11.3% of edges, 23.8% of top-5 slices, and 6.5% of
roots whose neighbours were ENTIRELY hidden memories. The predicate deliberately
ignores `valid_at` (the bake-off oracle's as-of shape would hide the 5.7% of
rows with a NULL `valid_at`). Consequence to carry into MW-5: this also shrinks
the graph `centrality_scores` runs on, hence the shield's bridge-node
population.

**Shadow entity lane.** The shadow recall probe resolves query n-grams using
the entity name index. It follows matching merged names by entity ID and puts
active name matches ahead of redirects for the same n-gram. Fuzzy extraction
uses its similarity scorer and candidates from the same type or concept cluster.

**Labelled neighbours (2026-11-25, memory spec MW-11)** — `memory_expand` and
`memory_recall` neighbours carry a `relation` (`supports`/`extends` read as
`similar`, an untyped FalkorDB edge as `linked`, a typed edge as its type;
depth 2 as `via <relation>`, the type of the path's last edge) and, where the
text may be shown, a `label`: a few words of the neighbour's own text
(`memory/neighbour_labels.py`: indexed SQLite lookups decide what may be
labelled, then one batched Qdrant `retrieve` off the loop reads the text; the
hook runs only the SQLite half on its pooled read connection). The proactive hook's breadcrumbs get the same labels
(`→ id:x (six words)`, `related_ids` unchanged). No label for a credential entry
(the reference store's row test, plus the point's own credential header or tag:
older entries still hold the value in their text), external or unknown-origin
text (the injection gate's predicate, stored origin first; no origin at all
counts as unknown), garbage, a missing point, or a hidden memory the caller did not
ask for; the hook never labels a hidden one. A failed credential, origin or
(without opt-in) visibility read withholds every label in the response. An expand
records its launch-time Claude Code session id, its nearest `claude` process pid
and that process's start time (`claude_pid`, `claude_started`) on its
`recall_used` event, and the hook's recall trace records the hint ids shown
(`hints`). Nothing reads them together yet: the followed-link read (a one-off
query, 14 days after deploy) can join the two on the process, since
`cc_sessions.pid` maps each traced conversation to it, and falls back to the
session id where a row has no pid. The session id alone goes stale after a
conversation reset, and a process's newest `cc_sessions` row can be a background
agent's. Attribution is per process: one Claude Code process's conversations and
agents count together. MEASURED on a live install: hook
label step p50 6-13 ms, max 14-28 ms over 20 prompts per run.

**Ruling candidates (2026-11-28, memory spec Amendment A PR 2)** — wired (live
in Claude Code sessions started after the deploy, since Claude Code reads its hooks
at session start, and once the server has created the table): the Stop/SessionEnd hook `scripts/structured_answer_capture.py` (skipped in
dispatched sessions; reads the transcript's last 25 MB; never stops a turn)
runs `scripts/structured_answers.py`, which reads answered
`AskUserQuestion` results from a Claude Code transcript (the `toolUseResult` of
the answer record) into the `ruling_candidates` table, one row per answered
question: the question, its options, the answer, the labels it chose, any free
text, notes, code/PR anchors (`entity_anchors`), session, branch and time. Only
`entrypoint == "cli"` results of a main-session `AskUserQuestion` call in the same
transcript count (an SDK harness can answer the tool itself, and another tool's
answer-shaped result is not an answer;
sub-agent records are skipped). Every stored text passes the known-values
redaction then the pattern scrub, after the label match; `redaction` records
`patterns_only` when the known values did not load. Rows are keyed by
(`tool_use_id`, question index), so re-reads and resumed copies add nothing.
These are RAW captures, not rulings: nothing that reads rulings
(`ego_directives` and its readers) selects from this table, and a later judge
decides which become rulings. `scripts/backfill_structured_answers.py` fills it
from past transcripts (dry run by default; `--apply` refused unless the known
values load). Growth follows the owner's answer rate (MEASURED: 2,400 answered
questions in 14 days on a live install), so no prune: the rows are the history a
judge and a lapse job read.

**Ruling judge, SHADOW (2026-12-03, memory spec PR 3a-2)** — wired (live in
sessions started after the deploy, once the server has created
`ruling_verdicts`). After its capture, `structured_answer_capture.py` starts
`scripts/ruling_judge_worker.py` detached, rate-limited across the machine by a
stamp under `~/.genesis/session_awareness/`; the worker runs
`genesis.memory.ruling_judge.run_once` under one machine-wide lock and refuses
dispatched sessions. Each run scrubs every candidate through one fail-closed
egress function (known secret values, then the text in canonical form with
invisible characters removed and look-alikes folded, the shared credential
scrubber, whole-component location and email placeholders backed by a final scan
of the same table plus anchors it must always consume, and a credential scan; a
location shape the table lacks entirely is not caught; a change to any egress
source file re-checks withheld rows; nothing is sent when the known values or the scrubber fail to load, a row
with any other finding is stored `skipped_secret`, and text that cannot be encoded
is never sent), asks
the decision client `ruling_kind` and `ruling_session_only`, and asks Haiku (the
shared headless runner) for a one-sentence restatement that must not copy the
owner's free text. Verdicts go to `ruling_verdicts` (one row per source item,
per-stage state, attempts, `judge_version`; SQL in `db/crud/ruling_verdicts.py`); answers are stored as they land, and a provider-wide fault never uses an
attempt. Batch sizes and limits live in the module docstring. Nothing reads
verdicts as rulings; per-anchor scope stays `not_run` until PR 3a-3. Levers:
`config/ruling_judge.yaml` (`mode: off | shadow`) and
`GENESIS_RULING_JUDGE_DISABLED=1`.

**Merge link rewiring** — the live merge (`_synthesize_and_deprecate`) COPIES
each original's external `memory_links` edges onto the synthesis
(`memory_links.copy_external_links`) so they don't dangle on the soft-deleted
original; COPY not MOVE keeps rollback reversible (it hard-deletes the
synthesis's links). The originals' now-stale edges are aged out by
`dream_link_repair`'s second pass at `deprecated_edge_prune_days` (config,
default 30 — must exceed the rollback review window), preserving ONLY the
synthesis→original provenance `extends` edge (ordinary `extends` from
`auto_link` is pruned). Age comes from the authoritative `deprecated_at`
column stamped at merge (the synthesis's `created_at` is unreliable —
`store()`'s exact-dedup can return an old pre-existing memory); non-dream
deprecations leave `deprecated_at` NULL and are never pruned.

**Relationship classifier (MW-2 lean keystone)** —
`memory/relationship_classifier.py`: coarse relationship judgment
(`duplicate`/`contradicts`/`succeeded_by`/`distinct` + confidence) between two
candidate memories, generalizing `entity_resolution.check_semantic_overlap`
(call site `dream_cycle_relationship_classify`, free-SLM chain, fail-safe
`distinct@0.0`). This is the function MW-5's merge gate consumes on ≥0.95
nominees; NOTHING calls it in the runtime yet (probe:
`scripts/dev/mw2_classifier_probe.py`, read-only vs a DB copy). Migration 0082
added five NULLable stamping columns to `memory_links` (`proposed_type`,
`confidence`, `classifier`, `review_state`, `safe_for_boost`) — NULL
`safe_for_boost` = boost-eligible (legacy default), no backfill, CHECK/PK
unchanged. Measured 2026-08-11 (n=300 sampled from the FULL ~197k-pair
similarity population — strength ≥0.75, synthesis-provenance excluded by
source marker, unordered-pair-deduped, boost-visibility-filtered, 0
fail-safes): 73.2% distinct / 16.4% duplicate / 10.0% succeeded_by / 0.4%
contradicts; ~17% of sampled edges had recall-hidden endpoints. `duplicate`
~80% hand-scored accurate, `contradicts` OVER-CALLED (bug↔fix pairs) — so
MW-5 must
challenge contradicts verdicts adversarially before acting, and the deferred
MW-2b machinery (candidate_similar type + CHECK rebuild + write-path change +
boost gating) is evidence-parked, not planned. The similarity linkers
(`linker.py` auto_link 0.90/0.75, `connection_pass.py` 0.80) still write
`extends`/`supports`/`related_to` — types recall ranking never reads
(`neighbors_of` is strength-only; type matters only via the `contradicts`
deny-list).

**Do not touch:** the drain's shadow hardwiring; the dry_run-independent link
write. **Trap:** with no embedding provider registered, memory silently
degrades to FTS5-only (see routing-providers entry).

**origin_class (WS-3 B0):** every store stamps
`owner | first_party | external_untrusted` into the Qdrant payload,
`memory_metadata`, and (KB paths) `knowledge_units` — derived in
`provenance.derive_origin_class` (explicit kwarg wins; external pipelines
outrank `source_subsystem`; `curated` is external BY DECISION — authority
tier, not authorship). Store-time derivation is conservative-first-party for
unknown internal writers; the fail-closed unknown→external rule lives only
at gate time (`security/immunity.py`). Migration 0053 backfilled history
(no owner heuristics); `scripts/backfill_origin_class_qdrant.py` mirrors the
payloads idempotently.

**Judgment axes (DARK — written, no reader):** `memory_metadata` carries six
write-only classification columns stamped at extraction time and consumed by
nothing yet — `speech_act` + `speech_act_confidence`
(# GROUNDWORK(mw-5-speech-act-protection)), `assertion_provenance`
(# GROUNDWORK(mw-4-provenance-weight)), `durability` + `expires_at`
(# GROUNDWORK(mw-4-durability-ttl)), and `preference_domain`
(# GROUNDWORK(mw-4-preference-domain) — the domain a preference is scoped to,
so a later conflicting preference coexists as a different-context truth
instead of overwriting). Contract + normalizers in `memory/judgment.py`;
distinct from `origin_class` above, which is a pipeline-trust label. Expiry is
opt-in (`durability='temporary'` + an elapsed `expires_at` only), so an
unclassified row never expires.

## 2. Execution — CC sessions (DirectSession)

Spawning, tracking, and recovering Claude Code sessions — Genesis's hands for
any task bigger than an LLM call.

Machine connectors can adopt a prepared `cc_sessions` receipt through the same
native runner (`cc/managed_session.py`, `DirectSessionRunner.adopt`), rather than
adding another execution queue. This opt-in mode registers before start hooks,
uses the existing background breaker plus a fail-closed effective ceiling,
keeps external unattended provenance, and supervises cancellation/deadline
cleanup. Structured terminal state and private full artifacts distinguish model
failure/partial output from legacy completion. Receipt retention and boot orphan
reconciliation prevent automatic replay; live registered work is excluded from
the stale reaper. It is a native primitive, not an enabled peer transport. See
`docs/reference/native-managed-sessions.md`.

Roster-eligible managed API turns now select a provider through enforced
tool-disabled, empty-MCP readiness checks before executing their task once.
Only provider refusals advance the configured roster; post-start failure never
switches providers or parks work. Preflight consumes the original deadline and
held native capacity. Selection/endpoint attribution uses one roster snapshot,
with additional metadata writes on an owned DB connection. The recovery worker
shares the OAuth-compatible readiness helper. `cc_fallback` is a non-routing
**Fallback** observation in the neural monitor for conversations and managed
turns; actual committed outcomes, not readiness alone, establish success.

Contained native peer requests take a separate public-context constructor before
private profile/identity/MCP builders. Explicit tools-free and exact-facade
invocation modes share owned scopes, helper processes and the receipt deadline.
The complete managed operation isolates provider observations and private
diagnostics, while ordinary same-owner work keeps its current behavior. Failed
drain retains native ownership; no contained transcript pointer is fabricated.
This primitive does not grant foreign admission; the native conversation binding
selects it only after explicit shared authorization and immutable trust checks.
See `docs/reference/peer-execution.md`.

Ordinary streaming and readiness share final-effective quota classification:
allowed/warning and explicitly usable overage are not refusals, and a later
allowed event supersedes a rejection. Result and no-result streaming paths
preserve usable answers, real refusal health and dropped-output replay guards.

A managed peer turn knows its deadline (`cc/turn_deadline.py`, #5933): as the last
step before the launch, after provider readiness, `managed_fallback.execute_selected`
adds the stored deadline and wrap-up time to the launch system prompt (and the
research budget when the turn has tools), never to the request, so its receipt
fingerprint is unchanged. A same-owner turn
also carries `CCInvocation.managed_turn`, whose span-settings variant pins at most
8 helpers at once, no nesting, no Workflow tool and a 120-search WebSearch budget,
and registers `scripts/hooks/turn_deadline_hook.py`
(PostToolUse and PostToolUseFailure), which tells each agent to wrap up. A
contained segment refuses the marker.


```yaml subsystem-map
entry: execution-cc
modules: [cc]
verified: 37e124b54 2026-11-08
```

Verification refresh is limited to advisory CLI identity below; other execution
evidence retains its dated basis. Structured-result classification can retain
`CCError.cc_session_id` without changing error/replay policy. Existing invoker
spans expose reported identity/source and wrapper return state as optional
attributes, separate from the Genesis `session_id` column; private execution
omits the new attributes. Missing metadata is unknown, never acquisition or
complete-attempt evidence. See `docs/reference/inbox-attempt-identity.md`.

- **Foreground model billing routes** (`scripts/gmodel`, `cc/gmodel_routes.py`,
  `cc/gmodel_settings.py`): Kimi K3 and MiMo V2.6 Pro select subscription, native
  API or OpenRouter from the isolated `gmodel.models` catalog. Auto recomputes at
  launch/resume and prints why it passed over a cheaper route; provider errors
  never switch billing routes. The chosen route (endpoint, bearer credential,
  model slots, context, effort, compaction/thinking switches) is pinned in the
  child environment AND an owner-only `--settings` file, which outranks user,
  project and local settings across mid-session reloads and `/cd` (except a
  `maxEffortLevel` cap, where the lowest file wins; the launcher warns). Managed
  settings outrank it and are a documented residual, not checked. Pass-through
  arguments follow a fixed grammar (`gmodel <name> [--route R] [claude args]`)
  and are refused or read as headless by whole token. The model holds until
  `/model`, which keeps the endpoint and key; the OpenRouter route's launch
  notice says a Claude ID there bills per token, and Kimi routes say Alt+T
  drops thinking (on the subscription, K2.8 Preview); `--effort` and
  `--autocompact` are announced as outranked by the pins. Catalog loading is strict for
  catalog members only, and selection validates only the requested entry;
  native tiers never load the catalog, and a flat roster peer never fails on it
  (a strict failure falls back to the lenient roster path). Published endpoints remain
  unverified until live acceptance; these entries never join the automated
  failover roster.
- **Replay-unsafe CC outcomes do not enter full-tools recovery, failover or
  durable parking.** Stream truncation and overloads with known-work or MCP
  evidence share this boundary; provider diagnosis remains available as a
  cause. Missing/unusable overload turn counts remain retryable by explicit
  policy, not proof of pre-work failure. See `cc/exceptions.py`,
  `cc/transient_retry.py` and `docs/reference/inbox-replay-safety.md`.
- The continuous Ego window driver wraps the Claude Agent SDK. A launcher
  owns the process group and waits for a durable run receipt before starting
  Claude Code. The driver groups results at the CLI's idle boundary, reports
  per-turn usage, and reports whether replay is safe after a transient error.

- **`gh` holds NO GitHub credential in any dispatched session — the SESSION may
  still reach one** (`cc/invoker.py` `_sealed_gh_config_dir` / `_gh_hardening` /
  `_build_env` / `_assert_no_gh_credentials`). The headline is split that way
  deliberately; see the SCOPE paragraph below, which used to contradict it. The
  sealed `GH_CONFIG_DIR` used to carry a copy of the operator's `hosts.yml`, so
  every gh-allowlisted dispatch ran with the operator's own scopes (install-
  specific; on the box where this was measured, `delete_repo` among them). The
  copy is gone and ALL FOUR of gh's documented credential variables are pinned
  empty for EVERY dispatch (`_GH_CREDENTIAL_ENV`, enumerated from
  `gh help environment`: `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`,
  `GITHUB_ENTERPRISE_TOKEN`) — they outrank `hosts.yml`, so an inherited value
  would beat the seal. Pinning `GH_TOKEN` ALONE was the first version and was
  bypassed: MEASURED, `GITHUB_TOKEN` wins over an empty `GH_TOKEN`, and gh
  documents the pair on one line.
  **Pinned again at the settings level**: Claude Code applies settings `env`
  AFTER launch, so a user or project settings file could otherwise restore a
  credential or `GH_CONFIG_DIR`. Every dispatch passes `--settings` carrying the
  same pins (`_settings_env_pins`, written by `cc_span_settings_path` to a file
  named by a hash of the pins). MEASURED on CC 2.1.280: `--settings` env beats
  both project settings env and the inherited environment.
  **Enforced by `_assert_no_gh_credentials` at the launch gate, UNCONDITIONALLY** —
  not by `_assert_hardening_present`, which `_launch_env` calls only for an
  invocation declaring a Bash allowlist. The credentials were briefly inside the
  per-binary hardening, which made an every-session claim depend on an invocation
  shape that, once no profile declares an allowlist, never occurs: the pin was
  written by the builder and verified by nothing.
  **"Every dispatch" means every `CCInvoker` dispatch, plus the dashboard's
  update sessions** (`dashboard/routes/updates.py`), which start `claude -p`
  outside the invoker and import its set and gate instead of keeping a second
  list. Tier 3 (`_spawn_detached_cc`) sets the four names empty as the last
  change to the environment and passes `_assert_no_gh_credentials` before the
  session's log is opened or a process starts; a refusal raises. Tiers 1/2 are
  started by the generated orchestrator script, which cannot import genesis
  while an update is replacing it: `_apply_supervised` substitutes the invoker's
  set into the script (`GH_CREDENTIAL_ENV`) and `spawn_cc` sets those names empty
  after the inherited environment. The orchestrator process itself keeps the
  server's environment, and so does `update.sh` on the direct path
  (`_apply_direct`, which starts no session); an `update.sh` a tier session runs
  inherits that session's pins. Two limits: these sessions pass no
  `--settings`, so the settings-level pin above does not apply to them, and the
  script's `spawn_cc` sets the names but does not run the gate
  (`tests/test_dashboard/test_update_template.py` runs the written script and
  applies the gate to what the session received). A session started outside
  both the invoker and the update routes does not go through this gate.
  **"`gh` holds no credential" is the claim; "the session is unauthenticated" is
  NOT** — tool scope decides the second, and a profile permitting `Read` with an
  outbound tool can still reach a credential FILE, which no env pin touches.
  **The allowlist entry is classified in one of three states** — hardened,
  deliberately needing none (`jq`), or unreviewed and REFUSED. A raw lookup plus a
  skip was a denylist in allowlist clothing: `git` would have been permitted
  unsealed, and `git -c core.pager=…` / `-c alias.x='!sh'` runs a program of its
  own accord exactly as gh does. MEASURED on the shipped guard, varying the ENTRY:
  `/usr/bin/gh` is permitted (rc=0) while a raw lookup misses — a real unsealed
  launch, which `basename` closes; `"gh "` is refused for every command (rc=2),
  because the guard's first-token split cannot emit whitespace, so stripping it is
  normalisation and closes nothing.
  **`reconcile_gh_seal()` runs at startup**, from the unconditional credential
  self-heal, because the seal's own stale sweep is reachable only from an
  allowlisted dispatch — so once no profile declares one, an install that ran the
  copying version would keep the token forever. The sweep still runs on an
  allowlisted launch and is what keeps the seal correct afterwards (VERIFIED on a
  live seal, `['config.yml','hosts.yml']` → `['config.yml']`) — it is maintenance,
  not the migration.
  **The rewrite addresses the seal by DESCRIPTOR, not by path**, and that is a
  consequence of making the sweep live: four path-level link checks were added one
  per review round and each round found the next spelling — a symlinked seal
  directory; a symlink named `config.yml`; the lock file one directory up, opened
  in a truncating mode BEFORE any of those checks ran; a HARDLINK, which
  `is_symlink()` cannot see and which satisfies every name, mode and content test
  because it IS the same inode; and a FIFO, which is none of the types the
  denylist named and which `is_file()` also rejects, so it was dropped from the
  comparison set entirely and the seal read as CLEAN. Two of those are worth
  spelling out. The hardlink made `_seal_matches` report CLEAN while a writable
  name outside the seal owned gh's `config.yml` — MEASURED, an alias was written
  through that name and read back from inside the seal, reopening the escape the
  seal exists to close; a 0500 directory is the only write protection and a second
  link goes around it. The FIFO was read THROUGH by gh, which adopted the account
  in it, and under a name in `desired` it would have HUNG the check itself, since
  reading a pipe with no writer blocks indefinitely.

  A sixth defect was not a file type but a TIME-OF-CHECK gap: the first version of
  the type allowlist inspected each name once and then re-read the content by name,
  so the gate described one inode and the bytes came from whatever the name pointed
  at by then (MEASURED by review: one false-CLEAN in ~500k trials against a racing
  writer). Every gate is now answered from one open descriptor per entry —
  `O_NOFOLLOW` so a link raises instead of resolving, `O_NONBLOCK` so a pipe cannot
  block, `fstat` on that descriptor, and the bytes read from it.
  So the seal is opened once with `O_DIRECTORY|O_NOFOLLOW`, every chmod, scan,
  unlink and create runs against that descriptor, each file is created
  `O_EXCL|O_NOFOLLOW` (a fresh inode at `st_nlink == 1`), nothing is kept, and
  `_seal_matches` checks `st_nlink` too — because it is what decides whether the
  rewrite happens at all. LIMIT: a symlinked ANCESTOR still resolves; that needs
  `openat2`/`RESOLVE_NO_SYMLINKS`, and it is stated in the code rather than implied.
  **SCOPE — do not over-read it:** `GH_CONFIG_DIR` is pinned only on the
  allowlisted path, so a session with `Bash` and no declared allowlist still
  reaches the credential on disk (MEASURED: an empty `GH_TOKEN` alone does not
  de-authenticate). Widening that pin by origin was measured wrong twice over and
  is documented in `.claude/docs/background-sessions.md`; the remedy is denying
  `Bash`, not an env pin.
- **NO dispatch profile grants Bash** (`cc/direct_session.py`,
  `_PROFILE_BASH_ALLOWLIST` is `{}`). `steward` was the only one — Bash restricted
  to `gh`, for upstream-PR stewardship — and it was REMOVED 2026-09-26 having never
  run (0 sessions, vs 257/167/154 for the three busiest). Removed rather than
  confined because four MEASURED facts converge on one unbuilt mechanism: `gh` runs
  arbitrary programs via its own config (closed by the retained seal); `gh` READS
  arbitrary files via `-F`/`--input`, so a tool-scope denial of `Read`/`Glob`/`Grep`
  cannot make "no file reads" true while `gh` is permitted; `gh` WRITES to
  caller-chosen paths; and per-profile denials are re-enablable via
  `tool_exceptions` absent a protected set. All four want a SUBCOMMAND-level
  allowlist. An operator lever gating the profile was built and discarded — a lever
  moves the decision without making the enabled state safe.
  **The mechanism is retained and is NOT dead code**: the allowlist map, the guard
  registration and `_BINARY_HARDENING` all key on the BINARY, so an install granting
  `gh` to its own profile via `genesis.cc.profile_overlay` still gets the sealed
  config dir and the program-route pins. An empty map is a statement about shipped
  profiles, never about the machinery. Rationale, and the bar for re-adding one:
  `.claude/docs/background-sessions.md`, "Why the one Bash-enabled profile was
  removed".
- **The slot door heals a bare slot — by CONSENT, never silently**
  (`scripts/cc-slot.sh`, the block above every latch; probe:
  `cc/slot_liveness.py`, a /proc walk for a live claude under any pane pid —
  never `#{pane_current_command}`, which reports `bash` for the canonical
  launch WHILE claude runs). A slot existing as a bare shell made
  `new-session -A` silently attach and discard the launch command — the
  operator landed at a prompt, every time, for weeks. The door now probes,
  DISCLOSES what it found (a no-tty entry gets the report and the manual
  route, nothing more), and on an explicit `[y/N]`-default-no at a real
  terminal kills the session BY ID so the untouched create path rebuilds it.
  Safety is three MEASURED tmux-3.4 properties: within one server, session
  ids are never reused (kill-by-id is a compare-and-swap; a stale id is a
  refused no-op); across server GENERATIONS the id counter RESTARTS at $0 —
  measured by falsifying the naive design — which is why the server-PID
  compare is load-bearing; and one `list-panes -s` call is one consistent
  state, so the human wait sits between two snapshots, never between a read
  and the kill. Consent binds to the DISCLOSED state: server pid, session id,
  the attachment+pane-command projection, and a fresh POISONED verdict must
  all re-derive identically after the yes, or the door stands down and `-A`
  absorbs the interleaving. Every failure direction lands on ATTACH. The
  block sits ABOVE `existing`/`_SESSION_EXISTS`/the capacity and OAuth gates
  so each reads post-kill reality on its only read — the staleness class that
  took the predecessor design through 7 review rounds is retired by
  construction. Forbidden mechanisms are test-pinned (no send-keys /
  respawn-pane / set-environment; exactly one new-session invocation).
- **The slot door has a builder mode, for code with nobody at the terminal**
  (`scripts/cc-slot.sh launch --issue N --key K --session-id UUID [--resume]
  [--slot N] --prompt-file F`; spec E, E3). It creates the slot through the same
  single create invocation, DETACHED (`-d`, never `-A`), and never prompts.
  - **Slot:** the caller's `--slot N`, refused (75) when taken and never
    swapped, so the launcher can record it before launching. Without it, the
    lowest free slot.
  - **Capacity:** SSH variables are cleared first, so the gate answers ALLOW or
    DENY, never an interactive reclaim.
  - **Exit codes:** 0 when the session is still there a few seconds after the
    create (a claude that exits at once is reported as a failure); 75 for a taken
    slot or a capacity refusal (retry later); 64 for bad input, including a pane
    command past tmux's client limit (MEASURED on tmux 3.4: 16300 bytes accepted,
    16340 refused); any other non-zero for a failure.
  - **OAuth:** the fallback token is never injected, because Remote Control
    cannot run on it.
  - **Environment:** the pane rebuilds claude's environment with `env -i`, from
    the variable names a manual slot carries plus `GENESIS_BUILDER_KEY`, so no
    other pane's identity, `GENESIS_CC_SESSION`, API key or token reaches it. The
    key is also pinned on the tmux session, so `tmux show-environment -t cc-N`
    maps a builder to its slot. Values are POSIX single-quoted, not `printf %q`,
    so the pane command does not depend on bash.
  - **claude:** starts with Remote Control (`build #N`), a fixed `--session-id`
    (or `-r` to resume), `--model opus` (Claude Code's alias for the latest Opus,
    so no version is pinned and a saved `/model` default cannot change it), the
    interactive slots' permission mode, and `config/builder_settings.json` for
    its subagent caps and its `Agent(fork)` permission deny (no fork subagents in a
    session with no owner present). A missing or malformed caps file refuses the
    launch.
  - **Attach:** builders share the slot numbers, so an operator's
    `ssh <host>-N` joins a running builder in `cc-N` (the intended attach path).

  Nothing calls it yet: the board launcher (E3a) will. `config/BUILDER_PROMPT.md`
  is the builder's first-message template, rendered by that launcher.
- **Roster peer availability is OBSERVATION, never a gate** (`cc/peer_availability.py`,
  recorded from the failover loop in `cc/conversation.py`). `roster.failover_chain`
  admits a peer on CREDENTIAL PRESENCE — "is `auth_env` set" — so a quota-blocked
  standby is indistinguishable from a healthy one in every self-report. This module
  records what the last real attempt showed, and the failover path still tries every
  peer in order regardless: a stale "unavailable" that suppressed a peer would drop a
  WORKING backup exactly when the home model is down. Two invariants worth keeping:
  only a PROVIDER REFUSAL (rate-limit/quota) is evidence about a peer — a local fault
  (offline, our timeout, an MCP crash, a stale session) is a `CCError` on the same
  branch but never reaches the provider, and `note_failure` declines it; and records
  refresh ONLY while the home model is down, so they are last-observed facts carrying
  `observed_at`/`age_seconds`, never current state. A third, learned across four review
  rounds: a self-report is an EXPOSURE surface, so the record stores NO FREE TEXT
  at all — every field is a closed set, and a row read from disk is either exactly
  what the module writes or it is DROPPED, never repaired. The state file is read
  into every health snapshot, reaches an LLM context via the health MCP tool, and
  is JSON-dumped whole into `sentinel/monitor.py`'s prompt with no sanitisation,
  so a text field here is a text field in an LLM prompt; the provider's prose goes
  to the log at the point of failure instead. That is a deletion rather than a
  guard, and it was the answer to two generators that no amount of patching
  closed: per-field REPAIR of a foreign document (seven findings), and inferring
  whether credential discovery had succeeded from a config loader that degrades
  silently by design (two P1s).
- **Research-profile direct sessions require the canonical `web-research` skill.**
  Foreground research subagents preload the same skill through agent frontmatter;
  autonomous blocker research injects it directly and requires the research MCP
  profile. Ordinary autonomous steps assigned the legacy `research` skill use a
  narrow compatibility adapter and receive the canonical method in their prompt,
  including when an API provider has no filesystem tools. Both background research
  paths derive the same recon boundary from the live tool registry: only
  public-repository GitHub.com search and bounded source inspection remain. These
  operations use a fixed unauthenticated API endpoint, never operator credentials;
  UTF-8 file reads are limited to 8 MiB.
- **Failover records availability only when a peer DEMONSTRABLY served** — a
  usable output, or answer text already streamed to the user. The degenerate
  empty non-error output (a silent cap) keeps its long-standing behaviour and is
  simply NOT recorded, so it cannot clear a real block with a turn that showed
  nothing. What to DO about that empty reply — advance to the next peer, or stop
  because this attempt may already have executed tools whose effects a re-run
  would repeat — is retry policy, and it lives on the `feat/peer-effects-guard`
  branch as its own change with its own review, together with the effects
  tracking it needs and the provider-refusal classification redesign (a closed
  allowlist rather than per-case exclusions).
- **A fallback records WHY home was unavailable, durably** (#5286). The refusing
  exception maps to a cause word (`rate_limit`, `overloaded`, `quota`, `credit`,
  `unknown`; `cc/fallback_recovery.refusal_cause`), which `fallback_state` stores
  as its `reason`. Entering a fallback emits `cc.fallback_entered` (home, peer,
  cause, limit kind, reset time) and recovery emits `cc.fallback_recovered` (home,
  peer, cause, duration), both persisted to `events`; the switch notices name the
  cause and the reset in the user's timezone. On the managed path the exception is
  gone by the time the fallback is reported, so the home attempt in the receipt's
  `provider_attempts` carries the cause; an older receipt reads `unknown`.
- **`StreamEvent.from_raw` is lossless on the live stream surface** — CC's
  `stream-json` emits ONE content block per `assistant` line, so the
  first-recognized-block parse drops nothing. MEASURED 2026-09-04 against CC
  2.1.246, 8/8 lines across two probes, 0 multi-block — including a
  thinking→text→tool_use turn and three PARALLEL tool calls, which the API packs
  into a single message and the CLI splits across three lines. The version is
  part of the claim: this is a property of a CLI build, and eight lines is a thin
  denominator for a negative property across versions and modes. The assumption
  is RECORDED by a canary in `invoker.run_streaming` (counting via
  `StreamEvent.recognized_blocks`, which lives beside the loop it mirrors so the
  two cannot drift) — a log line nothing polls: it makes a future batching CC
  diagnosable in one grep, it does not alert. If it ever fires, `invoker`'s
  `collected_text` recovery and every `event_type` consumer need revisiting.
- **Cross-session awareness — how concurrent CC sessions perceive each other.**
  LIVE. Two DISTINCT stores answer two different questions, and conflating them
  is the trap: `cc_sessions` (+ a `/proc` walk, `observability/cc_slots.
  enumerate_cc_slots`) is what the DASHBOARD renders; `session_heartbeats` is
  what SESSIONS tell each other. They share no source and neither substitutes
  for the other. The trap in READING the slot rows: `rss_mb` is the slot's
  WHOLE PROCESS TREE (the `claude` process plus its Serena LSP and MCP-server
  children — most of a session's real cost), while `proc_rss_mb` is the root
  process alone. It used to report only the root, which understated a slot
  roughly threefold and kept the slot-memory thresholds from ever firing; the
  measurements and the threshold basis live in the constants' own comment in
  `observability/cc_slots.py`, not here. `session_heartbeats` has exactly ONE
  reader in the tree —
  `scripts/proactive_memory_hook.py`, which prints a `[Concurrent | …]` tag into
  each peer session's context on UserPromptSubmit — so it is an AGENT-ONLY
  channel with no human surface. Written by that same hook and refreshed
  (liveness only, `updated_at`, at most one write per minute per session --
  the throttle is a stamp FILE whose contents carry the claim time; the flock
  around it resolves the parallel-tool-call race, it is not itself the
  throttle) from `scripts/hooks/session_observer_hook.py` on
  PostToolUse, because `get_active_sync` hides any row older than ten minutes
  and a heads-down session would otherwise vanish from its peers while busiest.
  **Field-source rules, each derived from measurement, not assumption:** the
  rendered `topic` is whichever of two sources is the more RECENT statement of
  what the session is doing: `cc_sessions.topic` (written by
  `memory/extraction_job.py` on a multi-hour cycle) or the charter's mission
  (set the moment a session declares a pivot), decided by comparing
  `cc_sessions.topic_updated_at` against `session_charters.mission_updated_at`
  (migration 0091). BOTH columns are new, and the second one is why:
  `last_extracted_at` is a PASS watermark the extraction job advances even on
  passes that write no topic (219 of 899 live rows carry a watermark with no
  topic), so using it as the topic's age would commit on that side the exact
  defect `mission_updated_at` exists to avoid. That column exists because `updated_at` CANNOT answer it — it is a row
  timestamp that `set_pointers` and the charter upsert also bump, so a pointer
  edit would promote a stale founding mission. Timestamps are compared PARSED, not
  lexically — for heterogeneous offsets and naive stamps, NOT for the
  microsecond reason an earlier draft gave (measured: 0 disagreements over
  200,000 same-format pairs). When the comparison is impossible — a pre-0091 row whose
  mission age is genuinely unknown, an unparseable stamp, or no extraction to
  compare against — the extracted summary keeps precedence, which is both the
  safe direction and the pre-0091 behaviour, so the migration is inert until a
  mission is next set. Then the mission regardless of age, then its newest live
  ledger item; the raw first user message is NEVER a fallback and the peer's
  typed prompt is never rendered at all, since another session's user text is
  decontextualised in yours. `model` comes from the SessionStart cache with
  `GENESIS_ROSTER_MODEL` taking precedence, NOT from `cc_sessions.model` — on a
  live install that column is dominated by the literal string `unknown`.
  Liveness comes ONLY from `session_heartbeats`. `cc_sessions.pid` is set on
  foreground rows since #1706 (at session start, and again, best effort, on each
  prompt of an interactive session, which also creates a row whose registration
  failed and refreshes `model` from the session's cached model) (MEASURED 2026-11-13 over rows started in the last
  three days: 91 of 91 checkpointed and 4 of 4 active rows carry one, 0 of 7
  completed rows do), but one process can carry several session rows (one pid
  on 2 rows after a `/clear`, another on 4), and the row's
  `status`/`last_activity_at` go stale on running sessions, so it must never be
  used to decide who is alive. **Every rendered field is
  peer-authored, so all pass through `sanitize_detail`** — a newline in any of
  them forges an extra `[Concurrent | …]` line in the reader's context. The
  writers are partial by design (each knows a different subset), so the upsert
  COALESCEs content columns; a writer distinguishes "read fine, nothing to
  report" (empty string — CLEARS) from "could not read" (None — PRESERVES), and
  collapsing those two is what makes a finished topic immortal.
  **Each tag also carries the peer's address** —
  `[Concurrent | <model> | a1b2c3d4 -> genesis-7f (cc-2:@1.%1)]`, the name
  `SendMessage` takes and its tmux pane — resolved by
  `session_awareness/peer_address.py`, the ONLY reader of Claude Code's own
  session registry (`$CLAUDE_CONFIG_DIR` or `~/.claude`, then `sessions/<pid>.json`).
  It picks candidates as Claude Code's own peer lookup does (the entries for
  that session id, following a session moved into a background job, and skipping
  spare, parked and socketless entries), then answers only when exactly one is
  live: the same pid domain (machine id plus PID namespace), a running process,
  and a matching start time, which is what rejects a recycled pid. Where Claude
  Code would fall back to probing a socket it cannot otherwise verify, this
  never opens one and says `(not reachable)` instead; with two live candidates
  it says `(ambiguous)`, and a registry field of the wrong type gives
  `(registry format changed)` — never a guess, because the registry keeps
  dead and resumed entries and a name or first-entry join is wrong. Names
  and panes are peer-written, so they are allowlisted and omitted WHOLE, never
  cut — a shortened name is a wrong address; the tool and `--json` results
  carry the same allowlisted form. An address is the same user's own claim, not
  an authenticated identity: the registry is a directory any process of that user
  can write, so read it as the hint `ListAgents` gives. Registry files are opened
  non-blocking without following symlinks, so a FIFO or link named like an entry
  cannot hang the per-prompt hook. The same lookup is
  `python -m genesis session-address <id>` (whose `--check` compares it with
  `claude agents --json`, Claude Code's supported listing) and the
  `session_address` MCP tool.
  **And the worktrees the peer holds** — the tag's body opens with
  `in <worktree> on <branch> (+N more claimed)`, from the worktree-ownership
  claims (`scripts/hooks/worktree_claim.py` `claims_by_session`), taken on a
  session's first edit in a worktree and owned by its PROCESS. A claim is
  matched by the peer's live pid, the one the address lookup above verified
  against the registry and the process start time, and failing that by the
  session id the claim recorded: `/clear` starts a new id in the same process,
  so an id-only join loses every claim made before it (MEASURED 2026-11-13: 4
  of 18 live claims). Locks are read raw from `<common dir>/worktrees/*/locked`
  (never porcelain), with a byte test for the namespace before any parse, one
  entry at a time so a malformed lock skips only itself. A claim shows only on
  positive identity (`claim_is_live`: start time matches, not a zombie); an
  unknown is not shown. The worktree named is the most recently CLAIMED one
  (the lock file's mtime: a lock is never overwritten), which is where the peer
  last first-edited, not proof of where it is now; the rest are counted. Names
  are allowlisted (`[A-Za-z0-9._/+-]`) and omitted when outside it, so the
  suffix can neither forge a field nor cost more than one budget unit a
  character. A peer with no claim shows no suffix. The scan costs 22-38 ms over
  638 admin dirs (MEASURED 2026-11-13, 5 runs, `claims_by_session` alone), is
  skipped once the hook's deadline has passed and checks it during the scan;
  an unfinished scan or any failure renders the line as before.

- **Slot environment pinning + usable temp directories.**
  LIVE. `tmux new-session` builds a new session's environment from the tmux
  SERVER's, updated by the client only for `update-environment` vars — so a slot
  created on a server someone else started inherited that server's values.
  MEASURED on tmux 3.4: `TMPDIR` and `GENESIS_CC_SLOT_OAUTH` resolve to the
  SERVER's value (both now pinned via `-e`), while `PATH` resolves to the
  CLIENT's (no gap, so deliberately NOT pinned). Both temp-dir candidates must be
  created AND writable AND accept `chmod 700` — creation is not usability, since
  `mkdir -p` succeeds on a directory that already exists, and one this user
  cannot make private would put session temp state where others can read it. When
  no candidate is usable both names are left genuinely UNSET rather than exported
  empty, and the pane command unsets them itself: this script ends in
  `exec tmux`, which STARTS the server every later slot inherits from, and
  omitting a pin is not the same as having no value.
  The `GENESIS_CC_WEB_OVERRIDE` cc-slot lever is decided the same way in both
  directions: set to `1`, a new slot pins `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=1`
  and loads `plugins/genesis-web-override` from the checkout with `--plugin-dir`
  (Claude Code's `WebSearch` answered by the Genesis chain); otherwise the pane
  unsets the flag. Every dispatched `claude -p` child pins it to `0` instead,
  through `genesis.cc.child_env.pin_dispatched_env`, because Claude Code falls
  back to a server-side default when it is unset.
  `tests/test_cc/test_child_env.py` finds the spawn sites from the source (a
  `claude -p` argv, or the dispatched marker) and fails on one that skips the
  pin; an argv built at run time is outside what it can see.
  Recovering a slot that is alive but running no claude — detecting it, and
  rebuilding it on consent — is a SEPARATE layer and is not shipped here.

- **Each interactive session in its own systemd scope** (`scripts/slot_exec.sh`,
  called by `cc-slot.sh`, the bashrc `claude()` wrapper and interactive
  `gmodel`). LIVE once deployed. A slot's claude runs in
  `genesis-slots.slice/genesis-slot-<slot>-<hex>.scope` with an interim memory
  cap (`MemoryMax=55%`, `OOMPolicy=continue`), so a runaway session loses its
  largest process to the kernel inside its own scope. An oomd action no longer
  takes every slot, but on systemd 255 it can take more than one cgroup (#3874).
  Without it every slot's claude sat in the tmux
  server's cgroup (tmux 3.4 moves panes into scopes without waiting, so claude
  is forked first; MEASURED on a live install, all slots in one login scope). A
  tmux server the door starts gets its own `app.slice` scope (out of the
  server's cgroup; its omit mark binds once oomd monitors the user manager). The
  learned per-slot limit is not built yet. Degrades a step at a time: no
  `OOMPolicy` on systemd before 253, then no cap, then (loudly) an unscoped launch without
  a user manager. Detail: `docs/reference/memory-resilience.md`, "Each
  interactive session in its own scope".

- **Subagent-spawn lockdown — one source of truth across the restricted sessions**
  (`cc/types.SPAWN_TOOL_NAMES = ("Agent", "Task", "Workflow", "Skill")`). A restricted
  session escapes its tool restrictions if it can spawn a child that inherits a fresh,
  unrestricted toolset. `Agent` is the current CC tool name; `Task` the obsolete alias;
  `Workflow` orchestrates subagents; `Skill` can run in a subagent. The denylists had
  drifted (sentinel-degraded blocked the class, reflection blocked all but `Agent`,
  inbox/mail/experimentation blocked only a subset); those sessions now all reference
  `SPAWN_TOOL_NAMES` — reflection (`_REFLECTION_DENY_BUILTINS`), the inbox/mail judges,
  and the experimentation completion (each asserted against the LIVE `--disallowedTools`
  value, not an orphaned constant). `sentinel/dispatcher._DEGRADED_DISALLOWED_TOOLS` keeps
  its own literal (deliberate import-cycle avoidance) but is held ⊇ by
  `tests/test_cc/test_spawn_lockdown.py`, which locks the class so a new denylist that
  forgets spawn-blocking fails CI. The mail judge — whose prompt uses NO tools — now runs
  an ACT-NOTHING denylist (Bash + all file-edit + spawn + side-effecting actions + web
  tools, closing the Read+WebFetch exfil path), and its empty-MCP config is resolved via
  the canonical `build_mcp_config("none")` (the old hand-counted `parents[2]` path pointed
  at a nonexistent `src/config/no_mcp.json`). The inbox judge denies every genesis MCP
  *write* (`memory_store`/`settings_update`/`follow_up_create`/…) via
  `build_reflection_disallowed`, `Bash` included, keeping the reads it needs plus the optional
  `observation_write`. (1) `Bash` is denied: the YouTube fetch it was kept for now runs in
  Python behind the genesis `web_fetch` MCP tool (`knowledge/processors/youtube.py` via
  `mcp/health/youtube_route.py`: one fixed yt-dlp argv, `--ignore-config`, no cookies,
  YouTube extractor and hosts only, caption keys held to language-tag characters, levers in `config/youtube_fetch.yaml`: `tls` certificate handling and `audio_max_minutes`, which caps audio transcription in knowledge ingestion only (the web_fetch route never transcribes audio) for the captionless-video audio fallback; every `web_fetch` MCP result, from any backend, is returned inside the keyed untrusted-content boundary (`web_tools._wrap_fetch_result`), and a `urls` batch stays one batch call with transcripts overlaid, never a per-URL fallback chain; a LinkedIn post keeps its ordinary page fetch, unchanged, and gets its video's caption track in a separate `video_transcript` field, or `video_error` when it cannot be read, with yt-dlp's "no video" message as the only sign of a text post (`knowledge/processors/linkedin.py` + `mcp/health/linkedin_route.py`, the same yt-dlp argv with the LinkedIn extractor, caption tracks only from `*.licdn.com`, never audio)); if the
  MCP registry enumeration fails the denylist drops both MCP servers wholesale and the
  judge has no YouTube path (fail-closed). RESIDUALS on the inbox judge:
  (2) the PRIVILEGED-WRITE consumers of forged observations are now gated (the
  memory-provenance work): `observation_write` stamps the session origin
  (`session_origin_from_env`) so an eval-session write lands `external_untrusted`, and BOTH
  user-model consumers — `process_pending_deltas` (accept) and `synthesize_narrative`
  (evidence → USER_KNOWLEDGE.md) — read only trusted-origin deltas via the SQL
  `origin_class_in=TRUSTED_PRIVILEGED_WRITE_ORIGINS` filter (filtering in-query, not
  post-LIMIT, so a forged-delta flood can't starve trusted deltas out of the window, and a
  TTL-resolved barred delta can't launder into the narrative). Fail-closed on NULL; barred
  rows are left for the 14-day TTL, never discarded. The autonomy-dispatcher `task_detected`
  pickup applies the same trust check (`immunity.is_trusted_for_privileged_write`) SKIP-ONLY
  — it refuses dispatch without resolving/hiding the row (the path is inert today; producer
  stamping is in the follow-up). (3) Writes are namespaced too: `observation_write` from an
  untrusted session stores the row with `untrusted:` in front of its type, source and category
  (substrings that LIKE readers match, such as `reflection` and `triage`, are broken) and caps
  `critical` at `high` (`provenance.namespace_untrusted_observation`). Nothing is refused, so
  gateway `task_detected` and the inbox judge's `user_signal` still land; no exact-name reader
  can take them for a pipeline's row. The user-ego world snapshot reads
  `untrusted:user_signal` and renders it inside the untrusted-content boundary. A test derives
  every LIKE pattern readers apply to these columns (raw SQL and the CRUD `*_like`/`source_prefix`
  keywords) and fails if one matches a namespaced value.
  **WS-3 observation write-provenance + laundering-critical read exclusions (PR-1, built
  2026-08-22):** origin is now definite at the WRITE boundary — the CRUD chokepoint
  (`db/crud/observations.py` `create()`/`upsert()` → `derive_observation_origin`) classifies
  EVERY caller (explicit arg → session env → source map → **NULL fail-closed**), so the
  observation `source` space (uncurated, ~200 live values) is NON-load-bearing for security: a
  missed/novel external writer degrades to NULL → excluded, never trusted. Channel-attended
  `task_detected` writes stamp `owner`/`external_untrusted` via `cc.types.task_detected_origin`;
  the two stdlib-only raw-INSERT hooks (`proactive_memory_hook` pivot writer,
  `emit_bugfix_audit`) stamp origin inline. Migration 0085 backfills historical rows. On the
  READ side, the LAUNDERING-CRITICAL surfaces now EXCLUDE external/unknown-origin content
  (fail-closed: `origin_class IN ('owner','first_party')`, NULL excluded) —
  `essential_knowledge._recent_decisions` (the always-loaded L1 file; its old
  `_active_session_pivots` reader is gone, since live sessions are now shown only in the
  session-start in-flight block, `memory/open_loops.py`, which skips external-origin rows), `reflection.gather_evaluation_context` (×4) + `_recent_observations` +
  `gather_for_calibration`, and `perception.context._build_memory_hits` + `_build_light_chain`
  (the deep-reflection/perception prompt pipeline) — severing the external→reflection→
  `first_party`-stamped-delta laundering path, with a deep-reflection prompt-rule belt and a
  write-side coverage guardrail (`tests/test_security/test_observation_surface_coverage.py`)
  that fails CI on any raw `INSERT INTO observations` bypass. The gate-4 pushed-surfaces
  `supervised` exemption is now channel-aware (owner-attended only). Session-origin coverage
  is durable across the gateway class: `get_or_create_foreground` (web/OpenClaw) and
  `register_voice_session` (voice) stamp `external_untrusted` on the `cc_sessions` row, so
  `reflection_window_origin` cannot read a NULL as first-party and launder an overlapping
  reflection's `user_model_delta` (0085 also grandfathers pre-deploy gateway/voice rows). The
  learning triage pipeline's per-session `retrospective`/`cc_debrief` observations are stamped
  with the analyzed conversation's channel origin (`cc.types.observation_origin_for_channel`),
  forwarded to BOTH the observations row and its memory-store copy — an inbox/mail session's
  debrief learnings can no longer surface first-party; and the coverage guardrail now follows
  the indirect `ObservationWriter.write` path + module-constant sources. On Telegram
  quote-replies, slash-command/task intent is parsed from the owner's own reply only (not the
  quoted composite), closing the `/task`+`/model`+`/effort`+`/resume` forge via quoted bot
  text. **STILL PARTIAL (PR-2, tracked follow-up):** the read-side breadth — the ~28 ego/sentinel/guardian/surplus/dashboard/
  MCP reads that should WRAP (not exclude) external content in a shared `render_safe` renderer,
  plus a read-side discovery guardrail and the boundary-marker zero-width normalization on the
  wrap path.
  **Out of scope (tracked follow-up):** `cc/direct_session` (its `research` profile runs a
  DOCUMENTED deep-research `Workflow` — blocking the class there would break that path) and
  the autonomy-executor sessions; those legitimately spawn/orchestrate and need a
  sandbox-preserving Workflow or an accepted-porousness decision.

- **Reflection tool lockdown — read-only + observations only**
  (`session_config.build_reflection_disallowed`, wired at `reflection_bridge/_bridge.py`
  into the reflection `CCInvocation.disallowed_tools`). Deep/strategic reflections run
  with a DERIVED denylist = (live `genesis-health` + `genesis-memory` registry − a read
  allowlist − `observation_write`) + the write/action built-ins (Bash/Write/Edit/Agent/
  Task/Workflow/Skill/…), so a future write tool is auto-denied. `--allowedTools` is NOT a
  strict allowlist under `--dangerously-skip-permissions` (verified empirically 2026-08-07
  via the init-event tool list — it left Bash available); only `--disallowedTools` removes
  a tool, so the scoping is a denylist. Guards (`tests/test_cc/test_reflection_tool_scope.py`):
  a sentinel asserts known write tools stay denied, a static AST scan rejects any
  write-shaped tool in the read-allowlist, and a fail-closed check confirms every
  registered tool is read-allowed or denied (a new upstream tool is auto-denied by the
  derivation). Reflection previously bypassed
  all tool scoping (the orphaned `build_reflection_config`/`_READONLY_DISALLOWED` was never
  wired) — root cause of a 2026-07-03 fabricated follow-up. Sacred-board companion: an
  autonomous/dispatched session's `follow_up_create` (source=`ego_dispatch`) is routed to
  the cold `tabled` lane, never the hot board (`mcp/health/follow_up_tools.py`).

- **Secure-by-default MCP scoping (ALL autonomous sessions)** — `CCInvocation.
  strict_mcp_config` defaults to **True** (`cc/types.py`), so `--mcp-config` is
  authoritative and the operator's user-scoped `~/.claude.json` servers (additive
  without strict — probe-verified 2026-08-09) never leak into a background session.
  `_build_args` suppresses the flag under `--bare` (bare+strict exits non-zero,
  probe-verified). This is the class fix behind the reflection lockdown above:
  ~15 autonomous `CCInvocation` sites (reflection, sentinel, inbox/mail, direct_session,
  ego cycle, autonomy executor/research) were leaking user-scoped MCP write tools.
  Foreground/interactive sites (`cc/conversation.py` ×3, `cc/checkpoint.py`) opt out
  with `strict_mcp_config=False` to keep the full toolset; a forgotten site fails
  closed (zero MCP), never open. The weekly reflection arms
  (`run_weekly_assessment`/`run_quality_calibration`) now route through the shared
  `_reflection_lockdown_kwargs` helper alongside `_reflect_inner` (they previously ran
  unrestricted). `autonomy/executor/step_dispatcher` pins CODE/VERIFICATION steps to
  the genesis-only `reflection` MCP profile (keeps memory/health, drops the
  arbitrary-source-edit servers; code edits flow through the audited Write/Edit
  built-ins). Defense-in-depth: `_USER_SCOPED_MCP_WILDCARDS` denied by name in
  `_UNIVERSAL_DISALLOW` + the reflection denylist. Guards:
  `tests/test_cc/test_mcp_strict_default.py`, `tests/test_cc/test_invoker.py`.

- `cc/direct_session.py` + `cc/conversation.py` (both >1000 LOC; split
  candidates). Profile machinery: `PROFILES`, `_PROFILE_ADDENDA`,
  `_PROFILE_SKILLS`, `_PROFILE_TO_MCP` (direct_session.py) +
  `session_config._MCP_PROFILES` (profile → MCP-server allowlist).
- **Spawn autonomy circuit breaker** (direct_session.py ~:600-635):
  `bayesian_posterior < 0.15 and total_corrections > 3` blocks non-foreground
  dispatch — flagged for review as a visible lever (Design Principle 3).
- Recovery: `recover_stale_claims` on boot (queue claims); the
  `session_reaper` job on the **learning** scheduler (CronTrigger every 6h
  + a boot-time kick) routes through `SessionManager.cleanup_stale` —
  stale non-foreground 'active' rows → `expired` (outcome unknown),
  end-hooks fired. Known interruptions record `failed`: `_run_session` has
  an explicit `CancelledError` handler, and `GenesisRuntime.shutdown()`
  cancel-and-awaits the runner's in-flight tasks (`DirectSessionRunner
  .shutdown`, 10s grace) BEFORE closing the DB so that handler can persist
  (2026-07-09; the old crud `reap_stale`, which relabeled orphans
  'completed', is deleted). J-9 counts only `completed` as success.
- **Foreground liveness (D3)** (`cc/foreground_reaper.py`): foreground rows stay
  `active` by design so the next turn can `--resume`, so a crash/restart mid-turn
  leaves one `active` forever — `query_stale` excludes foreground, so nothing
  reaped them. The `session_reaper` job now ALSO runs `reap_dark_foreground`
  (its own inner try/except — a notify failure can't abort stale-session
  cleanup): foreground rows idle >24h → `checkpointed` via `checkpoint_dark`
  (non-destructive — `get_active_foreground` matches `checkpointed` and
  `get_or_create_foreground` flips it back to `active` on reuse, so `--resume` is
  intact). On the CRISP "unanswered user turn" transcript signal (age-guarded to
  exclude a mid-flight turn, and not already covered by a rate-limit park or
  dispatch) it notifies the origin user their request was interrupted; the FUZZY
  "I'll report back" signal is shadow-logged only until its precision is measured.
  Observability-only (never re-dispatches). Lever: `cc_foreground_reaper`
  (`off|observe|notify`, default `notify`) + `GENESIS_FOREGROUND_REAPER_DISABLED`.
  **Evidence fast path + its own job:** a terminal-registered row (pid recorded
  at SessionStart, `id == cc_session_id`) whose process is provably GONE is
  checkpointed after `dead_process_minutes` (default 30) instead of waiting out
  the 24h gate — `close_dead` is the lever, and anything but literal `true`
  degrades it to off. That needs a cadence the 6-hourly `session_reaper` cannot
  give, so `session_reaper_dead_pid` runs it with `dead_only=True` at the
  configured interval, CAPPED at one hour (an IntervalTrigger resets on
  restart, so a longer one may never fire; polling more often than the
  eligibility age is harmless, which makes the cap free). It has no boot kick
  of its own and needs
  none — `session_reaper`'s kick calls `reap_dark_foreground` with
  `dead_only=False`, which runs the dead-pid path too. **Alive-proof outranks
  death evidence on both paths**, and is checked TWICE: once as a pass-level
  snapshot, and again inside `checkpoint_dark`'s conditional UPDATE, because a
  heartbeat landing between the two would otherwise checkpoint a running
  session and tell its user the work was interrupted.
- **Perimeter-session hardening:** `_NO_WEB_TOOLS` / `_NO_OUTREACH_EXTRAS`
  blocklists strip risky tools from perimeter profiles — a security edge, not
  configuration convenience.
- `cc/context_injector.py` (memory→session injection) lives HERE, not in
  memory. GROUNDWORK: `reflection_bridge/_bridge.py` (v4-executor),
  `session_config.py` (hook-inheritance).
- **Light-reflection topic repeats (development candidate)**: Light is the
  system thinking about what code cannot settle. The Light prompt carries a
  "Changes since the previous Light finding" table computed by code
  (`awareness/signal_format.light_signal_changes`): each signal's previous and
  current value, labelled as a counter, an alarm started or cleared, or a band
  crossing. The model sets `material_change` from that and its own judgment of
  moves that cross no line. The bridge stores every reflection output, then
  suppresses the Light-topic summary (or posts a periodic stub) only when the
  model sets `material_change` false AND code finds no condition change
  (`light_condition_changes`: an alarm started or cleared, a fixed-level
  alarm rose, an active alarm crossed its own threshold, a band crossed, a signal appeared or went away) between the run behind the last full
  post and this run; when code does find one, the summary is posted with those
  changes listed. That check covers the alarm signals and the signals whose
  collector sets thresholds (`container_memory_pct` only); every other value is
  the model's to judge. Wording is not compared. An absent or true flag, a multi-message
  summary that differs, parse fallbacks and an unknown baseline all post. The
  previous values come from the awareness tick whose corpus row was written up
  to 60 s before the finding or post (`reflection_corpus.tick_written_before`);
  two runs in that window, or a reading that failed in that run, count as
  unknown and post.
  `genesis_version_changed` is left out of Light's signal list, change table
  and condition check (`LIGHT_HIDDEN_SIGNALS`).
  A manager-local Light-topic lock spans history through send persistence;
  unrelated categories retain their independent delivery. History uses
  insertion order so a current stub supersedes an older future-dated row. Deep and
  strategic topic delivery retain their direct path. Installed verification is
  still outstanding.
- **Background-wait ceiling ownership** (invoker.py): the CLI's headless
  `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` (default 600s) SIGKILLs a dispatched
  Workflow/subagent mid-run with a partial result. `CCInvocation.bg_wait_ceiling_ms`
  now owns it, clamped below `timeout_s` so graceful truncation precedes the hard
  kill; the background lane (direct_session) sets it to the full budget. Since
  #5948 a dispatched session has no background tasks and no `Workflow` tool by
  default (next bullet), so research there runs its helpers in the foreground
  inside the one turn, and the ceiling binds only in the lever's `allow` mode or
  for a source the launch pins miss. A hit sets `CCOutput.bg_truncated` → a visible
  user notice + a `cc.bg_truncated` event. Foreground turns keep the 600s default so a
  conversational turn never lingers holding the per-session lock, and instead route long
  research to the background lane (`conversation._BG_RESEARCH_ROUTING`, gated on
  `origin_delivery_supported` = Telegram-only, matching the delivery resolver, via
  `direct_session_run(profile="research", deliver_to_origin=true)`).
  Origin: the 2026-07-20 silent-death of a Telegram deep-research run.
- **One turn per headless run** (`cc/child_env.py`, lever
  `cc/headless_background_config.py`, #5948): a `claude -p` run can take more
  turns after its first answer (one per finished background task, Monitor event,
  wakeup or workflow), and Genesis records one answer per run. In the
  `headless_background` lever's `prevent` mode (default) every headless launch
  Genesis makes carries `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`,
  `CLAUDE_CODE_DISABLE_WORKFLOWS=1` and `BASH_MAX_TIMEOUT_MS=7200000`, and denies
  `Agent(fork)` plus `child_env.NO_FUTURE_TURNS` (ScheduleWakeup, CronCreate,
  CronDelete, RemoteTrigger, Monitor, PushNotification): through
  `pin_dispatched_env` for every launcher, in the invoker's settings layer (env
  and a `permissions.deny` derived from those pins, so one read of the lever
  decides both and the allowlist check verifies the launched file), and as one
  comma-joined `--disallowedTools` value at the six command sites (Guardian
  diagnosis and canary, dashboard update launch and its generated script,
  remote-module command, experimentation router). A shell command is then
  stopped at its limit, 2 minutes unless the call asks for up to 2 hours; a
  longer job runs with `nohup … &` and a foreground wait loop, and work longer
  than a turn goes to `direct_session_run`. The two update launches also carry a
  2-hour default limit in both modes (`child_env.UPDATE_SHELL_ENV`, #6124). The
  Ego window session reads every turn and is exempt (`without_single_turn`).
  `allow` launches as before. `GENESIS_HEADLESS_BACKGROUND` in the launching
  process outranks the config file; the host Guardian follows only its own
  environment and overlay. The streaming path still takes the first result and
  the non-streaming path the last (#6069 tracks reading every turn). In both
  modes a run that still shows a later turn is marked (`cc/later_turn.py`):
  `CCOutput.later_turn` is `later_result` when the result taken is not the run's
  first (`result_index` above 0) and, on the streaming path, `background_task`
  when the stream listed a background task before it; a mark is one WARNING
  from `genesis.cc.later_turn` and one `cc.later_turn` event (beside
  `cc.bg_truncated`, where a bus exists) and changes nothing else. The Guardian
  diagnosis parser logs a later result the same way.
- **Background-session delivery model** (`DeliveryMode`, direct_session.py): a
  handed-off task can deliver its terminal outcome (success AND failure) back to the
  conversation it was dispatched from. `direct_session_run(deliver_to_origin=True)`
  captures the foreground origin via `GENESIS_SESSION_ID` (the foreground `cc_sessions`
  row id the health-MCP child inherits), threaded through the queue onto the request;
  `DirectSessionRunner._deliver_result_to_origin` resolves the origin's channel+thread
  and delivers a targeted send (`OutreachRequest.target_chat_id`/`target_thread_id`,
  honored in `_deliver` before category routing — DM or forum topic). Legacy callers
  (all 8) derive `SILENT`/`FAILURE_ONLY` from their notify bools → unchanged. Fixes the
  latent bug where a successful background result was saved but never sent.
- **Rate-limit park + auto-resume** (`cc/rate_limit_park.py`, `cc/rate_limit_reset.py`,
  `crud/cc_rate_limit_parks.py`, config `cc_rate_limit_resume`): the durability half of
  the same 2026-07-20 incident. When a CC call hits a rate/usage limit, the work is
  PARKED (a `cc_rate_limit_parks` row — the durable lineage object) instead of dying —
  foreground turns (after failover+contingency both fail) and background `direct_session`s
  (a new catch before the generic `except`). The park stores a parsed `reset_at`
  (`rate_limit_reset.parse_reset` off the annotated `CCRateLimitError.raw_event`/`raw_text`,
  previously discarded); `cc_sessions.rate_limit_resumes_at` finally gets a producer, and
  the foreground copy is mode-aware (no longer promises resume nothing backed). A
  `CronTrigger` engine (PR-2b) re-dispatches the actual parked work at reset via the
  delivery model (`delivery_mode=result` + `origin_session_id`); a still-limited retry
  re-limits its OWN park in place (attempts+1, backoff) — resolved by `park_id` threaded
  in `caller_context="rate_limit_resume:<id>"` — so the `needs_user` escalation stays
  reachable. Gate posture: a resume completes already-approved work (a foreground prompt,
  or an already-gated dispatch), so it is not new autonomous initiative. Reflection-bridge
  and the task executor deliberately do NOT park (periodic self-retry / already durable via
  `task_states`). Resume engine (`cc/rate_limit_resume.py`, `_wire_rate_limit_resume`
  on the learning scheduler, `CronTrigger */10`): reclaims stale claims → lists due
  parks → claims + re-dispatches each via the queue (`delivery_mode=result`); the
  re-run self-validates (re-limit → its own catch re-parks with backoff); exhausted
  parks escalate to `needs_user` with a governed (`rate_limit_park` signal) alert.
  Lever `cc_rate_limit_resume` (off|propose_only|**live**, default live) +
  `GENESIS_RATE_LIMIT_RESUME_DISABLED`. Because the resume rewrites `caller_context`
  to `rate_limit_resume:<park_id>` (needed for that re-limit lineage), the ORIGINAL
  dispatch context (`ego_proposal:<id>`) is preserved separately on
  `DirectSessionRequest.origin_caller_context` — threaded park payload → queue →
  request → session metadata — and the three ego-dispatch consumers (proposal-outcome
  recording, the post-exec auditor gate, the on-end follow-through hook) resolve back
  to it via `rate_limit_park.effective_caller_context`, so a resumed ego dispatch's
  outcome, audit, and follow-through survive the park→resume (closed 837f8b63).

## 3. Autonomy & egress gating

Every autonomous action on the outside world funnels through deterministic
in-code gates. Owner-facing delivery (Telegram/voice/email-to-owner) is NEVER
gated — that contract is one-directional.

**"Never gated" is about APPROVAL, not about timing.** Owner-facing delivery is
never held for permission, but `outreach/governance.py` can still DELAY it: the
quiet-hours window deferred every non-`ALERT`/`BLOCKER` category, which held an
explicitly-scheduled 01:30 reminder until 07:00. Quiet hours now ship DISABLED
(a zero-width `00:00`/`00:00` window in `config/outreach.yaml`; `_in_quiet_hours`
treats `start == end` as off, matching `ego/cadence.py`), so nothing delays an
owner-facing send by default. The salience thresholds and the shared daily cap
are the other timing/volume controls on that path.

Governance can also DROP an owner-facing send as a duplicate, writing no history
row (`GovernanceGate._is_duplicate`). Inside the signal type's window
(`_DEDUP_WINDOWS`, default 24 h; 0 turns dedup off), a delivered row with the same
`(signal_type, topic, category)` suppresses it, and so does one with the same
signal type, category and `content_hash` (SHA-256 of the first 200 characters of
`context`, topic ignored). The content-hash match is skipped for the signal types
whose topic is the message identity (`_TOPIC_IS_IDENTITY`: `queued_alert`,
`morning_report`, `career_outreach_nudged`, `peer_message`) and for any empty or whitespace-only
context. Before that exemption, at least 3 of a live install's 84 recorded
morning-report job runs (mid-July to October) delivered nothing this way: the
next day's report finished drafting a few seconds sooner, fell inside the 24 h
window, and opened with the same 200 characters. For a queued alert the topic is
`alert:<dedupe_key>`, or `alert:<source>` when the producer passed no key, so a
keyless producer's distinct alerts still collide on the topic check. `backup.sh`
gives a repeated failure one dedupe key with `alert_stable_key`
(`scripts/lib/alert_queue.sh`), which leaves the per-run
`Time:`/`Duration:`/`SQLite lines:` lines out of the hash.

Peer messages use their peer/epoch/message identity as the topic. Every
`agent_send` first reserves the existing pending queue; the adapter checks its
immutable payload and canceled/dequeued state before committing a new outbox
message. Collection ACKs and peer traffic are excluded from human engagement
judgments, without changing outbound governance or granting authority.

```yaml subsystem-map
entry: autonomy-egress
modules: [autonomy, outreach, distribution, content, campaigns, issue_invitations.py]
verified: 0164dd1f0 2026-10-14
```

- **The chokepoint is `outreach/pipeline.py _deliver`** — ~12 send paths
  converge there. `EmailAutonomyGate` (`autonomy/email_gate.py`, WS-8
  capability cells) sits below the LLM tool layer, unbypassable: HOLD writes
  the `approval_requests` row FIRST, then `pending_email_sends`; the
  `email_gate_watcher` job (every 5 min, learning scheduler) drains approved
  sends.
- **Desktop takeover is gated before it exists** (`autonomy/desktop_gate.py`,
  GROUNDWORK — no caller; the actuator is inert and the loop lands later).
  Authority is per SESSION, not standing: an approved, unconsumed
  `approval_requests` row (`desktop_takeover_gate`) carrying the session id AND
  `context.kind == desktop_session_grant` (holds share the action_type, so
  without the kind bar approving one held action would grant the whole
  session), resolved through `DESKTOP_GRANT_RESOLVER_PREFIXES` — deliberately
  NARROWER than `classify_resolver`'s human class, because `dashboard` is
  stamped by a route any local process can reach with the internal token and
  `user` is merely a default; neither proves a person acted. Bounded both ways
  against a config TTL (a future-dated resolution would otherwise never
  expire). SCOPE, stated because the obvious reading is stronger: that bar
  closes the APP-LAYER path — no Genesis component using the sanctioned
  approval APIs can mint itself desktop authority — but it does not make a
  grant unforgeable, since `resolved_by` is a column and `genesis.db` is
  writable by the uid every Genesis process runs as. That is a property of the
  whole approval substrate, not of this gate, and closing it needs provenance
  SQL cannot express. Screen-supplied text (window title, element name) is
  passed through `strip_control_chars` and bounded before it reaches the
  approval description a human reads, so a hostile window cannot forge lines or
  reorder what is displayed away from what is approved. Desktop rows are also withheld from the generic dashboard approvals
  queue, which renders every row as a CLI-fallback card, and refused by
  `resolve_request` — the funnel for the per-item Approve button, Telegram
  `cli_approve`, and the `cli_approve_all` button's own trigger row, which
  resolves directly and so sidesteps the batch sweep's exclusion.
  Classification reads the RESOLVED
  TARGET from the accessibility tree, never the acting model's prose about its
  own intent — and IDENTITY reads the control (window + element + type) rather
  than the typed text, so ordinary typing is not held; only FINANCIAL also
  reads text, because a card number is dangerous as content. A password field
  is a REFUSAL with no approval path (matched on the target alone, so a window
  named "Password Manager" does not make its controls unreachable); above
  STANDARD holds per action; STANDARD under a live grant allows with an
  `expires_at` the device re-checks and an audit log line + event, the one
  outcome that actually acts. In `shadow` the gate classifies, records the cell
  and logs the full verdict INCLUDING a missing grant — the state a shadow
  install is actually in — then refuses, creating no approval row. A hold
  queues NOTHING — there is no pending
  table and no drain, because a held desktop action aims at a screen that has
  moved, so every action executes against an observation taken after the last
  approval. The capability cell (`desktop:control:*`) can DENY permanently but
  can never GRANT: `desktop` is absent from `PROMOTABLE_DOMAINS`. Arming needs
  BOTH `mode: live` and `live_opt_in: true` in
  `config/desktop_takeover.yaml` (default `shadow`; env kill
  `GENESIS_DESKTOP_TAKEOVER_DISABLED`), and the domain is deliberately absent
  from the settings MCP so arming cannot happen through one API call. Excluded
  from `approve_all_pending` and outside `_VOICE_GATED_TYPES`, so neither a
  batch tap nor a bare spoken "approve" can hand over the keyboard.
- **Discord is shadow-gated** (`autonomy/shadow_gate.py`): three doors —
  `pipeline._deliver`, `outreach_poll` webhook, discord-bot `send_reply` —
  observe-only into `capability_shadow`, best-effort so it can NEVER break the
  real send. Retention-pruned >45d via `scripts/prune_capability_shadow.py`
  (disk-hygiene), mirroring the immunity shadow store. Enforcement
  (hold-for-approval) is the designed next stage. CI
  backstop: `scripts/check_external_io.py` fails on new ungated egress
  endpoints.
- **The Contributor Work-Log posts public GitHub issues, gated like email.** A
  server-side MCP tool (`contributor_issue_propose`, genesis-health) sanitizes a
  curator-drafted issue via the fail-closed `contribution/sanitize.py scan_prose`
  (title+body+labels — every string that egresses) and enforces the label policy
  ON THE CONFIGURED PUBLIC TRACKER (fail-closed, AFTER the scan: a proposal missing
  an `area:*` domain label or a difficulty/environment label —
  `_AREA_LABELS`/`_ENV_DIFFICULTY_LABELS`, or one carrying an invitation without
  `kind:defect`/`kind:docs` or carrying `design-decided` (`genesis.issue_invitations`,
  shared with board promotion) — is `rejected` with no row; a
  human-approved cross-repo post is not subject to the policy), then HOLDS it: the
  `approval_requests` row FIRST, then `pending_issue_posts` (mirroring the email
  gate). By default each hold is per-item owner-approved on the dashboard (excluded
  from `approve_all_pending`, like email). **Autonomous posture (opt-in,
  `require_approval: false`):** the propose tool resolves its OWN approval
  server-side (`resolved_by="genesis:contributor-worklog"`, fail-CLOSED — only an
  explicit boolean false disables the human gate; default true so a fresh clone
  never auto-posts), so the curator posts without a human — Genesis is the vetting
  authority (scan_prose + the rate cap). The `contributor_issue_watcher` drain
  (every 5 min, learning scheduler) resolves approved holds under the
  `contributor_worklog` mode lever (`autonomy/contributor_worklog_config.py`,
  default `propose_only`): `live` → `gh issue create` (shadow-gated door
  `observe_github_issue_create`, `mark_posted` BEFORE `mark_consumed` +
  pre-post `gh issue list` dedup for idempotency), rate-limited by
  `max_posts_per_day` (rolling-24h `count_posted_since`, per-row before the create
  so N approved rows in one tick are bounded; cautious-rollout brake); `propose_only`
  → dry-run terminal (never posts). The STOP is `mode: off` / the env kill (freezes
  the drain, incl. approved held rows). Terminal rows pruned >30d via
  `scripts/prune_contributor_issue_posts.py`, except a posted row naming a
  follow-up, kept while that follow-up exists (the record that it already has an
  issue); held rows never pruned. The propose-time TITLE dedup still sees only
  held rows and posted rows of the last 30 days (`TERMINAL_RETENTION_DAYS`); the
  same-follow-up check has no age bound. The
  curator campaigns are LOCAL user data (uncommitted).
- **Cold marketing-email substrate (PR1) — gated like email, recipient resolved
  in CODE.** The `marketing_send` MCP tool (genesis-outreach) stages a cold
  marketing email to a recipient resolved from the owner-curated
  `marketing_prospects` store by `prospect_id` — the tool takes NO address
  parameter, so the LLM never supplies a recipient. It refuses unless the
  `marketing_outreach` lever (`outreach/marketing_config.py`, default `off`,
  invalid→off, env kill `GENESIS_MARKETING_OUTREACH_DISABLED`) is enabled, the
  prospect exists, is not opted-out (PERMANENT suppression, never pruned), and its
  address is RFC-shaped; then enqueues to `pending_outreach` with
  `labeled_surplus=True` (threaded through the queue so the drain rebuilds a BULK
  request). Every staged send still converges on the same `_deliver` →
  `EmailAutonomyGate` chokepoint: the BULK capability cell ships at ASK, so
  everything HOLDS for owner approval (ships INERT). A GRANTED bulk cell adds a
  deterministic scope guard (`_scope_guard_trip` g2): the autonomous recipient
  MUST be a curated, non-opted-out `marketing_prospects` row (authorization is
  DECOUPLED from send-lifecycle status, so a `contacted` follow-up still sends) —
  an unknown / opted-out recipient trips (`recipient_not_curated` / `opted_out`)
  → demote + hold (fail-closed). **Marketing-recipient posture (any GRANTED class):** the gate
  looks the recipient up in `marketing_prospects`
  (`marketing_prospects.find_in_recipient`: bare addresses out of a
  `Name <addr>` or list form) and HOLDS without demoting when (1) the recipient
  is a prospect and the thread has inbound mail — a reply to a prospect is the
  owner's to approve in every mode, decided BEFORE the scope guards (g1's
  exact-match on the stored `From` header would otherwise demote the reply cell
  for a send that was held anyway); then, after the scope guards, (2) the
  recipient is an opted-out prospect, whatever the class (g2 covers BULK only);
  (3) the send is BULK or goes to a prospect and the `marketing_outreach` lever
  is not `live` — so the IDENTITY follow-up on an unanswered prospect thread is
  held in `off`/`observe`, like the BULK first touch. Keyed on DB state, never on
  the caller-supplied `labeled_surplus`. A cold IDENTITY send to a non-prospect
  is untouched. The owner REJECTING such a hold keeps the grant
  (`email_gate_watcher._is_posture_hold`: curated prospect + cell still
  GRANTED); every other rejection stays a correction. At delivery the drain's
  kill-switch re-check covers every approved hold that is BULK or goes to a
  prospect, whatever its class (`email_gate_watcher._is_prospect_send`; a lookup
  error pauses), and both delivery paths stamp every prospect the recipient
  string names (`marketing_prospects.mark_contacted_in_recipient`), so a
  `Name <addr>` recipient counts as contacted. Known limit: in `live`, a
  follow-up on a second, unanswered thread to a prospect who replied on another
  thread is not a "reply" and sends.
  Graduation for the BULK cell rides the generic
  capability-promotion path (`capability_grants.detect_promotable_cells` →
  `email:send:bulk` qualifies once it has ≥5 owner-approved successes +
  posterior ≥0.70). That path is scoped by
  `is_promotable_cell` — two closed sets, an allowlisted (DOMAIN, VERB) pair
  (`PROMOTABLE_CELLS`, `("email", "send")` only today — keyed on the pair, not
  the domain, so a future verb under an allowlisted domain cannot inherit
  eligibility) and a risk class that is not
  FINANCIAL — enforced in BOTH the candidate scan and `apply_event`, which
  raises `InvalidTransition` on an `APPROVE` that fails either bar. FINANCIAL
  is the bar `RiskClass` already claimed ("never trust-unlockable") and nothing
  enforced: financial cells stayed out of the matrix only because
  `email_gate.check` holds them before the first CLASSIFY, which is one
  caller's statement ordering rather than a mechanism. So a future capability's
  cells stay at ASK or below — classifying and accumulating evidence, still
  able to be DENIED_PERMANENT, but gating every action on the owner — until
  someone adds its domain in code. Promotion is the one transition
  that converts per-action approval into a standing grant; a denylist would hand
  that conversion to every new capability by default. **Contact-stamping (loop-fix):** on a CONFIRMED
  delivery a matching prospect is advanced active → `contacted` via one
  active-guarded CRUD (`marketing_prospects.mark_contacted_in_recipient`, which
  stamps every prospect the recipient string names) called from
  BOTH delivery paths — the email-gate drain (`email_gate_watcher`) for a HELD →
  owner-approved send, AND `pipeline._deliver` for a GRANTED-cell autonomous send
  (which delivers inline and never touches the drain, so the fix survives
  graduation). Keyed on the RECIPIENT being a curated prospect, NOT `cell_risk_class`
  (a FINANCIAL-misclassified pitch is still stamped); a send that never delivers
  (dropped/expired/rejected) leaves the prospect `active`, re-eligible. Without this,
  `mark_contacted` had no caller and `list_active` re-returned a delivered prospect
  every tick. **DEFERRED (hot follow-up, before arming at volume):** an atomic
  per-prospect in-flight dedup + a per-window approval-flood cap + the batch-approval
  card — `marketing_send` has no autonomous caller until the campaign is armed.
- **Marketing reply → owner Telegram ping (notify-only).** When a GENUINE human
  reply lands (auto-responders + foreign senders already gated out by the
  reply→engagement bridge, `outreach/engagement.py`) AND the reply's recipient is
  a curated `marketing_prospects` row (`get_by_email` — NOT the thread
  `signal_type`, which the owner-approval resume path overwrites to
  `email_gate_resume`, so it never survives a held→approved cold send), the owner
  gets ONE brief `submit_raw` Telegram ping (`make_marketing_reply_notifier`,
  wired in `runtime/init/outreach.py`). Owner-facing, so never gated; best-effort
  (a non-DELIVERED ping is logged, not retried — the reply is already durably
  recorded in `outreach_history`/`email_threads`). Attacker-controlled reply
  fields are HTML-escaped + control-char-stripped (`_sanitize_ping_field`) because
  the outreach telegram path delivers with `parse_mode="HTML"` unescaped. The
  `ReplyHandler` still dispatches a session that drafts the reply; the draft
  reaches `EmailAutonomyGate`, which holds it for the owner (the posture gate
  above) whenever the thread it answers has inbound mail and its recipient is a
  curated prospect.
- **`content/egress.py gate()` is LIVE** in the pipeline: anti-slop scrub +
  PII scan for EXTERNAL channels and `content`-category drafts only. Never
  applied to owner channels — don't add them.
- **A blocked autonomy task gets an owner card** (`autonomy/task_unblock.py`).
  When the executor blocks a task (`engine._persist_blocker`) it writes the
  blocker's `kind` and sends a Telegram card in place of the old plain
  "Blocked:" text; its short spoken line goes with the card's first delivery
  only, never a reminder. The card goes only to a task whose phase is
  `blocked`. The card is one `task_unblock`
  approval row per block (`task_id` + `blocked_at`) with no timeout. Its
  buttons follow the kind: `question` offers Retry (the step re-runs from its
  start without an answer) and Cancel; `review_error` offers Resume and Cancel;
  `gate`, `step_failed` and a blocker with no kind offer Cancel only. Retry and
  Resume approve the row, and the dispatcher's Path 1b claims it and resumes
  the task. Cancel moves the task BLOCKED -> CANCELLED and then rejects the row.
  Each dispatcher cycle (Path 1c, and `recover_incomplete` at boot) makes a
  missing card, re-sends an undelivered one, re-sends a delivered one after
  4 h, and cancels the row of a task that left BLOCKED or blocked again
  (`signal_type` `task_unblock` for the first delivery, `blocked_task_reminder`
  for later sends, which is off the voice allowlist; both 0 h dedup windows).
  A tap acts once: a second tap, or a tap on an old copy, answers "This card
  is no longer open". No generic path resolves this type: per-item Approve,
  approve-all, a quote-reply (`resolve_from_reply`; `hydrate_delivery_map`
  skips it), a bare "approve" and voice all refuse it
  (`approval_gate.GENERIC_REFUSED_ACTION_TYPES`), and the dashboard approval
  queues do not list it. A run never overwrites a `cancelled` phase written
  after it read the task (`TaskCancelledInStoreError`; it stops). MCP
  `task_control cancel` and the dashboard cancel also cancel a BLOCKED task
  (`CCSessionExecutor.cancel_blocked`), refused while a run of it is in flight.
- `_NEVER_DISPATCH_ACTION_TYPES` lives in `ego/session.py`, not here.
- **`DistributionManager` is not dead code** — instantiated by
  `modules/content_pipeline`, but its autonomous publish path is
  GROUNDWORK(autonomous-distribution) dark; the live Medium path is the
  `content-publish` CC skill (browser automation).
- **campaigns/** ships infrastructure only — a hard public/private contract:
  campaign names/prompts/targets are USER DATA (DB + private backups), never
  tracked source; zero shipped defaults. `CampaignRunner` cron-ticks
  programmatic prechecks then dispatches DirectSessions; a 120s reaper
  reconciles finished sessions. Every terminal session status counts as
  finished, `expired` as a failed run once the session runner no longer holds
  it; a tick that skips on a session pending
  over a day reports it in the log, the skipped run and job health (#6238).
  Prechecks receive a `db` handle in their ctx;
  `github_activity_pending` uses it to gate a digest campaign to ticks with new
  unresolved `github_account_activity` observations (fail-open on a first run or
  missing handle) so a quiet window spends nothing.
- GROUNDWORK across the entry: cross-vendor-review, per-step-verify,
  trace-verify, task-verify (built, dark), outreach-voice,
  autonomous-distribution.

## 4. Scheduling & background work

Genesis's system jobs, surplus-compute usage, and deferred-work accountability.
Note: the *learning* package hosts the other big scheduler (see entry 10).

```yaml subsystem-map
entry: scheduling-background
modules: [surplus, scheduler, follow_ups]
verified: 46d810374eb0 2026-12-28
```

- **Surplus generators are deliberately BLIND to `infrastructure_alert`
  observations (2026-07-16)**: `_gather_context` excludes them so a stale/
  unverified infra critical can never be amplified into an autonomous
  "self-unblock" action (the git-corruption false alarm). Infra problems
  reach the user via guardian/health-alerts/morning-report — not surplus
  brainstorming. Don't "fix" the missing context.

- `surplus/scheduler.py` (~790 LOC) is the system-job hub (dream cycle, recon,
  pipeline cycles, maintenance, code index, model evals…); job bodies
  live in `surplus/jobs/` (gates/runners/dream/gitnexus) and the dispatch
  pipeline in `surplus/dispatch.py`, with the scheduler keeping every method
  name as a thin delegate/facade. (The long-disabled `schedule_code_audit`
  job was removed 2026-07; `CodeAuditExecutor` + the CODE_AUDIT task type
  remain for dispatch/judge consumers and manual enqueue.)
  `dispatch_once()` is **idle-gated** — surplus tasks only run when idle;
  follow-up dispatch is deliberately NOT idle-gated.
- **Durability model:** no persistent jobstore — jobs are re-registered at
  every boot + CronTrigger + `misfire_grace_time`, backed by two durable DB
  queues (`surplus_tasks`, `deferred_work_queue`); `dead_letter` is a failure
  record expired by TTL and deleted a week after it was written once
  finished, not a queue anything drains.
  **IntervalTrigger resets on restart** — anything >1h must be a CronTrigger
  (documented bug class). Boot sweeps reclaim orphans immediately: the
  surplus scheduler resets `running` rows at start() without burning
  attempt_count (restart ≠ task failure), and the learning init kicks the
  recovery orchestrator at boot. Both assume SINGLE-WORKER dispatch —
  re-gate on worker ownership if v4-parallel-dispatch ships.
- **Once-per-boot jobs run AFTER bootstrap, never inside `start()`
  (2026-12-28).** The dream-cycle integrity check, brainstorm check, code
  index, recon gather, maintenance cleanup, J-9/model/analytical scheduling
  and the GitNexus strip run once at boot from `run_boot_jobs()`, which the
  runtime starts with `kick_boot_jobs()` after every init step of a complete
  bootstrap, in the
  background, after a 60 s settle (`GENESIS_SURPLUS_BOOT_DELAY_S`; 0 runs them at once)
  so they do not compete with the deploy's first health checks. Bootstrap
  used to wait 51-119 s for them. Each step is guarded. A `stop()` during the
  delay ends it with no step run; a running step gets up to 25 s to finish
  (`_BOOT_STOP_GRACE_S`, inside systemd's 90 s stop budget) and no later step
  starts, with the scheduler paused meanwhile.
- **`surplus/intake.py`** (intelligence intake: atomize → score → route)
  auto-ingests curated sources into the knowledge base with NO manifest gate —
  an INTENTIONAL bypass of the conversational confirm-first path; don't "fix"
  it. BUT only tasks in `types.KB_ROUTING_TASK_TYPES` (insight-producing +
  bookmark-enrichment) route to the KB; action/maintenance/monitor/pipeline-
  intermediate output is point-in-time OPERATIONAL TELEMETRY, gated OUT at
  `dispatch._route_insights` (before the gate it filled the KB with db-
  maintenance/eval reports — 71% surplus; d0006 purged the historical rows).
  `source_pipeline` is per-source (`intake._pipeline_for_source`): Genesis-
  authored → `surplus`/first-party; crawled recon/model/github/web →
  distinct labels classified `external_untrusted` (wrapped on recall).
- **`scheduler/` (top-level package) is the UserJobScheduler** — user-authored
  cron jobs (via MCP) that dispatch background DirectSessions. Distinct from
  `surplus/scheduler.py`. Saved `active` is desired intent, while MCP/dashboard
  `registered` derives current membership in the running scheduler. Failed
  create registration retains the saved ID; retry `resume` on that ID or the
  next startup reloads active intent. There is no automatic in-process
  registration retry loop. Dispatch history `passed` means spawn accepted,
  not session completion or delivery. See [user-job recovery](../reference/user-jobs.md).
- `follow_ups/` = accountability ledger + dispatcher (every 5 min) that turns
  follow-ups into surplus tasks; retention sweep on the learning scheduler. The
  `follow_up_create` MCP tool routes USER-OWNED and purely-local operational work
  here; Genesis-repo work goes to the public GitHub tracker as an issue (CLAUDE.md
  "Where deferred work goes"). Templated pipelines write via `crud.follow_ups.create()`
  directly and are governed at their own call sites. The
  `follow_up_create`/`update` MCP tools take a `work_state`
  (ready/blocked_on_trigger/deferred_cold) and DERIVE the hot(`follow_up`)/
  cold(`tabled`) lane, so priority never picks the lane; `blocked_on_trigger`
  requires a `revisit_condition` (nullable column on `follow_ups`).
  The validator profile instead routes to eligible private user_input_needed
  CRUD with fixed codex_interactive/NULL-session provenance, retained-key
  creation replay and conditional update eligibility. It has no dispatch or
  promotion authority. Dashboard mine/system partition treats codex_interactive
  as attended alongside foreground_session.
- GROUNDWORK: v4-parallel-dispatch, v4-surplus-tasks, v4-rate-tracking.

## 5. Information intake & research

Everything that pulls outside information IN: knowledge ingestion, the inbox
drop folder, web search/fetch, recon jobs, and the research pipeline.

```yaml subsystem-map
entry: intake-research
modules: [knowledge, inbox, research, recon, web, pipeline]
verified: 17c18b6cb361 2026-12-28
```

Verification refresh is limited to the inbox trace parent: the existing retry
await has an advisory `inbox.evaluate` span linking observed child attempts by
batch/row ID. Its returned state describes that await, not delivery, baseline
completion or source acquisition. Existing execution decisions remain separate;
other intake evidence retains its dated basis.
The 2026-12-22 refresh covers only the inbox second opinion below (#2802),
read against the code; other intake evidence keeps its dated basis.
The 2026-12-28 refresh covers only the `web/` fetch destination guard below,
read against the code; other intake evidence keeps its dated basis.

- **knowledge/**: orchestrator + manifest + tree index. Content-hash gate
  (`has_unchanged_source`) makes re-ingest of changed sources re-distill;
  `remove_unit` tombstones a source when its last unit is deleted (invariant:
  only that method may tombstone). The conversational path
  (`knowledge_ingest_source` MCP) requires explicit user confirmation —
  contrast the intake bypass in entry 4. A distilled batch's credential units
  go through the credential chokepoint; its other units are stored as written
  (uploaded documents are not redacted, owner ruling 2026-11-23).
  Scoped caller-file change: optional orchestrator read locations keep original
  source/directory identities in manifest/cache/tree keys; actual file extraction,
  original copies and PageIndex uploads use the read location. Omitted options
  retain ordinary processor origins and traversal behavior. The existing HOME
  guard applies to the automatic tree upload. Ordinary and shared file
  writers claim the canonical origin before publishing under a stored key.
  An incompatible or unverified legacy origin refuses replacement. Existing
  records stay readable. The install owner can preview and confirm a legacy
  key's file origin with `python -m genesis.knowledge.reconcile_source`.
  This stamp covers that path contract; other intake
  mechanisms retain their individual evidence below.
- **inbox/**: file-drop monitor with approval-gated dispatch.
  Explicit owner-requested disposition review uses the manual-only Tier-1
  `inbox-review` skill, reached by the attended-request pointer in `CLAUDE.md`.
  Its read-only `scripts/inbox_review_rulings.py` helper enumerates exact-tagged
  retained FTS history in a snapshot, including uncertain metadata, without
  ranking, authority adjudication or writes. The workflow uses existing memory
  and per-review outcomes documents; it adds no ledger or automatic evaluation.
  Activation prerequisites and deterministic/native validation limits are in
  `docs/reference/owner-inbox-review.md` (verified: 2026-11-09).
  `monitor.py` owns scanning, approval, retries and baseline writes;
  `batch_runner.py` executes one approved batch and post-processes its output,
  reached through the monitor's `_run_one_batch` forwarding method. Its manager
  session scopes only the invoker/retry await, stamping child environment and
  invocation-failure attribution. The prior task context is restored before
  handlers, postprocessing and detached work; explicit follow-up transcript IDs
  retain their namespace. This does not grant supervision or change external
  provenance, approvals or replay policy. See `docs/reference/inbox-session-attribution.md`.
  Before any
  DB, approval, response, or baseline mutation, it composes and validates one
  deterministic system prompt from `INBOX_EVALUATE.md`, the complete
  `evaluate` skill, the complete `user_evaluate` skill, and an explicit
  precedence footer. A missing, unreadable, or empty component fails the scan
  closed without caching a partial prompt; a successful composite is reused
  byte-for-byte by the approval route, CC invocation, and prompt-version hash.
  Evaluations request one model-reported Evidence section per item, preserving
  source claims, acquired quotations or acquisition limits, current mechanism/
  user evidence, and labelled uncertainty. The existing optional output-memory
  extractor is unchanged and may still lose qualifications or introduce an
  unsupported claim; evaluator evidence is not mechanical source grounding or
  a guarantee of memory correctness. Reuse and
  deliverable-backed BUILD/adoption boundaries are described in
  `docs/reference/inbox-evaluation-quality.md`.
  ADAPT output requests an explicit `why_not_adopt` explanation; the parser
  preserves its optional string and warns on missing usable rationale without
  changing existing recommendation routing or build ownership.
  **Second opinion** (`inbox/second_opinion.py`, #2802): an evaluation that
  passes its URL checks gets a second model's recommendation (the
  `inbox_second_opinion` call site, API only, never paid), rendered as a
  `### Second opinion` section the writer alone receives. The model reads the
  source pages, the owner's note and the evaluation's facts, never its
  recommendation, Summary or Gap column; the prompt passes the shared egress
  scrub (`security/egress_scrub.py`, redact-only: no 64-bracket JSON budget;
  its prose rules are in `security/prose_scrub.py`).
  Every failure is a labelled absence and
  the item completes. Where the two recommendations differ the file starts
  with a "Split verdict" line, the evaluation's own follow-up says so, and an
  item it leaves without a visible row while the second model recommends
  acting gets one `[SPLIT]` follow-up (only the recommendation word and the
  two model names cross: the model the evaluation ran on and the routing
  configuration's second-model id, never the provider-reported one).
  Lever: `second_opinion_enabled`. See
  `docs/reference/inbox-evaluation-quality.md`, "Second opinion".
  The phase order is prompt preflight → recover pending → resume approval →
  detect → create → dispatch;
  `approval_key_stable=True` (ONE
  site-level approval key). Resume consumes an approved grant before releasing
  its awaiting row. Resume state transitions require the row to retain its
  original `processing` status and exact awaiting-approval marker; a concurrent
  claim, completion, supersession or new approval marker wins over the stale
  transition. A lookup/retirement failure preserves that row and defers
  all new/modified/retry site work for the scan, while healthy approved siblings
  can resume after successful consumption. The refresh path folds parked files into the
  batch so approvals fire once (#914). A pending approval is HELD until the
  user resolves it (no re-ask, no age-based cancel) and is auto-cancelled only
  when *orphaned* — no live inbox row (`awaiting_approval:`/`dispatching:`)
  still references it (`count_live_rows_for_approval`); this replaced the old
  4h staleness cancel that re-detected unchanged files and nagged. Three checks
  sit between a response and the baseline: a coherence check (annotates, never
  blocks), a give-up-LANGUAGE URL-failure check, and a URL-COVERAGE check
  requiring every recognized input URL occurrence's parsed identity to appear in
  the response — that last one catches SILENT omission, which the language
  check cannot see by construction. Scheme and host case plus one leading
  `www.` are presentation variants; authority, path, query, and fragment
  identity remain exact. Prompt and coverage share source-aware URL occurrences:
  only matching unmatched wrappers in the same-line source context justify
  removing closing delimiters, including prose parentheticals, quoted links
  and matching backtick runs. Literal terminal punctuation and repeated tokens in different
  contexts retain their own identities. The read-only coverage report retains
  these occurrences too; it does not reconstruct coverage from normalized URLs.
  It separately reports stored input, baseline-only membership, whole logical
  items, response presence and Source/mention evidence; strict decoding rejects
  corrupt v2 inputs as a whole. These are retained-evidence facts, not proof of
  source acquisition or model judgment; see `docs/reference/inbox-coverage-evidence.md`.
  Its output guard protects every inbox file the monitor may evaluate (any type), retained response targets and the
  database and its SQLite companions by resolved path and existing file identity, independently of report
  selection; an existing output directory receives a generated report filename.
  An ordered proof finds the first source-frame closure; ambiguous tokens stay
  raw and cannot supply wrapper context for later URLs.
  The wrapper correction is scoped to this URL path; the entry's existing
  verification stamp remains the basis for its other claims. Coverage
  is ENFORCED by default (`url_coverage_mode`, `config/inbox_monitor.yaml`;
  `shadow` observes without acting): an uncovered URL re-queues its item
  through the bounded retry lane, logging only stable opaque URL ids. It
  shipped shadow and was flipped on measurement — 0 of the first 42 evaluations
  under the `**Source:**` contract would have re-queued. Parking is visible: an
  item that exhausts its retries, or a file the retry-storm guard parks (at all
  three of its call sites), queues ONE durable owner alert per file and reason
  per scan, naming the file by its path inside the inbox folder; an exhausted
  item's alert also names each parked logical item by the URL's HOST, its LINE
  in the file and the coverage-log `url#` id — never path or query text, which
  can carry share tokens — while a storm alert names the file only. The retry-lane storm site
  abandons only URL-failure rows. An approval that ends unanswered (`approval_ended:`)
  does not spend a retry and leaves the row an ordinary retriable failure, so
  an identifiable unchanged batch keeps its retry budget when asked about again;
  with `resilience.parking_mode:
  live`, a network outage (`CCNetworkOfflineError`) does not spend retries. Follow-up and
  build-lane durable writes finish before the completed baseline commits, so a
  cancellation cannot permanently hide their absence. On restart every
  pre-dispatch `pending` row is atomically returned to the bounded retry lane;
  complete outstanding work is re-derived from the current source and completed
  baseline, so a crash during multi-row creation cannot silently lose the
  never-created tail or leave pending rows suppressing the file forever.
  Retry reuse matches the complete ordered logical batch, with the queue's
  existing tracking normalization and preserved annotations. Missing, corrupt
  or regrouped identities get fresh bounded rows through normal approval while
  old history remains. Both creation and reuse atomically reject newly ineligible
  selected history, including unmatched rows; lost writes discard the whole
  in-memory drop, leaving partial durable rows for restart recovery.
  Replay-unsafe batches persist a hold independent of the retry cap; readable
  held blocks are excluded from future deltas without becoming completed
  baseline content, while unreadable holds block their source file. The
  operator-only per-item release requires explicit replay acknowledgement and
  an unchanged source, then returns through normal approval/claim handling.
  Recovery procedure and limits: `docs/reference/inbox-replay-safety.md`.
- **Inbox vault sync** (`scripts/inbox_sync.sh`, run by
  `genesis-inbox-sync.timer` every 5 minutes; enabled everywhere, a no-op
  unless `inbox_monitor.sync_remote` names an rclone remote). It mirrors notes
  vault → inbox and pushes responses back. A local response is removed only
  when the vault was seen to hold it (`.genesis-seen-in-vault`, scoped to the
  remote) and no longer does; removal goes to the Genesis trash. What a pull
  replaces or removes goes there too, through `--backup-dir`. Each
  configured run writes a heartbeat (`~/.genesis/state/inbox_sync.json`), and
  `inbox/sync_health.py` raises one `infrastructure_alert` per outage from the
  awareness tick when the heartbeat goes stale (30 min) or cannot be read, the
  config is unusable, responses are held because the trash refused them, or a
  caller other than the timer runs the sync with no remote set.
  `inbox/sync_config.py` is the one reader both sides share.
- **recon/**: scheduled intelligence jobs (release watch, model intelligence
  Sun 8am, models.md synthesis Sun 10am, GitHub discovery, skill-security scan
  via external NVIDIA SkillSpector). Emits findings for triage
  (`recon_findings`/`recon_triage`) — intelligence-only, never auto-acts.
  `account_activity.py` (`AccountActivityMonitor`, sibling to `ReconGatherer` —
  which is intentionally no-push) is the exception that DOES push: a 2h
  deterministic (no-LLM) poll for EXTERNAL activity on owned repos (issues, PRs,
  comments, discussions + their replies) that pings first-time contributors via
  `submit_raw` (pipeline lazy-resolved at tick — surplus inits before outreach).
  Keys on immutable `created_at` (not `updated_at`, which GitHub's `?since=`
  filters on) with a pre-poll watermark cursor, so an edited/closed old item
  never masquerades as new. Uses `run_gh_checked` so a failed poll never advances
  the cursor; an undelivered ping is held in a `github_ping_pending` marker and
  retried each tick until it lands. An account-level **notifications lane** (repo-
  independent, same tick, own sidecar cursor) additionally surfaces activity
  BEYOND owned repos — @mentions anywhere plus responses on the owner's OUTBOUND
  contributions (`reason=author` on non-owned repos; owner-repo author items are
  dropped as the deep-poll already has them). It reports a thread only when
  somebody who is NOT the owner and NOT automation acted on it inside the window
  the notification covers, reading the thread's comment, review and timeline
  surfaces to decide; a read it could not complete yields a digest row rather
  than a drop, since dropping asserts absence. Pings immediately in `live`.
  `off`/`observe`/`live` lever + `notifications` reason-allowlist in
  `github_steward_config`.
- **Research sessions can search and inspect public GitHub.com data through
  read-only recon MCP operations.** The transport uses a fixed unauthenticated API
  endpoint so operator-private repositories and viewer-specific fields are outside
  its authority. Empty results remain distinct from API failure; tree and UTF-8
  source reads are bounded, with file reads limited to 8 MiB and output truncation
  reported explicitly.
- **recon/career_outreach.py** (`CareerOutreachMonitor`) — the recon entry that
  not only pushes but ACTS: a daily surplus-cron ACTUATOR driving a configured
  external career-agent module (SSH CC dispatch, declared in the install's
  `~/.genesis` module overlay) to stage first-touch outreach drafts into the
  owner's mail Drafts (the module never sends — owner clicks Send), then pushing
  ONE Telegram nudge for newly-staged drafts. Ships `off` (`career_outreach_config`
  `off`/`observe`/`live` + `GENESIS_CAREER_OUTREACH_DISABLED` kill). Bridge
  lazy-resolved at tick; `execute_operation` returns an error DICT (never raises)
  so a dispatch error surfaces → job-health failure; `check_health_cached` gates;
  absent-module → clean no-op (generic installs). The owner nudge lists the drafts
  THIS tick's auto-run staged (the engine's own `Staged` replies — no mailbox census,
  which is unreliable: a bare SSH `claude -p` read answers from priors, returning a
  false-empty list); a `career_outreach_nudged` observation is the per-company
  nudge-dedup ledger. Observe mode is a bridge-REACHABILITY probe (a minimal dispatch
  proving the `claude -p` hop answers — module `check_health_cached` alone does not,
  it passes even when the remote's model auth is dead), NOT a seeder. ONE daily job
  (`max_instances=1` is per-job; a second would race
  the single remote). Discovery-sweep driving is GROUNDWORK-deferred. The auto-run
  drives the engine's COMPLETE flow INCLUDING its own accuracy/verification gate
  (never bypassed) under a headless contract. The reply is classified ONCE into a
  closed outcome set (`classify_autorun_reply` → NoneLeft/Staged/VerifyFailed/
  ModuleError/ProtocolError) — every malformed shape collapses to ProtocolError, so
  the tick loop matches on outcome TYPE and never branches on raw payload (robust by
  construction). A gate-refused draft is `VerifyFailed` (NOT a job-health error); a
  same-company re-selection breaks the loop. Turn/timeout budgets (`dispatch_max_turns` default 80 via the ipc
  per-call `max_turns` override; `dispatch_timeout_s` default 900, capped 1800 by
  config + a 3600 SSH-adapter ceiling) cover the gated flow (research → draft →
  verify → stage), MEASURED ~5.5 min live. **Bite-relay (independent capability on the
  same daily tick):** its OWN `bite_relay_mode` lever (off/observe/live, ships off),
  DECOUPLED from the auto-run above — it READS a structured HTTP `data_module`
  (`pipeline` op, distinct from the SSH reasoning module) and pushes ONE owner Telegram
  nudge when a company advances into an engaged stage ({in_conversation, interviewing,
  offer}). Dedup is a PERMANENT per-(company, stage) `career_bite` observation (a
  point event — `unresolved_only=False`, 365d TTL — unlike the re-emittable
  `career_outreach_nudged` marker); observe SEEDS the ledger without nudging. Health-
  gated on the DATA module SEPARATELY: an unhealthy/absent data bridge is a CLEAN SKIP
  (not a job-health failure — the read service is legitimately down when the search is
  dormant), while a read the service answered with an error IS a failure. Being a pure
  read + owner-nudge (no CLI dispatch, no outreach send), it can run `live` while the
  auto-run stays gated. Hardening: external company names are control-char-sanitized
  (`strip_control_chars` — collapses newlines / Unicode line+paragraph separators /
  zero-width+bidi) before the `parse_mode="HTML"` nudge, so a crafted name can't forge
  or conceal notification lines; a present-but-wrong-type pipeline bucket/entry surfaces
  as a job-health failure (distinct from a legitimately-absent stage) rather than a
  silent "no advances"; EVERY malformed entry shape (non-dict, missing/null/blank/
  whitespace-only id, or an id that is not `str`/`int` — `bool`, `float` and containers
  are all rejected, since `9` vs `9.0` and a repr-ordered container both re-key the
  marker) is decided by ONE validation choke point (`_bite_entry_id`), whose
  normalization is hash-identical to `_bite_hash` so routing
  through it never changes an existing marker's dedup identity; the
  deliver-before-`_record_bite` crash-window is closed by a PERMANENT
  `outreach_history` delivered-`(signal_type, topic)` lookup (`delivered_topic_exists`,
  unwindowed — the outreach pipeline's own 24h dedup is NOT longer than this job's daily
  retry interval, so the `REJECTED` branch is belt-and-suspenders, not the recovery), and
  a recovery consumes no nudge-cap slot since it sends nothing and reports as ONE counted
  summary line (never one detail per entry — `details` feeds job-health's unbounded
  `last_error`); the per-tick scan ceiling
  is a ROTATING window (contiguous windows, one whole ceiling per tick-DAY, no persistent
  cursor) so an oversized response bounds work without permanently excluding the tail —
  full coverage in `ceil(len/ceiling)` CONSECUTIVE tick-days, with a missed tick or the
  live nudge cap deferring entries to a later cycle rather than dropping them; and the
  auto-run no-progress warning excludes bite activity, since the two
  sub-capabilities are independent. That independence is ENFORCED in `gather`: each
  branch is awaited under its own guard, so a raise in one becomes that branch's
  `errors=1` result and the other still runs — and because that also removes the raise
  from the runner's own `except`, the exception rides out on `CareerOutreachResult.raised`
  so the runner still emits the ERROR-severity `career_outreach_monitor.failed` event with
  its traceback (an isolated crash must not go quiet in the ERROR stream). Misconfig fails LOUD, not
  silent: an invalid `bite_relay_mode` fails **closed to `off`** (its `observe` seeds
  permanent markers, so degrading to `observe` like the auto-run would silently suppress
  the backlog); an ENABLED lever whose `data_module` is unset/unresolvable records a
  job-health **failure** (not a green no-op); and pause is rechecked **before** the
  pipeline read AND again after the data-module health probe (itself an awaited external
  call), not only between nudges.
- **web/**: stateless search (SearXNG primary, Brave fallback) + fetch
  (`WebFetcher`: Scrapling's curl, httpx without it; 50k-char cap),
  sanitizer-wrapped; consumed via importers (MCP web tools, research, recon,
  pipeline), not runtime init. **Fetch destination guard:** `egress.py` judges
  addresses, never names (`check_url` refuses loopback/private/link-local/
  tailnet and similar ranges however spelled, before any backend);
  `connect_pins.py` makes curl and httpx connect only to checked addresses on
  the first request and every redirect hop (one timeout for the whole redirect
  loop, the guard's lookups included; credential headers stay with the first
  origin). A name the guard cannot
  resolve is not connected to and fails as a DNS failure; behind a configured
  proxy a request sent to the proxy is judged by its URL (every hop) and every
  other request is pinned; each hop's route is decided in Python and curl is
  handed that proxy alone. TinyFish and Firecrawl fetch from their own
  clouds after the up-front check. The Ladder backend is removed; the browser
  backend (Crawl4AI) is not available in this version (`backend="crawl4ai"`
  errors, the provider reports unavailable). Callers: `mcp/health/web_tools.py`,
  `recon/web_monitoring.py`, knowledge ingestion. Detail:
  `.claude/docs/web-tools-guide.md`.
- **research/**: `ResearchOrchestrator` over the provider registry — read-only
  capability, no egress gate needed.
- **pipeline/**: tiered research collection → triage → elevation feeding
  capability modules (crypto/prediction); pause-guarded. It is research
  plumbing, NOT the cognitive pipeline.
- GROUNDWORK: vision-ocr (image processor).

## 6. Channels & interfaces

Every surface a human (or host process) talks to Genesis through.

```yaml subsystem-map
entry: channels-interfaces
modules: [channels, dashboard, mcp, hosting, browser, mail, peers, live_agent]
verified: 85fa07cda 2026-12-24
```

December 24 verification covers dedicated Antigravity stdio admission and
the existing shared catalog checks it reuses. See the caller identity
section below for request scope and the [parity table](../reference/harness-parity.md)
for the remaining activation and approval work.

December 19 verification at `db68d6165` covers `mcp/shared_http` composition. It receives
initialized request-owned resources and supplies SDK transport limits, app-wide
authority/authentication, per-message caller/profile binding, shared/local
ancestry admission, nonblocking tool capacity and authenticated version/catalog
status. The gated explicit `--shared-service` path constructs the actual
standalone services with a bounded facade, frozen limits and outer resource
owner. Its readiness helper sends a local `READY=1` datagram after completed
bind, skipping a stopping startup; notification failure uses the existing
listener/SDK/registry cleanup path. Both installers render four inert
`Type=notify` templates without enabling them. Actual manager readiness, measured
start/stop settings, native clients and rollout remain separate. Ordinary session
selection remains unchanged. See `docs/reference/shared-mcp-http.md`. That scoped check
(5a3de4eee, 2026-11-08) does not requalify the other channels/interfaces subsystems.

The explicit `scripts/genesis_mcp_forwarder.py` consumer reads existing P3
credentials and forwards shared-only RPC through the qualified SDK dispatcher.
It preserves request IDs, reports uncertain outcomes without resending tools,
retires failed generations for later requests and handles stdin EOF with
cancellable pipe output. Its versioned `/mcp/v1` endpoint shares the same SDK
manager and guards as `/mcp`; nine immediate file fields use caller-cwd
interpretation, and ingestion keeps original cache/manifest identities while
reading the caller file. The caller's resume file/text decision travels with
the request. Task submission validates required input before path interpretation.
Missing shared scope and invalid supplied hints refuse before file consumers.
Ordinary stdio retains its defaults.
The ordinary health frontend can host the full local health catalog and send
the five eligible reads to `/mcp/health/v2` on the same shared service. The
backend checks the catalog and the prepared HOME, database and status
paths on every read before SDK dispatch. If the initial probe or first
legacy negotiation fails, the session keeps all health tools locally. The
rollout ceiling defaults to `off`. Memory and bookmark routing, writer and
native-client checks and matched measurements still gate activation. See
`docs/reference/mcp-shared-forwarder.md`.

The neural monitor includes the non-routing **Fallback** observation, and the
dashboard labels the shared fallback indicator as last successful/observed use.
Individual managed provider selection remains scoped to its native receipt;
the shared banner is not an assertion about all concurrent sessions.

- **peers/**: operator-managed SQLite registry, explicit SAM/fallback authentication,
  pinned node/realm/principal and scoped credentials. Disabled by default; no
  implicit capability grants. Enrollment requires no daily task budget; the
  deprecated allowance field remains only for database compatibility. Local
  `genesis peers` CLI writes relationships; `/v1/agent/a2a/health` authenticates
  through the existing runtime loop. The Agent Card returns `503 not_ready`
  until the conversation service below is installed and ready.
  Revocation disables access immediately; only active peer credentials contribute
  to fallback readiness, while inactive credentials still participate in scope
  collision checks. Scope checks also reject equality with loaded active/fallback
  Flask signing keys, without request-time credential-file reads.
  Local readiness reads a consistent, read-only registry snapshot and reuses
  conversation admission's runner/database checks. Intentional disablement has
  its own startup/capability status and does not count as a deploy regression.
  Health snapshots and the existing minute status writer report current readiness
  independently of the boot manifest. External health accepts only a sample from
  the active primary server's MainPID observed within 90 seconds. Authenticated
  health probes return 503 with readiness details when enabled but unready.
  The existing awareness tick records readiness incidents and sends ordered
  outage/recovery Telegram notices. Unknown readings preserve an open incident;
  deliberate disablement closes it quietly. Incident/phase delivery history
  supplies durable retry deduplication without a second queue.
  `peers/conversation.py` serves enrolled asynchronous A2A conversations on the
  existing Flask/runtime loop: it atomically persists native receipts, binds
  contexts and retries to relationship epochs, and admits at most two
  outstanding peer turns globally and per peer, without a daily submission
  quota. Same-owner turns use Genesis identity/cognition, available memory
  enrichment and observe/interact tools, minus the owner-authority control tools
  every managed (peer-turn) session is denied in `cc/direct_session.py`
  (`_NO_PEER_TURN_CONTROL`: campaign, task, experiment and evolution runs, goal,
  focus, reflex, cognitive-rollback, verification-close, zero-drop and
  document-delete), and minus `ego_decision` unless the peer holds owner_relay
  (#5502). Cross-owner turns require an additional
  explicit conversation_shared grant, use only public identity and mode-bound
  shared history, and select contained tools-free native execution before private
  builders. Saved receipt trust/epoch prevents reclassification from exposing old
  context. An atomic fixed pending-outreach owner notice is informational; an
  owner action starts a new ordinary workflow, never promotes the foreign turn.
  Foreign proactive outbox sends and approval-description reads remain refused.
  Both modes retain external unattended provenance and the native background ceiling. Result heads and full artifacts have bounded
  disclosure checks. Approval attribution survives notification updates; the API
  lists pending owner actions and never resolves them.
  Native receipts record their public-state clock through transactional native
  and attributed-approval triggers. Get/List share state, timestamp and pending
  approvals in one authorized snapshot; List uses timestamp/ID ordering and an
  opaque issued-position cursor scoped to peer/epoch/context. Heartbeats do not
  bump public status, and incomplete projections fail readiness explicitly.
  Presented peer/backend bearers are refused before owner mutation shortcuts. Deployment/enrollment and
  connector-only ingress verification are separate prerequisites. No new listener
  or peer execution queue. See `docs/reference/peer-registry.md` and
  `docs/reference/agent-conversations.md`.
  `peers/outbox.py` retains addressed A2A messages for collection, with scoped
  idempotent ACKs and atomic first-reply correlation in the native receipt.
  `channels/agent_adapter.py` queues locally through ordinary outreach governance;
  `agent_send` is denied to observe/restricted mail profiles and available to
  permitted interact turns. Pending/deferred delivery preserves typed message
  identity. ACKs confer no owner engagement or approval. This is a pull channel,
  not a new listener; an external peer client must durably deduplicate before
  ACK/execution. See `docs/reference/agent-outbox.md`.
  `peers/collector.py` is Genesis's own client of that contract, for another
  Genesis owned by the same person: the `peer_collect` job (learning scheduler,
  every 2 min) polls each enabled `peer_remotes` entry over HTTPS (30 s, no
  redirects), admits a turn in-process through `ConversationService.send` before
  ACKing, and posts the disclosed full result back as the reply. `peer_collected`
  holds each message's state and texts; `peer_collect` in outreach.yaml sets the
  per-context and per-day loop brakes. A turn cut off by a restart after it started
  is held for the owner (one that never started is retried). A turn cut off at its
  deadline after it started replies with the partial answer it committed and is not
  retried (`cc/turn_capture.py` builds it; one that never started is retried).
  Owner levers: `peers remote` and
  `peers collected` (`peers/remotes.py`).
- **channels/**: adapter framework. Telegram (`bridge.py` =
  `genesis-bridge.service`, boots a full runtime — LEGACY FALLBACK ONLY:
  it yields at startup, exit 200, when the genesis-server process lock is
  held, because two runtimes dual-poll getUpdates and both write
  status.json; the server hosts the same adapter via
  `hosting/standalone.py`. The polling stall watchdog records liveness
  from successful EMPTY getUpdates round trips too —
  `LivenessHTTPXRequest` — so idle chat is not a stall. A tap on a host
  Guardian question, `guardian:<APPROVE|DENY|READ>:<nonce>`, is passed on to
  the Guardian, which cannot read Telegram while this bot does: it is appended
  to `~/.genesis/shared/guardian/taps.jsonl` (`telegram/_guardian_relay.py`;
  lines older than 24 h or past 64 KiB pruned; the host Guardian reads the
  file each check, read-only, and judges whether a line answers its current
  question: `guardian/gate_record.read_relay` and `decide`). When that write fails, or the owner taps
  the Guardian's "Let me read directly", the adapter stops polling for 15 min
  (`pause_polling`, serialised with the stall restart; the watchdog is stopped
  and restarted with it) and records each pause in
  `~/.genesis/telegram_pauses.jsonl` and as a `guardian.telegram_paused` event); voice (HA,
  OUTBOUND-only — inbound voice arrives via `dashboard/routes/voice_api.py`;
  uses `media_player.play_media`, never `assist_satellite.announce` which
  reopens the mic); Discord webhook; email SMTP. All env-gated. "OpenClaw" here
  is only the MIT origin of the Telegram transport code. Device/edge-side voice
  software (firmware, esphome, S2S/ambient bridges, edge deploy) lives in the
  separate `GENesis-Voice` repo — `channels/voice/` here is only the in-runtime
  channel. **Voice memory surface** (verified 2026-08-11): the S2S session is NOT
  memory-blind — `genesis_bridge.get_system_prompt` injects USER.md identity +
  essential-knowledge Active Context, exposes an `ask_genesis` pull-recall tool
  (searches the EXTRACTED long-term index only via `HybridRetriever.recall`, so it
  lags the 1-2h extraction cycle and has NO recency path), and each conversation
  lands as a transcript + `cc_sessions(source_tag='voice')` row mined by
  `memory/extraction_job.py`. **Cross-session recency resume** (`voice_recency.py`,
  gated by `voice_recency_resume` — ships `off`, armed after live E2E): at session
  start `get_system_prompt` injects the age-stamped tail of the most-recent prior
  voice conversation, read DIRECTLY from the transcript via a sync `mode=ro` sqlite
  lookup keyed on `last_activity_at` (NOT status — the 300s idle reaper coincides
  with the edge's 300s reconnect cache, so a status filter would miss the just-ended
  session at the exact moment a new one starts), fail-closed to `""`.
  `cc_sessions.satellite_id` (added via `_migrate_add_columns`, not the base
  `CREATE TABLE` — mirrors `last_extracted_*`) persists the device for the optional
  `per_device` scope; default `global`.
- **dashboard/**: Flask blueprint at `/genesis` (~54 route modules);
  `_async_route` bridges sync Flask onto the runtime event loop; heartbeat
  thread detects degraded-but-alive Flask; web terminal (its WebSocket accepts
  same-origin handshakes only: `routes/terminal._refuse_cross_origin_terminal`).
  **Auth posture — API READS ARE OPEN BY DEFAULT, and this is the fact auditors
  keep rediscovering.** Two app-level hooks act on API reads, and neither
  authenticates: `host_gate.check_host_header` refuses a request whose Host header
  does not name this machine (IP literal, `localhost`, its hostnames, its
  Tailscale name, or `GENESIS_DASHBOARD_ALLOWED_HOSTS`; `/v1/*` is out of
  scope, and the supervisor's network-open routes pass by IP; it is not a cross-site
  control, because a page can aim a request at an IP address), and
  `auth.check_api_network_scope` refuses an untrusted TCP peer (loopback and
  the tailnet are trusted, and the host's proxy delivers LAN traffic as
  loopback). Both are registered by `auth.apply_dashboard_gates`, which the
  standalone host and the Agent Zero server-startup extension both call. The
  credential hooks leave a gap: `auth._check_auth` is blueprint-level and gates HTML
  pages only, returning None for any `/api/` or `/v1/` path;
  `auth.check_api_mutation_auth` is app-level and returns None for
  GET/HEAD/OPTIONS. So a dashboard password does protect the blueprint's HTML
  pages — that gate is structural and it does refuse an unauthenticated page
  GET — except `/genesis/monitor`, which the standalone host registers directly
  on the app (`hosting/standalone.py`), outside the blueprint, and serves to
  anyone (a static shell whose data comes from the open API reads below). It
  protects the MUTATION routes only while the `GENESIS_DASHBOARD_API_AUTH` kill
  switch is on (the default); set to off, `check_api_mutation_auth` returns
  before any credential check. And **no request hook requires a credential for
  an API read on any install, configured or not.** A GET under the API prefixes (`/api/genesis/`
  and `/api/t/`) is therefore anonymous unless its own handler adds a
  predicate, and only a small minority do (`routes/references.py` is one: its
  `_auth_or_403` does refuse an anonymous caller once a password is set).
  API read protection is per-handler or absent — never structural.
  `is_authenticated()` returns True
  when no password is set, so such a predicate is INERT on a passwordless
  install by design (nothing is narrowed for an operator who chose not to
  configure a credential). The `/v1/*` bearer predicates are the opposite and
  should not be generalised from: `auth.check_bearer_token` fails CLOSED with a
  503 when `GENESIS_MCP_HTTP_TOKEN` is unset, password or not. Network
  isolation is the primary control — see
  `SECURITY.md`, which is authoritative for the threat model. Consult this
  before concluding a route is protected because a password exists.
  One open read reduces its own body: `GET /api/genesis/health` answers every
  network (`auth._OPEN_FROM_ANY_NETWORK`), and for a caller with neither the
  internal bearer nor a verified session (`has_verified_credential`, never true
  without a password) `routes/health.redact_for_untrusted` drops each call
  site's `last_response` (the text its last model call returned; a site that
  had one carries `last_response_hidden: true`), the deploy checkout's file
  names and probe error, and all of `live_repairs` but its counts, then
  reduces the rest to an allow-list (`_withhold_free_text`): numbers,
  booleans and nulls stay, a string stays only under a key listed as a
  status, name, id, commit or timestamp and only while it has that shape, and
  every other string (error, reason, message, detail text) is replaced by
  `<field>_hidden: true`, with `free_text_hidden: true` on the response. A
  string field a producer adds later is therefore withheld until listed. The
  Agent Zero adapter's own copy of that route (`az_plugins/genesis/api_health.py`)
  calls the same function. The in-process readers of the snapshot (the health
  MCP tools, ego context) are not affected. Both monitor pages show a note in
  place of a withheld Last Response and of a discarded item's reason or
  error, plus a page-level note; the dashboard header shows the same note.
  That is every browser on an install with no dashboard password.
- **mcp/**: 5 Genesis MCP servers (health, memory, outreach, recon,
  discord-bot). The profile→server allowlist lives in
  `cc/session_config._MCP_PROFILES`. `genesis-health` is the big one (~35 tool
  modules). `standalone_health.py` serves from `~/.genesis/status.json` when no
  live runtime (stale-but-functional). Surplus liveness there comes from the
  server's in-memory `surplus_dispatch` success pulse, which the status writer
  carries in `liveness_pulses` (verified 2026-11-08): it is trusted only while the
  file is at most 300s old (`snapshots/surplus.py` `STATUS_FILE_MAX_AGE_S`), and
  any stale, future-dated or mistyped field reads `liveness_error`, never green.
  The optional fixed-main Serena services qualify provider 2.1.0 and MCP 2.2
  readiness; they select classic tools and reject switching or REPL capability.
  Their existing locking, per-profile limits and native stdio worktree routing
  remain in place. Shared Claude clients default to the SDK stdio relay.
  Scoped verification covers correlated
  expiry errors, negotiated protocol headers and simultaneous clients on
  disposable providers. It uses
  the qualified provider SDK. Codex and shared Claude clients launched
  with `GENESIS_SERENA_SDK_STDIO=0` use Terse.
  Provider upgrades require a drained, disabled sharing window;
  this code does not upgrade or restart an enabled service. See
  `docs/reference/serena-shared-main.md`.
  External Codebase has pinned configuration staging/diagnostics and bounded
  native query unit entry points in `scripts/codebase_managed.py`.
  The captured worker's immutable release records select an exact configured
  build across staging, managed execution, queue source identity and worker argv.
  v0.11.0 and v0.12.1 are qualified (v0.12.1 with 21,200-file / 300 MiB discovery
  limits); future releases require their own reviewed
  record and native acceptance. A different supported binary at the configured
  path still refuses; policy updates do not update existing settings or consent.
  Scoped CBM verification uses isolated configuration and captured-owner execution
  through the stock adapter to harmless children; installed-provider and real
  kernel containment qualification remain separate.
  Status separately observes conditional queue initialization-lock prerequisites
  without opening the queue or changing current-schema availability.
  Install and bootstrap render disabled query/client-slice templates without
  auto-upgrading a PATH provider. They no longer register Codebase or GitNexus
  at startup. Managed Codebase readers remain available through the explicit
  launcher after configuration and activation. Queued indexing uses the
  existing durable queue and an exact-build native worker in a separate
  8 GiB, zero-swap scope, with final managed admission and canonical repository
  locks. This does not activate the service or establish production capacity
  or unattended resource-failure readiness. See
  `docs/reference/codebase-managed.md`.
  The prepared typed timer tail calls the captured original owner and accepts
  only complete, context-bound native outcomes. Automated requests target
  Codebase Memory. GitNexus recovery still reconciles existing work, but new
  timer claims require `GENESIS_GITNEXUS_INDEXING=1` for supervised rollback.
  GitNexus selection captures
  Node/package metadata before reservation and confirms the pinned installation
  only after original scope registration and admission. It uses the shared
  native-intent seam; imported vendor files remain trusted installed inputs.
  This wiring defers until protocol readiness and preserves the independent
  provider admission gates.
  Scoped code-intelligence contribution verification against main70fa89bf5
  (2026-11-15; observer implementation belongs to this contribution): the runner's
  source-only queue-health observer retains a boot-local consecutive-busy clock,
  queues a warning after two observed hours, and retries pending notices through
  the existing best-effort guardian transport. Captured helper bytes, exact
  per-descriptor kernel lock records on layered filesystems and a bounded own
  notification worker preserve the original tick status. The timing record is
  observation-only; provider state, quarantine and launch/readiness authority are
  unchanged. This check does not requalify the other channel/interface subsystems
  or native production capacity.
  Initial owner admission observes the complete known managed-scope namespace
  before reservation, rechecking terminal identities and recursive population.
  This point-in-time census is not global physical exclusion. Standalone manual
  indexing retains its existing policy; physical exclusion remains a gate.
  `scripts/lib/code_intel_supervisor.py` wires exact-context explicit owner-loss
  reconciliation through the captured runner and canonical locks. It preserves
  orphaned uncertainty, original physical obligations and one-time accounting.
  Matching terminal leader states alone do not prove controller process end.
  The same-connection final drain observes callback-created evidence before
  commit. The acknowledgement grants no retry or acceptance. The captured runner
  sweeps unresolved original owners before claiming after strict readiness.
  Unproved ownership stays held. Cutover, native qualification and production
  capacity remain separate gates.
  Explicit request/revoke/status operations use the existing provider-state
  grant and bind actual work, retained debt, evidence, provider and runner/
  watchdog source, policy, boot and bounded dual-clock deadlines. Invalid grant
  metadata is observable and exactly revocable without clearing independent
  holds. Retained selected trials settle once; failed-origin work cannot become
  automatic pending work, and missing/corrupt bindings preserve work and retain
  uncertainty. Captured `claim-selected` atomically consumes one current grant;
  only its first committed reply reaches the same original actual owner. Spent
  or lost replies cannot reconstruct runtime authority. Ordinary owner admission
  still refuses selected provenance. GN binds ordinary versus selected recovery
  argv to actual durable origin before owner construction and during source
  recapture. Captured `accept-retry` publishes explicit metadata for a clean,
  already-settled selected trial after exact source/policy, debt and physical/
  control checks. It never settles accounting, retires an inflight pointer or
  launches a provider. Immutable replay recovers a lost acceptance reply without
  resend; current drain annotations allow only older known retained provider
  evidence to use the acceptance watermark. Trial/newer hazards and physical
  obligations remain independent holds. Cutover and automatic readiness remain
  separate gates.
  Typed native runs take their environment (a fixed list) and resource policy
  from the installed runner unit's environment, never the calling process, so a
  grant, its claim and its acceptance compute the same identity from different
  sessions; GitNexus resolves from `/` (see docs/reference/codebase-managed.md, "Native environment and
  policy source"). The Codebase `inherit` slice is the runner unit's `Slice=`,
  read in the same service read as its environment.
  Selected acknowledgements recheck repository-wide physical/control holds after
  their final drain. A transient same-transaction fresh proof binds the original
  lifetime subject and exact-sequence raw cleanup evidence; it grants no durable
  override and leaves provider quarantine independent.
  Recovery evidence refuses partial zero-watermark acceptance receipts, matching
  ordinary admission; invalid positive receipts remain explicit safety evidence.
  The retained retry helper participates in existing server restart detection.
  The queue's `scripts/lib/index_marker_legacy.py` isolates malformed legacy
  artifacts in retained import receipts without replacing business failures;
  real filesystem/SQLite errors remain visible. Schema 3 atomically fans requests
  into independent provider legs, preserving legacy shared debt, claim history
  and raw import evidence; older writers refuse it. No ordinary command converts
  an existing queue (a rollback would strand it): on an older queue `write`
  spools in the schema-2 format and other commands exit 2, and a missing queue
  is not created while an update runs. Explicit `strict-cutover` uses the
  initialization lock and the queue publication barrier for one transaction to
  convert to schema 5, drain evidence and publish protocol-3 completion.
  The supervised operator keeps the freeze holding both indexing locks.
  New scalar settlement uses
  complete provider/protocol/sequence/nonce/repository context. `import-status`
  observes receipt totals without initialization or migration; `automatic-ready`
  fences automatic reconciliation/claim/launch until it validates the complete
  record and readiness flag. Older captured readers refuse the positive flag.
  Strict-cutover behavior was verified against main `bfbb464e8` on 2026-12-04.
  This verification covers the queue, captured runner and settlement path.
  After explicit completion, the checked
  consumer validates complete NUL list/claim/escalation acknowledgements and
  transport status, dispatches one provider from its authoritative typed claim and
  settles the complete context. Entrypoint and freeze repository normalization
  preserve trailing newlines and collapse Linux root aliases before lock hashing.
  Retained terminal decisions replay without
  resending known completions; missing terminal evidence, native intent/scope
  cleanup and persistent resource quarantine remain separate activation gates.
  `scripts/lib/code_intel_execution.py` adds an explicit stdlib scope-evidence
  observer with private bounded pipe transport and complete-subtree task/counter
  checks. Its optional queued seam preserves first-intent-before-Popen, accepted
  descriptors and actual child wait independently of lifecycle-release errors.
  It has no automatic queue caller, stop authority or quarantine state.
  The existing foreground watchdog lacks a post-return scope-quiescence barrier;
  strict queue integration must retain unresolved cleanup ownership separately.
  Synthetic/descriptor fixtures do not qualify native OOM or production indexing.
  Schema 4 adds explicit protocol-3 journal APIs in
  `scripts/lib/index_marker_execution.py` on the same admitted connection:
  unique reservation, actual scope registration, single-use committed native
  intent, retained typed report/stop/cleanup facts and exact-once application.
  Shared publishers and exclusive replay/admission reuse `.queue.lock`, including
  busy spools. Completion is independent from safety and cleanup; late disproof
  keeps cleanup invalidated without restoring old accounting or overwriting a
  newer inflight pointer. `code_intel_scope.py` supplies fresh original-subtree
  proof to admission and exact-pointer retirement, retaining sticky invalidation
  and independent provider holds. Newly measured owned OOMs use the existing
  durable evidence path; preparation OOM remains visible after admission refusal.
  A Codebase memory-headroom refusal is checked after scope registration, so it
  settles as a preparation refusal (pending, uncharged, no provider hold) and the
  runner logs its MiB numbers; a refused claim logs a line each tick, and a request
  whose attempts keep ending pending for 2 h (from its first unresolved attempt)
  queues a health alert. A claim refused because the provider holds a recorded
  safety hold queues a health alert at once, per provider, repeated daily until
  supervised recovery clears the hold.
  Typed manager inspection is read-only and bounds every call by its remaining
  deadline. Registration binds the manager's native cgroup ID to the captured
  original leaf on 64-bit Linux; missing-leaf cleanup verifies the visible
  original ancestor chain. Collector read failures retain the affected physical
  hold without aborting unrelated reconciliation; publication failures propagate.
  Intent callback RuntimeError refuses child creation
  with private diagnostics. Strict cutover establishes protocol readiness;
  native kernel and production acceptance remain separate. Synthetic fixtures do not
  establish native kernel or production acceptance.
  `scripts/lib/code_intel_source.py` provides explicit captured-source diagnostics
  and a finite assembly API: Python and shell buffers match one immutable Git
  tree, and Python compilation/hashing use those same bytes with original origins.
  Private sealed handoff checks its caller-bound digest before entry compilation;
  cached local modules refuse. Service startup enters captured runner and
  entry helpers, including the queue/availability and scope/watchdog closure;
  only the canonical runner lock crosses its entry handoff. Optional queued
  inputs freeze the native environment with one registered invocation slot,
  preserving process-control environment and managed config/path/admission
  checks. Private runtime transport is not launch authority; automatic
  readiness stays fenced and
  the supervised recovery caller remains separate.
  The private CBM reporter consumes its bounded startup ACK before worker entry,
  verifies its actual live parent and original scope, and rechecks ownership at
  registration and native intent. Original counter baselines and fresh startup
  OOM observations survive the handoff; either hierarchical or local sampled
  kills refuse startup. The existing private output carries framed control
  data, with provider output routed to logging. Watchdog/CPU/IO policy binds
  the same source identity. On Incus, the timer gates on container cgroup PSI
  and the scoped watchdog uses local I/O and memory stalls with a verified CPU
  quota and spare core. Unproved bounds retain the local CPU stall check.
  The private initial-owner endpoint takes the
  canonical locks, reserves its actual self once, owns scoped reporter and
  monitor children, and sends ACK only after fresh child checks. Its sole
  private cancellation-pipe writer retires the monitor through EOF. Required
  physical control precedes blocking publication; raw waits, producer EOF,
  monitor-group absence and original cleanup independently constrain closure.
  Work expiry first enters the existing stop transition; final cleanup expiry
  retains an open obligation rather than certifying completion.
  Pending startup pressure precedes ACK, and every first stop chooses the
  observed scope or the actual unacknowledged child. Monitor interval waits
  wake on private EOF; manager-client cancellation and actual reaps remain
  owned, and an unavailable client wait keeps closure open.
  First stop intent is distinct from resolved action: failed validated attempts
  retry inside the same original budget while children and output drain.
  Terminal child identity retains raw wait authority without allowing terminal
  subjects into default live scope proof. The canonical launcher reuses captured
  literal-argument compatibility with its exact executable/environment basis.
  Synchronous manager observations and non-atomic name-based actions retain
  their documented trusted-manager boundaries.
  Pre-startup stop intent fixes a two-second local drain bound clipped to work
  expiry; accepted TERM and late group proof cannot certify closure. Transient
  cleanup reads retry within the fixed final budget, requiring fresh proof.
  The initial scope also requests the frozen runtime cap, zero randomized extra
  and final SIGKILL; only its actual producer requires these effective typed
  properties before ACK. Generic readers retain their existing contract.
  Manager runtime enforcement survives ordinary owner return/death, but is not
  a cleanup receipt or native qualification. Kernel/manager failure and explicit
  trusted-manager abandonment remain limits; activation is still fenced.
  Separate producer histories retain the first baseline and one strongest
  actual sample across delayed delivery. Unknown closure stays open; unregistered
  launches stay uncertain. A retained local-only kill leaves uncertainty even
  after successful waits, without changing historical resource accounting or
  inventing an accepted stop. Timer dispatch, GitNexus's runtime adapter, supervised
  recovery and native qualification remain separate gates.
  `index_marker_recovery.py` adds explicit transaction-only schema-5 storage,
  original-owner control completion, persistent provider holds and an exact
  terminal/control/source acceptance-watermark reader on the same queue.
  Incomplete startup retains actual child waits as uncertainty, without
  fabricating registration or native completion. Optional original-scope startup
  observations preserve owned OOM kills, including the first sample, before
  duplicate/conflict reduction; clean control cannot erase resource evidence.
  Default initialization stays4; new native authority requires5, with no live
  cutover or positive automatic readiness here. The explicit acceptance setter
  changes only the five existing receipt fields after completed-trial validation.
  Explicit
  transaction-only retry grants in `index_marker_retry.py` require schema5 and
  captured supervision. Selected consumption shares the existing transaction,
  final drain and physical owner, preserving original identity and first-commit
  acknowledgement; it does not implicitly migrate or enable automatic work.
  Legacy uncertainty preserves original settlement/shared debt and uses
  non-claim observations for ambiguous pending/reused identities. Common scalar
  reduction covers reconciliation and embedded outcomes; import batches dedupe
  provider revision advances. Retained cleanup evidence preserves healthy
  sibling eligibility after original physical/control release; unresolved extra
  conflicts remain provider-scoped. Explicit orphan reconciliation supplies no
  retry grant, acceptance, automatic readiness or production qualification.
  Whole-install removal enters the same fixed guarded transaction from direct
  and host cleanup: runner/repository/lifecycle locks survive exec and all root
  deletions; native query/client cgroup proof and orphan-scope checks precede
  cleanup regardless of configuration validity. External configured state and
  foreign symlink targets are retained. Host cleanup uses the container user's
  default coordination namespace unless an explicit `--container-genesis-home`
  names an external namespace; literal argv assigns it after login initialization.
  No live-install removal acceptance is
  claimed by isolated fixture tests.
  Native enable/disable/remove share the fixed exclusive lifecycle lock. Enable
  validates installed immutable state, typed backend commands/caps and loaded
  client slice limits; it requires initial quiescence, enables without starting,
  revalidates after reload, then starts and proves readiness.
  Source authority rejects configuration and implicit dependency namespaces at
  full-name, dash-prefix and unit-type scopes across native lookup paths.
  Failed startup attempts the same canonical-source retirement as disable/remove: inspect both
  fixed sources before a validated reload and refuse unsupported definitions.
  Supported canonical retirement remains usable without valid settings or the
  selected interpreter, proves actual quiescence and preserves immutable state.
  Remove unlinks fixed artifacts only after validating the full population;
  partial unlink failures refresh only after proving quiescence and accepted
  remaining sources. Managed frontends use the installed interpreter and
  normalized HOME, preserve literal paths through a fixed environment bridge,
  and prove shared admission and kernel caps inside the transient child:
  256 MiB/zero swap/Tasks32 under a 2 GiB/zero-swap/Tasks512 aggregate. They
  retain fixed analysis tools, permanent PID readiness and native stop
  propagation without backend activation or a raw fallback. Their own-cap OOMs
  use the existing counted containment policy; uncertain or ancestor-limit
  events still page, and explicit operator overrides remain. Queued-worker
  admission integration remains separate.
- **hosting/**: the OUTER layer that calls the runtime. Standalone's scoped peer
  request-input handler provides a trusted 256 KiB body reader with a five-second
  absolute deadline on peer send/cancel POST paths. It bounds framing and refusal
  cleanup while preserving the configured listener and ordinary-route/WebSocket
  policies; it does not activate the peer API. See
  [peer request input](../reference/peer-request-input.md). `standalone.py` is the
  default (`python -m genesis serve`; also hosts the OpenClaw
  `/v1/chat/completions` endpoint, and registers the desk brain at
  `/v1/desk/chat/completions` — `dashboard/routes/desk_api.py`, an
  OpenAI-compatible surface that routes each turn through `ModelRouter` on two
  lanes rather than spawning a CC subprocess, so a desktop client holds no model
  credential. Bearer-authed with `GENESIS_DESK_TOKEN`, which opens this route
  and no other `/v1` route or the MCP transport, so the credential a desktop
  client holds cannot execute tools, write memory or start Claude Code; the
  broad `GENESIS_MCP_HTTP_TOKEN` is still accepted here during a transition.
  A client that ALSO calls a `/v1/voice/*` route (e.g. `tool_call` for memory
  recall) still needs the broad token there; voice has no scoped token yet.
  All `/v1` bearer reads go through `genesis.env.bearer_token`. Text-only, and an
  empty completion is a 502 rather than a blank turn); Agent Zero adapter
  optional.
- **browser/**: profile/state layer (`profile.py` reads and clears
  cookies in BOTH local profiles, `~/.genesis/camoufox-profile` and
  `~/.genesis/browser-profile`, matching domains by whole label and refusing to
  edit a profile another process has open; the cookie tools use the live
  browser context instead when this process runs that browser),
  `BrowserLayer` enum (the navigate result's `layer` values, numbered as in
  `mcp/health/browser.py`), pgrep patterns as the single source of process
  detection, plus two launch guards:
  `engine.py` resolves the Camoufox binary every launch passes as
  `executable_path` (camoufox's own read-only selection; never its in-launch
  delete-and-download), also asked by the `browser_automation` capability in a
  subprocess; `packages.py` refuses a launch on browser modules pip replaced
  under the process. Before the browser tools launch Camoufox or the Chromium
  fallback, `profile_backup.py` copies the profile to
  `<profile>.pre-v<version>-<time>` when a different browser build is about to
  open it (the profile's own record against the engine's; caches and locks left
  out, launch locks only at the profile root; a copy the profile changed under is
  discarded, and so is one whose own record is not the version its label names;
  a copy whose files still match the profile's makes a second copy unnecessary,
  so a launch that never opened the profile makes no second one; a lock beside
  the profile makes concurrent sessions copy once; a copy never moves the disk
  into the disk guardian's ORANGE or RED free-space tier, judged by the guardian's
  own `dg_floor_tier` through `util/disk_headroom.py` (time-to-full left out: the
  copy's own burst would raise it), though a disk already ORANGE
  still gets one; never stops the launch, though a launch waits up to 10 minutes
  for another session's copy of the same profile).
  `scripts/browser.py` copies too when it can import Genesis (else it says so and
  launches without a copy). The Chromium fallback and that CLI run
  through patchright when installed. `scripts/disk_hygiene.sh` keeps
  the newest copy per profile, and the newest per version for 90 days. Once
  the paired Camoufox engine has been in use 14 days, it also removes older
  engine versions and the pre-0.5 root engine (`scripts/prune_browser_engines.py`
  decides; none while an override or `camoufox set` choice is in effect or access
  times are not kept, never an engine a running browser uses, the one the browser
  profile last ran, or one launched in 14 days, never camoufox 0.5's own files).
  Every install gets the `browser` extra (pinned camoufox 0.5.7+, playwright and
  patchright on one minor): bootstrap.sh and install.sh install it after the core
  packages, never fatally (`venv_setup.sh` `install_browser_extra`, checked by
  `provision.py check-packages`). `provision.py` (run by
  `scripts/install_browser_stack.sh`: unit `genesis-browser-stack.service`, which
  bootstrap starts without waiting and its daily timer retries; inline in
  install.sh) installs what the tools launch: the
  engine the camoufox package pairs with (only from camoufox 0.5.7: 0.4's fetch
  empties the cache and 0.5.3-0.5.6 have no pin), the Chromium the fallback
  launches (`chromium.py`: patchright's when installed, else playwright's; where
  it lives is asked of the package's own `install --dry-run`, and a build counts
  only with its marker AND executable, a broken one repaired by upstream's
  `install --force`), and their system libraries (`install-deps` through
  `sudo -n`, else the command is printed). Free space is checked on every
  destination with the disk guardian's effective figure (`util/disk_headroom.py`);
  every step's timeout comes off one run budget inside the unit's limit. One
  outcome line; a re-run is a no-op. The Chromium launches refuse with the
  operator step while their build is not installed: the MCP fallback judges it at
  the executable its started driver names, the CLI where the package's dry-run says
  the headless shell lives. The `browser_automation` capability is probed when
  genesis-server starts, so after an update that pins a new engine it reads
  degraded until the next restart after the unit finishes (documented, not
  refreshed). The automation TOOLS live in
  `mcp/health/browser.py`: each layer (Camoufox, Chromium, remote CDP,
  TinyFish) has its own idle clock and cleanup, so a stale-page restart or the
  1 h idle reclaim of one layer never touches another (TinyFish included:
  leaving it does not end its paid session, which bills until its own idle
  reclaim); a click that opens a new tab switches the tools to it. `browser_fill` refuses a payment card number
  as the value and `browser_run_js` one in its script (the value check only:
  telling card FIELDS apart is not judged yet; the planned card-fill flow in #3172 owns it).
  `browser_fill_card` (off unless `config/payments.yaml` `card_fill.enabled`) pays with a
  vault card in a second, short-lived Camoufox `BrowserContext` that only
  `mcp/health/payment_context.py` creates or holds (an AST contract test pins it):
  the merchant's cookies and storage (sessionStorage included) are handed over,
  it refuses a checkout or card frame not on https at a host the vault's release
  accepts (a dotted DNS name: no IP, single-label or loopback host), every
  document is masked transparent from creation and kept so by an observer, top-layer content
  (modal dialogs, popovers, fullscreen, backdrops, view transitions) and the page background included; a nested frame Camoufox's init script
  missed (no mask at all) is masked by evaluate and re-checked, while a defeated mask or an unmasked
  top document fails the check, the owner's tap shows the Pay button label and the
  extra field names, the tool clicks Pay itself and returns fixed codes only.
  Card values never leave in a URL: a Pay control whose form DECLARES GET is
  refused before the tap, and a context-wide network route aborts the first
  request of any redirect chain whose URL carries a typed card value
  (`card_url_blocked`, do not retry): the number anywhere in a digit run; the
  CVC, expiry, name and postal code as a whole parameter or path segment equal
  to the value (exact equality, so a coincidental `?qty=123` with CVC 123 is
  blocked too). A script-handled form that is GET only by default is not
  refused. A redirect hop carrying one cannot be stopped by a
  route; it is seen and reported (`card_url_leaked`; before Pay,
  `card_url_before_pay`, or `card_value_in_request` when only a short value
  matched, which may be a coincidence). WebSocket URLs are not covered. This guards a trusted
  merchant's flawed form, not a hostile page script: one that reads a field can
  still send it another way (a request body, an encoding the guard does not undo).
  Selectors are plain CSS (a `>>` chain, an `engine=` part, quoted text or XPath
  is refused, mirroring Playwright's own selector parser) and every
  resolved element must live in the frame whose origin the tap shows
  (`owner_frame`); a checkout whose host is itself a public suffix is refused;
  the accessibility tree is off while card fill is on (owner ruling Q14).
  Top-level navigation requests (sent, committed or not; a fragment or history
  change sends none) and new windows are counted from the first keystroke: a
  checkout that moves on while the card is typed ends `moved_while_filling`
  (do not retry), never "nothing paid", unless a card value also went out in
  a URL, which ends `card_url_before_pay` (also do not retry). Not seen: a
  script-only submit (fetch, no navigation) and a navigation inside a child
  frame (a hosted card frame posting its own form). The network-guard flags are checked
  again after the last await before the click; a bank frame preloaded hidden
  and shown after Pay is a `challenge`.
  Before the tap it waits up to 10 s for a hosted widget's frames, fields, Pay
  and total to mount (after it, a missing element means the page changed).
  After the grant, after the claim and before Pay it re-checks the tapped
  title, origins, Pay control, amount, extra fields and for a bot check, and
  before Pay reads every card field back; it keeps reporting progress until
  the end, so a client's idle timeout does not cancel it past the claim.
  While it runs, the idle reclaim skips Camoufox, Turnstile's X clicks in the
  same MCP process stand down (other processes on the display: not yet), and after the claim a stale-page restart is refused. Cookies are not
  handed back to the main context yet, and a 3DS challenge closes the context
  (`challenge`, outcome unknown).
  Every `_impl_browser_*` result and error passes `@_redacted` (card numbers in
  snapshots, script results, urls, titles and exception text become
  `[card redacted]`; a contract test requires the decorator on each), and the
  `security/card_redaction` log filter sits on the `mcp_health.log` handler
  (every propagated `genesis.*` record) and on the browser, FastMCP and MCP
  SDK lowlevel-server loggers, redacting log lines and tracebacks. The tool
  timeout text and the CAPTCHA Telegram alert's page URL are redacted too.
  Results are also checked for a card SPLIT across structure (digit groups on
  separate snapshot lines, list items or dict values; a container that spells
  one is withheld whole), and `browser_screenshot` refuses to capture a page
  whose frames render a card in text, field values, placeholders, labels,
  titles, alt text, options or CSS-generated content.
- **mail/**: Gmail IMAP recon (weekly two-layer monitor: cheap-LLM briefs →
  CC judge, sanitizer-wrapped) + reply poller (4h) + `ReplyHandler` dispatching
  restricted `mail`-profile sessions. Sending is NOT here — all sends go
  through the outreach gate (entry 3). Trap: never default a recipient to the
  agent's own address (self-send loop).
- **live_agent/**: one persistent Claude Code session driven from a program
  through `claude-agent-sdk` (`LiveAgent`): start-or-steer turns, explicit
  interrupt, `can_use_tool` permission asks surfaced as approvals that default
  to deny, and a bounded progress stream (`ProgressSummarizer`, lines ≤500
  bytes) for a voice front end. It runs the install's pinned `claude`, with
  Claude Code's own system prompt and every settings source, so it loads hooks,
  skills and MCP servers like a terminal and registers as an owner foreground
  session. The host updates its initialized model and checkpoints existing rows
  after disconnect only when the recorded child is confirmed dead; failures
  remain visible and leave the existing reaper as fallback.
  Hosts can declare `output_surface="speech"`; identity injection
  then requests direct spoken replies without terminal model/effort headers.
  Hosts: `scripts/live_agent_cli.py` for a direct terminal, or the opt-in
  `genesis-live-agent.service` with a private Unix control socket and
  `scripts/live_agent_attach.py` owner client. Detaching preserves the agent;
  reconnect sends current state/full pending asks, not event history. Slow
  controllers disconnect rather than accumulate unbounded delivery queues.
  The unit renders without default enablement. Only the `owner_cli`
  initiator may call `turn()` until model-initiated turns pass the
  autonomous-CLI approval gate. Turns the session injects itself
  (background-task notifications, peer or scheduled messages) still run, as in
  any terminal session, and each approval line shows the tool input it would
  run. Traps (measured once each on CLI 2.1.299, 2026-10-22): a
  `priority: "now"` steer waits for the running tool
  to finish, then ABORTS the turn (its own result) and runs as the next turn,
  while `interrupt()` kills the running tool; and a host started inside
  another Claude Code session must drop that session's identity variables
  (`PARENT_SESSION_VARS` in the CLI), which the SDK cannot remove.
- GROUNDWORK: unified-bridge, outreach-pipeline (channels/base.py),
  guardian-dialogue (dashboard health route).

## 7. Ego & self-model

The two autonomous decision-making egos and the identity documents that shape
them.

```yaml subsystem-map
entry: ego-self-model
modules: [ego, identity, deliberation]
verified: 6b33f10fa 2026-12-05
```

- There are two Egos. The User Ego (CEO, Opus) uses the `ego_cycle_user`
  MCP profile and the Genesis Ego (COO, Sonnet) uses `ego_cycle_genesis`.
  Both share `EgoSession`
  (~108K). `EgoCadenceManager`: adaptive proactive cycles, morning-report cron,
  30-min mechanical sweep, goal-staleness scans. Review cadence + budget
  controls before adding call sites.
- The two Ego cycle profiles expose `ego_cycle_recall` through a per-session
  stdio server. The tool defaults to that Ego's journal and can explicitly
  search both journals. It returns bounded results and includes cycle output
  on request. The FTS5 index refers to the existing journal.
- Continuous-window settings and storage are groundwork. Both Egos default to
  classic cycles. The window and turn tables hold lifecycle and usage, and
  continuous journal entries can point back to a window and turn. Existing
  classic journal rows have no window attribution. The dashboard settings
  editor and owner-attended settings calls can change window settings.
  The context builders also expose keyed sections for window wakes. The
  structured history reads the latest assessment plus outcome and proposal
  counts for the same Ego. Observation receipts can be deferred until the
  corresponding section is sent.
- **Questions channel (`questions[]` in both output contracts)**: the ego can
  ASK the user directly — no approval gate (asking is NOTIFY_USER-class).
  `_process_questions` → ONE sequential background task → outreach
  `submit_and_wait` (NOTIFICATION category, governance applies); reply →
  `origin_class="owner"` observation + reactive signal to the ASKING ego
  (`set_reply_signal_sink` → cadence `push_reactive_event`); timeout/
  undelivered → first-party observation. Reply waiter is in-memory — restart
  mid-wait orphans the question (accepted; late reply falls to triage).
  Sequential delivery is load-bearing: two concurrent waiters in one chat
  make standalone replies unresolvable (`resolve_scoped_pending`).
- **`capability_aggregator.py` → `capability_map` table** = per-domain
  self-confidence from up to 6 sources (inverse-confidence weighted; the
  Outcome-Bus feed is flag-gated, default OFF). Reads split by intent: `get_all` and
  `get_by_domain` are raw accessors; `get_prompt_rows` and `get_weakest` are
  prompt-facing and apply two bars — `MIN_SAMPLE_SIZE` combined samples (also
  enforced on write, one shared constant) and `STALE_AFTER_DAYS` behind the
  freshest row, and they break confidence ties on `sample_size DESC` (ties at
  exactly 1.0 are common enough to fill a top-15 on their own, so without it the
  rendered set is arbitrary). Note what `updated_at` means: when the AGGREGATOR
  last wrote the row, not evidence age. Only 3 of the 6 sources are windowed
  (ego_proposals / cc_sessions / outcome_events, 30d); intervention_journal,
  autonomy_state and procedural_memory are not, so domains fed only by those
  never age out — correct for present-tense state, a known wart for the
  journal's historical events. The honest uniform reading is "the aggregator
  stopped vouching for this row N days ago". Anchored on the freshest row that
  is USABLE — date-shaped, parseable, and not in the future. Freshest-row
  anchoring means a TOTAL refresh outage hides nothing; excluding future-dated
  rows from the anchor (inside the subquery, not by clamping afterwards) stops
  one clock-skewed row from defining the window and blanking everything. A
  PARTIAL outage is not covered. Nothing is ever pruned; rows below a bar stop being refreshed and
  stop being RENDERED as present-tense capability — `get_by_domain` and
  `count_all` still read them deliberately.
  Withheld rows are named on every exit of all three renderers THAT RENDERS
  DATA, not only the empty and deep ones (the query-error exit does not
  count them — that read already failed, so the count would too): a corrupt or future-dated row is just as excluded on the
  light branch, which renders no table and so gives the reader nothing else to
  notice the loss by (`unusable_note` is also what logs). Both depth-taking
  renderers HONOUR `depth="light"` — accepting the keyword and emitting the full
  table anyway silently bills the caller for fifteen rows it did not ask for —
  and they share one sentence (`_capability_render.qualifying_subset_line`),
  because on a branch that renders no table the sentence IS the whole claim and
  two copies drift into one qualifying its figures and the other not.
  This is the naming-trap twin of this document — unrelated to the subsystem map.
- Proposal pipeline (`proposals.py`): batch WHAT/WHY/HOW digests to Telegram,
  content firewall via `validate_batch()`, 6h digest rate-limit GROUNDWORK;
  `_NEVER_DISPATCH_ACTION_TYPES` blocklist lives in `session.py`. Dispatches
  record `follow_ups` rows for accountability. `integrity.py` chain-verify is
  GROUNDWORK, explicitly NOT wired.
- **Operate-vs-develop scope stamp (2026-08-06)**: the boundary is LLM-judged,
  structure-enforced. The realist emits a per-proposal `scope` (`operate` |
  `develop`) on every genesis-ego proposal (rubric = realist rule 8; the
  `autonomy.classify_domain` SELF_MODIFY/AUTONOMOUS_BUILD fast-path overrides
  it); the reconcile `revise` verdict re-scopes sharpened content (it authors
  content pre-realist). Persisted on `ego_proposals.scope`/`scope_revision`
  (migration 0078; genesis-ego pending rows that passed the realist were
  grandfathered `operate`). Deterministic enforcement at the chokepoints every
  proposal crosses: **create** (`create_batch` — unstamped genesis draft
  DROPPED fail-closed; `develop` + self-dev-disabled created-then-TABLED;
  `operate` persisted), **revise** (`_reconcile_revise` refuses to apply an
  unscoped/develop-when-disabled sharpen — keeps the draft as a survivor for the
  realist), **dispatch-claim** (`claim_proposal_for_dispatch(allow_develop=…)` —
  a develop row is unclaimable on BOTH dispatch paths while disabled). Fail-
  closed uniformly: any absent stamp ⇒ dropped, never shipped. `EgoConfig.
  genesis_self_development_enabled` flips enforcement off (unlock); the regex
  marker gate it replaced (`_flag_develop_scope`) is deleted.
- **Pending cap is TOTAL across both egos** (15): `_process_proposals` counts
  the global pending pool (informational rows excluded; develop-flagged
  incoming excluded) and evicts global-oldest-unranked (24h guard). Evo-origin
  rows are now cap-countable (deliberate).
- **Revalidation cadence is live end-to-end**: `create_batch` stamps
  `revalidate_at` (shared helper `config.next_revalidate_at`), migration 0077
  backfilled pre-PR-6a pending rows, and reconcile reaffirm/revise RE-STAMP the
  clock (a re-validated item leaves ⚠due). Genesis-ego dispatch/investigate
  proposals get a default `expected_outputs` deliverable
  (`~/.genesis/output/ego-reports/<id>.md`) when the ego omits one; both
  dispatch-prompt paths render the required-files block
  (`_required_outputs_block`).
- **Goal provenance + additive autonomy (2026-07-16)**: `user_goals.origin`
  ('user' | 'genesis_ego', immutable after create — excluded from `update()`'s
  allow-list; CHECK-constrained; migration 0063). A `genesis_ego`-origin goal
  reviewed from the genesis ego cycle is paused/deprioritized DIRECTLY
  (`session._apply_own_goal_change`: no proposal, audit observation
  `goal_autonomous_action`); everything else — user-origin goals, the user-ego
  cycle, close/priority-increase/delete — keeps the recommend-only proposal
  path (`goal_actions.py`). The approval gates (proposal + autonomous-CLI) are
  untouched: the ego skips proposal CREATION only for its own additive
  artifacts. **ACTIVE since PR-3 (2026-07-16)** — two parsed output keys on
  the genesis ego cycle, both source_tag-gated in `_process_cycle_output`:
  `own_goal_creations` (`session._process_own_goal_creations` — THE only code
  stamping `origin='genesis_ego'`; validated in `_validate_output`; caps: 1
  per cycle + `config.max_active_ego_goals` active; `find_similar` dedupe
  across active+paused of both origins) and `own_goal_reviews`
  (`_process_own_goal_reviews` — own-lane only, non-ego goals skipped never
  proposed; routes into the #1086 double-gated direct-apply). The
  `ego_goal_create` MCP tool still has NO origin argument (provenance is
  never caller input) and all three goal-mutation MCP tools (create/update/
  progress — the last resets the staleness clock via updated_at) are
  DISALLOWED in ego cycle sessions (`_EGO_CYCLE_DISALLOWED_TOOLS` →
  `--disallowedTools`).
  Every user-facing goal surface (user-ego scanner/context, morning report,
  world snapshot, dispatch prompts, computed focus, j9 metric, extraction
  dedupe) filters `origin='user'`; the genesis context renders the own-goal
  lane (`genesis_context._own_goals_section`, staleness-annotated — what
  makes own-goal review non-blind). Visibility: `goal_autonomous_action`
  observations are user-visible by default (NOT in INTERNAL_OBS_TYPES,
  locked by test) + a morning-report own-goals count line. Paused own-goal
  tail is deliberately unbounded (user decision 2026-07-16), watched via
  that count line.
- **identity/**: SOUL/USER/VOICE/STEERING CAPS-markdown + `IdentityLoader`
  (wired via perception). Its cache refreshes when the resolver's source paths
  or file metadata change, including atomic dashboard saves. Every reader
  resolves SOUL/VOICE/CONVERSATION/STEERING through `identity/paths.py`
  (`.example` seed fallback; `<stem>.local.md`
  layer, whose replace form says so in the text). `cc/session_config` reads
  SOUL+VOICE, then the owner's STEERING and (in `live`) the learned global
  rules, through it, not via the loader; that block reaches direct sessions
  that pass no prompt of their own and the eval bench (which leaves out the
  learned rules). Deep/Strategic reflection and perception read STEERING
  separately; the other background builders (task-executor steps, inbox,
  mail, sentinel, campaigns, research) carry none (#5524). `STEERING.local.md` is the
  owner's own layer (dashboard editor); the triage pipeline no longer appends
  captured rules to it (they go to the learned-rules store). **USER.md auto-synthesis is PERMANENTLY DISABLED** — the
  evolver writes system-owned `USER_KNOWLEDGE.md` instead, ledger-tracked.
  A damaged local layer leaves readable shipped text in force and displays a
  recovery notice. Editors require a successful strict read.
- **deliberation/**: `deliberate()` multi-model panel with explicit dissent —
  reachable ONLY via the `deliberate` MCP tool, recursion-blocked,
  never-raises. On-demand, not a default judgment path.

## 8. Guardian & sentinel — infrastructure self-healing

Two complementary watchdogs: the host-VM Guardian (outside the container blast
radius) and the container-side Sentinel (CC-driven diagnosis/repair).

```yaml subsystem-map
entry: guardian-sentinel
modules: [guardian, sentinel, tz_align_config.py]
verified: 204c69c1f 2026-11-22
```

- **guardian/** is bidirectional: host side (`python -m genesis.guardian`,
  systemd timer; `check.py` runs 6 parallel probes → 6-state machine → act;
  Proxmox disk/RAM provisioning verbs) and container side (`watchdog.py`
  monitors the host Guardian every awareness tick, incl. git-SHA code-drift
  detection; the drift comparison runs only on `main` and `live`, while the
  host reconcilers that share its version probe run on any branch; after two
  reads of a Guardian stuck in confirmed_dead/recovering/recovered it runs the
  gateway's `reset-state`, but never while the Guardian holds an owner approval
  question open (`open_gate`) or a Deny for the current outage
  (`denied_incident` == `first_failure_at`); `reset-state` makes the same
  check itself with the Guardian timer stopped, refuses while a Guardian check
  runs or its timer cannot be stopped, itself restarts only a timer it stopped
  (the watchdog still restarts the timer after a successful reset), and
  otherwise clears those fields with the outage). Every 10 minutes, whatever the
  heartbeat, it also reads the Guardian status: a question or Deny held for over
  6 h while Genesis's server runs is reported to the owner once per hold (a
  question: a Guardian pause stands it down; a Deny: the failing signals are
  named and the Sentinel is asked to investigate, once the owner approves, and
  asked again each interval until it accepts; `guardian/held_report.py`). The
  host only publishes those hold fields once the persisted Guardian gate ships
  (#5826 tracks the contract test).
  Config `~/.genesis/guardian_remote.yaml`; missing → silently
  disabled.
- **Owner approval spans checks** (Gates 1 and 2, #5348): the Guardian no
  longer waits for the owner inside one tick. A question is a record in the
  host state (`StateData.open_gate`, shape in `guardian/gate_record.py`): stage
  (`gate1`, `diagnosing`, `gate2`, `executing`), the outage it is about (its
  `first_failure_at`), a 12-hex nonce carried by both buttons
  (`guardian:APPROVE:<nonce>`), the message id, the numeric chat id Telegram
  returned for that send, and the bot/chat it was sent through; for Gate 2
  the proposal, its stored raw diagnosis and a digest of (action, drop
  candidate, escalation). It is saved BEFORE its message is
  sent, so a killed tick never loses it; a failed send is retried every tick.
  Each later tick, before the state dispatch (`check._service_gate`): Genesis
  paused, all signals alive, or another outage closes it (the message edited,
  no buttons, one recovery message); otherwise one short getUpdates read
  (2 s, no offset, `allowed_updates: []`) and a read of the relay file
  Genesis's own bot writes (`~/.genesis/shared/guardian/taps.jsonl`, reopened
  every read with no symlink followed, non-blocking, nothing but a regular
  file read, a malformed line skipped on its own, never written by the host;
  `gate_record.read_relay`), merged by update id: a button tap counts only for
  the current nonce, on any message showing the question (a send whose id was
  never saved, a retry, a reminder: #6007, owner ruling 2026-12-23; a typed
  reply still only as a reply to the saved message), in the chat it was sent to (a relayed line by that
  saved numeric chat id, so an `@name` chat works; a record saved without one
  falls back to the configured chat), and, when the creds bridge
  carries `TELEGRAM_ALLOWED_USERS`, only from a listed user (a direct tap from
  anyone else is answered "Not authorised."; a relayed one is ignored);
  a DENY among one check's taps for the current nonce wins, relayed or
  direct, even over a later APPROVE (owner ruling: a slip onto Approve after
  a Deny never runs a recovery); a line for any other nonce never acts, so a
  decision already acted on (a new question has a new nonce, or the question
  closed) stands; handled update ids are remembered so no tap acts twice; a
  tap carrying an older question's nonce (answered, replaced, or re-sent
  through a changed bot or chat) is refused as "answered" or "stale".
  Unanswered, it is re-sent every 4 h with the SAME nonce; the older message
  is edited to point below once the reminder is saved (a failed send leaves
  it as it was). Each state save before a send, an edit or a tap's answer is
  checked: a failed one skips that step, puts back what it changed in memory
  (so the end-of-check save cannot write the question or an unspent tap
  away), and the next check repeats it; the one exception is a Gate 2
  escalation into a wait on update.lock, which owns the episode from then on
  (its alert promised a fresh question), so the old tap never runs. The prompts lead with the buttons; a
  typed APPROVE/DENY is offered only for when the buttons do not show, and is
  read only while Genesis's bot is down (its relay carries button taps only).
  Then the tick returns, so the heartbeat and post-cycle duties run.
  Gate 1 APPROVE saves `diagnosing`, runs the second diagnosis in the tick
  (a killed tick re-runs it without asking Gate 1 again) and opens Gate 2.
  Gate 2 APPROVE re-runs the cheap shaping (F.1 redirect, the `live`
  proposal, `hold_for_lock`, the spent budget) on the stored diagnosis: a
  changed digest re-asks with the new proposal, an ESCALATE closes and
  escalates, the same one is saved as `executing` before anything runs, and
  the engine's pre-action checkpoint clears the record. A tick that wakes on
  `executing` (killed before that checkpoint) runs nothing and asks Gate 1
  again, unless the engine saved a wait for update.lock first: then the
  question closes and the lock wait continues. DENY holds for the outage (`denied_incident` + `denied_signals`, the
  signals recorded when Gate 1 opened, which Gate 2 carries, together with
  those failing at the Deny tick, S8): no new question until every signal is alive again, a signal that
  neither showed failing fails (a flapping signal the owner was told about
  does not re-ask), or the host reboots. A pause and unpause (or a probe while
  paused) is no recovery: with a Deny held, the outage resumes in
  `confirmed_dead` (`state_machine.process`) instead of re-running the ladder
  into a new diagnosis and question. A close that clears the alert latch
  (stand-down, recovery, an earlier outage's question, a failed re-check)
  clears it in the same state save as the close, before any Telegram call.
  The confirmed_dead auto-reset is skipped while a question is
  open or the outage was denied. A host reboot, maintenance or a gateway
  pause closes an open question as stood down; one seen mid-check ends that
  check. While a question is open, the storage-pool provisioning proposal
  waits for the first check after it closes (one owner question at a time). Missing keys in an older
  state file read as no question (today's behaviour). The frozen-lock gate
  keeps its in-tick wait for now.
- **Recovery-brain auth canary** (`guardian/cc_canary.py`): once per
  `cc.canary_interval_h` (24), on a tick whose probe found Genesis healthy, one
  minimal real `claude -p` call through the diagnosis's own credential path
  (`DiagnosisEngine._resolve_cc_env`) and its empty MCP config, as the last step
  of the tick. A failure pages once per episode with Claude Code's own reason,
  and recovery pages an all-clear; a page queued for the host queue drain counts
  as sent (`AlertDispatcher.send_or_queue`). State in
  `<state_dir>/cc_canary.json`; at most one attempt an hour. A failure episode that starts within
  `confirmation.post_reboot_grace_s` (1200) of a detected host reboot gets that
  longer bootstrap grace, because a cold boot of the container stack is slow.
- **Delivered-alert history (development candidate)**: host `alert/sent_log.py`
  records successful alert deliveries as displayed text, with two bounded JSONL
  generations. The read-only `sent-log` gateway and existing container ingestor
  use a terminal success/count protocol; an unreadable generation fails the
  whole page. Locked appends sequence timestamps within a 300-second future
  window; inadmissible clock outliers remain on disk until eligible, with a
  new bounded stream after a large clock reset. Host redeploy and installed
  conversation-history verification remain outstanding. The `test-alert`
  gateway verb (`--test-alert`) sends one INFO test alert through the same
  dispatcher, never queued, and prints one JSON line, so a delivery can be
  triggered on demand and its history row checked.
- **Snapshot deletion window** (`guardian/deletion_window.py`): routine
  snapshot deletions (the superseded healthy snapshot, prune, and what incus
  would expire before the next window) wait for `snapshots.deletion_window`,
  default 05:00-07:00 in the user's timezone, because deleting a large btrfs
  subvolume can stall filesystem commits for minutes under quota accounting.
  The window's zone is `snapshots.deletion_window_timezone`, else a configured
  user timezone, else the host clock's zone (a host Guardian usually has no
  genesis.yaml; a UTC host clock does not count), else UTC; `disk-status`
  reports which (`config|user|system|fallback`). Guardian log stamps carry
  their UTC offset. The gateway `set-timezone <zone>` verb sets the host
  clock's zone, then the container's, with the installers' calls; host jobs
  then follow local time, as on a fresh install. `scripts/tz_align.sh` calls it
  with genesis.yaml's zone, from `genesis-tz-align.timer` (12:20 local daily)
  and from the dashboard's Timezone control (which starts the service and
  writes `timezone_chosen: true`, so a chosen UTC is told apart from the shipped
  placeholder); without a guardian it sets the container clock through
  `sudo -n timedatectl`. Settings lever `tz_align` (off/live, default live; an
  invalid mode reads as off; read by `tz_align_config.py`) + `GENESIS_TZ_ALIGN_DISABLED`. A move runs each
  daily or weekly host job whose new local time falls between its last run and
  the move once, at the move (systemd recomputes calendar timers from their last
  trigger); midday keeps that burst out of the deletion window when the
  container already reads the install's zone. A zone changed again while a run
  is applying is re-read and applied (up to 3 passes); a host that does not
  answer within 120 s fails the unit. The dashboard starts it only for a real change (a new or
  newly chosen zone), and a host move to a different zone waits 60 min after the
  last one (`~/.genesis/state/tz_align_last_move`), since each move can re-run
  daily host jobs.
  The healthy snapshot is still created on its cadence. Reserve relief and
  delete-first never wait; early relief waits only while the pool stays above
  its reserve until the window opens. `any` restores immediate scheduling.
  With the window enabled, each routine deletion rechecks the live clock
  after reserving its cooldown and waits the 5-minute settle since the last
  action, so a window pass deletes one snapshot and the next pass continues.
  A deletion whose outcome is uncertain (timeout, failed re-list) stops the
  batch; one that definitely failed is skipped (the next candidate goes
  without a settle) and is named in a warning after the window. Read-only attempts use
  `.last_window_attempt` for retry pacing and do not stamp pool relief's
  `last_action`; only actual deletion candidates reserve that shared cooldown.
  A window closing during stamp IO may leave a conservative cooldown without
  starting a delete. DST opening calculations search real UTC instants, so a
  wholly skipped window waits for the next real occurrence and a repeated hour
  remains one daily pass. These are simulated-host contract tests; deployment
  and live-host validation remain separate. Incus expiry preemption covers
  owned non-healthy snapshots present at the pass; missed/first windows and
  snapshots created later with short expiries can still expire outside it.
- **Shared backup decryption (development candidate)**: the standalone
  `guardian/cred_integrity.py` file authenticates one passphrase-encrypted,
  integrity-protected message for credential recovery and backup/restore.
  It runs under system Python without Genesis imports. File recovery replaces
  destinations only after successful authentication; the streaming API accepts
  results only after checking the complete message. Native GPG controls cover
  this candidate; installed rollout and configured-NAS writes remain unverified.
- **guard-layer watch** (`guardian/guard_layer_watch.py`, a SIDE-watch in
  `run_check`, not a `probe_*`): asks whether the AGENT TOOLING can still
  evaluate — the `genesis-hook` LAUNCHER end to end, the container venv
  interpreter, `hook_input` / `shell_parse` importability, container `node`, and
  the host's own `cc.path` binary (probed as the CONSUMER `diagnosis.py` launches,
  not as `node --version`, so a PATH failure is a true positive rather than a
  false one). Host-side by necessity: a broken guard layer bricks CC sessions, and
  the container-side Sentinel is itself a CC call site, so it would dispatch into
  the same broken tooling (`sentinel/remediation_map.py` `UNMAPPED_BY_DESIGN`
  encodes that reasoning independently). Deliberately NOT a `probe_*`:
  `SignalResult` carries no severity, so every probe feeds the confirmation ladder
  into `RecoveryEngine.execute` — a broken hook file must never be able to trigger
  `RESTART_CONTAINER`. Two polarities motivate it: an unimportable `hook_input`
  fails CLOSED (Bash refused, loud), while a dead launcher or venv makes
  `genesis-hook` exit non-2, which Claude Code treats as non-blocking, so every
  guard is silently OFF while Bash keeps working — the quiet one nothing else
  reports. **ALERT-ONLY, by decision rather than omission.** A draft carried one
  automatic repair verb; an adversarial audit REPRODUCED two ways it destroyed
  work (`git checkout HEAD -- <file>` overwrites the index, losing staged content
  recoverable only via `git fsck`; mid-merge it clears the conflict stages and
  silently resolves to ours while `MERGE_HEAD` remains) and showed its dirty/clean
  signal failed OPEN, since `git diff --quiet` is tri-state and both error codes
  read as the value that authorised the write. Detection shipped alone; the repair
  verb is tracked separately. A test asserts the module defines no repair function
  and no executed payload carries a mutating git verb.
- **autonomy zombie-scheduler watchdog** (`autonomy/watchdog.py`, run out-of-process
  by `genesis-watchdog.timer` every 300s via `watchdog_runner.py`; distinct from the
  container `watchdog.py` above): reads `~/.genesis/status.json` (written by the runtime's
  `status_writer_loop`) and RESTARTS its auto-detected target — genesis-server on any
  install where that unit file exists, NOT the deprecated relay — on status-file staleness, or a
  specific scheduler on a stale `scheduler_heartbeats` entry (`awareness`/`surplus`,
  `job_health.last_run` age > 900s) — the "zombie scheduler, alive but not dispatching"
  case. Restart is deferred while `heavy_workload` is set (dream cycle; the flag expires 2 h
  after it was set or last renewed, and the weekly run renews it for at most 6 h, #6092), during a boot
  stabilization window, or a network outage; a target in its first start attempt
  (a start step, no automatic restart yet, under 300 s) is left to systemd's own
  start timeout, so a start that times out every time still escalates, and a target that is activating, inactive or failed is STARTED, never
  restarted, so a running start step (ExecStartPre) is never SIGTERMed; repeated restarts (flap) or max-restarts
  escalate to a durable owner/Telegram alert. This is why a wedged/dead surplus needs no
  `subsystem_stale` alert (§9): it is detected and self-healed here at 900s.
  A boot still advancing is never restarted on a stale status file (#5988): the
  server's startup integrity check reports SQLite progress to
  `~/.genesis/startup_progress.json` (`util/startup_progress.py`, phase
  `db_integrity_check`, then `post_check` until the first status.json publish clears
  it, refreshed for at most 900 s). While that record belongs to the unit's current
  InvocationID and MainPID, NRestarts is 0 and it was refreshed within 300 s, the stale
  and zombie branches SKIP before the bootstrap grace, leaving its counter untouched, and queues one
  advisory alert once the boot passes 2 h. A stalled check or a crash loop falls
  through to the bounded grace as before. The post-restart health waits of
  `deploy_code_only.sh` and `update.sh` read the same record: a live one does not
  count the attempt and moves the deadline to a full window from now, capped at
  `HEALTH_WINDOW_MAX`; such ticks have their own clock-independent bound, set so
  counted attempts plus ticks stay inside the cap. A failure (update.sh: the
  rollback reason) says how often progress extended the wait and names the last
  phase. On `live` update.sh reads the reader from the reviewed base, never a
  candidate.
  A boot after a clean stop does not run that check before serving. `genesis
  serve`, once its event loop has returned and the runtime closed the database
  without error, writes `~/.genesis/db_clean_stop.json` inside the server's
  process lock (`db/clean_stop.py`), only from the genesis-server unit's cgroup
  (never the bridge, a terminal host or update.sh's bare `genesis serve`) and
  never while the database is quarantined. Any runtime boot consumes it; the
  blocking check is skipped only when the record names the same database file
  (path, device, inode), the same kernel boot id and container init start, the
  genesis-server unit, is under 2 h old, and the boot itself runs in the
  genesis-server unit (the bridge or a terminal host that took it checks before
  serving). Anything else, a kill, a crash, a reboot or a missing record, checks
  before serving as before, and a quarantine refuses either way. After such a skipped check, `genesis serve` starts the transient
  unit `genesis-db-integrity-check` once bootstrap is done
  (`db/background_check.py`, with the database's absolute path as its argument
  and in the unit's description; never a second one while one checks the same
  database, and a running check of another database is alerted rather than
  accepted; it runs in the server's working directory and gets GENESIS_HOME,
  SQLITE_TMPDIR, the alert queue the server drains and the secrets file it
  resolves as absolute values; a literal `$` in its command line goes over as
  `$$`, which the service manager would otherwise expand), which runs
  `scripts/db_integrity_check.sh`: the integrity CLI with
  `--quarantine-on-failure` and `--expect-identity <st_dev>:<st_ino>` of the
  file the server named (a missing file, or another file at that path, is
  "could not complete": no pass recorded, nothing cleared, quarantined or
  stopped), then on a quarantine the contain step it shares with
  `backup.sh` (`scripts/lib/db_contain.sh`: stop genesis-server and
  genesis-bridge) and one critical alert. When the CLI proves corruption but
  cannot write the quarantine marker (exit 3, `CORRUPT-UNMARKED`), the script
  makes the same stops and removes the clean-stop record, so the next boot runs
  the blocking check, which refuses the database; one critical alert (backup.sh
  does the same on exit 3). Throughout, it holds the quarantine lock
  (`db_quarantine.lock`) exclusively, from before the server stop until the old
  server invocation is gone: while that lock is held the server writes no
  clean-stop record and a boot accepts none (`db/clean_stop.py`), so a restart
  racing the containment, including one that cancels the stop, checks first. Both critical alerts go straight to Telegram
  (`scripts/lib/telegram_direct.sh`, shared with backup.sh; the secrets file is
  read only then) and into the alert queue only when that send fails or is not
  configured, because the queue is drained only by the server those branches
  have just stopped; each names any stop that failed. An indeterminate result
  stops nothing and warns through the queue (its verdict is the CLI's stdout;
  stderr is logged, and is the alert's detail only when stdout is empty, as on
  a crash). backup.sh likewise judges the CLI by its stdout alone. Their
  shared database connection refuses every statement once the quarantine marker
  exists (`db/connection.py`), so the stop writes nothing to it. restore.sh
  stops a running `genesis-db-integrity-check` before it swaps the database
  (the check holds it open, and its contain step could act mid-restore), and
  refuses the restore if it will not stop. The watchdog alerts once per run of
  that unit past 2 h (one queue key per run), read from systemd, so also while
  the server is down, naming the last passing check of the database it
  monitors. Every passing whole-database check (the boot, that unit, backup.sh,
  restore.sh, the weekly job, which records the file its own connection
  checked) records itself and the database path in
  `~/.genesis/db_integrity_last_ok.json`.
  Each tick also reads the container's `io.pressure`; above full avg10 25% it
  logs, besides the pressure line, the top in-container processes by current
  I/O rate with their systemd units and, for a process under a Claude Code
  session, that session's `claude` pid (`_log_io_culprits`, a 1 s sample
  through the shared `genesis.util.proc_io` sampler the Guardian's recovery
  also uses). The line carries the summed in-container rate as its
  denominator: a small total during a stall points outside what the container
  can see (the host, a process owned by another user, or I/O byte counters
  miss, such as fsync storms and swap). Unreadable processes are counted, and
  command lines are never logged.
- **Deploys install the newest CI-green main commit** (#4937): `scripts/wait_main_ci.py
  --newest-green <head> --remote <name> -C <root>` is the one picker. It names the commit on the head
  line closest to the head whose own `ci.yml` run (push, schedule or dispatch) passed, asking gh about
  github.com by name. Exit 0 prints `<commit> <behind>`; 4 means no passing run was found; 5 means CI
  is not readable here (gh missing, no github.com login, or a remote not on GitHub); anything else
  means a read failed. `update.sh` picks before its pre-update backup and installs exactly that commit.
  `deploy_code_only.sh deploy|pull` pick only when there is something to merge, and move there
  through `scripts/lib/pin_target.py` (#6226). When nothing newer than HEAD has passed, they merge
  nothing. Exit 4 or 5 takes main's head with a warning (`update.sh` records `ci:*` in its history
  row); any other answer refuses with nothing changed. `GENESIS_DEPLOY_UNGREEN=1` takes the head for
  one run and is refused in a supervised update session. An explicit `pull --to` is used as given. A
  `live` rebuild with candidates still bases on main's head (#6286).
- **`live` is armed** (#2978): `scripts/lib/deploy_live.sh` is the readiness
  marker. `deploy_candidates add` and `rebuild` refuse until it is in the
  server's base (merge-base of the commit the server booted from and
  origin/main). Where a host guardian is configured (`~/.genesis/guardian_remote.yaml`),
  the deployed commit its last probe recorded (`~/.genesis/host_gateway_state.json`,
  written by update.sh and the nightly align timer) must also resolve to one
  commit in this clone, from the object store only, that has the host guardian's
  `live` ban (#3546, `HOST_REQUIRED`) as an ancestor. It is required by commit,
  not by the marker, because update.sh redeploys the host only when a guardian
  path changed. A missing, unreadable, non-regular, oversized or unresolvable
  probe is a named refusal whose remedy is a re-probe
  (`systemctl --user start genesis-cc-align.service`) or a detached
  `scripts/update.sh` from main. `drop` runs no readiness check. Nothing
  sources the marker. Admission refuses a candidate that changes it, and
  deleting it disarms every install. Accepted gap (owner, 2026-11-20), until
  the Guardian's own drop lands (the #4841 rework, PRs B1 and B2): no automatic
  path removes a candidate that keeps the server down. The Guardian proposes a
  container restart (next bullet), which keeps the candidate's code; remove it
  with `scripts/deploy_candidates drop <branch> --wait 0`, then a detached
  `scripts/deploy_code_only.sh restart`.
- **Recovery on a `live` checkout** (#3492 D3): `REVERT_CODE` (stash, then
  revert HEAD) never runs where the container checkout is on `live`, judged by
  git's own HEAD (`refs/heads/live` bans, whatever the manifest says) and then
  `scripts/lib/live_checkout.py`, both over `incus exec`; a failed git, or
  anything but a clean `other`, counts as live. `check.py` turns that proposal into
  `RESTART_CONTAINER` before Gate 2 (after F.1's git-health redirect), and
  `recovery.py` refuses it as a backstop. A restart ends lock holders and lets
  a boot repair run where one is installed; a bad candidate is removed by
  `deploy_candidates drop`. With `recovery.live_engine: true` in the host's
  guardian.yaml (default false, and only a real bool arms it; #2978) the
  Guardian runs that drop itself (`guardian/live_drop.py`): before Gate 2,
  `check.py` reads the engine's `list --json --move-refusals` and proposes the
  drop of the newest candidate (the last one `live` holds that the manifest
  lists), an ESCALATE to `rebuild` when a drop is half-done, or
  `RESTART_CONTAINER` when no drop can run. A drop is proposed only when the
  view's `drop_preview` (that drop's own plan, computed lockless; it writes
  only unreachable git objects) names the same branch and every other
  candidate it takes out, and Gate 2's identity section, never cut and at
  most 3,000 UTF-16 units, lists them all; otherwise the proposal is
  `RESTART_CONTAINER`, naming why. The approved drop is ONE call to
  the engine's guarded form (`--expect-branch live --expect-head
  --expect-candidate --expect-leaving <the list Gate 2 showed>
  --restart-server --wait 0`, 120 s client timeout; a plan that takes out a
  different set refuses, nothing changed), which
  drops, confirms and queues the restart under one update.lock hold; the
  Guardian then judges only whether genesis-server booted from `live`'s new
  tip (`scripts/lib/serving_commit.py`, as `deploy_code_only.sh status` reads
  it), with no 30 s probe: the next check judges health. It restarts once
  itself on exit 4, on exit 1 after the manifest save when the engine's view
  shows the drop done, and on exit 5 only while the pre-drop server still
  runs. The attempt is recorded in the Guardian state, and saved to disk,
  before the engine call (#5007); a clean refusal (2, 97, or "nothing
  changed" by the engine's words or its view; 200 and the deploy marker are
  lock waits, below) puts back
  the record that was there before. An outcome it did not see (timeout,
  130/143, an unknown code) keeps it, and the next diagnosis names it:
  while the checkout has not settled since, nothing is proposed; once the
  drop finished, a server not booted from `live`'s tip is offered a restart
  before any further drop. The record lasts until a healthy snapshot. While
  it is set, any action that ran ends in RECOVERED, which waits out the
  backoff and then moves once to CONFIRMED_DEAD; that one transition passes
  the episode's alert latch, so the next diagnosis always comes (the
  escalation, at max_escalations). A container restart or rollback proposed
  while that drop may still be running says at Gate 2 that it would interrupt
  it, and an approved action held back by the backoff says it did not run.
  **update.lock (B2, #4841 rework), also only with the flag on and the
  checkout on `live`:** no recovery action runs while `update.lock` is held,
  or unreadable while `incus info` does not report the container STOPPED
  (read fresh each time; frozen or unknown is not stopped). Every
  `update.lock` a deploy on the checkout can take is read: the login shell's
  `GENESIS_HOME`, genesis-server's own `Environment=`, and the
  `GENESIS_HOME` line of its `EnvironmentFile=` files (read as plain
  key=value, never evaluated; each deploy script resolves it from its own
  environment), by a stdlib program run in the container as `python3 -I
  -S -c` (nothing read from the checkout). Every
  read follows one rule: only ENOENT is absence, and any other failure, or
  a value it cannot parse safely (a quote or space inside it, a `$`
  expansion), is a failed lookup. A failed lookup never stops the
  resolver: every path it found is still flock-tested, the fd scan
  included, and a lock held at any path reads held (exit 75) whatever else
  failed; only with none held does a failed lookup read unreadable (exit
  74), and the wrapped command never runs then. An `EnvironmentFile=` line
  is read as systemd reads it: whitespace around the key and value, an
  `export ` prefix, `#`/`;` comment lines, CRLF and one pair of quotes. A user manager that does not answer, or a genesis-server unit
  systemd does not report loaded, is best effort (owner rulings 14abd7df,
  b5dff1b1): the default and login-shell paths only, and the wait text
  says the relocated path could not be checked. An fd scan backs it:
  every `*/locks/update.lock` an open fd in `/proc/*/fd` points at is
  flock-tested too, whatever its path (best effort, bounded). `/proc/locks`
  and `lslocks` cannot do this: the deploy scripts take the lock with a
  `flock FD` helper that exits, and the kernel then hides the lock's row
  (measured on a real deploy); the shell's open fd still shows it. A scan cut short
  by its bound is said in the wait text, never read as complete. One file
  named twice (a trailing slash, a symlinked home) is locked once, by
  device and inode. The login-shell value follows the same parse rule. The
  resolver makes one `systemctl show` (3 s) and a 2 s scan, so a queued
  restart keeps more than 20 s of its 30 s exec. The rule
  (`live_drop.lock_blocks`) is read at three checkpoints: the entry of the
  approval flow (every route; any proposal, ESCALATE included, becomes an
  ESCALATE that waits), after the post-Gate-1 re-diagnosis and the `live`
  proposal, and in `RecoveryEngine.execute` after the backoff check and
  before anything is counted, alerted, snapshotted or saved (read again
  after the pre-recovery alert, and after a pre-recovery snapshot). On
  `live` (or a branch it cannot read) the server restart is queued as `flock
  -n -o -E 75 update.lock systemctl …` (a confirmed-absent lock dir: run it),
  so it never holds the lock across the start, whose boot repair takes the
  lock itself; exit 75, a failed lookup (74) or a lock file flock cannot
  open (66, 73), like the drop's exit 200 or its deploy-marker refusal, is
  a wait too. Confirmed off `live` it is main's
  plain command. **Held across the action (#5058):** RESTART_CONTAINER and
  SNAPSHOT_ROLLBACK run inside `live_drop.hold`, one `incus exec` whose
  resolver holds every update.lock it found while a holder child prints a
  handshake line and waits on its stdin; the host releases it by closing that
  stdin (bounded by the action's own timeouts plus the approval verdict judged
  inside it, 82 s at the defaults: 150 s + that for a restart, the restore
  timeout x (2 + newer snapshots) + 60 + that for a rollback, which checks
  the hold before each newer-snapshot delete and before its retry, and stops
  once the hold ended; after a failed restore it lists the snapshots again
  inside the hold and deletes only those newer than the healthy one in both
  listings, none once the healthy one is gone). A container stop ends the holder with it. In the
  hold's own mode the resolver makes an absent `locks/` dir in an existing
  Genesis home and takes its lock, so a deploy cannot create it after the
  scan; a run that finds no Genesis home at all reads free, as the probe
  does. The bare queued restart's command and the probe are unchanged.
  Exit 75 is a held lock, any other end without the handshake is unreadable
  (it waits unless the owner approved the frozen gate or incus reports the
  container stopped); nothing runs then. Stopped at hold time, there is no
  holder of ours, so a rollback's delete or retry goes on only while incus
  still reports the container stopped; owner-approved on an unreadable lock,
  the action runs without the lock, as before. While held, a queueing deploy
  (`deploy_code_only.sh`, `deploy_candidates`) waits and a `flock -n` one
  (`update.sh`, `restore.sh`, `bootstrap.sh`) refuses at once; a tick killed
  mid-hold leaves the holder up to that bound, and the next tick reads the
  lock held. RESOURCE_CLEAR on `live` runs its cleanup (`sudo -n`) in the
  queued restart's own exec (in the hold's mode), so the lock is taken once.
  Each cleanup command is bounded by coreutils `timeout` (30 s for the `find`,
  10 s for the sync and cache drop, each killed 5 s later), and the cleanup
  runs in the background, waited on for at most 50 s: `timeout` itself waits
  on a child stuck in uninterruptible I/O, and an abandoned child holds no
  lock. So the restart is queued and the lock freed whatever the cleanup
  does. The cleanup's own status is a `cleanup_rc=` line (`unfinished` when
  abandoned): a failed or unconfirmed one (no sudo rule, a command that failed
  or timed out) is logged and named in the restart's detail, and a restart
  that worked still succeeds. An approved action's approval is judged again right before it
  runs (after the snapshot): health back, a stand-down, or a kept
  frozen-gate approval past 2 h (#5099, its age read again after the health
  read) runs nothing. A verdict that stands first reads its failed probes
  again (`health_signals.reread_failed`, by a name-to-probe registry), at the
  same time as the pause state: a fast failure is as old as the slowest probe
  and the pause check after it. The stand-downs are judged first, then every
  failed probe now alive makes it "recovered", and the kept snapshot carries
  the fresh reads to the state machine; a re-read that raises, or a name with
  no probe, keeps its failure. When nothing runs, the state goes back as before the checkpoint, and then
  the usual effects apply; a verdict read that raises puts the state back
  too, then raises. RESTART_CONTAINER and SNAPSHOT_ROLLBACK are judged once,
  inside their hold, right before `incus restart` or the first restore (so
  before any delete), not in execute(): the hold's branch reads, handshake and
  the rollback's snapshot listing all come first. Each hold's bound gains the
  verdict's worst case (82 s at the default probe timeouts, the re-read and the pause re-check counted one after the other, a conservative bound since they run together), and a hold that
  ended during the verdict (or before it, when no verdict is supplied), with the container not stopped, runs nothing and
  waits as a held lock does. So for these two a held lock now wins over a
  recovered Genesis: the episode waits on the lock rather than standing down,
  and the next wait tick reads health again. The other actions keep their
  short reads (unit, branch, I/O sample) after the check. The I/O-triage kill checks the sampled process's
  starttime right before `sudo kill` (the cumulative fallback keeps the
  cgroup check only); the rate sampler reads the starttime on both sides of
  each later counter read and drops a sample whose identity changed between
  them. A wait where nothing ran costs no attempt (counters, backoff stamp
  and drop record put back); one where work ran first (a drop that changed
  `live`) keeps it, its backoff counted from the end of that work. A waiting episode is CONFIRMED_DEAD
  with persisted fields (`waiting_on_update_lock`, `waiting_since`,
  `last_alert_at`, the last written only by `stamp_alert`; `gate_attempt_at`,
  a frozen gate that could not be delivered, so a held alert never delays a
  gate; `frozen_approved_at`, a kept approval), the auto-reset is
  skipped while it waits, and each tick reads the lock instead of staying
  latched: off `live` the wait ends quietly; on it, free, or the container
  stopped, reopens it into a fresh diagnosis
  and both gates; held sends one EMERGENCY every 2 h and restarts nothing (the
  first alert says what already ran when a drop ran before the held
  restart); unreadable on a running container gets no
  plain alert: its first message, at the next tick, and then one every 2 h, is
  an APPROVE gate for a container restart. A wait that began held gets its
  gate at its first unreadable read, at most once per wait (a persisted
  `frozen_gate_sent`, ended with the wait), then every 2 h, so flips between
  held and unreadable cannot repeat it (owner ruling 91998f4f; it names
  what incus reports and that the boot repair, where one is installed, #3492,
  heals a restart during a deploy; DENY or no reply keeps waiting; a spent
  budget alerts instead, and that alert counts as the wait's gate). A gate
  that cannot be sent goes out as a plain alert asking for no reply; sent or
  durably queued, it counts as the gate (the next in 2 h), otherwise it is
  tried again after 10 min, never every tick. A held wait's plain alert
  counts only once sent or queued. The gate waits 50 min for a reply, on
  every path (getUpdates conflicts included), inside the unit's 3900 s
  timeout; then the wait goes on, and a reply read after that deadline is
  not acted on (and said). Before an APPROVE runs, a stand-down (maintenance, gateway pause,
  Genesis paused) holds it and the lock is read again: held refuses, free or
  a stopped container, or a checkout no longer on `live`, declines the
  stale approval and the episode reopens at the next tick (with its full
  time budget), and only an unreadable lock on `live` runs the approved
  restart. An APPROVE its recovery backoff holds is kept on disk, not
  waited out in the tick (the reply can come at the gate's deadline, and
  the post-approval reads take most of what the unit timeout leaves): the
  first tick after the backoff runs it through the same checks, without
  asking again. Meanwhile the wait's 2 h re-alert keeps its cadence (owner
  ruling 953ca5ee) as a plain alert that asks nothing and says the approved
  restart waits for the recovery cooldown and about when it runs (in the owner's timezone); a lock that then reads held, a spent budget, the end of
  the wait or 2 h kept drops it, and each is said. That stand-down and health check (signals
  read again after APPROVE, before anything runs) is one check shared with
  Gate 2's APPROVE and its deferred wait, on every install: a healthy
  Genesis or a stand-down runs nothing. Each wait event
  sends one message (#4898 item 2).
  The re-alerts carry a host-side hint (`cgroup_ops.lock_holders`: the
  container's cgroup subtree, the `/proc/locks` FLOCK row matching
  `update.lock`'s inode; with no live row (the usual case, for the reason
  above) or no inode, the processes whose open fds point at it, where the
  host can read them, else the processes naming a deploy script; only the process name and pid are
  shown, never its arguments; the inode is the one at the path the probe
  resolved; a host that could not read says "cannot tell", never "none
  seen", and a pid the lock row or an fd confirmed is named even when its
  name cannot be read; bounded at 2 s), which
  never changes the rule. Turning the flag off, or leaving `live`, ends the
  wait. IO_TRIAGE reads the lock again after its I/O sample, just before
  the kill: held or unreadable kills nothing and waits, at no attempt.
  Residual: while the lock is free, the probe and the queued restart
  hold it for an instant, so an update.sh starting in that instant fails fast
  with "update in progress" and can simply be re-run.
  Off, the
  behaviour above is unchanged and no candidate is read. On every install
  (#5007): each approved action, before it runs, counts its attempt and saves
  RECOVERED to disk (the backoff is re-stamped when it ends); when that save
  fails, nothing runs, the checkpoint's changes are put back, the episode's
  alert latch is cleared so the next check asks again, and one CRITICAL alert
  names the state file. The checkpoint is written with that latch clear (on
  disk only). A killed tick (systemd's stop or TimeoutStartSec) saves nothing
  more (an open approval question is saved as it changes, above), so the disk holds either that checkpoint (outcome unknown: the next
  tick diagnoses afresh) or the previous tick's state; a RECOVERING read from disk goes on as RECOVERED. A cancelled
  `incus exec` client is killed and reaped. An approved action held back by a
  backoff of at most 900 s (one that ran out between two reads included) is
  waited out inside the tick, then runs unless Genesis is back, paused, or the
  Guardian stood down (the latch is then cleared, as on a DENY); a proposal whose own budget is spent (IO_TRIAGE's
  counter for IO_TRIAGE, the main one for the rest) becomes ESCALATE on the
  re-diagnosis path before Gate 1, and on every path before Gate 2. The diagnosis
  snapshot carries the boot repair's
  `live-move repair:` journal lines and a summary of the newest
  `deploy-backups/*-live-move-repair/REPAIR.json` that is neither dismissed
  nor superseded and names `~/genesis` (6 h window on the ts in its dir name,
  never the stored one), chosen inside the container (one `python3 -I -S -`
  over stdin, as the configured container user, #3627) so newer ineligible
  reports cannot hide it; JSON-quoted, capped at 2,000 characters and fenced
  as untrusted; empty, and the prompt unchanged, when there are none. The
  pick is a stub that runs the repair loader's own `newest_eligible` (#3892;
  no copy of its rules lives in the collector): from the installed kit
  (`~/.genesis/lib/live-repair/current`, resolved physically), else from
  HEAD's blob (`git show HEAD:`, never the working tree), which is also what a
  kit older than the function gets; each module is read as a regular file of
  at most 1 MiB, and with neither the pick prints nothing. A cross-reader
  test runs deploy health, the pick and `newest_eligible` on one dir set. The
  container reads are bounded where they are produced (only a report dir
  named as the writer names it and not a symlink; one regular report opened
  without following a symlink, 4 MiB; the repo compared as the repair loader
  compares it; dirs ordered by the loader's `report_order`, seconds then
  pid, a name over 300 s ahead skipped and at most 8 dirs read, as deploy
  health does; a newer one over that cap, unreadable or not a JSON
  object is shown as "report too large" or "report unreadable", never skipped
  for an older one, unless the top-level repo, result or dismissed_at read
  from the writer's indent-2 layout makes it ineligible; journal lines cut to
  400). It shows the newest ELIGIBLE report, by design, where deploy health's
  `live_repair_unresolved` reads the newest READ one, and
  Telegram alert fields are cut before escaping. Residual: a container that
  fakes git's own output can still pass the probe.
- **`RESTART_SERVICES` waits for systemd's own start** (#3492 D2): it reads
  genesis-server's `ActiveState`, `SubState` and `InvocationID` first. A unit
  still `activating` gets no command, because its start step may be the boot
  repair healing the checkout, and a restart would SIGTERM it. A `failed` or
  `inactive` unit gets `start --no-block`, an active one `restart --no-block`.
  The result is then judged by the unit, polled every 5 s for up to 200 s by the clock (a
  stop, a start step and RestartSec at the unit's 90 + 90 + 10 s): success
  only once a new invocation is `active`, since just after a `--no-block`
  restart the old process can still read active. Three unreadable reads in a
  row end the wait, and a unit at its start limit (`Result=start-limit-hit`)
  is reported at once with that named. A client timeout on the
  command is not a failure in itself. A unit that fails or never comes up is
  reported with its state and the boot repair's newest `live-move repair:`
  journal line (cut to 400), and that report is the recovery-failed page.
- **Merged ≠ deployed**: guardian code reaches the host ONLY via
  `scripts/update.sh` / `guardian-gateway.sh` (the host-deploy gate in the dev
  skill). Known wart: the watchdog's stale-alert wording inverts when the
  deployed script is NEWER than the host checkout.
- **Planned-maintenance stand-down** (`check.py::_gateway_pause_active`): reads a
  self-expiring `<state_dir>/paused.json` — written by the gateway `pause [ttl]`
  verb, bounded by `expires_at` and capped by `gateway_pause_max_ahead_s` — and
  stands the whole check cycle down beside the indefinite `maintenance_file`. This
  is the *capability* a deploy uses to pause the Guardian across the server restart
  — instead of escalating to `confirmed_dead` and firing a false down/recovered
  alert — so that a paused restart is silent. The container-side caller is
  `scripts/lib/guardian_pause.sh` (`_guardian_pause`/`_guardian_resume` plus a lease
  renewer that holds no lock and, once its parent is gone, stops at its next wake
  instead of pausing again), sourced by
  `scripts/update.sh`, which arms the resume on its EXIT trap. The TTL means a deploy
  killed before its `resume` self-heals rather than muting the watchdog. During
  stand-down the heartbeat carries a `standdown` marker so `probe_guardian` reports
  DEGRADED (alive, not watching) rather than HEALTHY. Distinct from the container
  `~/.genesis/paused.json` runtime kill switch (that pauses all of Genesis; this is
  host-side and Guardian-only).
- Provisioning verbs are EXECUTE-ONLY — approval is the CALLER's
  responsibility (container obtains it via Telegram before invoking). Two
  families: Proxmox VM grows (`provision-grow-disk/-memory`, hypervisor API) and
  LOCAL container-capacity grows (`grow-root`, `set-container-limits` in
  `guardian/grow_capacity.py` — incus resizes the thin LV+fs / cgroup caps ONLINE,
  grow-only, spike-proven). Both flow through `provision_grow(kind=disk|memory|
  root|limits)` → owner-approval → the execute verb. The limits verb closes the
  VM↔container coupling (a grown VM's RAM/cores reach the container).
- Proxmox disk IO limits (#5161): `provision_disk_io_limits(disk, limits)` →
  `outreach/rpc.disk_limits_via_pipeline` → `guardian/provisioning/container.
  coordinate_disk_limits` (refuses before asking on anything
  `guardian/provisioning/disk_limits.py` or the in-force read can settle, then
  asks with before/after) → the `provision-disk-limits` execute verb →
  `flow.execute_disk_limits_action` (fresh gate, own weekly cap
  `max_disk_limit_sets_per_week`, ledger row by id before the PUT) →
  `ProxmoxAdapter.set_vm_disk_limits` (one digest-bound config PUT, re-read of
  config and `/pending`, outcome applied / pending / failed / unverified /
  refused, never retried). A grep test locks each hop to its one caller.
- The provisioning ledger serializes changes across host processes and
  preserves unreadable history. Its failure disables capped provisioning
  while read-only host capacity remains available to the container.
- Read-only `host-profile` verb (`guardian/host_profile.py`) feeds the
  `infra_profile` host plane; the CC diagnosis prompt inlines the shared-mount
  `INFRASTRUCTURE.md` (truncated) so the diagnostician starts with the body
  schema instead of re-deriving the machine's shape.
- **Out-of-band tiered alerts** run every tick through the guardian's OWN
  Telegram (survives a dead/thrashing container): storage-pool data%/metadata%
  (`pool.py`) and **RAM** (`memory_watch.py`, E-rest) — the latter over two
  axes worst-of, container cgroup (via incus-exec, best-effort) + host-VM
  `/proc/meminfo` (the reliable axis). Both use the shared `_tier_for`/
  `decide_alert` hysteresis and the shared per-axis exit margin
  (`pool.held_tier`: a tier is left only that many points below its line;
  `storage_pool.exit_margin_pct` and `memory_tiers.exit_margin_pct`, default
  5; the pool's state `pool_alert_state.json` keeps `axes`, and its severity,
  exhaustion warning and provisioning rung follow the measured tier, not the
  held one). RAM adds more flap damping on top: a blind axis holding its
  last tier (stale after one re-alert window, and named in the page), and a
  baseline of the highest tier paged since the last recovery that lasts one
  re-alert window (state `memory_alert_state.json`: `tier` = that peak,
  `axes`, `blind_since`). Read-only `disk-status`/`ram-status` verbs expose
  the same raw measurement to the container.
- **Capacity reporting** publishes host storage and memory pressure to the
  optional Guardian shared mount. Genesis combines fresh readings with
  local alerts as context, or shows a standalone advisory when only the host
  sees pressure. Host-only alerts do not open a Sentinel approval while the
  outage path may own the same incident. Live provisioning remains
  owner-approved in Genesis. Opted-in Proxmox installs retain the
  confirmed-outage fallback.
- **Pool RELIEF** (`pool_relief.py`) runs every tick, BEFORE `_check_cycle`
  (during an outage's diagnosis that is about hourly, since the tick is a
  oneshot). The tiers above only alert, and a thin pool once filled to 100%
  under six-hourly CRITICALs because the space was held by the guardian's own
  healthy snapshot. Two layers now free guardian-owned space:
  - `snapshots.mark_healthy` rotates **delete-first** when the pool refused
    the create on a real measurement of a NAMED pool, the lifeline is ≥23h
    old, AND LVM measures the healthy snapshots hold ≥ max(1 GiB, 1%) that no
    live volume maps (`pool.snapshot_only_bytes`: pool used − Σ live mapped, a
    lower bound; stateless). LVM-thin only; on btrfs/dir relief is the guard.
    One more create is tried after those reads: only a pool refusal then
    deletes first (pressure cleared → ordinary create-first rotation).
    The settle is reserved before the delete. Healthy snapshots are never
    retention-evicted before a create. A refused refresh retries in ~1h
    (own `.last_healthy` marker) and alerts, throttled.
  - relief deletes ONE guardian snapshot per pass when free data ≤
    `min_reserve_pct` (3%) or free metadata ≤ `min_meta_reserve_pct` (10%):
    pre-recovery oldest first, then superseded healthy, the lifeline last;
    a failed delete falls through to the next unless the client timed out
    (outcome unknown → stop and alert); 5-minute settle stamped before
    the delete (delete-first starts it too); a re-measure just before the
    delete must show the same pool still short (eased → stop, `eased`).
    `safe_to_snapshot` refuses a new snapshot inside the reserve; a failed
    delete never falls through to the lifeline. Pool identity is incus's
    DECLARED `lvm.vg_name` / `lvm.thinpool_name` (`pool.parse_pool_backend`);
    only lvm (thin), btrfs and dir are measured — others are undetected. Unable to measure, read or name the pool for 1h →
    daily WARNING. Rollback (healthy) snapshots have ONE deletion chokepoint,
    `SnapshotManager.delete_healthy` (plain `delete` refuses them): allowed
    only with a just-created replacement or THIS tick's probe-confirmed
    HEALTHY (`check._probe_confirmed_healthy`: the last `signal_history`
    entry is from this tick and `all_alive` — NOT the state, which also
    reaches HEALTHY with the container down via auto-reset/unpause); the
    daily healthy refresh uses the same verdict. Relief runs a pre-cycle pass (non-healthy only) and a post-cycle
    pass (healthy allowed when the probe said HEALTHY); prune and pre-create
    retention never delete a healthy snapshot; a retention eviction defers
    delete-first. The snapshot gate shares relief's admission rule
    (`unactionable`) and trusts only validated tiers/reserves.
  - Ownership is the full generated name (`<prefix>YYYYmmdd-HHMMSS` plus
    `-healthy`/`-pre-recovery`), never a bare prefix — for EVERY listing
    (prune, rotation, rollback target), and `take()` refuses any other label. It never acts on an
    unmeasured or ambiguous pool (unknown backend, several thin pools).
  - EARLY level (`pool_runway.py`): a bounded 7-day `pool_history.jsonl`
    (bytes, per pool identity) gives a growth rate (seen in BOTH halves of a
    2/6/24/72h window, or across a sample gap > max(30 min, 3 intervals));
    data or metadata full within `early_horizon_hours` (48) → relief acts
    with LESS authority: pre-recovery, superseded healthy, and the lifeline
    only once older than `lifeline_max_age_hours` (48) AND, on LVM,
    `SnapshotManager.lifeline_holds_space` (delete-first's evidence). A young
    lifeline is taken only at the reserve; the pre-delete re-check re-applies
    the level. Invalid early keys disable early + extend only
    (`validate_early_config`), never the reserve.
  - LVM partial extend (`pool_extend.py`): autoextend's OWN trigger, not the
    rate — `genesis-thinpool` profile, data ≥ 80%, VG free < one 20% step,
    metadata not short → `lvextend` by VG free minus
    max(`extend_keep_free_mib`, 2× metadata LV), ≥ 1 GiB, whole extents,
    re-planned right before the mutation (never above the fresh plan); a
    timeout → `extend_indeterminate` (pass ends); a failure → 24h backoff.
    The only way the guardian grows a pool.
  - Levers: `storage_pool.relief_mode` (`live`/`alert_only`/`off`) and
    `GUARDIAN_POOL_RELIEF_DISABLED=1`. Runbook:
    `docs/reference/thin-pool-recovery.md`.
- **Container-swap invariant reconciler** (`swap_watch.py`) runs every tick:
  re-asserts `limits.memory.swap=true` (incus config) and live-activates the
  cgroup `memory.swap.max` (via `cgroup_ops`) when observed at `0` — the
  self-heal for installs that advance via bare `git pull` and never re-run
  host-setup. Heals page INFO; failures page WARNING, throttled PER PROBLEM
  CLASS (`swap_off`/`ceiling`, 24h once delivered — a failed delivery itself
  retries in 5min rather than silently adopting the 24h window); kill switch
  `swap_reconcile_enabled: false`. **Opt-in ceiling**: install-local
  `swap_ceiling_pct` (percent of HOST SwapTotal, page-aligned) asserted via
  Incus's native `limits.memory.swap=<bytes>` key under a hard
  `limits.memory` cap, else a direct cgroup write
  (`cgroup_ops.write_swap_max`). `swap_ceiling_pct: off` removes a ceiling
  (key back to `true`, a finite live cap lifted to `max`); deleting the
  setting leaves whatever is set alone, so no ownership record exists. A
  tick that can't compute the target holds rather than resetting the key to
  `true`.
- **Host zram swap** (`scripts/lib/host_swap.sh`, E-rest E3): a
  compressed-RAM-first swap tier on the host VM — `zram-swap.service` at swap
  priority 100, sized `min(MemTotal/2, 4GiB)` (per-install `cap_gib` in
  `/etc/genesis/host-swap.conf`, or `HOSTSWAP_CAP_GIB`; a new size applies at the
  next boot, not by a live swapoff).
  Applied by `install_guardian.sh` Step 9c (fresh) and the gateway `redeploy`
  verb (existing installs retrofit on next update; output to stderr, never
  fails a redeploy). Degrades to one-line skips (container vantage, no
  zram.ko/zramctl, external zram, no sudo); durable opt-out = `sudo systemctl
  mask zram-swap.service`. Completes the swap story `memory_resilience.sh`
  leaves as a warning — see `docs/reference/memory-resilience.md`.
- **sentinel/** is LIVE-wired but **shadow-only autonomy**: config mode
  `"live"` is NOT implemented (dispatcher warns + downgrades); every proposed
  action requires human approval. `InfrastructureMonitor` (call site 37, free
  models) observes each awareness tick and wakes the dispatcher; state persists
  to `~/.genesis/sentinel_state.json`. A dispatch counts as resolved only
  when EVERY approved action exited 0 (`_record_execution`); per-action output
  goes into the observation and log.
- **sentinel/codex_mcp_stop.py** (`python -m genesis.sentinel.codex_mcp_stop`):
  the Failure Inventory remedy for memory held by a shared Codex app-server
  daemon's MCP servers (#4302). Dry-run by default; `--execute` only inside an
  approved action. Resolves targets when it runs: direct children of a
  `codex app-server --listen` process that lead their own process group and
  read a pipe the app-server writes and write one it reads, on any descriptor,
  that no other app-server child also holds
  (matched by pipe identity and `fdinfo` access mode: the MCP Python SDK moves
  the protocol off fd 0/1, so a stdin test missed every Genesis server),
  excluding Codex helper binaries, systemd-unit members and
  anything under a `claude` process. Lever `codex_mcp_stop.mode` in
  `config/sentinel.yaml` (`propose_only` | `off`) +
  `GENESIS_CODEX_MCP_STOP_DISABLED=1`. Proposed early by the health alarm
  `infra:codex_mcp_held` (WARNING, tier 2 via `_TIER2_PATTERNS`), which fires
  when that same `scan()` totals `codex_mcp_stop.propose_at_mb` (default 3000)
  or more of proportional memory (Pss + SwapPss per member,
  `proc_io.pss_swap_kb`: a page shared by N processes counts 1/N in each, so
  many copies of one server are not counted in full each; `Group.rss_kb` keeps
  RAM+swap per process for the stop tool's report and the inventory, whose
  `scan()` call skips the proportional read). While the alarm's `alert_events`
  row is open it holds until the total falls below
  `codex_mcp_stop.clear_below_mb` (default 80% of the line), so a reading at
  the line raises one alarm, not one per crossing. No state is kept in memory:
  the open row is read on each call inside the hold band, so every process
  agrees with the awareness tick that writes it, and a restart there keeps the
  alarm. A row read that fails inside the band reads unknown (the row stays
  open), never "was not firing". A member whose `smaps_rollup` cannot be read
  is counted at its RAM+swap, and the alert says how many were. The scan runs
  off-loop and is cached 60 s in `mcp/health/errors.py`.
  Because that alarm does not clear by itself, `check_fire_alarms` lets a
  confirmed alarm that is stronger by the classifier's order (tier, then
  CRITICAL first) cancel (`resolved_by="superseded"`) a park whose triggering
  alarms are all WARNING, but only when the alarm dispatch would lead with is
  that challenger and passes backoff; a park with any CRITICAL trigger is never
  taken over, and a cancel that fails keeps the park. The cancelled pattern
  starts the 15-minute resolved cooldown. Alarm clearance likewise preserves
  the park when cancellation refuses or fails. Both paths verify the same
  park under the state lock before clearing state or starting its cooldown,
  so a late cancellation cannot overwrite a newer approval. Recovery uses the
  time recorded on the cancellation row to restore only the remaining cooldown.
  The shared approval gate can reconcile persisted requests while the model
  router is down if the approval database is available. A declined dispatch or
  action is quiet for 24 h through `handle_approval_resolution` (every pattern).
- **sentinel/codex_mcp_inventory.py** reads the managed daemon's loaded thread
  inventory and MCP groups once per minute while the learning scheduler runs.
  Daily pruning applies a 72-hour cutoff to aggregate `codex.mcp_inventory`
  events. Thread and process group identifiers used for comparisons stay in
  memory. See the [MCP process report](../reference/mcp-process-report.md) for
  limitations and the collection switch. Shadow evidence compares the
  scan-wide threshold with repeated post-unload growth on the verified
  daemon. Both comparisons measure RAM+swap against their own 4096 MB line
  (`codex_mcp_stop.SHADOW_RAM_SWAP_LINE_MB`), the alarm's rule before it moved
  to proportional memory: `legacy_threshold_crossed` therefore no longer
  mirrors the live alarm, which fires on `propose_at_mb` MB of Pss + SwapPss.
- **sentinel/process_stop.py** (`python -m genesis.sentinel.process_stop`):
  the Failure Inventory remedy for ONE runaway process. Dry-run by default;
  `--execute` only inside an approved action. Resolves targets when it runs:
  this user's processes (not pid 1, not zombies or kernel threads, not the
  tool's own ancestors) outside any systemd `.service` unit that hold
  `process_stop.propose_at_mb` (default 6144) MB of RSS+swap, excluding
  `init.scope`. `--execute` requires `--only PID:STARTTIME,...` copied from the
  dry-run and stops only those identities still eligible, so an approval never
  covers a process that crossed the line later. SIGTERM, then SIGKILL, through
  a pidfd opened before the start-time check, to the process alone. Claude Code
  sessions (foreground and server-dispatched `run-*.scope`) are eligible. Lever `process_stop.mode` (`propose_only` | `off`) +
  `GENESIS_PROCESS_STOP_DISABLED=1`. Proposed early by the health alarm
  `infra:process_memory_high` (WARNING, tier 2), from the same `scan()`,
  cached 60 s.
- GROUNDWORK: guardian-cgroup, guardian-bidirectional, sentinel-live-autonomy.

## 9. Ambient cognition — heartbeat, reflection, attention

The loops that make Genesis think between conversations.

```yaml subsystem-map
entry: ambient-cognition
modules: [awareness, perception, reflection, attention, session_awareness,
          session_charter.py]
verified: 41c7343b3 2026-11-15
```

- **Peer-handoff surface (2026-09-26)**: a SessionStart hook
  (`scripts/surface_handoffs.py` → `session_awareness/handoffs.py`) counts the
  `*.md` handoffs another install left in a configured directory
  (`config/handoffs.yaml` `dir`, unset = OFF) that have no local handled record
  and no `<name>-REPLY.md` sibling at least as new, and tells FOREGROUND sessions they exist — as
  untrusted claims to verify, never with their content, never dispatching work.
  Read-only on the shared directory; handled state is local
  (`~/.genesis/handoffs/handled.json`, namespaced by the configured directory and
  keyed to name + content hash, so a rewritten handoff resurfaces). The hook's scan
  runs in a forked worker under a hard deadline (`SCAN_TIMEOUT_S`) — a hung mount
  reads as UNKNOWN, never as silence. Marked via `python -m genesis handoffs mark`.
  Write side (2026-10-07, `session_awareness/handoff_send.py`): for installs that
  share no directory, `python -m genesis handoffs send` delivers a file over ssh
  into the peer's configured `dir` (refuses when unset; same sha = no-op, different
  content needs `--replace`; read back by sha256), and with `--session` adds one
  fixed-text pointer row to that peer session's ledger and checks `charter.md`.
  `handoffs sessions` is a read-only peer listing. Peers: `config/peers.yaml` +
  local overlay. Context transfer only, untrusted on arrival; not the findings
  pipeline. See `docs/reference/peer-handoff.md`.
- **PR-watch inline surface (2026-07-21)**: a SessionStart hook
  (`scripts/surface_pr_updates.py` → `session_awareness/pr_watch.py`) mirrors the
  GitHub-steward owner notifications already in `outreach_history` (category
  `notification`, topic `%steward%`) into foreground CC sessions as a one-line
  `[PRs] …` nudge, so a status change missed on Telegram still reaches the user.
  Those rows are written by `recon/account_activity.py` — a Python poller inside
  genesis-server, whose topics are prefixed `GitHub steward: …`, which is what
  the `%steward%` LIKE matches — and by the `github-activity-digest` campaign's
  digests. There is **no** `upstream-pr-steward` campaign — MEASURED, the slug
  names none of the 6 `campaigns` rows and was never committed as a campaign
  definition. #792 added the `steward` DirectSession profile and referred to an
  intended campaign for it; the profile is real, the campaign is not.
  Read-only, **home-anchored DB** (NOT `genesis_db_path()`/`repo_root()`, which
  would read an empty `<worktree>/data/` — the same trap `_charter_db_path`
  avoids). Seen-state is a home-anchored JSON sidecar
  (`~/.genesis/pr_watch/seen.json`), NOT `outreach_history.opened_at` (that
  column is unwired, always NULL); a change resurfaces each session for
  `resurface_days` then stops, and the sidecar self-prunes to the `lookback_days`
  window (no retention step). Lever: settings domain `pr_watch`
  (`config/pr_watch.yaml` + `pr_watch_config.py`) + `GENESIS_PR_WATCH_DISABLED`
  kill switch; skips dispatched sessions (`GENESIS_CC_SESSION=1`) so the human's
  next foreground session still gets the nudge.
- **Infra protection posture (2026-07-16; network plane 2026-07-17)**: hourly
  `_check_infra_protection_posture` reads the infra profile's effective facts
  and raises one `high` `infrastructure_alert` when a memory-plane protection
  is missing (container `memory.swap.max=0`, oomd pressure-kill off, host swap
  absent, incus swap knob explicitly `"false"`) or the profile is stale (>3d =
  refresh broken → distinct "posture UNKNOWN" alert). Also covers the
  **network plane** — reads the *effective* facts `networkd_default_route_keepconfig`
  (KeepConfiguration on the default-route link's OWN drop-in, not any-link) and
  `network_watchdog_enabled` (`systemctl is-enabled`, not mere file presence),
  gated strictly on `networkd_manages_default_route is True` — a networkctl-derived
  fact (the running daemon reports the default-route link
  `AdministrativeState=configured`) that suppresses the rules on NetworkManager
  installs, so no false-positive on the public repo. Only EXPLICIT defect
  values alert — absent/`None` facts stay silent (no guardian plane, cgroup
  v1, fresh install). One open row per source via `supersede_except_hash`;
  auto-resolves on recovery. Completes the silent-skip closure: provision
  (bootstrap, #1082) → reconcile (guardian, #1083) → alert (this). The
  provision-or-surface convention: a resilience feature that skips on a
  missing prereq must either provision it or register a fact this check reads.
  The storage section's `user_manager_io_delegated` (io in the user manager's
  `cgroup.controllers`) feeds `cgroup_io_settings_inert`: an advisory that
  names every place Genesis sets an `IOWeight`-family key on a user unit or
  scope (`infra_profile/cgroup_io.py` `SETTERS`, locked against the tree by a
  test) and says those keys have no effect there. It is informational: alone
  it is a `low` note (dashboard only; the morning report reads
  critical/high/medium), never the `high` alert (the deploy-staleness
  informational-class pattern), and it carries no crash-resilience claim. A
  note never decides the unverifiable-plane hold: with only notes computable
  and a plane unverifiable, the open row is kept. Blind spot: it is silent
  once io is delegated, though weights then still need BFQ or iocost; and
  while a plane stays unverifiable with no row open, the note is not written
  either (the same hold that applies to real gaps).
  The host plane's `hypervisor_disks` section (`infra_profile/hypervisor_disks.py`,
  built from the guardian's `provision-status`, whose capacity read adds a
  `current=1` Proxmox config read for the in-force values) feeds
  `hypervisor_disks_unlimited`: a real alert naming every VM disk with no IO
  ceiling in force (no base rate that Proxmox turns into a non-zero throttle;
  zero values and burst keys alone set none, and the deprecated `bps*` forms
  count after Proxmox's own conversion to `mbps*`). The disk names are folded into the alert key (`slug[a,b]`, via
  `_infra_posture_subjects`), so a change in which disks are unlimited
  re-raises; slugs without subjects keep their bare key. A kill-switch file
  (`~/.genesis/hypervisor-disk-limits.disabled`, or the absolute path
  `GENESIS_HYPERVISOR_DISK_LIMITS_DISABLE_FILE` names) turns the rule off at
  the next hourly run, and the plane's relevance check then stops holding an
  open alert. An unconfigured-provisioning answer resolves the alert rather
  than holding it. Blind spot: an install with no Proxmox provisioning
  configured is never checked.
  Container disk IO limits (`infra_profile/container_io_limits.py`) read two
  sections: the container plane's `io_limits` (`collectors/io_limits_facts.py`:
  the root filesystem's backing class from mountinfo's documented fields and
  sysfs placement, `virtual` / `block` / `unknown`, with the device names as
  metrics) and the host plane's `container_disk_limits` (`guardian/host_profile.py`:
  the root device's configured `limits.read`/`limits.write`/`limits.max` from
  `incus config show --expanded`, and the container cgroup's host-side `io.max`
  via `cgroup_ops.read_io_max`, a metric). On `virtual` storage, where Incus
  disk limits cannot apply, `container_io_limits_inert` is an informational
  note, raised only inside an Incus (`lxc`) container; on `block` storage, `container_io_limits_unset` (none configured) and
  `container_io_limits_unenforced` (configured, but the kernel holds none) are
  real alerts. Posture-plane relevance takes the whole sections map, so a
  failing host section on virtual storage holds nothing. Blind spot: the
  host-side `io.max` read is unverified on a block-backed install (no such
  install has been checked); an unreadable read on configured physical-disk
  limits raises the informational `container_io_limits_unverified` rather than
  resolving an open alert.

- **Git-health alerts self-heal, slot-scoped (2026-07-16)**: the per-tick cheap
  probe auto-resolves open `git_cheap` observations on pass; the daily deep
  fsck auto-resolves `git_deep` only (fsck READS — a passing fsck must never
  clear a live `rootfs_readonly` cheap alert). Creates carry
  `skip_if_duplicate=True` (atomic INSERT…WHERE NOT EXISTS — the only guard
  that works across concurrent loops). The cheap probe stays single-failure.
  **The deep fsck re-checks once before paging (#2745, owner decision
  2026-10-08, superseding the single-failure rule for this probe):** a failing
  run is re-run 120 s later (an `asyncio.sleep`, cancellable at shutdown). A
  re-run that fails on its own pages `critical` as before, with "(reproduced on
  re-check)" and its failing lines; a re-run that times out, is killed or cannot
  start is inconclusive, keeps the first run's lines and pages with "(re-check
  did not complete: ...)". A service stop is not a failure: the stop cancels an
  in-flight scan, and a fsck that died of SIGTERM aborts the scan with no
  verdict and no row. Because a re-check can race too, a failing re-check
  whose every line is `missing <type> <sha>` for an object that exists on a
  `git cat-file --batch-check` lookup right after (same type) is recorded as a
  transient (scan race, with the re-check's lines kept); any other line, an
  absent object or a failed lookup still pages. The lookup reads headers only,
  so it never clears an object fsck called corrupt: those print `error:` lines.
  It ignores replace refs (as fsck does), and never vouches for the empty tree
  or empty blob, which git can answer from memory with no file on disk.
  A failure that passes its re-check becomes one `high`
  `git_deep_transient` row PER event (morning report and dashboard, never
  Telegram). A clean run does not resolve these rows; they expire on the 3-day
  `infrastructure_alert` TTL, so a recurrence shows as several rows. Why: all 5
  deep alerts recorded 2026-07-18 to 2026-10-08 were resolved without repair (2
  by the monitor's next run, 3 by a manual re-run), in an object store shared by
  hundreds of worktrees; on 2026-10-09 a concurrent `git fetch` writing a ref
  mid-scan, and later a `git add` (blobs plus an index), were caught producing
  exactly such "missing" lines (2 of 3 live scans that night; objects present
  seconds later). fsck
  runs with `--no-dangling`, and the evidence keeps every non-noise line (stderr
  first), so thousands of dangling objects can no longer bury the real error.
  The tick dispatches the deep scan out-of-band (`_dispatch_git_health_deep`),
  so neither fsck run holds the tick lock; a run still going after ~37 min logs
  one WARNING (the daily scan has stalled).

- **awareness/**: the 5-min heartbeat. Signal collectors (the richer
  `learning/signals/*` set REPLACES the bootstrap placeholders in
  `signals.py` — those stubs are GROUNDWORK(signal-bootstrap), not the live
  collectors). Tick → depth classification (MICRO/LIGHT/DEEP/STRATEGIC) →
  reflection dispatch. Also a FAMILY of per-tick and hourly `_check_*` monitors
  that read state and raise/resolve observations — **`awareness/loop.py` holds
  the authoritative list**; what follows names only the ones carrying a trap,
  and is deliberately not an inventory. Per-tick: CC-slot RSS leak
  watch, subscription-cap detection, SQLite WAL hygiene, resilience-axis folds,
  liveness heartbeat, and (hourly) embedding-backlog degradation — counts
  `memory_metadata.embedding_status='failed'` (permanently keyword-only rows the
  rate alert misses), hybrid `high` (dashboard) / `critical` (Telegram) by band —
  plus (hourly) deploy staleness: merged-vs-deployed drift (update.sh age,
  commits behind from local refs, missing systemd units, host-guardian
  deployed_commit via `~/.genesis/host_gateway_state.json`; collectors in
  `observability/snapshots/deploy_health.py`), `high` on any drift, `critical`
  only sustained (≥7d AND ≥20 commits, or a missing unit alerted >24h). The
  same check reports tracked files edited in place in the deploy checkout
  (`main_checkout_dirty`, judged by the deploy scripts' own bash predicate,
  so a deploy would refuse): its own wording without the update.sh advice,
  never critical; an unreadable status alerts only on the second consecutive
  tick, and the first unreadable tick (or a tick during a deploy) holds the
  check rather than resolving a standing dirty alert. On `live` (the integration
  branch `scripts/deploy_candidates` rebuilds), the drift is measured from the
  commit `live` was built on, and five non-paging `live_*` classes have their own
  wording (`live` unreadable; the checkout off `live` while the manifest lists
  candidates; listed candidates `live` does not hold; `live` holding candidates
  nothing lists; a candidate's update.sh-only files on `live`), held over a deploy
  tick and a first unreadable tick the same way. A first tick whose engine read did
  not answer is held too; a second in a row raises `live_unreadable` only while a
  live alert stands in the store, so an install that never uses `live` never alerts.
  An update.sh history row the busy database would not take after the restart
  waits in `data/update_history_spool` (`db/update_history_spool.py`, #6234); every
  tick writes it through the server's own connection, and two non-paging classes
  (`update_history_spooled`, `update_history_spool_bad`) report one still waiting
  or set aside, with their own wording.
  Also (hourly) ego cycle liveness (`_check_ego_liveness`, `ego/liveness.py`): an
  ego with no COMPLETED cycle past a conservative multiple of its current
  interval (the `job_health.last_success` gap — never the `is_running`/heartbeat/
  `next_fire_at` proxies that stay green through a deadlock) raises one
  self-superseding `high` `ego_alert` per ego, auto-resolving when a cycle lands;
  `gated`/`paused`/fresh-install are never stalls.
  Also per-tick (WS-2 M10) the SINGLE designated `alert_events` writer:
  `_persist_health_alerts` recomputes the firing set via the pure
  `mcp/health/errors.py::_compute_alerts()` and reconciles a durable open-set
  (open row per firing alert, `resolved_at` stamped on clear) — replacing the
  in-memory, per-process, one-generation `_alert_history` dict so incident
  history survives restart. It does NOT drive the ego cadence (ego has its own
  scheduler). Trap: PEP 562 lazy `__init__` — don't eager-import `loop.py`.
- **Subsystem-cessation alerts (the honest-liveness family, `_compute_alerts`)**:
  three durable `subsystem_stale`-family alerts so a dead scheduler cannot read
  healthy. `subsystem_stale:<name>` (ego CRITICAL; inbox/dashboard/outreach WARNING)
  fires when a subsystem's heartbeat — the freshest valid pulse across the durable
  `events` table and the in-memory event-bus ring — goes overdue past its per-subsystem
  `HEARTBEAT_EXPECTED` threshold (via `mcp/health/manifest.py::compute_heartbeat_staleness`);
  `subsystem_never_started:<name>`
  tells a FAILED / never-pulsed start (cross-referenced against the persisted bootstrap
  manifest, past a boot grace) from a fresh install; `subsystem_heartbeat_unknown` covers
  a corrupt/unreadable pulse. Pause-gated subsystems (`surplus`, `inbox`) downgrade
  overdue→`paused` while globally paused; conditional-pulse ones (`outreach`, whose
  channel-independent daemon pulses only while its scheduler runs) are exempt from the
  never-started inference. **surplus is EXCLUDED** from `subsystem_stale`: its wedged/dead
  state is owned by the PR-B dashboard tile (a `job_health.surplus_dispatch` signal) and
  the zombie-scheduler watchdog (§8), and its loop-END event-HB is load-fragile — a healthy
  15-30 min dispatch legitimately gaps it, so its `HEARTBEAT_EXPECTED` overdue is a generous
  3h (matching the tile) to avoid crying wolf. reflection/awareness ride the awareness tick's
  own `tick_overdue`.
- **scheduled-job telemetry (WS-2 M9)**: `runtime/_job_health.py` keeps the
  cumulative `job_health` row AND now appends per-run `job_run_events` (era
  attribution the cumulative row can't give). Each terminal outcome updates
  its own cumulative counter. Startup cleanup preserves the totals.
  Run-event writes are debounced off the
  persisted `job_health` anchors — a success only when ≥1h since the last, a
  failure on streak onset + hourly heartbeat — so a stuck sub-hourly poll costs
  ~24 rows/day. `duration_ms` is honest-or-NULL (only from an explicit
  `record_job_start` marker; never derived from `last_run`). 90-day prune via
  `_wire_drip_retention_jobs` — which (2026-07-24) also prunes the observability
  `events` bus table itself (`events_prune`, the last high-volume table that had
  no retention). **Failure payloads:** the three
  scheduler emitters (reflection, outreach, surplus) thread the exception into
  `observability/failure_details.py`, which sets `error_type` **IFF** a real
  exception caused the failure — a semantic failure (external blocker, e.g. a
  429 quota result) carries `error_reason` and no `error_type`. That presence
  test is the structural internal-vs-external discriminator; do NOT infer it by
  pattern-matching the message, because ONE event type carries both kinds
  (`weekly_assessment.failed` fires for a genuine TypeError *and* for a provider
  quota block). `job_health.error_type` mirrors it and clears on recovery
  alongside `last_error`. Frames come only from
  `util/tasks.normalized_frames` — a second normalizer would split one bug
  into two fingerprints. **The funnel (2026-07-23):** `record_job_failure`
  gained an `exc=` param and, when an exception caused the failure, ALSO emits
  a throttled `job.failed` event (via `util/tasks.emit_sync`). Its hour
  window starts at the previous typed signal within a failure episode, so a
  semantic failure cannot suppress the first exception signal. This bridges
  the ~50 background-job loops that wrote only to `job_health` onto the event
  bus, where the reflex arc (a
  bus subscriber) can reach the largest class of internal defects - previously
  invisible. Semantic/no-exception failures stay off the bus; callers that emit
  their own domain `.failed` pass `emit_event=False` to avoid double-counting.
  Fire-and-forget (a broken emit never blocks the `job_health` write), and
  `job.failed` is in the ego's `_REFLEX_OWNED_EVENT_TYPES` so it never spins a
  reactive ego cycle. Ingested by the reflex arc as of PR-2b (`ingest.py`
  consumes `job.failed`, guarded on `error_type` presence).
- **A resumed reflection runs against a DIFFERENT tick than the one that asked.**
  When a user approves a reflection's gated CC fallback, `_resume_approved_reflections`
  dispatches it with `self._last_tick_result` — the CURRENT tick — because the
  loop's own scoring may never reach that depth again. So what a person approved
  and what runs are about different moments — and per that method's docstring
  the reason is availability, not a preference for fresher state: the current
  tick is the only one it has. The ORIGINATING tick is genuinely unrecoverable: the approval context is
  built from a fixed key set with no tick field, and `_approval_key` excludes
  per-invocation identity on purpose so recurring dispatches reuse one pending
  row rather than minting a new approval every tick. The resume log therefore
  names the approval, its age, and the tick being run against, and says outright
  that this is not the requesting tick — rather than implying a lineage that
  does not exist. Giving it one would mean a key-neutral carrier that does not
  currently exist; do not smuggle a tick id into `action_label` or
  `extra_context`, both of which feed the approval key.
- **perception/**: the real-time reflection engine — MICRO (and LIGHT without
  a CC bridge) run in-process via the router; DEEP/STRATEGIC go to the CC
  reflection bridge. GROUNDWORK: user-model-synthesis, pre-execution-gate
  (template exists, gate not live).
- **reflection/**: the deep/scheduled path (self-assessment, quality
  calibration, learning-stability). **Cadence trap:** jobs FIRE DAILY but an
  idempotency gate holds each to ≤1 SUCCESS per week — a failed day retries
  tomorrow, not next week.
- **attention/**: Track-1 ambient attention — SHADOW, not in runtime init;
  runs via offline CLI over pulled snapshots. The 6-module core is pure and
  edge-portable (no wall clock, no I/O, no genesis deps — test-enforced);
  `sampler.py` (L1.5 judge) is the only LLM caller, outside the core.
  **Firewall: transcript text is never persisted** — only refs + derived
  features reach `attention_events`. Config is versioned DATA
  (`~/.genesis/config/attention_config.json`).
- **session_awareness/**: WS-C ambient session-theme layer — SHADOW.
  The proactive memory hook folds each genuine user prompt's embedding
  into a per-session EMA + entity ledger
  (`~/.genesis/sessions/<id>/session_theme.json`); on a drift-trigger
  fire it spawns the detached worker (2-slot flock semaphore), which
  retrieves+ranks candidates over four lanes — vector, decisions
  (`tags~decision`, the OMI-incident class), entity-keyword drift, and
  the **entity lane** (ledger keywords → entity nodes → ≤2 typed hops →
  mentions; `ranking.ENTITY_LANE_MODE`, LIVE since the E4b flip (#993) —
  entity hits rank normally with a reserved floor of 2, and the verdict's
  `entity_candidates` count reports the live lane's contribution) — all
  Qdrant lanes EXACT search (filtered HNSW without
  payload indexes drops valid results; found 2026-07-09). Headless-
  Haiku arbiter judges candidates per fire (fail-closed parse, group-
  kill on timeout). Verdicts → `ambient_verdict.json`, tuning →
  size-capped shadow log; each arbiter attempt (incl. pre-spawn
  failures, success=0 with reason) also records a `call_site_last_run`
  row (`ambient_arbiter`, neural monitor) via its own short-lived RW
  connection. **Zero memory-row writes — never bumps
  retrieved_count** (retrieval connection is mode=ro; protects
  MEM-005/H-1 baselines). Fail-open at the hook boundary. Kill switch:
  `GENESIS_SESSION_AWARENESS_DISABLED=1`.
- **SessionStart context injection + its watcher** (LIVE): identity, charter and
  essential knowledge reach a foreground CC window from
  `scripts/genesis_session_context.py`, split across several SessionStart hook
  entries; a mis-wired invocation degrades to a loud in-band alert, never
  silence. **The trap this exists for:** Claude Code PERSISTS a hook's stdout
  above a size threshold and shows the model a short preview instead. It is not
  an error, nothing announces it, and the preview reads as ordinary furniture —
  195 windows over a month ran without identity, charter or EK before anyone
  noticed. Each part is therefore bounded, mirrored whole under
  `~/.genesis/sessions/<sid>/`, and carries a recovery pointer inside the
  preview by construction. **Do-not-touch edge:** that threshold is undocumented
  by CC and MOVES between versions — never key behaviour on a byte count, treat
  the wrapper as the signal, and re-measure on a CC pin bump
  (`docs/reference/cc-compatibility.md`; the cap has ONE home in
  `scripts/hooks/hook_output.py`). The hourly injection check
  (`observability/snapshots/context_injection.py`) is the independent ground
  truth: it counts the HARNESS'S OWN filings rather than trusting any emitter's
  arithmetic, so an emitter bug or a moved cap cannot silence it. Scoped to
  Genesis checkouts (foreign filings counted, never alerted); alerts at
  `critical` — the fast Telegram path, deliberately, because this class went
  unnoticed for a month. Settings lever + env kill switch as usual; disabling
  RESOLVES the open alert rather than orphaning it. **Cross-store coupling (do
  not touch blind):** the watcher's blind-scan guard uses a NON-EMPTY
  `~/.genesis/sessions/` as its proof that CC has ever run here — without it, a
  moved CC data root reads as a clean all-clear instead of blindness. That
  directory is pruned at 60 days by `scripts/disk_hygiene.sh` (step 8b), so the
  60-day floor is load-bearing for THIS check too: lower it toward a live
  session's age and the guard silently disarms. The two do not collide today (60d
  is far past any live session), but the coupling lives only in the script's own
  comment — recorded here because it is exactly the do-not-touch edge the map is
  for.
- **Open-PR resurfacing** (LIVE): a SessionStart surface lists open PRs left
  idle past a threshold, so a ready-but-forgotten PR is re-raised instead of
  rotting. Sibling of the PR-watch surface above (external PR *changes*); this
  one is age-based and passive. `session_awareness/repo_pulse*.py`. A PR the
  repository's inactive-PR workflow (`.github/workflows/stale-prs.yml`) has
  labelled `stale` is fetched by a second listing (GraphQL, with the time the
  workflow's `github-actions` actor applied the label). While nothing has touched
  the PR since that marking it is aged as at least 30 days plus the time since
  (rendered `≥Nd`), because the marking itself moves `updatedAt`; any later
  update ages it by `updatedAt` as usual, label or not. The label name and the
  30 days are `repo_pulse.STALE_PR_LABEL` / `STALE_PR_MARK_DAYS`, held equal to
  the workflow's by `tests/test_scripts/test_stale_pr_workflow.py`.
- **PR queue worklist** (#4519; merged, live verification pending): a
  read-only hourly sweep
  (`scripts/pr_queue_sweep.py`,
  `src/genesis/session_awareness/repo_pulse_gh.py::list_queue_prs`,
  `scripts/systemd/genesis-pr-queue-sweep.service.template`,
  `scripts/systemd/genesis-pr-queue-sweep.timer.template`, and the persistent
  timer inventory in `scripts/uninstall.sh`). The closing-session skill treats
  its cached list as a lead and reruns the guard
  (`scripts/hooks/git_push_guard.py`, `--check-pr`) before acting. A parked PR
  needs a maintainer `## Parked` reason and return condition; the list warns
  when that comment is missing and shows its age when present. Each non-draft
  PR also carries an advisory `codex` clause (#5271): Codex's own state line at
  the head commit, a request made after the head (the first check suite's time,
  else the commit time), or a limit or error reply, whichever is newest. It
  never touches readiness. The sweep does not auto-wake parked work or write to
  GitHub. Live install and timer
  verification remain pending.
- **Holdout scenarios** (shipped; per-install data, none in the repo): hidden
  exact checks that builders never see, in `$GENESIS_HOME/holdout/HOLDOUT.md`,
  written only by the `holdout-writer` subagent (regression scenarios from
  today's behaviour, or intent scenarios from a specced issue before it is
  built). `scripts/holdout_runner.py --pr N` runs each touched scenario at the
  merge's first parent and at the merge, prints ids, verdicts and `Protects`
  lines only, and the validating-merges skill ("The holdout check") maps the
  verdicts into the evidence document. The session observer records nothing for
  that subagent, so its work stays out of memory. An advisory hook,
  `scripts/hooks/holdout_fence.py`, records any other agent reaching the
  directory or receiving its text, and the runner names the scenarios those
  exposures may have spoiled. An install without the file
  has no holdout and the runner says so. Format and rules:
  `docs/reference/holdout.md`.
- **Post-merge verification obligations** (shipped; producer automatic; consumer
  the standing validator session, started only on the owner's explicit
  instruction and self-paced once started, per the validating-merges skill's
  "Standing mode", or any manual validator; nothing dispatches or restarts one
  automatically — issue #1718):
  the pulse worker's verification lane opens one `pr_verifications` row per
  MERGED PR, so "run the E2E after merge" survives the merge instead of living
  in someone's memory. A documentation-only diff is auto-closed with the reason
  recorded — DETERMINISTIC by path (`session_awareness/doc_paths.py`), never a
  model call, so a prompt/skill change is exempted by rule rather than by
  judgement. An unreadable changed-file list fails toward KEEPING the
  obligation. Deliberately NOT `follow_ups`: its readers (ego dispatch via
  `get_actionable`, morning report via `get_pending`) would surface these as
  actionable work, and they are a ledger for a validator, not work — see the
  `20260906234824_pr_verifications` migration docstring for the full
  New-Store-Gate justification. The CONSUMER is the **validator session**
  (`scripts/pr_verification.py`, with its doctrine in the `validating-merges`
  skill and its readers on `repo_pulse_worker.py`). Its picker,
  `repo_pulse_worker.py --next-for-validation`, names the ONE row to work next:
  not-yet-done and passing rows awaiting tracking, then never-attempted, then a
  parked row past 7 days, never fail-intent. A not-yet-done row whose stored
  evidence declares `no_progress` (the validator's judgment that its remaining
  steps are the previous attempt's) waits 7 days after that attempt once its
  tracking is complete (a `TRACKING PENDING:` last note is offered at once), then
  returns to the front; deployed rows with an `E2E:` plan first, newest merge first. Deploy
  is merge-commit ancestry of the serving commit, except a stacked PR, which is
  kept and labelled because ancestry cannot prove it either way. It fails closed
  (picks nothing) when GitHub or git cannot answer. The verdict is DERIVED from the
  validator's evidence document by `session_awareness/pr_evidence.py` (a strict
  pydantic model plus a total decision tree), never asserted by the caller — a
  caller-asserted design policed by refusal rules produced documents with no legal
  verdict twice. The health MCP pr_verification_close tool uses that same policy
  and shared CLI recording helpers, with independent PR and actual merge-commit
  checks before previews or writes. CLI and MCP use one empty-safe attempt-note
  formatter and require explicit `e2e` claim/gap mappings for every declared plan
  before a closing result. Both check the merge SHA first and use a single fresh
  source snapshot for the close-time E2E and completeness checks, including
  previews. Old evidence still parses and reasoned `E2E: none` declarations need
  no mapping. The shared source parser
  also supplies the existing script facade (verified: 2026-11-06).
  Both writers also refuse a closing verdict while an event-gated gap's date has
  come, and print or return advisory completeness prompts (`completeness_prompts`)
  on every run; the prompts change no verdict and are not stored. They do not
  replace the independent verifier (#4180; verified: 2026-11-14).
  `scripts/verification_review.py prepare` acquires private source packets through
  `session_awareness/pr_verification_sources.py`: bracketed PR identities, complete
  file pagination, Git-parsed diff reconciliation and content digests. It acquires
  review inputs only; it does not judge evidence or authorize a close. Usage and
  refusal bounds: `docs/reference/verification-review.md`.
  Typed `pr_completeness.CompletenessReview` receipts and the read-only `check`
  command bind a retained independent inventory and evidence to that packet.
  Both close writers require the current receipt before a close or would-close
  preview. Open and tracking-pending attempts retain their existing path.
  Checkpoint reports stored receipt binding independently of routing and leaves
  source freshness unchecked. Retained reviewer execution is separate evidence.
  Fixture lookup injection stays outside the public MCP schema. Its
  server-side calibration gate forces preview until operator opt-in, including
  attempt notes. Real writes use a separate admitted existing-only connection;
  MCP preview uses SELECTs on the shared handle. CLI close and recheck previews
  use an admitted, URI-encoded read-only connection, preserving committed WAL
  data without checkpointing; SQLite sidecar/lock coordination remains possible.
  Event-gated gaps are captured by
  the shared close CRUD as structured rechecks on the closed row. The backlog
  lists due dates and named events, with result commands bound to its database;
  the recheck CLI appends failed/done measurements without reopening the row.
  Unfinished or malformed rechecks survive retention; malformed histories are
  surfaced for inspection rather than hiding later rows. Owed rechecks refuse
  closes before migration, including CLI/MCP previews. Each close and attempt
  records which client wrote it (`closed_by` / `last_attempt_by`, from
  `caller_context.client_kind()`) and the session (`recorded_session`; on the
  MCP path, for a Claude caller, the full id of this process's newest terminal
  row when the caller's `session_id` claim prefixes it, else the spawn-time env
  id only if it is that row, else NULL; a headless run or one with no claude
  ancestor keeps the env id, #4909); the
  path-rule exemption records `repo-pulse`, existing rows stay NULL, and the
  label decides nothing. Only a PASS verdict discharges
  an obligation; the other verdicts leave the row OPEN and annotate it, so a PR
  nobody could verify says why instead of looking untouched. The one non-obvious
  invariant, because the obvious one is false: a PASS verdict implies the row is
  closed, but **NOT** the converse — a closed row may carry no verdict at all, and
  most do, because the docs-path exemption discharges rows a validator never
  looked at. `status` means "obligation discharged"; only `verdict` says a
  validator concluded anything. The verdict vocabulary and column names live with
  the code (`crud/pr_verifications.py`) rather than here, since a five-value set
  (`not-yet-done` was the fifth, added after the tool had run) is the kind of
  detail this map should not be the second copy of. `doc_paths.is_doc_path`
  is a pinned duplicate of the merge gate's `_is_doc_path` (`src/` must not
  import `scripts/`), held in parity by
  `tests/test_session_awareness/test_doc_paths.py`.
- **Session charter + ledger** (session-manager stages 1-2): the
  `session_charters` + `session_ledger` DB tables (migration 0058) are the
  canonical store; `~/.genesis/sessions/<sid>/charter.md` is the regenerated
  human mirror (pre-0058 `charter.json` files are a legacy read-fallback,
  imported once by `scripts/backfill_session_charters.py`).
  `scripts/genesis_precompact.py` (PreCompact hook, both triggers, 5s
  fail-open timeout, stdlib-only sqlite3, BEGIN IMMEDIATE) persists a
  foreground session's IMMUTABLE origin — the first typed user prompt,
  extracted from the transcript head at the FIRST compaction boundary — and
  bumps `compaction_count` thereafter (+ `waypoints.jsonl` deterministic
  spine). `origin_prompt`/`origin_ts` are write-once (filled only WHERE
  origin_prompt IS NULL); `mission`/`pointers`/ledger rows are living fields
  owned by the `session_charter*`/`session_ledger*` MCP tools on
  genesis-health (`mcp/health/session_charter_tools.py`), which may create a
  stub row before the first compaction. Read paths:
  `genesis_session_context.py --part charter` re-injects origin + mission +
  EVERY open ledger row (uncut; above the block's size cap it degrades
  STRUCTURALLY — every id and the `charter.md` path survive, never a mid-row cut
  — and the part's fixed overhead is pinned by a test, so a flat cut can never
  reach the rows) in every
  startup/resume/compact window (NOT clear) — position within the window is not
  guaranteed, since CC concatenates parallel hook output in COMPLETION order.
  On compact/resume its header also names the session-type skills to reload,
  read from the mission's `Spec:`/`Build:`/`Closing:`/`Validating:` first word,
  or the router's other names for them (`Rebuilder:` and `Revival:` read as
  build and also name `revive-pr`, `Reviewer:` as closing; `Multi-purpose:`
  names the core and the skill for the work in hand) (a builder slot with none
  reads as build; none at all asks a development session to record one) — a
  pointer, never skill text (#5635).
  A ledger read that hits its fetch cap is ANNOUNCED in the footer, never
  silently dropped. `genesis_urgent_alerts.py` emits a per-turn
  INVENTORY — `[Ledger open: N | mission: …]` plus one `- <full-32-hex-id>
  <text>` line per open row (capped visibly; ids render in FULL because
  `session_ledger_update` does no prefix resolution, so a truncated id is not
  actionable), a `mission: UNSET after N compactions` drift label, and
  `→ escalated: follow_up <id>` beside a row that has an escalation follow-up
  (matched on `dedup_key`; the sweep that WRITES those rows is
  `GROUNDWORK(ledger-escalation)` — NOT built, so this link renders as nothing
  today). Both mode=ro, fail-open. A count
  was the previous tag and a count is indistinguishable from "handled" — a
  session ran a week with its founding asks open behind `open: 6`. Ledger rows
  outrank follow-ups in any status report. Ledger statuses:
  open/in_progress/done/absorbed/dropped —
  `absorbed` + `evidence` is written by the repo-pulse exact tier (below)
  as well as the MCP tools. Dispatched sessions
  (GENESIS_CC_SESSION=1) are skipped — task_states is their continuity spine.
- **Ambient ledger extractor** (session-manager stage 3) — **SHADOW**. At
  each PreCompact snapshot the hook fire-and-forgets
  `scripts/ledger_shadow_worker.py` (`--end-byte` stat'd at the boundary);
  the detached worker (`session_awareness/ledger_worker.py`) reads the
  transcript delta since its own cursor
  (`~/.genesis/sessions/<sid>/ledger_shadow_cursor.json`, advanced ONLY on
  recorded ok/empty_delta — failures re-cover their window), extracts
  agreements/pivots via headless Haiku (`ledger_extractor.py`: DATA-framed
  prompt, fail-closed parse, verbatim-quote verification), matches against
  the live ledger (exact hash + SequenceMatcher ≥0.85 — the precision
  signal) and prior shadow events (`duplicate_of`), and records rows to
  `session_ledger_shadow_runs`/`_events` (migration 0059). **The live write
  path is BUILT and SHIPPED OFF: the shipped config is `mode: shadow`, so
  the live `session_ledger` is never written until an operator flips it.**
  Shared subprocess core with the arbiter: `session_awareness/headless.py`;
  canonical typed-prompt filter `session_awareness/transcript.py` (the
  PreCompact hook keeps a parity-tested stdlib duplicate; honors
  `promptSource` typed/queued, excludes bare slash-commands + markers).
  In `live`, qualifying proposals promote into the real ledger stamped
  `added_by='ambient_ledger_extractor'` (migration 0090 widens the CHECK;
  distinct from `ambient`, which any dispatched CC session already uses, so
  the leak invariant can still tell them apart). Promotion is a SWEEP over
  the shadow store, not over one run's in-memory events — the shadow row is
  the retry state, so a failed live write costs only time and the cursor is
  never coupled to promotion outcome (`promoted_item_id` marks a completed
  one). **Idempotency is the novelty recheck inside a `BEGIN IMMEDIATE`
  transaction and only that** — a foreground `session_ledger_add` landing
  mid-flight is detected and the proposal disqualified rather than
  duplicated; every SQL clause in the sweep is an efficiency filter, not a
  safety property (mutation-verified), which is why `duplicate_of` is
  deliberately NOT among them: it suppressed re-proposals whose chain root
  was ineligible, permanently and silently. The sweep is scoped to
  `mode='live'` (the flip is not retroactive — proposals gathered under the
  shadow promise are never drained on it) and to the CURRENT
  `prompt_version` (a bump never ships the old generation's backlog). The
  gate is re-read immediately before the write, so a mid-run rollback to
  `shadow` takes effect. INTERIM cap of 5 rows/run, logged when it bites;
  qualifying / promoted / disqualified / failed counts all reach the run's
  telemetry line, so a sweep that failed on every row is distinguishable
  from one that found nothing. The sweep also runs on live-mode EMPTY-DELTA
  invocations (a quiet session must not strand a failed promotion), asks the
  duplicate GROUP's own promotion state before writing — observed-before-
  closure disqualifies, observed-after is a renewal and promotes — and
  requires the event-link UPDATE to touch exactly one row, rolling the whole
  promotion back if the candidate was pruned mid-sweep.
  Levers: settings domain `session_ledger_shadow` (off|shadow|live) read
  live per call — **`live` requires BOTH `mode: live` and
  `live_opt_in: true`**, a renewed opt-in that legacy overlays (which could
  persist `live` while it was reserved) cannot satisfy; a non-boolean
  `enabled` reads as off, and every other malformed value degrades to
  shadow, never to live. `GENESIS_LEDGER_SHADOW_DISABLED=1` hook-level
  kill. Per-session flock; `--backfill` replays historical transcripts in
  typed-turn windows (`trigger='backfill'`, cursor untouched, never
  promotes). Measurement: `scripts/ledger_shadow_report.py` (recomputed
  precision, FP adjudication, FN windowing, leak invariant) — note its
  automated precision CANNOT gate the flip: promotion requires
  `match_kind='none'` and the report classifies exactly that set as its
  false positives, so the metric measures the complement of what would
  ship. The flip gate is hand adjudication of what would have been written
  (v1: 17/40 wanted = 43%, 2026-08-29 — the reason prompt v2 exists).
  Retention 45d via `scripts/prune_ledger_shadow.py` (disk-hygiene step 8) —
  EXCEPT promoted events + their runs, which are the leak invariant's
  attribution record and survive retention unbounded (owner decision
  2026-09-05; bounded in practice by live-mode-only promotion at
  PROMOTION_CAP per compaction). Promotion inserts the ledger row and stamps
  the claiming event in ONE transaction, so a crash leaves both or neither.
  Telemetry: `call_site_last_run` row `ambient_ledger_extractor`
  (deliberately not a critical site).
- **Repo-pulse annotator** (session-manager stage 4) — **LIVE (exact tier)**.
  At SessionStart boundaries (startup/resume/compact, never clear; foreground
  only) `genesis_session_context.py` fire-and-forgets
  `scripts/repo_pulse_worker.py` (home-anchored `--db-path`;
  `GENESIS_REPO_PULSE_DISABLED=1` kill switch). The detached worker
  (`session_awareness/repo_pulse_worker.py`) takes a GLOBAL flock + 30-min
  silent debounce (`~/.genesis/repo_pulse/`), reconciles prior proposals
  against current ledger state (confirmed ONLY with same-PR evidence — the
  attribution guard; dropped→rejected; done/stale/missing→superseded),
  enumerates merged PRs since its cursor (`repo_pulse_gh.py`: slug resolved
  LIVE via `gh repo view` — config slugs return plausible-stale data; capped
  windows record `limit_hit` loudly), then matches against OPEN ledger rows
  across ALL sessions (`repo_pulse.py`): the **exact tier** auto-absorbs only
  on an explicit `Ledger: <32-hex>` PR-body marker (ledger UPDATE with PR
  evidence via `ledger_update`; bare hex → proposal; `annotation_exists`
  re-absorb guard protects reopened items), the **fuzzy tier** (headless
  Haiku, echo-numbers-only fail-closed parse) is proposal-only in EVERY mode.
  Two sibling reconciliation lanes ride the SAME merged PRs to resolve standalone
  `follow_ups` (target_kind='follow_up', migration 0084): the **follow-up marker
  lane** (#1397) auto-absorbs a follow_up whose id is cited `Follow-up: <id>` in
  OUR own PR body; the **issue-close lane** (WS-A) resolves the follow_up that
  spawned a Genesis-posted contributor issue when a contributor's PR CLOSES that
  issue (`Closes #N` → `closingIssuesReferences`, joined via
  `pending_issue_posts.source_ref`; default-branch + same-repo scoped). Both reuse
  `absorb_followup` + the annotation store + the `annotation_exists` re-absorb guard.
  Store: `repo_pulse_runs`/`_annotations` (migration 0062,
  `UNIQUE(tier,item_id,pr_number)` dedupe; CRUD `db/crud/repo_pulse.py`).
  Cursor (`cursor.json`, gh-format mergedAt watermark) advances monotonically
  ONLY on recorded ok. Proposals surface in the charter injection block
  (≥ `inject_confidence_floor`, cap 3, confirm-hint) and resolve via
  `session_ledger_update` → next reconcile sweep — or via the dashboard
  Sessions tab cockpit (PR-4b: per-session charter/ledger/waypoints/pulse
  detail at `/api/genesis/cc-sessions/<id>/charter`, confirm/reject POST
  with hint-identical semantics; the waypoints.jsonl spine gets its first
  reader here); confirmed/(confirmed+rejected) is the fuzzy precision
  metric. Levers:
  settings domain `repo_pulse` (off|propose_only|live, default live — the
  lever gates only the reversible exact absorb; invalid degrades to
  propose_only). Retention 45d via `scripts/prune_repo_pulse.py`
  (disk-hygiene). Telemetry: `call_site_last_run` row `repo_pulse` (not a
  critical site — failed runs self-heal by re-covering their window).
- **Undisposed-ledger escalation (2026-09-06)**: repo-pulse above CLOSES a
  ledger row whose work landed in a cited PR; this is the other half — the row
  whose work never landed and whose session died. A `session_ledger` row is
  rendered by its OWN session's injection and by nothing else, so a dead
  session's open rows become unreachable by every process and person.
  `session_awareness/ledger_escalation.py` (learning scheduler, hourly at :17 —
  it MUTATES, so not the read-and-alert awareness band) escalates a row
  untouched ≥ `stale_days` whose owning session has been quiet ≥ `quiet_days`
  (`~/.genesis/sessions/<sid>/last_prompt_time`, content preferred over mtime so
  a backup restore cannot make every dead session look live) into a
  `user_input_needed` follow-up. BOTH thresholds are load-bearing: a stale row
  in a LIVE session is that session's to dispose. Reverse sync completes the
  follow-up once the row reaches a terminal status. The link is the follow-up's
  `dedup_key` (`session_awareness/ledger_escalation_link.py`, whose formula the
  two import-free hooks inline under a parity test) — this sweep is the WRITER
  its GROUNDWORK note named. Levers: settings domain `ledger_escalation` + env
  `GENESIS_LEDGER_ESCALATION_DISABLED`; `escalate_added_by` is a provenance
  allow-list, `foreground` + `relayed` (the owner's request written by a
  dispatched session) by default, so the ambient extractor's PROPOSALS
  cannot ask the owner to dispose of something nobody committed to.
  **Trap: it must never write `session_ledger`** — an evidence write would bump
  `updated_at` and read as a disposition the owner never made, i.e. the sweep
  answering its own question. **Do not touch blind: `ledger_escalation` is
  deliberately ABSENT from the morning report.** Follow-up content reproduces
  ledger row text verbatim, and real rows on a live install have carried
  plaintext credentials a session pasted in; the morning report renders
  `content[:200]` into Telegram. Wiring this source to any egress surface needs
  a redaction pass first. Follow-ups ship `domain=None` (unclassified) because
  the sweep cannot tell a dropped user errand from a stale internal dev item —
  both shapes are really in the ledger.

- **Zero-drop stranded-work detector** — **LIVE (findings store + sweep)**. The
  reconciler behind the zero-drop rule: "what work has fallen through the
  cracks?" is answered by ENUMERATION, never by a session that remembers.
  Spawned beside the repo-pulse worker at SessionStart boundaries (never
  clear; `GENESIS_ZERO_DROP_DISABLED=1` suppresses THAT spawn only — a
  per-process variable cannot be a system-wide off switch, and one honoured on
  every trigger would stop the heartbeat while the health manifest, unable to
  read another process's env, went on expecting it: a permanent false overdue
  alarm. Config `enabled: false` / `mode: off` is the real kill switch, and it
  is what `_subsystem_enabled` reads) and once a day by
  `disk_hygiene.sh` as the wall-clock floor, `scripts/zero_drop_worker.py`
  detaches into `session_awareness/zero_drop_worker.py` (run record in
  `session_awareness/zero_drop_runrecord.py`; DB-lock retry/evidence and the
  heartbeat in `session_awareness/zero_drop_lock.py`; reaper-archive
  recognition in `session_awareness/zero_drop_reaper.py`; the alert writers in
  `session_awareness/zero_drop_alerts.py`): GLOBAL flock + 60-min
  silent debounce under `~/.genesis/zero_drop/`. It is a SIBLING of the pulse
  worker, deliberately not a lane inside it — the pulse holds ledger-absorb
  authority, and a detector must not live in a process that can rewrite what it
  observes. Its never-do list is a requirement: no push, fetch, PR open/close,
  branch delete, unclaim, or write to ledger/follow-ups/tasks.
  Sweep (`zero_drop_git.py`, read-only, injectable runner): ONE `for-each-ref`
  with `%(ahead-behind:<base>)` (base read locally from
  `refs/remotes/origin/HEAD`, validated with `is_safe_base_ref` and falling
  back with a DISTINCT note — `%` and parens are LEGAL in a ref name, and an
  unsafe base that reached the formatter froze the branch leg on every sweep
  with no note at all), live `ls-remote`
  for remote presence (never the fetch-stale remote mirror — class is part of
  identity), the full `--state all` PR history (`repo_pulse_gh.list_all_prs`),
  and `git status --porcelain -z` per worktree (`-z` because the default
  porcelain C-quotes exactly the paths most likely to be somebody's untracked
  work). MEASURED 2026-09-05: 209 refs + 1651 PRs + 161 worktrees in ~14s.
  `_refuse_empty` distinguishes the two rc=0 empties, which mean opposite
  things: NO BYTES is a true empty set (an unborn repo, a cleared remote —
  MEASURED 2026-09-13 on git 2.43 as exactly 0 bytes, since `--exit-code` is
  the optional flag that would make it an error), while output that PARSED to
  nothing is a format change and freezes the class. Refusing both froze the
  branch classes forever on a condition that never changes. `list_worktrees`
  refuses either way, on its own reasoning: the main worktree is always
  listed, so nothing parsed is always unreadable. All three enumerators now
  COUNT lines they cannot read (ls-remote was the last to silently drop them,
  so a partial parse read as a complete listing), and both subprocess runners
  scrub git's repo-discovery environment — `GIT_DIR` and friends OVERRIDE
  `-C`, so an inherited one would point the sweep at another repository, which
  since the empty-set change reads as "no branches" and resolves the lot.
  Classification (`zero_drop.py`, pure): this repo squash-merges, so every
  merged branch reads permanently ahead — a naive ahead-count query was ~12%
  precise (145 candidates, ~18 real). A head-ref-NAME PR join is what recovers
  precision, but it is evidence about the PIPELINE, never proof the work
  landed: verdicts are ordered by EVIDENCE STRENGTH, and a name never outranks
  a SHA. (1) `headRefOid == tip` — the PR merged exactly this commit, MEASURED
  2026-09-06 for 119 of 123 merged-covered branches. (2) ancestry — the tip is
  reachable from the merged head (`is_ancestor`, local, three-valued: a missing
  object is UNANSWERABLE, never False). (3) push state from `ls-remote`'s SHA —
  matched by NAME first and, when that misses, against the set of remote head
  SHAs, because a branch renamed locally (or a `pr<N>` review checkout) has its
  tip on the server under another ref name and reading it as ABSENT assigned
  `unpushed_branch`, i.e. "these commits exist only here", which was false —
  MEASURED 2026-09-12: 2 of 251 local branches, both verified against the
  remote by name;
  tip == remote tip means nothing here is local-only, whatever the PRs say;
  tip diverged (and not merely behind, merges excluded) means local-only
  commits are PROVEN and NO PR on that ref can cover them. (4) the `mergedAt` /
  `closedAt` time guards, demoted to confirming a tip already known pushed.
  (5) the name join itself — indexing only, scoped to head refs in THIS repo so
  a fork PR cannot cover a same-named local branch. PR history is indexed BOTH
  ways (`PrIndex.by_name` + `.by_head_sha`, union via `for_branch`, name rows
  leading): a name-ONLY lookup gated tier 1 behind tier 5, so a branch renamed
  or checked out locally under another name matched no historical `headRefName`
  and its exact-SHA evidence never reached the classifier. MEASURED 2026-09-12
  over 251 refs / 1775 PRs: 4 of 26 `flagged_no_pr` rows (15%) were that blind
  spot, each a local branch at the exact head of a real PR (1 open, 2 merged, 1
  closed). An exact head SHA also stands in for push state on an OPEN PR — the
  commit is demonstrably on the server — which is the only form of coverage a
  renamed branch can have. Unresolvable coverage is
  FLAGGED with the resolving command (`refs/pull/<n>/head`), never suppressed;
  an unresolvable PUSH state is HELD (neither flagged nor resolved). MEASURED
  2026-09-06 on 217 refs: the older name-join-as-proof suppressed 5 branches
  holding commits that exist on no remote — 4 behind CLOSED PRs, 1 behind an
  OPEN one. No prefix denylists by design — a backup branch is ACKED with a
  reason instead, leaving a record rather than an invisible rule. Age gates:
  12h on the branch tip, 6h on the newest DIRTY FILE (not the tip — an old tip
  with a fresh edit is somebody typing). Every gate that HOLDS or DEBOUNCES
  rejects an implausibly FUTURE timestamp first (`not_future`,
  `FUTURE_SKEW_TOLERANCE` 5m): git accepts a future commit date and a restored
  snapshot yields future mtimes, and a gate asking "is this newer than the
  cutoff" then answers yes forever, holding the item off the board until wall
  time catches up. A future value is read exactly like an UNPARSEABLE one, so it
  is judged on its merits (which FLAGS) rather than excused; `_within_minutes`
  and `_freshness` take the same guard, the latter because a negative age is
  never `> STALE_AFTER_S` and so announced a wedged board as FRESH. The three
  comparisons that fail toward flagging are deliberately untouched. Classes follow the COMMITS, not the
  name: `unpushed_branch` (commits on no remote) | `pushed_no_pr` (safe, but in
  no pipeline) | `dirty_worktree` (a detached worktree keys on
  `@detached:<path>`, which no ref name can collide with; one branch checked
  out in SEVERAL worktrees at once — `git worktree add --force` — takes a
  `<branch>:<sha256(path)>` discriminator behind the same forbidden ':' (a
  DIGEST, not the path: a path may hold a newline, and a raw one would route the
  identity into the control-character quarantine, which lands in neither
  `present` nor `held` and so RESOLVES a live finding — the readable path is
  carried separately as `worktree_path`), stamped as
  `branch_duplicated` by `list_worktrees` over the WHOLE listing so the worker's
  hold path and the classifier cannot disagree about a key; CONDITIONAL because
  the identity is the ack key and an unconditional suffix would expire every ack
  ever written, MEASURED 2026-09-12: 0 of 165 worktrees duplicated here; an identity that
  cannot round-trip safely — a path with a control character, or a BRANCH name
  carrying a bidi/zero-width character, which check-ref-format PERMITS — is
  DERIVED as `@opaque:<sha256>` rather than refused, and counted as the META
  `opaque_identities`. Refusing it put the worktree in neither `present` nor
  `held`, so `apply_sweep` resolved the uncommitted work it named; refusal is
  only right when the alternative is a key that lies, and a digest is neither.)
  A PRUNABLE worktree is HELD, not resolved: `prunable` means git could not
  find the directory, which is UNREACHABLE and not necessarily gone — an
  unmounted volume gives the byte-identical `gitdir file points to non-existent
  location`, and the code already HELD the sibling condition (a failing `status`
  call), so one unreachable path was held and the other resolved. Cost named
  rather than hidden: a genuinely deleted worktree's row now needs an ack to
  clear (a confirm-by-repetition refinement is filed, not built). Both branch
  probe loops share the worktree leg's derived WALL-CLOCK deadline — a probe
  COUNT cap bounds calls, not time, and the flock is held throughout while every
  loser exits `lock_busy` silently.
  Store: `zero_drop_findings` (migration 20260905215957, mirrored in
  `_tables.py`; CRUD `db/crud/zero_drop.py`). Identity is `UNIQUE(class,
  branch)` — never the SHA, which would fork the row on every commit and
  disarm escalation. Lifecycle: present ⇒ `consecutive_runs`++ and escalate
  ONCE at `escalation_k` (visibility only); absent ⇒ resolved; re-present ⇒ a
  NEW episode (count restarts, `reopen_count`++). An ack is SHA-keyed
  (`acked_tip_sha`) and expires the moment the branch moves.
  Absence from a sweep means THREE different things and only one of them is
  "gone": an age gate filtered it, a PR verdict covered it, or it genuinely
  went away. The first is HELD — neither present nor absent, left exactly as
  it is — because conflating them destroyed real state (MEASURED: one edit
  inside an acknowledged worktree pushed it under the 6h gate for a single
  sweep, resolving the row and discarding an acknowledgement the branch had
  never invalidated). Unreadable worktrees are held the same way, per ITEM:
  one bad worktree must not blind all 161.
  **A degraded leg FREEZES its classes** — a failed/capped listing skips
  reconciliation for that class entirely rather than resolving branches it
  never looked at, and a degraded run is not a counted run. Per-leg stage
  counts (namespaced — the legs share key names) go to `last_run.json` so
  every suppression adds up to its denominator, and every published count
  carries the coverage line naming which classes that run actually swept.
  A FAILED sweep replaces the run record too (`_write_failure_record`, under
  the same flock): the record is written at ONE place, the last statement, so
  a raise used to leave the previous record intact — and when the cause was
  IN that record (a timezone-naive `computed_at`, which parses and then raises
  TypeError on the aware subtraction) every later sweep died at the same line
  and wrote nothing, freezing the board until someone deleted the file by
  hand. The failure record carries `degraded` (so `blind` reads True) and no
  MEASUREMENT-shaped keys — but it DOES carry `coverage`/`frozen_classes`,
  because omitting them is not neutral: the status tool reads
  `frozen_classes or []`, so an omission renders as a positive claim that
  nothing is frozen at the moment everything is. A `failed` prior debounces on
  a short floor (`FAILED_RETRY_FLOOR_MINUTES`) rather than the full interval —
  exempting it entirely was worse than the behaviour it replaced, since the
  uncaught raise (an unreadable DB) happens AFTER both expensive legs run.
  Each class reconciles in its own transaction, opened with `BEGIN IMMEDIATE`
  and rolled back whole on failure, so a class that raises mid-DML cannot
  leave partial writes for the next commit on the connection to flush while
  the record reports that class as not applied. IMMEDIATE, not a deferred
  SAVEPOINT: the class reads its prior rows and then writes, and a deferred
  transaction's upgrade loses AT ONCE while the server is writing (SQLITE_BUSY,
  or SQLITE_BUSY_SNAPSHOT once it has committed; no busy handler either way,
  so only elapsed time separates this from a long-held writer). MEASURED
  2026-11-07: 0 ms to the error; 24-33 runs per class frozen on "database is
  locked", all 86 class tracebacks at a write after the read. Taking the
  writer slot first makes the server's write wait instead (measured hold for
  a 421-row class: median 87 ms, max 151 ms, against the 5 s busy_timeout; it
  grows roughly linearly with rows). A class or the blindness alert that
  still loses the lock is retried whole (3 attempts, the connection layer's
  delays); each lost attempt is logged with its SQLite error name and timing,
  `applied[cls].lock_retries` records retries that succeeded, and a unit that
  gives up writes a lock-holder snapshot (`db/lock_holders.py`) and records
  its `writer_pids` under `lock_evidence` in `last_run.json` (never in
  `degraded`, whose text feeds the blindness alert's hash). The blindness
  alert's own losses are a different cause: single-statement writes DO wait
  out busy_timeout, so a loss there means a writer held the slot past 5 s.
  A class whose rollback itself fails leaves the connection in
  a transaction; the worker then discards that connection, skips the classes
  not yet reconciled, and finishes the run on a fresh one.
  Untrusted text reaching a MODEL: a branch identity is the ack key and is
  emitted VERBATIM, paired with a neutralised `branch_display` and an
  `identity_unrenderable` flag. `check-ref-format` bans control characters but
  says nothing about the Cf category — MEASURED 2026-09-13 on git 2.43, a
  branch name containing U+202E/U+200B/U+2066 is LEGAL — so the older
  structural argument for emitting the key bare was false in the one direction
  that mattered; neutralising the key itself would merge two identities.
  Surfaces: `zero_drop_status` (read-only, in the reflection allowlist —
  findings + counts + the detector's own freshness, because a stale board's
  zero is unverified rather than clean) and `zero_drop_ack(class_, branch,
  reason)`.
  **The ACCOUNTING VIEW widens that answer past git without a second store**:
  `session_awareness/zero_drop_view.py::build_view` DERIVES five parts on
  demand — gaps (delegated whole to `_impl_zero_drop_status`, so the
  neutralisation rules cannot drift), the open-PR pipeline (repo-pulse cache,
  its `computed_at` age ALWAYS rendered and its count WITHHELD past the TTL —
  a dead worker's snapshot presented as a number is the same false-clean one
  layer out), store counts (stranded work, ledger, follow-ups), owner-pending,
  and a roadmap naming what the board does NOT cover. Every count carries its
  denominator, each part degrades INDEPENDENTLY (an unreadable store cannot
  blank the readable ones), and a source past its freshness bound — or one that
  cannot say WHICH repository it counted — WITHHOLDS its count rather than
  rendering an unattributable or stale one; the same false-clean rule the
  detector applies to itself, one layer out. Every figure describing one store
  comes from ONE read of it, so two sections of a board cannot disagree about
  the same population (`follow_ups.get_lane_counts` returns per-status
  actionable counts and the deferred remainder together; the remainder is a
  COMPLEMENT, so a `kind` added later is absorbed rather than dropped). The same
  withholding rule reaches one axis further out, into the TAB's own TRANSPORT:
  when a refresh starts failing after a board has loaded, the header badge drops
  its number for a named warning rather than presenting the last board as
  current, and it names every fault that holds at once instead of ranking them,
  so fixing one does not hide the next. The predicate is the outstanding FAULT —
  the last completed attempt failed and a board had loaded before it — never the
  transport's current phase, which returns to "refreshing" for the duration of
  every retry. Both accounting surfaces
  (`GET /api/genesis/zero-drop` + the Zero-Drop tab, and the morning report's
  Ground-Truth line) call that one assembler so they cannot disagree; the
  morning-report line is COUNTS ONLY, never a branch name, because that
  section's freedom from redaction work is exactly what its integers-only
  discipline buys. `session_charters.ledger_counts_all` is the first
  cross-session ledger count anywhere — a SUPERSET of the population
  `ledger_escalation` acts on, which filters further by provenance.

  The ack is the ONLY suppression path by design — there are no
  prefix denylists — so it ships with the detector rather than after it.
  Levers: settings domain `zero_drop` (off|observe|alert, default OBSERVE;
  invalid degrades to observe, never a silent off — a dead detector answers
  with a stale, confident zero). `alert` maintains ONE superseding observation
  (follow-up-watchdog shape, created BEFORE the supersede so a failed write
  cannot leave the board empty), auto-resolved when it comes clean; it is not
  the default yet because `infrastructure_alert`'s 3-day TTL re-mints a stable
  board's alert until episode-scoped dedup lands.
  **Blindness has its own alarm, raised in every running mode**: a dead
  detector is caught by the heartbeat, but a LIVE one with a permanently
  failing leg (an expired `gh` token) keeps pulsing and keeps the board
  frozen, so every health surface reads green while nothing new is ever
  detected. That is the same stale, confident zero reached through the door
  nobody guards.
  Retention 45d RESOLVED-ONLY via `scripts/prune_zero_drop.py`
  (disk-hygiene) — pruning an acked row would silently un-suppress it.
  Telemetry: durable `events` heartbeat, subsystem `zero_drop`, registered in
  `HEARTBEAT_EXPECTED` (3600s/48h — hourly on an active box, daily floor on an
  idle one), in `_NO_BOOT_PULSE_SUBSYSTEMS` (a detached worker emits no
  bootstrap pulse), in the `subsystem_stale` watch tuple (which is hardcoded,
  NOT derived from `HEARTBEAT_EXPECTED` — registering only the former gives a
  display row and no alarm) and in `_subsystem_enabled` (so turning the
  detector off does not buy a permanent alarm).

## 10. Learning & evaluation

Self-improvement loops and the instrumentation that keeps them honest.

```yaml subsystem-map
entry: learning-evaluation
modules: [learning, eval, experimentation, feedback, calibration, ledger, transcript_analytics]
verified: a07abcd 2026-12-26
```

- **eval/ego_runtime**: opt-in canonical proposal-operation probes using fresh
  two-table SQLite fixtures, real resolution/revocation/revision/claim helpers,
  independent committed-state reads and claim-gated artifact checks. Nine fixed
  cases cross continuous and clean-reopen modes. No approval simulator, model or
  candidate runtime runs; runtime comparison runners remain unbuilt. See
  `docs/reference/ego-runtime-offline.md`.
  This verification refresh covers the probe slice, not a new audit of the
  whole learning/evaluation entry.
- Verification refresh is limited to the sampled qualification-runner behavior
  below; other learning and evaluation evidence retains its dated basis.
- **learning/skills/usage.py**: skill-usage telemetry (issue #3197), read-only
  glue over Claude Code transcripts and `cc_sessions.skill_tags`. Per skill:
  tool loads, slash loads, SKILL.md reads (not counted in a session that edits
  that file), skill-injection nudges, dispatched injections, agent-frontmatter
  preloads and nudge-to-use conversion, with a state (active / zombie / dead /
  not_nudgeable). The state counts only CHOSEN uses (loads, slash loads,
  reads); injections and preloads are configured deliveries, shown as columns
  and never deciding it (owner ruling, 2026-10-20). Every
  transcript count is split interactive (`entrypoint: cli`) vs headless, since
  headless dispatch, SDK and test runs outnumber interactive sessions many times.
  Exposed as the `skill_usage_status` health MCP tool (single-flight, progress
  per file) and `python -m genesis.learning.skills.usage`. A zero means none
  found in the scanned sessions; the window and denominators are in the output.
  It parses transcripts itself; `transcript_analytics/extract.py` also reads
  `Skill` tool_use records, so once that library's storage ships this report
  should become a query over it rather than a second parser.

- **transcript_analytics/**: optional local transcript analytics library. It
  extracts physical records, preserves unresolved identity and usage, and
  applies the shared credential scrubber to structured content. Schema5 records
  distinguish executor identity from delegation evidence. This development
  candidate adds the parser, durable per-source records, audited historical
  readers and live query views. Readers capture immutable source selections;
  tool blocks remain distinct, and uncertain result or delegation matches stay
  unresolved. This CLI candidate exposes opt-in capped collection, status, live
  SQL, disposable cache building and independent live/cache verification. The
  canonical configuration defaults off and accepts the existing private overlay;
  default paths follow the canonical runtime homes while explicit paths win.
  Timer ingest defers a missing default projects directory only after
  confirming an absent or empty store under the writer lock.
  Status reads confined snapshot metadata and reports individual source stat or
  fingerprint errors while continuing; bounded SQL previews and streaming CSV
  preserve full query counts without retaining every result row in Python.
  Source evidence validates the selected original block's ID/hash and reports
  ambiguous reused IDs without choosing an owner. Its regular-file reader bounds
  physical records at 1 MiB, withholds oversized/recursive context and reports
  oversized targets unavailable while retaining search rows and original files.
  Applicable result envelopes retain their hash eligibility and are scrubbed.
  Install and bootstrap render an hourly user timer. Persistent opt-in and
  importable DuckDB and PyArrow are required to arm it. The shell and service
  must resolve the same source and store paths. A timer already armed
  can retry after a transient config error because each tick checks config
  before reading transcripts. The opportunity-scan skill uses the local CLI
  for on-demand analysis. Additional backup and recovery integration remains
  independent of collection and search.
  Unknown historical content is excluded from content metrics. Views version 24
  preserves missing call/result hashes as unknown and admits ownership from the
  same evidence used by supported status and delegation; absent envelopes remain
  distinct. Duplicate orphan results retain scrub-failure evidence. Query manifests
  identify the views version. Historical actors without identities cannot form
  lineage nodes. Paired-result IDs remain searchable raw evidence but do not
  prove or contradict lineage: their independent result context was not retained.
  Independent companion evidence and scoped unpaired results remain eligible;
  paired-only associations stay unresolved and excluded from confirmed coverage.
  Ingestion keeps one captured
  canonical root, rejects malformed persisted root bindings and isolates source
  stat failures. Transcript and sidecar-fingerprint reads admit regular descriptors
  without blocking; fingerprint metadata is limited to 1 MiB. The extractor's
  independent sidecar reopen remains outside adversarial-concurrency guarantees;
  parser signatures and historical formats are unchanged.
  It does not describe a deployed capability.
  Hook names are limited to literal command targets and option-free supported
  interpreter operands; ambiguous commands report `<unknown>` while preserving
  their scrubbed command. Invalid negative durations/counts and reversed call
  timestamps remain unknown; signed exit codes remain signed. Both model-refusal
  subtypes retain selected scrubbed diagnostics. Recursive JSON is treated as a
  malformed record, and chronology is evaluated against the captured byte limit,
  including an incomplete suffix in its fingerprint. Dependent query views must
  preserve those unknown-duration semantics when deriving fallback latency.

- **The graders are TOLD the response status; they must never infer it.** The
  triage/outcome/delta graders each judge an `InteractionSummary`, and the
  summarizer (`learning/triage/summarizer.py`) sizes `response_text` for them.
  If it hands over a bare prefix, a response that stops mid-word is
  indistinguishable from one the model abandoned — and the resulting verdict is
  written to permanent record via `observation_writer` (tagged
  `source_subsystem=reflection`, alongside the other self-observation sources).
  So: `_MAX_RESPONSE_TEXT` is a SAFETY VALVE sized above real traffic, not a
  working limit; anything elided is elided from the MIDDLE with an explicit
  marker and the ENDING preserved, because the ending is what "did generation
  finish" is judged from.
- **A note about the response is emitted only on a POSITIVE signal.** The first
  fix here asserted the opposite of `CCOutput.bg_truncated` as fact
  ("COMPLETE — the model finished normally") and told the grader not to disagree.
  That flag is one stderr substring match (`cc/invoker.py` `_stderr_bg_truncated`) whose producer
  documents the match as version-drift tolerant, and a hand-built `CCOutput`
  (e.g. `mail/monitor.py`) simply defaults it — so its `False` means "that
  substring was absent", never "the model finished normally". Restating it as a
  fact was the original defect with its sign flipped. `learning/response_context.py`
  is now the single place that decides what the graders are told: silence by
  default, a narrow note when the runtime really did kill background work, and a
  note about elision driven by the character count the summarizer REPORTS. Both
  signals travel out-of-band, on `InteractionSummary`. Deriving either one by
  searching `response_text` puts the response in charge of the prompt's factual
  claims about it — a debrief that describes this mechanism, or an inbox item
  echoing a prompt back, would manufacture a pipeline-status claim that is
  simply false. For the same reason the elision marker states only how many
  characters were removed and makes no claim about whether the model stopped
  early; that is the question the grader is there to answer. The same rule now
  covers `tool_calls`: names come from the runtime's own `tool_use` events
  (`CCOutput.tools_used`) when the invocation streamed, and the prompt says so.
  `conversation.py` also uses the NON-streaming `run()`, where no such events
  exist, so the text-scraping fallback stays — but a scraped list is presented
  as "tool names found in the response text", never as tools that ran, because
  the regex cannot tell a tool that ran from one the reply merely discussed.
  KNOWN AND ACCEPTED, with both consumers named: `prefilter.should_skip` still
  counts a scraped name, so a reply that only mentions tools can buy itself a
  grading pass; and `pipeline.py`'s `session_tools_count` carries that count
  into a stored procedure's `extraction_context`. Neither is a decision gate the
  wrong way — `should_skip` can only cause MORE grading, never less, and
  tightening it would skip real tool use on every non-streaming path. It also fences `response_text`, which is
  unbounded untrusted content sitting next to authoritative lines — though the
  fence delimiters are fixed literals, so a response containing them can still
  break out; closing that is tracked separately. The three-state
  `CCOutput.tools_used` (None = nothing watched, () = watched and saw none) is
  what keeps "no report" from rendering as the finding "none".
- **The REQUEST is sized the same way as the reply, by the same function.**
  `_MAX_USER_TEXT` was 500 and was a working limit, not a valve: MEASURED on
  this install, 222 of 1481 inbound messages (15.0%) exceeded it, the longest
  5,924 characters, and `inbox`/`mail` pass whole-file and joined-subject
  content that no messaging limit bounds. Each one reached `DeltaAssessor` —
  the grader comparing what was asked against what was delivered — as a bare
  prefix with nothing saying so, which reads as an underspecified request.
  `summarizer._fit` is now one mechanism serving both texts, and
  `user_text_elided_chars` carries the request's count out-of-band exactly as
  the response's does.

- **learning/** is the de-facto cron host: `rt._learning_scheduler` registers
  ~20+ jobs well beyond learning (recovery orchestrator, reapers, email-gate
  drain, retention sweeps, plus the eval/feedback jobs below). CronTrigger
  discipline is load-bearing here. Loops that actually run: procedural
  extraction (extract → judge → promote hourly, novelty + contradiction gates),
  weekly skill evolution, daily triage calibration. The **triage pipeline**
  (`learning/pipeline.py`) is wired into Genesis's own conversation loop
  (Telegram, dashboard) rather than terminal Claude Code sessions; its
  `retrospective_triage` job and downstream tables (`retrospective` /
  `cc_debrief` observations, `speculative_claims`, `behavioral_corrections`,
  `capability_gaps`) produce rows only when Genesis-hosted turns run (on a
  terminal-only install, `retrospective_triage` has not run since 2026-05-08
  and those stores hold 0 rows).
  Weekly skill evolution is **propose-only** (autonomous auto-apply retired
  2026-08-01, #1276): it STAGES every SKILL.md edit (MINOR and larger) as a
  `skill_proposal` observation for human/CC review and never writes a skill
  file — no proposal is ever blocked or auto-applied. Under propose-only NO
  cognitive-file-modification ledger pre-image is created (the apply/resolve
  path that would record one is a deferred follow-up). Two ADVISORY signals ride
  the staged proposal for the reviewer, and neither gates staging: a deterministic
  validator suite (`skills/validator.py` — structure, trigger coverage,
  testability/vague-language, size, examples, and MINOR-content consistency; any
  hard failure un-passes it) whose outcome is recorded as a `validated` flag
  (for MINOR it reflects that suite; for MODERATE+ an LLM apply-recommendation)
  plus `validation_detail` on failure; and, WHEN ENABLED (gate on, router +
  baseline available), a shadow
  **skill-edit Critic** (`skills/skill_edit_critic.py` +
  `eval/rubrics/skill_edit_regression.py`) that screens for self-modification
  pathologies via the `judge` call site and logs a `skill_evolution_gate`
  verdict (WS1 shadow). The validator suite above is live (advisory); only the
  `autonomy_level` param is retained as (currently unread) groundwork for the
  future WS1 `enforce` mode. A complementary **held-out replay
  gate** (`eval/skill_replay/`, tool `skill_replay_run`) goes further — it
  REPLAYS a frozen per-skill golden suite (`~/.genesis/eval/skill_golden/`,
  authored via `eval/skill_golden_set.py`) against OLD vs NEW content in
  bare-Claude isolation and logs a recommend-only zero-regression verdict
  (`skill_replay_verdict` observations); also shadow, out-of-band, mutates
  nothing. Levers: `skill_evolution_gate` settings domain (off|shadow for the
  Critic + a `replay` off|shadow sub-config) + `GENESIS_SKILL_EVOLUTION_GATE_OFF`.
  `tool_discovery.py` static maps are deprecated (GROUNDWORK
  provider-migration) — use ProviderRegistry.
- **The whole-session lesson builder** (Stream 1 of
  `memory/extraction_job.run_extraction_cycle`, plus its `procedure_rebuild`
  drain) adds at most 7 new lessons per source session in any rolling 24 hours,
  counted by `procedural_memory.created_session_id`. That column is written once,
  at insert, so a refine that rewrites `source` cannot reopen a slot. Lever: the
  `lesson_builder` settings domain (`off | shadow | live`, shipped `live`; an
  unreadable base or overlay reads as `shadow`). In shadow the builder runs its
  real model call and checks, stores nothing, and appends each would-be lesson
  to `~/.genesis/output/lesson_builder_shadow.jsonl`. That file is also the
  shadow cap's count, so it rotates by time (the two files always hold the
  window) and drops a lesson that repeats one already recorded for the session.
  Queued rebuilds wait, unspent, until the mode is live; the drain scans past
  capped sessions, so they never starve an eligible one. A second key,
  `segment: whole | shadow | incremental` (shipped `shadow`), is the first half
  of judging only what is new (#4807): `cc_sessions.lesson_built_through` holds
  the `tool_use_id` of the last tool entry judged, and
  `learning/procedural/build_segment.select_part` cuts the spine after it (by
  position, since result timestamps are not monotonic; the spine parser keeps a
  replayed call once, so ids are unique), leaving for later everything from an
  unanswered call after the last user turn (parallel results can arrive out of
  order) and fitting the rest to the judge's budget. The marker is read before
  the parse and is the compare-and-set's expected value, and a reset whose old
  id is still in the file holds, so an older or partial parse never moves it
  back. In
  shadow the whole session is still built; one `Lesson segment [shadow]` log
  line per built session says what the new part would do, and the marker moves
  by compare-and-set when the builder ran and the cap allowed. `incremental`
  (#4813, needs `mode: live`, else it runs as shadow) replaces the whole build:
  `_judge_from_marker` (in `learning/procedural/incremental.py`, which the
  extraction cycle and the drain call into) judges up to 4 parts per pass from the marker in the cycle, and in the drain
  up to 4 parts but at most 1 builder call per queued item (the drain runs before memory extraction, so its worst case
  stays a batch of 20 single builder calls), each with up to 20
  earlier tool turns shown for reference only and the session origin from the
  whole spine, a timeout per part, and a compare-and-set after each. A
  `candidates` flag triggers every part of its request. Entries left over
  (budget, spent cap, failed build, a marker another writer moved) queue one
  `procedure_rebuild` item per session that says only "continue from the
  marker". A call left waiting for its result is judged when the result comes:
  with a message, by the next cycle; alone, the empty-message branch queues the
  drain when that result made an entry after the marker ready (a hook or
  system line queues nothing), and the drain never re-queues a call still
  waiting. A request merged into an
  item a drain already claimed is queued again. The drain reads every
  such item by the current mode (incremental judges from the marker, whole or
  shadow rebuilds the whole session), claims it atomically, retries a failure up
  to 8 attempts and then raises `procedure_extraction_lost`. Each lesson built
  from a part also logs its grounding against the part alone, to measure
  lessons built from the context turns.
- **Learned-rules capture** (`learning/corrections.py`, router site
  `correction_classify`): after each memory-extraction cycle saves its
  watermarks, one background call judges the owner-typed turns of foreground
  Claude Code sessions newly read that cycle (last 7 days, newest 40), each with
  the Genesis turn before it. Code keeps a result only if its quote is the
  owner's verbatim words in that turn and in no Genesis or context message
  before it (the delta and up to 200 earlier messages; compaction summaries
  excluded; light markdown stripped), and the rule survives credential
  redaction. A restatement adds evidence;
  `global`/`dev` rules at confidence 0.7 or more that the owner's steering does
  not already state are stored under `max_new_per_day`. Results that would relax
  a gate, rest on quoted material (a blockquote or fenced block counts; stored
  `external_untrusted`), have a quote under 3 words or sharing no word with the
  rule (non-Latin quotes exempt), are project rulings, low-confidence, over the
  cap or restate an owner file go to Genesis memory (tag `owner_correction` plus
  the reason). Nothing renders into sessions yet; lever `learned_rules`.
- **Learned-rules capture, Genesis chat** (`cc/conversation.py`
  `_capture_owner_turn`, `corrections.spawn_chat_capture`): each owner turn on an
  owner-attended channel goes to the same capture as `genesis_chat`, in a
  background task started before the Claude Code call, so a timeout or error
  still captures. Telegram: only the owner's own messages (the first
  `TELEGRAM_ALLOWED_USERS` id, never a forward), keyed by chat + message id;
  context is the Genesis message replied to (its text read from the update; the
  voice transcript echo is not Genesis text), else the last Genesis reply, and
  the quote check covers the 200 `telegram_messages` rows in the same thread
  stored before the turn began (the chat lock runs each turn whole, so these are
  the Genesis messages shown before it), each also as Telegram shows it (the
  channel converter's output, HTML rows with tags dropped). Telegram's own
  quote and code-block spans reach capture as Markdown quote and fence blocks,
  so they count as pasted. Terminal: keyed by the Genesis session and a clock reading; context
  and quote check come from the session's last 200 replies, which the loop keeps
  in memory for its 50 most recently active terminal sessions (moved with a
  stale-resume recovery, lost on restart). A terminal turn with no kept reply (a
  session's first turn, or after a restart or reset) is not captured.
  Memories name the Genesis session, no line. The triage pipeline no
  longer writes `STEERING.local.md`; BIS still logs approach-failure corrections.
- **Learned-rules files** (`identity/learned.py`): `render_all` writes each
  scope's active rules to `$GENESIS_HOME/learned/GLOBAL.md` and `DEV.md`
  (atomic, 0600, in shadow too; a symlinked `learned/` is refused) at server
  start and after a capture batch adds a rule or evidence, under a fixed
  header (never grants approval, never waives a gate, loses to owner text); one
  `- rule [source; added; id]` line each, within 3,000 UTF-16 units per scope,
  oldest that do not fit left out of the file with a count notice. The store
  refuses rule text that looks like file structure or a `[x; y; z]` entry.
  `learned_text(scope)` (`identity/learned_read.py`, no database imports)
  returns the file only in `live`, and only a file the renderer could have
  written (its header first, within the 3,000-unit budget), and never raises.
  Every `SystemPromptAssembler` user (Genesis chat over channels, the
  terminal, OpenClaw, private peer conversations), Deep/Strategic reflection
  (`reflection_bridge`) and perception (`IdentityLoader.identity_block`) add
  the global rules right after STEERING. Chat gets them in new conversations
  only: a resumed turn carries no system prompt (`cc/conversation.py`). Direct
  sessions without a prompt of their own read it through
  `cc/session_config._load_identity_block`. At session start
  `scripts/learned_rules_context.py`, its own SessionStart entry with its own
  output budget (never the steering part's room), emits the global rules and
  then the dev rules (sessions in a Genesis checkout); it prints nothing for a
  dispatched session, outside `live`, or when nothing is rendered, and one
  UNKNOWN line when a live file holds text the reader refused or could not
  read. Do not switch the lever to `live` before consolidation and the undo
  page land (#5525).
- **eval/**: J9 = fire-and-forget emit hooks on live cognitive paths (the
  "cannot break production" contract — hooks must never raise) + weekly Sunday
  aggregation (hard 7-day window) + an on-demand batch judge as a surplus
  task. The model gauntlet is weekly but OFF by default (paid inference) and
  NEVER auto-mutates the roster. Eleven snapshot dimensions: the original five
  (memory/system/ego/cognitive/procedure) + cognitive_drift + three
  snapshot-only WS-1 A2 series (approvals gate-throughput, goals scaffold,
  noise/passivity) + `dev_quality` (findings-per-PR by severity, code-audit
  gauge, edit-failure flow; fed by the `pr_review_harvest` job — Sun 06:45
  user-tz, 45 min BEFORE the 07:30 aggregation, deliberately a separate job
  so a gh outage degrades to stale rows instead of silently nulling the
  dimension; the harvester reads INLINE PR comments via
  `gh api pulls/N/comments` — `gh pr view --json reviews,comments` misses
  bot findings) + `misses` (snapshot-only: failed-call rate and the repeat
  share over `tool_call_outcomes`, with `trend_ready`; #4750).
  `run_weekly_aggregation` swallows per-dimension failures
  silently — the registration test in `tests/test_eval/test_j9_eval.py` is
  the guard; keep it in sync when adding a dimension. Resolver-origin
  classification for the approvals series is canonical in
  `db/crud/approval_requests.py classify_resolver` (free-text convention —
  a new `resolved_by` writer must extend the prefix tuples + drift test).
- **eval/bench/** (`genesis eval bench`, WS-1 A3): Genesis-vs-bare-Claude
  paired A/B on real tasks. FOUR A/B-ish surfaces now exist — don't conflate:
  `eval bench` (CC-arm task A/B), `eval benchmark` (provider×dataset table),
  the gauntlet (roster agentic fix-loop), Crucible/Evo (in-process prompt
  A/B). Bench isolation contract: Genesis arm = fresh no-callback CCInvoker +
  genesis-memory MCP env-redirected to a WAL-safe DB snapshot
  (`GENESIS_DB_PATH` + `GENESIS_MEMORY_WRITEBACKS_OFF` — recall is
  read-MOSTLY: without the seam it bumps retrieved_count in shared prod
  Qdrant); bare arm = `--safe-mode` (the only OAuth-compatible CLAUDE.md
  suppression; `--bare` refuses OAuth) + cleanroom CLAUDE_CONFIG_DIR.
  Task set is PRIVATE (`~/.genesis/eval/bench_tasks_v1.jsonl`; loader
  refuses in-repo paths). Judge = `bench_task_success` 1.1.0, UNCALIBRATED
  (every surface stamps `judge_calibrated: false`). Missing or contradicted
  explicitly required deliverables receive an instructed score ceiling of0.5,
  below the unchanged0.6 pass threshold; writing quality stays separate.
  Progress/refusal outcomes retain their task context. This prompt instruction
  is not deterministic semantic enforcement; old-version references require
  fresh review. Skill replay shares the rubric. Every new
  genesis-memory tool must be classified in `eval/bench/arms.py`
  (static-AST forcing test). Don't run across Sun 07:30 (J-9 aggregation).
  **A5 read surface** (WS-1 A5): the persisted paired win-rate is readable via
  `/api/genesis/eval/bench` (a compact result card in the dashboard internals
  tab) and the `bench_status` MCP tool — both aggregate-only (never per-task
  private text), shaped by the shared `eval/bench/surface.py`, filtered on
  `model_profile='bench:genesis'` (the genesis row's `metadata_json.stats` is
  self-contained), and stamped with the uncalibrated-judge + `insufficient_data`
  caveat. A stats-less/all-skip run surfaces flagged, never crashes.
- **eval/qualification journal**: groundwork for the six-part offline
  qualification rebuild. Private append-only evidence with an exclusive writer,
  immutable version-2 campaign manifest funding the full scheduled maximum,
  decimal reservations, provider-scoped generation ownership and receipt-derived billing
  and recovery state. Incremental publication follows durable append; uncertain
  publication stops derived-state reading until reconstruction. Historical
  reading never creates or truncates files; version-1 evidence cannot execute.
  Read-only `study-check`/`study-report` validate a frozen continuation plan and
  select the first eligible historical answer for each logical coordinate,
  regardless of its grade. Original journals supply physical counts and costs;
  unresolved reservations and separately bound raw receipt annotations remain
  visible. Full current admission, exact request/source identity and finite
  remaining allocations are checked without credentials or provider requests.
  This tranche cannot acquire or resume requests and reports an inherited prefix
  without claiming verified study closure. See
  `docs/reference/qualification-lineage.md`.
  The isolated qualification CLI supplies explicit execution and reporting
  callers; it does not schedule automatic execution. Production credentials and
  accounting stores are outside this boundary. See
  `docs/reference/qualification-journal.md`. Offline reference admission also
  binds current policy, source-labelled decisions and whole-corpus feedback
  receipts; all public admission boundaries validate the full current policy
  context, and declared frontier identities cannot grade configured candidate
  families, including bare and gateway model IDs.
  Feedback actors declare their own role and approved model identity; human
  declarations reject machine identity fields. Approval independence includes
  frontier labelers and feedback reviewers. Missing historical actor metadata
  remains a review obligation. Human approval binds the exact corpus and policy;
  receipts do not authenticate
  reviewers or calibrate confidence. See `docs/reference/qualification-references.md`.
  Corpus validation registers rubric/J9/novelty versions and class floors;
  standalone adapters run production relevance and novelty judgments with
  synthetic routers or caller-provided transport. Novelty uses disposable
  full-schema SQLite fixtures and observes the actual rendered candidate IDs.
  The isolated runner supplies execution/reporting orchestration.
  See `docs/reference/qualification-corpus.md`.
  Qualification's pinned transport supplies a caller-provided adapter router
  through the production delegate, a shared one-egress wire guard, response-hook
  durability and exact lexical Decimal GET billing. Frozen gateway `model`,
  optional `backend_model` and `receipt_model` keep namespace-specific exact
  matching; omitted pins retain strict legacy IDs, with no inferred aliases or
  migration of stopped campaigns. Documented selected-route
  metadata is checked on live acceptance and replay; gateway response caching
  is explicitly disabled. Contradictory served identities retain unresolved
  liability, while expense settlement cannot qualify invalid routing evidence.
  Frozen schedule/provider
  mapping and explicit credential identity are required; dedicated mode retains
  its nonreset-key policy, while shared mode requires a separately approved
  operating plan. Any journal incident
  pauses new requests and replay until verified recovery. These checks do not
  admit more than reported or exact limit-minus-spend headroom supports. Local
  client setup precedes durable dispatch; recovery metadata uses the shared JSON
  authority before redaction, and diagnostic formatting cannot interrupt calls.
  External JSON has explicit local byte/depth bounds and a shared forward string
  scanner. Unsafe response/receipt bodies retain opaque error evidence; decoded
  strings stay untrusted through bounded nested JSON redaction. Refusals preserve
  unresolved funding and never resend a completion.
  Credential lending preserves known redaction values while keeping production
  aliases hidden from the SDK, including log calls on SDK threads.
  These checks do not
  establish provider spend bounds or owner approval. This verification refresh covers the qualification slice;
  other learning/evaluation entries retain their previous verification scope.
  See `docs/reference/qualification-transport.md`.
  A gated native first-party DeepSeek profile shares the same bounded controller
  and guarded HTTP lifecycle. Native tariff calculations remain separate from
  legacy provider receipts and cannot supply invoice or promotion authority.
  See `docs/reference/qualification-native.md`.
  Complete offline preflight checks all registered corpus floors, current
  reference policy/approval/source identities and explicit call-site parameters.
  Production rendering determines duplicate questions and selected novelty IDs.
  Historical exports require full Git identifiers and repository-relative paths;
  procedure metadata requires strings or string lists. Independent database
  reads verify committed effects; evidence binds schema creation and table DDL.
  Normalizer source evidence includes builtin tool registries and the shared
  shallow MCP source population; full path/hash rechecks detect membership drift,
  and cached owners must match an uncached scan without cache invalidation.
  Disposable current/promoted replay uses both real stores, checks all original
  procedure columns and verifies new insertion semantics; synthetic classifiers
  isolate novelty wiring. Dedicated serial process only; no execution consent,
  paid eligibility, model quality or promotion follows from this evidence.
  A fresh interpreter follows checkout changes; unchanged checkouts permit
  repeated checks with matching caches.
  The runner recomputes it before credentials. See
  `docs/reference/qualification-preflight.md`.
  Complete admission requires exact source archives in durable private storage
  and separately restored bytes bound by human approval. Original paths remain
  logical provenance identities; archive creation supplies no approval or
  independent-backup claim. Missing retained evidence refuses before rendering.
  The isolated serial CLI supports Flash-only, explicit Pro–Flash or historical MiMo–Flash execution
  under an exact frozen operating plan and a separate local spending assertion.
  Bounded `study-run` uses a separate count-bound consent, fixed nonrelaunchable
  root and one existing physical journal per request. Only the precise closed
  upstream-pool rejection can receive a finite replacement. Both offline study
  readers census the complete owner/sibling population; model errors and
  unresolved expense remain separate. This adds no paid authorization, route
  selection or activation. See `docs/reference/qualification-continuation.md`.
  The paired judge screen freezes the original Flash archive and a 30-case
  sample. A separate four-call probe plan can establish exact gateway identity
  with its own source, price and spending decision. An exact three-probe
  continuation can carry one settled and acknowledged proof from a stopped
  plan. It binds the original evidence and verifies the new owner and child
  journals before screen admission. Receipt waiting is bounded and reads
  generation metadata. Screen requests run serially under a separate decision.
  The per-contract follow-up uses a disjoint holdout, checks that the
  paired baseline can be improved, and carries the original closed screen's
  liabilities forward. Each contract has its own stopping decision and replay
  verifies the eligible dispatch sequence. Interrupted reports retain verified prefixes,
  unresolved liabilities and detached receipt evidence. See
  `docs/reference/qualification-runner.md`.
  An explicit manifest-bound Pro incumbent sample retains complete reference
  admission and full Flash gates. Sampled Pro reports completion separately
  from qualification; execution and detached reporting use the same declared
  paired population and status rules. Exploratory case and reference-class comparisons do
  not treat repeated responses as independent cases or authorize promotion.
  A credential-scoped lock precedes journal writers and credential reads. The
  dedicated-mode pre-dispatch key snapshot must fund the whole selected pending
  population, including effective/member headroom; uncertain evidence stops
  acquisition without resending dispatched coordinates. An explicit version-2
  shared-key policy uses verified experiment receipts and
  pending allocations, without exclusive account snapshots or attributing
  unrelated traffic to the experiment. Mode and fingerprint stay frozen across
  dispatch and GET-only recovery. Observed expenses and
  unresolved liability remain distinct; operating allowances are not guaranteed
  invoice ceilings. Source population/cache checks at admission and completion
  invalidate scoring on detected drift, without a per-request source-integrity
  guarantee. Detached reports score retained snapshots under current admission,
  read no credentials and do not authenticate current external spending consent.
  Unmarked legacy histories retain detailed incomplete reports; malformed sample
  markers are refused during validation.
  No paid quality, promotion or live activation follows from synthetic wiring.
  After source review, the integrated runner passed 1,777 affected tests and a
  complete synthetic 750-case/2,250-request actual-CLI run plus credential-free
  detached report. Independent readback reconciled all 9,001 journal rows and
  531 frozen source/test inputs. Current-main database schema and test controls
  were included in acceptance; the E2E observed no Python network attempts.
  This is synthetic wiring evidence, not real
  model quality, provider billing or deployment. See `docs/reference/qualification-runner.md`.
- **Contained Headlong stock controls**: opt-in developer CI under
  `scripts/ci/headlong_*`, separate from the canonical proposal baseline in
  PR #3590. Pinned upstream modules execute only inside a disposable container,
  with synthetic providers and fixture effects. The intended matrix has nine
  route controls plus eight selected upstream test invocations; actual success
  requires the contained job's report. This supplies no real CLI/model, owner
  policy, initiative, or G/H/B/C runtime-parity result. No production entry point
  is added. See `docs/reference/headlong-offline-controls.md`. This stamp refresh
  covers this developer-evaluation slice, not a new audit of the whole subsystem.
- **Contained native action port**: the same opt-in CI image also qualifies real
  Claude Code through the public Agent SDK against a loopback scripted backend.
  Its MCP tool invokes actual canonical proposal claims and a fixed disposable
  effect. Eleven expected cells and a separate handler-error instrument control
  require native completion plus independent committed-state/artifact checks.
  Integrated success requires the actual contained report. No production provider,
  inference, B/C orchestration or Codex parity is added. See
  `docs/reference/headlong-native-action-port.md`.
- **Contained Headlong reference redaction**: a separate B-only derived source
  preserves controller-issued references through generic card masking while
  retaining other secret rules and rejecting reference loss/boundary conflicts.
  Independently runnable contained controls compare pinned/adapted sanitizers;
  this adds no production provider or native monolith qualification. See
  `docs/reference/headlong-reference-redaction.md`.
- **Native monolith probe**: opt-in contained B1 experiment replaces only the
  pinned monolith invocation, retaining outer context/probe/backoff/wake code.
  Thirteen cases/fifteen wakes/thirteen native sessions plus reader correlations
  require actual state, bytes, run attribution, context and pacing evidence.
  Command cleanup is measured through task-local group-closure records for
  version discovery, setup, appends, wakes, history and correlation readers;
  missing, live or unverifiable scopes cannot pass. Verified container init
  identity and before/after census additionally reject unexpected survivors.
  This stamp refresh covers that developer-evaluation cleanup slice only.
  Integration requires its actual post-review CI report. Tiered memory is off,
  deterministic related context remains on, and only the protected MCP effect is
  exposed; no full runtime, dispatcher or capability parity follows. See
  `docs/reference/headlong-native-monolith.md`.
  The reference-redaction prerequisite retains issued IDs; explicit conflicts
  stop before SDK execution and preserve existing timer/reactive pacing.
  A private shared mechanics inventory describes the same cases without
  replacing their predicates. The reused bridge has closed fixture source
  attribution (`monolith` default or `ego-owned-loop`) on all native records;
  this adds no C loop or new proposal authority.
- **Offline C1 journal state**: `scripts/ci/ego_owned_state.py` reuses Campaign
  for immutable manifest, intake, prepared/bound attempt and observation records.
  External cursor, generated timer ordinals, pacing/retry and related-memory
  pointers replay from that private journal; unresolved attempts stop automatic
  replay. `ego_owned_loop.py` adds a finite contained adapter using the existing
  native bridge and pinned data-only context helpers; it verifies independent
  proposal/effect and retained child evidence before logical commit. A separate
  four-case native smoke requires actual contained results; state tests alone
  do not establish native C success, full workflow/Codex parity or production
  activation. See `docs/reference/ego-owned-loop.md`.
  The shared thirteen-case native corpus and a separate sixty-cell synthetic
  reducer population have their own contained report, exact ID coverage and
  mutation controls. Actual contained evidence is required; real-process crash/
  timing/recovery and final B/C comparison remain separate qualification work.
  A separate instrumented recovery controller declares twelve process-kill and
  seven late-I/O cells, preserving plain-C reopen and existing container-init
  ownership. Actual native process/cleanup evidence is required; its host tests
  establish neither abrupt recovery nor actual clock behavior. Timing and final
  B/C readback remain separate.
  An additional contained actual-clock controller covers timer waits across
  plain-CLI reopen, fixed reactive arrivals, backoff shutdown and exclusive
  writer contention. It requires a genuine during-backoff arrival and retains
  the complete population; injected-clock tests do not qualify those timings.
- **experimentation/**: Crucible A/B + Evo fan-out — on-demand via MCP tools
  only; **recommend-only is the safety invariant** (no autonomous promotion,
  no live-cognition writes; Bonferroni + held-out re-validation).
  `standalone_router.StandaloneLiteLLMRouter` is the ONE offline Router shim
  (calibration + bench both use it — don't add inline copies).
- **feedback/**: the Outcome Bus (`outcome_events`) — **write-path LIVE
  (harvest 8:45/20:45 + the first real-time emits: task executor COMPLETED/
  FAILED, WS-2 P1b); read-path SCHEDULED / NO OUTPUT YET** — the ego-ECE
  calibration consumer (`feedback/calibration.py::compute_ego_calibration`,
  scheduled from `runtime/init/learning.py`) runs twice daily and reads Tier-1
  ground-truth rows via `outcome_events.calibration_pairs(tier=1)`, but writes
  a row to `ego_calibration_snapshots` only once Tier-1 ego outcomes exist;
  because ego rows on the outcome bus are currently Tier 2 or Tier 3, it skips
  with `no T1 rows yet — skipping snapshot` (283 runs, 0 snapshots written on
  the measured install). The broader grading/reinforcement read path stays DARK
  until the P2 grader lands.
  Tier taxonomy is load-bearing: Tier-1 ground truth outranks user approval.
  `record_outcome` must never raise. Deliberately "observation, not
  reinforcement" — don't rename toward RL.
- **eval reference integrity**: `eval/reflection_golden_set.py` generates
  private unapproved drafts (`proposed_passed`, no automatic `user_passed`),
  preserving historical files. `eval/calibration.py` exposes opt-in
  `strict_references` whole-file schema, rubric/context and declared human
  provenance and exact grading-question uniqueness checks before scoring.
  Zero-case generation leaves no output, allowing retry. Complete drafts are
  synced and closed in sibling staging before atomic no-overwrite publication. Reflection CLI and both
  MCP experiment consumers retain the separate historical reference default.
  Reflection calibration CLI exposes
  `--strict-references`; legacy reports remain compatible. Declared provenance
  is not authenticated approval or model qualification. See
  `docs/reference/golden-reference-integrity.md`.

- **calibration/**: the pure ECE/MCE + confidence-bucket primitives
  (`metrics.py`, `types.py`), consumed by the WS-2 ledger (`ledger/cells.py`) and
  the ego-ECE path (`feedback/calibration.py`). **Four distinct "calibration"
  surfaces exist** (this package, `learning/triage/calibration`,
  `feedback/calibration` ego-ECE, `eval/calibration` golden-set loader) — don't
  conflate. **WS-2 P5 sunset DONE (migration 0090):** the legacy per-domain
  curve/reconcile loop (`curves.py`/`logger.py`/`reconciler.py`, the
  `calibration_curves` table, and the proto-ledger `predictions` table — archived
  to `predictions_legacy_ws2`) is retired; `calibration_cells` (P3) is the live
  calibration surface.
- **ledger/** (WS-2 P1a+P1b+P2+P3): the cognitive ledger — falsifiable predictions
  in `ledger_predictions` (migration 0064), written only through the
  validating CRUD (`db/crud/ledger_predictions.py`) against the code registry
  (`ledger/metrics.py`: 9 v1 metrics, each with a pure-SQL resolver; NO
  import path to `genesis.routing`, locked by test). **Writer hooks LIVE
  (P1b)**: `ledger/writers.py` fires fire-and-forget from four commit paths —
  outreach `_deliver`, executor pending-claim, BOTH build-lane create sites,
  ego `create_batch` — with measured base-rate prior seeds (reply ≈0.02, not
  0.5) and stated-confidence seams (`OutreachRequest.stated_confidence`;
  `task_submit` optional field → outputs JSON envelope). Hook failures
  increment a counter surfaced as `ledger:write_failed:<class>` via
  `_compute_alerts` (never block the action). **Grader LIVE (P2a)**:
  `ledger/grader.py` runs twice daily (`ledger_grader` 6:15/18:15, env
  kill-switch `GENESIS_LEDGER_GRADER_DISABLED`) — mechanically resolves due
  predictions (`list_due_open`) by running each metric's resolver, mapping
  keyed on `outcome_value` (non-None ⟺ `resolved`), and writing outcome+Brier
  through the CRUD's idempotent `resolve()`; ZERO LLM calls (own no-`routing`
  import lock). Registry drift / resolver faults alarm
  `ledger:metric_vanished:<class>` / `ledger:grade_failed:<class>` via the same
  counter→`_compute_alerts` path. **Autonomy-evidence rewire LIVE (P2b)**: the
  `learning/pipeline.py` self-grade feed (autonomy `record_success/correction`
  off the LLM classifier verdict — the A1 harm) is REMOVED; the grader now feeds
  `direct_session` earn-back from mechanically-graded `task_execution/completed`
  rows — FAILURE-ONLY (lane `completed`→success, `phase:failed`→correction,
  nothing on slowness/cancel) and SHADOW-FIRST behind `ws2_ledger.autonomy_feed`
  (off/shadow/live, default shadow, read live via `ledger/ws2_ledger_config.py`;
  live feeds the same seam #1119's `autonomy_events` windowed ledger consumes).
  Approval-time proposal effects (reflection prompt, cell promotion, autonomy
  earn-back and goal changes) atomically claim the approved row before applying.
  Cancellation changes only approved rows. After a claim, the handler records
  the outcome against that claim and repeated approvals cannot apply it again.
  **Calibration table LIVE (P3)**: `ledger/cells.py` recomputes
  `calibration_cells` + `calibration_cell_history` (migration 0069) at the end
  of every grading pass — Murphy decomposition + ECE per (domain, class,
  metric, lane, 30/90/all-time window) over resolved rows keyed on
  `resolved_at`, stated/policy_prior lanes partitioned at grouping time,
  Beta-binomial shrinkage (m=10) cell→parent-domain→global, per-tool base
  rates from `tool_call_outcomes` as the strict policy_prior lane, and
  ok/thin/unknown cold-start labels (thin/unknown NEVER render as a bare
  percentage on any surface). Writes are upsert-then-prune (never an
  observably-empty table mid-rebuild); history prunes at 180d in-pass; a
  recompute failure never blocks grading — it raises the standing
  `ledger:cell_recompute_failed` WARNING (stale-cells signal) on the same
  counter→`_compute_alerts` contract as the writer/grader alarms.
  Surfaces: `calibration_status` MCP (escalation phrasing on thin/unknown,
  top over/under-confident domains), dashboard Calibration tab
  (`/api/genesis/calibration` — cells + mechanical/fallback shares), and
  perception's advisory text repointed from legacy `calibration_curves` to
  ok stated cells (90d-preferred, ego.* excluded, byte-stable sentence
  contract). **Consumers LIVE (P4a)**: the ego-proposal **arbitration
  discount** (`ego/proposals.py::annotate_calibration`, gated by
  `ws2_ledger.arbitration` off/shadow/enforce, default shadow) reads each
  proposal's stated-lane 90d cell (`ego.<action_type>` /
  `approved_and_executes`) — thin/unknown → escalation note only (never a
  discount on ignorance), ok with overconfidence gap >0.15 →
  `_calibrated_confidence` + a digest badge; the calibrated value drives
  digest sort ONLY in enforce; a proposal is never suppressed (sovereignty
  invariant). Lookup failures count into the standing
  `ledger:arbitration_failed` WARNING. `calibration_status` also carries the
  **E1 earn-back evidence stream** (`earnback` key: windowed
  `autonomy_events` counts + posterior per demoted category — surfaced
  MCP-side instead of the design's `v_earnback_evidence` view, declared
  deviation). **B5 knob SUBSTRATE (P4b)**: `ledger/learned_knobs.py` — a
  CLOSED 3-knob registry (`awareness.signal_weights.*`,
  `awareness.depth_thresholds.*`, `memory.activation_blend.*`) with base file
  `config/learned_knobs.yaml` (documentation, never machine-written) +
  install-local overlay `~/.genesis/config/learned_knobs.local.yaml` written
  ONLY via `apply_knob_change` → `cognitive_ledger.record_file_modification`
  (actor `ws2_effector`; pre-image/rollback/MCP tool inherited; bounds
  validator-enforced ≤5%/step, ≤±20% cumulative). Startup applier in learning
  init re-syncs DB-backed knobs from file (SQL clamps backstop);
  `memory/activation.py` reads the blend through a module-level seam
  (import-time load + `reload_blend()`, shipped-constants fallback). The
  deterministic calibration TRIGGER (cell ok, n≥50, 2-window miss → ego
  proposal) is DEFERRED — structurally dormant until a lane grades
  awareness/memory behavior (tabled). The fuzzy LLM-fallback lane is
  deferred (no `acceptance_pass` writer yet). Outreach
  metrics resolve off `outreach_history.engagement_signal`
  (spike-measured 99.5% mechanical); the engagement_outcome CHECK now
  ENFORCES the canonical vocabulary (rebuild #4 in the
  `_migrate_add_columns` chain — its DDL must preserve the three older
  probe fragments, locked by test).

## 11. Routing & providers

How every LLM call picks a provider, and the registry for non-LLM tools.

```yaml subsystem-map
entry: routing-providers
modules: [routing, providers, decisions]
verified: 9a95483a8e7f 2026-10-09
```

- Verification refresh is limited to the interim general judge ordering below;
  other provider-health evidence retains its original dated basis.
- **Interim general judge preference (2026-10-09)**: the shipped `judge`
  chain tries V4.1 Flash through DeepSeek direct, then OpenRouter, then V4 Pro.
  This owner-selected ordering precedes completed quality qualification; it is
  not a claim that Flash has met the protected judgment gates. J9 relevance
  and the skill-edit critic also consume the general judge chain. J9 chain
  offsets retain rotation and can select Pro first for a rotated call. Bench
  and skill replay inherit the chain when no judge override is supplied. An explicit
  provider override can still lead with Pro. Standalone single-provider defaults
  and the sole validated novelty suppressor retain Pro. Model identity remains
  recorded per judgment; comparisons across providers require that attribution.
- **Egress scrub (2026-12-31)**: every free provider carries `data_policy`
  (`local`, `no_train`, `trains`; a free provider with none, an unknown value,
  or `local` on a hosted type reads as `trains`). `LiteLLMDelegate.call`
  scrubs a copy of the messages before a call to a `trains` provider or any
  free provider that is not `local` (`security/egress_scrub.scrub_for_egress`):
  secrets.env values, credentials and card numbers are replaced for good;
  locations, emails, phone numbers, private addresses, SSNs, the install's
  release fingerprints and the names in `~/.genesis/config/SCRUB_NAMES.txt`
  become per-call placeholders that are put back in the answer. A credential,
  known value or card still present after the scrub, in the text or its
  decoded form, withholds the call (400, `reached_provider=False`,
  `CallResult.scrub_refused`, `scrub_withheld`): no breaker, ledger or activity
  mark; the router skips the other scrubbed providers and tries the rest;
  a call every provider withheld logs a WARNING `scrub_withheld` event and
  writes no failed run; `RoutingResult.scrub_withheld` says every attempted provider
  refused it, and the session observer then drops and counts that batch. A
  scrub that cannot run sends nothing and raises the `egress_scrub:failed`
  health alert until the next scrub succeeds. Settings domain `egress_scrub`
  (`mode`: `enforce` | `report_only` | `off`, invalid enforces), env kill
  switch `GENESIS_EGRESS_SCRUB_DISABLED=1`.
- **Free Groq lanes (2026-12-30)**: three Groq free-tier models, each its own
  provider entry at 10 requests a minute, 100 a day and 200,000 tokens a day:
  `groq-free` (gpt-oss-120b), `groq-qwen-free` (qwen3.8-27b) and
  `groq-oss20b-free` (gpt-oss-20b). The session observer leads on
  `groq-oss20b-free` and no longer lists the other two, and entity adjudication
  starts on `groq-qwen-free` then `groq-oss20b-free`, so neither spends
  `groq-free`, which reflection and the small jobs need. NVIDIA NIM providers
  stay defined but are in no shipped chain; a local overlay may add one.
- **Provider health evidence**: NVIDIA's `/v1/models` catalog is supported
  but observational only; success, failure and probe exceptions do not mutate
  its breakers. Probe support, credential presence and breaker authority are
  serialized separately. Unsupported configured targets retain breaker-based
  display instead of a false missing-key status. Listing membership does not
  establish completion entitlement, credential validity or remaining quota.
- **October 2026 model refresh**: the stable NVIDIA DeepSeek alias selects
  V4.1 Flash after the old Flash endpoint returned HTTP 410. Eight ordinary
  Pro chain references and both Fusion panels use MiMo V2.6 Pro; the novelty
  suppressor's exact validated pair and standalone evaluation judge remain
  DeepSeek Pro. Candidate compatibility has been probed; candidate quality for
  these protected judgments has not been qualified. **2026-10-07:** that NIM
  alias left every chain — on this install's key NVIDIA accepted V4.1 Flash
  requests and never answered (every probe variant timed out; of 26 calls in
  `activity_log`'s retained window, 10-06 18:02 to 10-07 18:03 UTC, 0 succeeded), so `listed` and even an earlier successful probe
  proved nothing durable. Its rung became `deepseek-flash` (DeepSeek's own API,
  the same V4.1 Flash, paid, prepaid account) followed by
  `openrouter-deepseek-flash` — so eight sites now lead with a paid rung (the
  dream-cycle synthesis and both challenge sites, wing_backfill, 38, 40, 43,
  44), and five that are all-paid (17, 20, judge, both challenge sites) fail
  outright, as before, once a configured spend budget is exceeded; five chains
  with other free rungs just drop it, and
  `attention_salience` keeps Mistral alone (no other free model JSON-verified).
  The provider block stays, unchained. `gemini-free-latest`
  (`gemini-flash-latest`) is declared but unchained: it resolved to 3.8 Flash
  (same model and quota as `gemini-free`), so it joins the chains only once it
  resolves to a different model.
- **DeepSeek V4.1 Flash 1017**: the native `deepseek-flash` alias already resolves
  to 1017. The OpenRouter rung explicitly pins the same revision and excludes
  DeepInfra text-inference endpoints. Chain order and membership are unchanged.
- **litellm loads on first use, not on import** (#3558): `litellm_delegate`
  imports it inside `_litellm()` on the first `LiteLLMDelegate.call()` (in a
  worker thread) and registers `_CUSTOM_MODEL_COSTS` then. So importing
  `genesis.routing`, loading the routing config, the onboarding floor check and
  building the standalone router all stay litellm-free: the SessionStart charter
  hook and the standalone MCP servers no longer pay its multi-second import. The
  server keeps importing it at startup (`runtime/init/router.py` calls
  `litellm_delegate.warm()`). Patch `litellm_delegate.litellm` as before; never
  re-add a module-level `import litellm` (locked by
  `tests/test_routing/test_litellm_lazy.py`).
- **Checked provider attempts** (`Router.route_call(before_attempt=...)`): A
  checked LiteLLM request authorizes each HTTP send, including redirects and
  connection retries. The delegate admits verified model and adapter pairs on
  the tested SDK version and checks the provider's HTTPS origin at dispatch.
  An unverified model, SDK version, or dispatch setting skips that provider
  locally. Genesis owns fallback and keeps checked prompts
  out of the replay queue. When changing a model in `crag_grade` or `judge`, verify
  the new pair with the recording transport test in `test_litellm_delegate.py`.
- **Coherent routing reloads** (`Router.reload_config`,
  `LiteLLMDelegate.for_config`): requests capture config/delegate/pacing/breaker
  bindings before yielding. Replacement/rename breakers preserve holds while
  detaching old callbacks; recovery names the current alias. Persisted identity
  digests and retirement-only provenance permit a replacement reset only with
  explicit retirement evidence, preserving auth/quota/operator/mixed/legacy holds.
  Runtime health probes and dashboard snapshots read generation-bound config and
  breakers; late probes cannot alter replacement health. Daily accounting preserves
  exact-name rows across same-alias model changes with synchronized pure reads;
  cross-alias budget migration is deferred. See the model-routing
  registry reference's reload section and `test_routing_generation.py`.
- **Reload controls**: registry-locked dashboard toggles preserve operator actions
  across model repoints. Shared pacing gates retain admissions across reloads and
  known alias renames. Routed trip events carry health identity; escalation rejects
  retired-model events even when event-bus dispatch waits before consuming them.
  Full captured registry views preserve API-key breaker/essential coverage. Proven
  retirement starts a fresh persisted incident namespace and retires old rows;
  account/operator holds retain their escalation and notification history.
  Continuing registered renames preserve persisted incident ownership and user
  acknowledgments; fresh sibling aliases cannot claim historical ownership.
  Captured pacing intervals stay immutable while admission locks/history are shared.
  Current health snapshots update the live cloud axis under the reload lock in both
  full and readonly runtimes; stale generations render without changing live state.
- **routing/**: `config/model_routing.yaml` defines 63 call sites,
  with free-first and explicitly paid-first chains; `never_pays` sites are filtered to
  free-only. **Daily free-tier budgets** (`daily_budget.py`,
  `DailyBudgetLedger`): providers may carry `rpd_limit` / `tpd_limit`, each in
  the provider's OWN unit and never converted between them. As SHIPPED today:
  Groq carries both (`rpd_limit: 1000`, `tpd_limit: 200000`, the latter read
  off Groq's own 429 text), and Gemini carries NEITHER — its free tier is 20
  requests/day per model (MEASURED 2026-10-07), but the quota belongs to the
  key's Google project and is shared by every consumer of it, so a shipped cap
  would be wrong wherever the key is shared or paid. When spent, the chain walk DESELECTS
  the provider until the next
  UTC day — no breaker trip (budget is not a health signal), one WARNING
  `provider.budget_exhausted` event at the crossing, counters visible in the
  routing config route (`daily_budget` map). Counters are router-observed and
  undercount-biased by design (429s/timeouts never counted; the provider's own
  429s backstop any undercount, while an overcount would deselect with no
  correcting signal); state persists to `~/.genesis/routing_budget_state.json`,
  server-only writer (WS-3c, like the breaker file), kill switch
  `GENESIS_DAILY_BUDGET_DISABLED`. **Provider-reported daily quota:** a 429
  whose body carries a `google.rpc` `QuotaFailure` with a `PerDay` quota id and
  a `RetryInfo` delay (≤ 26 h) is parsed by `retry.daily_quota_reset_s`; the
  delegate flags it (`CallResult.daily_quota_exhausted`) and the ledger
  deselects that provider until the reset the provider gave (`blocked_until`
  in the state row, restored on restart, same event and kill switch). **Rate-limit
  hold:** the same ledger skips a provider that keeps answering 429
  (`DailyBudgetLedger.held`, checked by the router beside `exhausted`, skip
  reason `rate-limit hold`): 3 or more 429s in a row, the first at least 60 s
  ago, hold it for 15 minutes, doubling to at most 6 hours while the first
  attempt after each hold is refused again; a 429 whose response headers carry
  `Retry-After` or a zero `…ratelimit-limit…` (`retry.rate_limit_hold_s`,
  `CallResult.rate_limit_hold_s`) holds at once for that long. A success ends
  every hold. Process memory only: not in the state file, cleared by a restart,
  kept separately by each process; same kill switch. A run of 429s ends only on
  a success, never with age. Per-provider circuit breaker (3 failures, exponential backoff
  capped 30 min — 4h for QUOTA_EXHAUSTED and NOT_ENTITLED; 429 = backpressure,
  NOT a breaker failure; state persisted cross-process to
  `~/.genesis/circuit_breaker_state.json`). **Empty balance as a client error:**
  a 400/422 is normally BAD_REQUEST (the payload's fault, never recorded by the
  breaker), except when the body's `error.type` or `error.code` is a measured
  balance token (`retry._BALANCE_ERROR_TOKENS`): that classifies
  QUOTA_EXHAUSTED, so the breaker opens after 3 failures and the provider is
  skipped. The token is matched as a field of the first JSON object in the
  error string, never as a substring, because a 400 body can carry request or
  generated text back; a non-JSON body stays BAD_REQUEST. The delegate also
  reports a litellm `BadRequestError` that carries HTTP 402 as 402 (every
  other status on that exception is still reported as 400). Cost: a topped-up
  provider stays skipped until its open window ends or the operator re-enables
  it from the dashboard. **Probe/call evidence symmetry** —
  a probe may only undo what a probe did: `probe_suspect()` downgrades CLOSED to
  HALF_OPEN on a failed probe and a clean probe may clear THAT, but a breaker
  opened by a real call failure (`_opened_by_call`) is closed only by a real
  `record_success`. A models-listing 200 evidences *reachable*, never *working* —
  it is what a 403-on-use, an exhausted quota or a truncated completion looks
  like from outside. The 403-on-use half of that is now classified in its own
  right: `NOT_ENTITLED` (`retry.py` `_ENTITLEMENT_MARKERS`, checked BEFORE
  `_QUOTA_KEYWORDS` because an entitlement message names the plan/tier/
  subscription it lacks, and two of those words are themselves quota keywords). It takes
  one behaviour from each neighbour — fail-fast like PERMANENT, so a dead
  provider cannot spend the chain's aggregate `max_total_s` before the walk
  reaches a working one; the 4h cap like QUOTA_EXHAUSTED, since an entitlement
  does not change in 30 minutes. Either neighbour alone gives up the other half.
  The same review pass closed the CLASS: QUOTA_EXHAUSTED now fails fast too. The
  old split was inverted — RATE_LIMITED, the one 4xx that genuinely might clear
  inside a backoff, already failed fast, while a spent allowance (a billing
  state, and usually account-global: one OpenRouter key limit covers every
  openrouter entry in a chain at once) was retried. MEASURED 2026-09-05 before the fix:
  ~11.9s avg per entitlement exposure (n=15), 4.1-6.8s per quota exposure
  (n=22), against a 180-600s aggregate `max_total_s`. The two categories are
  distinct in the ROUTER; the operator-facing surfaces have NOT caught up.
  Three of them still branch on the literal `quota_exhausted`, so a
  NOT_ENTITLED breaker falls through to the generic outage arm and an
  entitlement gap is reported as a provider being down — the exact
  misreading this classification exists to end, moved from the router to
  the alert layer: `observability/snapshots/api_keys.py` renders "down
  (circuit breaker open)", the dashboard overview renders "API down",
  and `routing/escalation.py` raises `provider_failure` with no category
  filter at all. A deliberate scope boundary, not an oversight.
  The probe heal deliberately does NOT fire `on_recovery`
  (which resolves the `provider_failure` observation and clears `first_trip_at`),
  so a listing can no longer erase an outage clock. This does not hold a provider
  out of rotation: OPEN auto-transitions to HALF_OPEN on backoff, HALF_OPEN is
  `is_available()`, so the next real call IS the retry. Supersedes PR #705. Consequence to know before touching it: the heal
  branch also zeroes `_trip_count`, so refusing it leaves the backoff climbing
  to the cap instead of resetting — a dead provider is retried less often, and a
  quota-dead one may wait the full 4h. `last_failure_category` is restored from
  disk for any NON-CLOSED saved state (OPEN or HALF_OPEN — see below) and never
  for CLOSED — a qualifier must not outlive the state it qualifies, or it
  poisons the heal guard for a healthy provider. The
  same rule governs `_opened_by_call`, with one asymmetry that decides the
  first cycle after any upgrade: a file written before the field existed has NO
  key, and a saved-OPEN row with no recorded origin defaults to **call**-opened,
  because legacy `probe_suspect()` produced HALF_OPEN and never OPEN — so a
  probe cannot have been the cause. Reading that absence as "probe" would hand
  the first post-upgrade probe a breaker real calls had opened. A keyless
  saved-HALF_OPEN row defaults the other way, to **probe**: that state is
  reachable both by `probe_suspect()` and by a call trip whose window elapsed,
  so its origin is genuinely ambiguous and assuming "call" would strand a
  provider that never failed a real call.
  **BOTH non-closed states restore, and that scope is what makes the guarantee
  outlive a deploy.** Restoring only OPEN silently expired it at the next
  restart: `.state` assigns HALF_OPEN when merely READ (it mutates and does not
  notify), and `save_state` serialises EVERY breaker's raw `_state`, so any
  other breaker's change persists a call-tripped one as `half_open` — which
  then restored CLOSED, i.e. a dead provider reading healthy and probe-healable
  again, the original defect returning on every merge-restart. The failure
  category restores under the same widened condition, because it qualifies any
  breaker that is not closed; blanking it for HALF_OPEN stripped the reason from
  `observability/snapshots/api_keys.py` and `dashboard/routes/vitals.py`. The ONLY
  external mutator of breaker state is the dashboard toggle
  (`dashboard/routes/providers.py`), and it goes through `force_open()` /
  `force_close()` rather than assigning private fields, so the origin flag
  cannot drift out of step with the state. It picks between them from the
  operator's intent (the dashboard posts `{"enabled": <bool>}`, the action its
  button showed), and without one from the raw `_state` field: never from
  `.state`, whose read moves an expired OPEN to HALF_OPEN and once turned an
  "enable" on an expired hold into a fresh disable. (Known limit: with no
  intent, a breaker a reader has already moved to HALF_OPEN is disabled, the
  button a fresh dashboard shows for it.) Both are COMPLETE transitions --
  they notify (which is what the registry wires to `save_state`) and clear the
  qualifiers they invalidate. They are complete with respect to
  BREAKER FIELDS only — neither fires `on_recovery`, so an operator re-enable
  deliberately leaves the `provider_failure` observation open. A guard test in
  `tests/test_routing/test_circuit_breaker.py` parses the tree for assignment to
  breaker private state on a non-`self` receiver; it cannot see `__dict__` or
  `object.__setattr__` writes. KNOWN LIMIT:
  `_opened_by_call` is two-valued while the question now has three answers
  (call / probe / operator), so the dashboard mislabels an operator disable. Degradation levels are
  hand-curated: L2 sheds nice-to-haves; **L3 keeps ONLY micro-reflection,
  embeddings, tagging** — changing those sets changes what survives an outage.
  Some call sites alias another site's chain — don't assume 1:1.
- **Exhaustion is now readable.** `attempts` alone never was: a provider skipped
  for an open breaker, a missing API key or an exceeded budget costs no attempt,
  so "attempts: 2" on a seven-provider chain is indistinguishable from a
  two-provider chain fully tried. The `all_exhausted` event carries
  `failed_providers` and `chain_size` alongside `attempts`; the log MESSAGE
  additionally keeps called-and-failed providers (`failed:`) apart from
  never-called ones (`skipped:` with the reason), while the payload's
  `failed_providers` keeps the combined meaning its consumers predate. The exhaustion
  `RoutingResult` returns `failed_providers` — which the SUCCESS path had always
  returned while the failure path accumulated the same list and dropped it.
  `chain_size` is the WALKABLE chain (post-`_filter_chain`), not the one written
  in `model_routing.yaml`: a `never_pays` site never walks its paid entries, so
  counting them would make every such exhaustion look like it stopped early. The
  two genuinely differ — MEASURED 2026-09-03, three of this install's nine
  `never_pays` sites (`4_light_reflection`, `12_surplus_brainstorm`,
  `45_intelligence_intake`) drop one provider apiece since Mistral Large moved
  off the free tier. One
  exit stays deliberately silent and the chain size is what exposes it: the
  aggregate-deadline `break` abandons the walk without recording anything, so a
  short `failed_providers` against a longer `chain_size` reads as "walked 3 of 7",
  not as "the chain was 3 long". NOTE the payload is deliberately NOT wired into
  `recent_provider_fallback_counts`, whose SQL filters `event_type =
  'provider.fallback'`; widening that filter would silently change what an
  existing metric counts.
- **routing/escalation.py**: breaker trips → a high-priority `provider_failure`
  observation at 5 trips (~10 min), carrying `first_trip_at` — the only
  per-provider "failing since" timestamp. Once the outage passes
  `_NOTIFY_AFTER_S` (1h) it ALSO writes a `priority="critical"` observation on a
  separate `provider_dead_notify:<name>` content hash, which the existing
  fire-once path (`outreach/scheduler.py::_critical_observations_job` +
  `mark_surfaced`) turns into exactly ONE Telegram. The age is read off the
  unresolved observation, not in-memory state, so it survives a restart; the
  EARLIEST unresolved row wins, because a duplicate would otherwise reset the
  outage clock. **The hour check is CLOCK-driven, not trip-driven**: the
  awareness tick (5 min) calls `sweep_due_notifications`, which reads the
  durable rows and holds no in-memory state — the trip-driven version starved
  when traffic stopped and its per-process flags produced four review defects.
  Lever: `provider_outage_notify` domain (off/propose_only/live) +
  `GENESIS_PROVIDER_NOTIFY_DISABLED`; off resolves open notify rows (so off→on
  re-notifies a still-dead provider, deliberately). **Severity follows essential
  coverage** (2026-10-07): in `live` mode the notice is `critical` (Telegram)
  only while an essential call site that lists the provider has no available
  provider left (`CircuitBreakerRegistry.uncovered_essential_sites_for`); while
  fallback covers every such site it is written `high` (dashboard + morning
  report) and says so. Unknown coverage keeps `critical`. A `high` row is
  promoted (resolved, re-created critical) only when its provider becomes the
  cause of an uncovered site, so covered outages never churn. Recovery resolves BOTH
  hashes — **notify hash FIRST**: the two
  are separately committed (this connection has no transactions), so a failure
  between them must leave the VISIBLE row open (a provider shown as failing when
  it is not, which the next recovery clears) rather than the SILENT one (an open
  notify row makes `skip_if_duplicate` suppress this provider's notifications
  until some later recovery happens to succeed). Do not raise the 10-minute
  observation to critical instead — it would page on every transient blip.
  ONE KNOWN GAP remains documented in-code, not fixed: the row is stamped at
  the 5th trip rather than the first (duration short by the ramp) — its fix
  needs the `first_trip_at` anchor bounded first; see the follow-up. The
  restart-gate gap that used to sit beside it is GONE by construction: the
  sweep consults no in-memory flag, so a restart changes nothing.
- **providers/**: the `ToolProvider` registry for NON-LLM tools (search,
  embeddings, STT/TTS, crawl, probes). Adapters register GATED ON ENV KEYS —
  silent non-registration is by design (absence ≠ bug). LLM breaker/health
  logic lives in routing, not here. No embedding provider registered → memory
  silently degrades to FTS5-only.
- A load-time guard warns if an `openrouter` provider flagged `free: true` points
  at a non-`:free` (paid) slug — the openrouter-free billing blind spot
  (`_detect_mislabeled_free_openrouter`, config-only, visibility not gating).
- **decisions/**: the decision question registry (`config/decisions.yaml`),
  the bounded-choice counterpart of the routing call sites. Each site declares
  a `choice` / `score` / `noul` question and what it `consumes`. Only a
  `threshold` consumer needs calibration, and it must also declare a
  `dead_band` and `tie_rule`, so `DecisionSpec.gate()` abstains near the cut
  instead of taking a branch a retry could reverse. The client
  (`decisions/client.py`, `decide_many`) asks one or more registered questions
  about one state in a single request through a `DecisionBackend` protocol and
  returns `Decision` values (confidence = the chosen option's probability).
  Its one backend is TypeSafe's hosted model (Jev, `typesafe-sdk`, pinned to
  `jev-1.13.0`, key `API_KEY_TYPESAFE`; use it as `async with`). A hosted
  backend runs in Typed mode, so the client refuses a `threshold` site there;
  no key means Legacy mode and no call. Provider trouble returns a
  `DecisionFailure` (`unavailable`, `auth`, `malformed`, `internal`), never an
  exception; answers that do not fit the spec are listed as malformed, never
  guessed. `record_usage` writes one `cost_events` row per request (tokens,
  price unknown) and never raises. The three `ruling_*` sites (memory spec PR 3a) are declared for the
  ruling judge. NO RUNTIME CALLER yet: the judge lands in the next PR. (This
  bullet was written with the change on branch feat/decision-client-typesafe,
  2026-12-02; the entry stamp above is older and covers the rest.)

## 12. Platform & data

The load-bearing floor: database, runtime bootstrap, resilience, observability,
config resolution, and hygiene utilities.

```yaml subsystem-map
entry: platform-data
modules: [db, runtime, resilience, observability, security, codebase,
          restore, util, infra_profile, onboarding, hostmetrics, trash, payments,
          env.py, secrets_location.py, _config_overlay.py, caller_context.py, caller_credentials.py]
verified: 85fa07cda 2026-12-24
```

December 24 verification covers the Antigravity caller and audit changes
below. November 29 verification at `0c211772b` covers the verified-format transcript recovery in
`restore/` below.

The November 8 verification at `5a3de4eee` covers the caller identity boundary.
Shared mode refuses
process-environment identity through both accessors, including after environment
drift; validated requests use `caller_context()`. Legacy reads remain raw and
per-call. This does not requalify the remaining platform/data subsystems or
activate shared MCP.

A 2026-11-07 verification at `5a3de4eee` covers the request-ownership
prerequisite below; the other platform descriptions retain their individually
cited verification dates.

The explicit stdio forwarder now has a read-only P3 header consumer in
`caller_credentials.forwarder_headers`. It reuses existing identity and
credential-file validation, creates/repairs nothing and excludes non-null
caller profiles. Native caller-label integration remains a closing gate on
the stack; this does not activate routing.

Shared validator-health also has a request-local automatic activity-write opt-out
around the entire message boundary. It preserves memory counters and the
construction-time persistence hard opt-out, without suppressing queued ordinary
flushes or validator-memory records. This does not strengthen batch durability
or make the service read-only.

Limited refresh: the shared span capture/writer/reader slice only. Other platform
claims retain their earlier verification scope. `start_span` now supports
`include_exception_text=False` for categorical failures without formatting the
exception; existing callers keep the default formatter. Inbox attempt metadata
uses the existing optional span persistence/API, not a new store or gate; see
`docs/reference/inbox-attempt-identity.md`.

`observability` seeds `cc_fallback` idle and reads its content-free last-run
provider/model/outcome. Failed historical attempts render as a warning, not an
inferred current provider outage. The readiness worker uses the shared
tool-disabled CC probe without changing its schedule or routing authority.

`util/codex_cli.py` is the only place under `src/genesis` that names the Codex
CLI. Its `codex_exec_argv`/`codex_child_env` give every Codex run Genesis
starts unattended (the executor's adversarial verifier, the contribution
reviewer) a child environment from `caller_context.dispatched_child_env`.
On Linux x86-64 the child uses the [verified managed Codex release](../reference/harness-version-pins.md)
and refuses a missing or mismatched pin. The dispatch environment carries
`GENESIS_CC_SESSION=1`, supervised marker dropped, origin kept.
`tests/test_codex_dispatch_marker.py` checks other `codex` literals and allows
known read-only references, including the inventory socket path and event
metadata. The inventory event's keyword details still go through the scan.
The marker is inert until the Codex project config forwards it to the Genesis
MCP launcher; it exists so an unmarked Codex run can mean the owner's own
client, as an unmarked Claude Code session does.

For Antigravity workspace startup, `scripts/antigravity_workspace.py` runs
the primary checkout's launch check. Only a qualified dedicated parent
without dispatch markers can receive owner reads. For dedicated
Antigravity stdio, `scripts/codex_owner_mcp.py` selects the
role before clearing inherited identity. Both roles use the primary server,
which installs `mcp/antigravity_stdio.py` before serving. Its request scope
wraps the client log, then admission checks the preapproved pair and the
captured tool binding before instrumentation. It intersects startup grants
with the current primary policy on each call. The external role also retains
the existing restricted bootstrap and discovery filter. The shared catalog's
registration checks apply here independently of HTTP routing. The
[parity table](../reference/harness-parity.md) records activation limits.

Tool calls from a labelled client (`GENESIS_CALLER_PROFILE`, read into
`CallerContext.profile`; owner-mode Codex sets `codex`) are logged to
`client_tool_calls` by `observability/client_call_log.py`, which
`install_instrumentation` puts on all four servers and which reads
`caller_context()` per call: client, server, tool, start time, `outcome`
(`returned`/`raised`/`cancelled` — how the call ended, not whether the tool
succeeded), and the written row's id for an allowlisted set of writer tools.
Never the arguments. The write runs after the call on its own connection,
shielded from cancellation; a failed or skipped write (no database file, table
not migrated yet) is a warning that never changes the tool result. Credential
lookups stamp the same label into `credential_access_log.client` server-side.
Retention: `scripts/prune_client_tool_calls.py` (default 180 days) from disk
hygiene. Unlabelled calls, which include every Claude Code session, log nothing.
Credential values returned through `knowledge_recall`/`memory_recall` are still
not in `credential_access_log` (#3983 removes them from those paths).

Fresh dedicated validator-health trackers disable new activity persistence
before DB attachment, retaining memory metrics and historical provider SELECTs.
Health instrumentation then has no transaction DB, so it cannot retire another
operation's pending transaction. Ordinary/default/external health, memory and
other tracker construction retain their existing defaults. This is not a
read-only-server or safe hot-toggle claim: explicit reap and job-health fallback
behavior remain separate. See `docs/reference/codex-validator-writers.md`.

Validator calibration settings validate the tracked base and prospective strict
overlay before reporting success or writing. Invalid/unreadable configuration
refuses with a clear message; no overlay is repaired or discarded implicitly.
Refusing a proposed update preserves a previously valid opt-in.

Explicit private execution marks escaping exceptions without changing their
types, arguments or causes. Automatic span errors inspect that provenance before
formatting; the shared execution/span-writer diagnostic filters also cover
marked causes, contexts and exception groups after the task-local scope exits.
Ordinary diagnostics remain readable. This covers the named emitters, not every
logger or unrelated exceptions with copied text and no provenance.

- **payments/**: the encrypted card vault, virtual cards only.
  `python -m genesis vault init|add|list|retire|migrate|status` (`payments/cli.py`);
  `vault_store.py` keeps `~/.genesis/payment_vault/` (0700, files 0600): an age
  X25519 identity in `identity.key` with no passphrase (owner ruling a4a95392:
  the per-payment Telegram tap is the gate, the cards are merchant-locked
  virtual cards), its public key, and `cards.db`, whose card details exist only
  as age blobs encrypted to that key, each carrying its own `card_ref` and
  merchant scope; cards.db also records the key file's sha256 and public key,
  checked before any add, so a damaged or swapped key is refused; the public
  key is checked again on the connection that writes the card, so a swapped
  database takes nothing. A vault made before the ruling holds the key sealed
  as `identity.age` and is refused until `vault migrate` unseals it once (the
  passphrase asked one last time; the vault is copied aside first; a migration
  killed part-way resumes with no passphrase). `add` requires a merchant scope
  or `--single-use`; init/add/retire/migrate need a TTY that can hide input
  and refuse inside a coding agent's session, Claude Code or Codex (accident
  guard). Needs the `payments` extra, which bootstrap and
  install.sh install on every install as a non-fatal step after the core
  (`venv_setup.sh` `install_runtime_extras`, with the `test` extra).
  `vault_service.py` runs inside genesis-server (started from
  `StandaloneAdapter.serve()`, never the bridge or terminal): it loads the
  X25519 identity from `identity.key` at start, and again on `status` or a
  release request while none is held (so a migrate or init under a running
  server takes effect), and drops it on a key/recipient mismatch and at stop.
  It serves status and the release ops on `~/.genesis/run/payment_vault.sock`
  (0700 dir, peer uid checked with SO_PEERCRED); `vault unlock` and `vault
  lock` are retired and answer why. Every load, refused load and drop lands in
  `payment_vault_events`; a load fails closed without its audit row.
  `approval.py` `PaymentApprovalRegistry` (created in `serve()`, audited
  through the vault service's own connection, bot attached after Telegram
  starts) asks the owner to approve a card release: a code-built,
  `parse_mode=None` message with one `payapprove:<nonce>` button. A tap
  grants only from the first `TELEGRAM_ALLOWED_USERS` id, on that exact chat,
  message id and text, unedited and accessible, once; anything else, a missing
  bot or audit, or 10 minutes without a tap refuses. Nonces live in memory
  only; no `approval_requests` row is written, and the type is in the gate's
  approve-all denylist, `refuse_generic` and both dashboard filters.
  `release.py` serves the release ops (request, status, claim, cancel) to the
  verified genesis-health peer; `release_client.py` is that peer's side, used
  by `browser_fill_card`, and `card_fill.py` holds the tool's rules (the
  switch, launch prefs, argument checks, fixed result texts).
  `action.py` serves the relayed-action approval ops (request, status,
  consume, cancel) to the same verified peer, with no key or card: a relayed
  session's purchase-like click, key press or line break asks the owner
  through the same registry (kind `ACTION`: Approve and `paydeny:` Deny), one
  pending request per requesting process, and a grant consumed once within
  120 s for the exact host, action and label shown; `action_*` rows only.
  The browser tools drive it (`browser.py` `_relay_driven`, a 10-minute hold
  per call). A successful rerun with a consumed grant returns `approved: true`
  and the browser request `nonce`. That nonce joins `action_requested` and
  `action_granted` via their `request` field to `action_consumed` via its
  `nonce` field. `relay_purchase_approval.enabled` in `config/payments.yaml` turns
  the approval flow off.
  Backup: `scripts/lib/payment_vault_backup.sh` from
  backup.sh §8 writes the three files as ONE GPG-encrypted tar,
  `creds/payment_vault.tar.gpg`, renamed into place once (cards.db via SQLite
  online backup, under the vault's directory lock, only when the set passes the
  check restore reruns), so no reader can mix files from two backups;
  `payment_vault` in `backup_status.json` is ok/absent/skipped (not
  attempted)/failed/missing, and failed or missing fails the run (non_db).
  restore.sh decrypts it only when it comes from the selected off-site snapshot
  (or Tier-1 when none was selected), checks member types and the vault, and
  stages it fresh in `~/.genesis/restore-creds/payment_vault/` (an earlier copy
  is moved aside); it never places it.
- **trash/**: recoverable deletes. `trash(path, reason=, caller=)` renames an
  item into the Genesis trash (`~/.genesis/trash`) with a tombstone, never
  copying, and refuses an item on another volume;
  `python -m genesis.trash list|restore`. Callers: cognitive rollback and the
  dashboard's file-browser and memory-file deletes (`docs/reference/trash.md`).
  File-browser mutations refuse Git metadata paths, including resolved aliases,
  separate Git administrative directories, and directory renames that would
  move a nested checkout's metadata.
  Task-worktree creation now refuses retained or occupied state. Stdlib only.
- **Worktree reaper trash** (`scripts/worktree_lifecycle.py`, outside `src/`;
  read at 26218b962, 2026-11-10): the daily hygiene run archives stale
  worktrees into `~/.genesis/worktree-trash`. An entry has two forms: a
  `<entry>.tar.gz` with a `<entry>.meta.json` sidecar and a locked, directory-less
  registration (the anchor that keeps its commits reachable), or a compacted
  `<entry>.compacted.json` stub whose head is pinned under `refs/archived/` and
  carried in a `<entry>.compacted.bundle`; each compaction run re-pins a lost pin.
  Nothing deletes or compacts on a schedule yet. `--expire-trash` (merged,
  content-proven redundant: `worktree_redundancy.py`, #2504) and
  `--compact-trash` (unmerged, every file equal to its head:
  `worktree_compaction.py`) are manual, and #4160 tracks scheduling them.
  `--recover` restores either form; a stub comes back detached at its pin.
- **hostmetrics/**: stdlib-only resource readings (container cgroup memory and
  CPU, PSI, disks, and the host's headroom through the guardian gateway) and the
  `preflight`/`status` CLI that admits or refuses a heavy job against the
  budget (`docs/reference/resource-budget.md`). `run` requires a reachable user
  manager and acknowledged scope; first caller cancellation stays cooperative,
  a second forces, and stopped-scope cleanup outlives the leader. Watchdog stops
  alone arm a ten-second force deadline. Importable without the runtime.

- **onboarding/**: the live *functional floor* (`floor.py`) — the honest "is this
  install usable" signal (CC OAuth login + ≥1 routing LLM key + ≥1 embedding key),
  computed on demand from persisted `secrets.env` + CC OAuth state. The LLM leg is
  **derived from the router's own merged config** (`routing.config.load_config`,
  honoring the `model_routing.local.yaml` overlay) reduced to the provider types
  referenced by an active call-site `chain` — resolved via the same env-var patterns
  as `litellm_delegate._resolve_api_key` — so it can't drift from what routing
  actually uses (a declared-but-unchained provider doesn't count); the embedding leg
  pins to the real cloud backends (`API_KEY_DEEPINFRA`/`API_KEY_QWEN`). Deliberately decoupled
  from the `~/.genesis/setup-complete` marker (which means only "bootstrap
  finished"). Single source of truth shared by three surfaces: the dashboard
  `setup-status` route, the ego cadence gate (`_should_run` requires marker AND
  `floor_met`), and the CC session-start onboarding prompt. Above the floor,
  `readiness.py` layers a cumulative 4-tier model on the same primitives —
  **T0 Bootstrapped → T1 Functional (`floor_met`) → T2 Connected (proactive
  Telegram reach: bot token + ≥1 valid `TELEGRAM_ALLOWED_USERS` id, parity-pinned
  to the live adapter start-gate `channels.bridge._load_bridge_config`) → T3
  Autonomous (`ego.enabled`)**. Pure over secrets + one injected `ego_enabled`
  bool (no runtime import on the hot path); web-search/autonomy-posture/surplus are
  enrichment, never tier gates (autonomy has no on/off switch — it's always
  initialised and gated per-action by the mandatory approval gate). `setup-status`
  emits `tier`/`tier_name`/`telegram_configured`/`ego_enabled` additively, plus
  non-gating **enrichment** from `readiness.compute_enrichment` +
  `autonomy.config_read.read_autonomy_default_level` (fail-safe, presence-based):
  `web_search_keyed_providers` (premium providers augmenting the keyless SearXNG
  baseline), `voice_configured` (explicit `VOICE_S2S_PROVIDER` opt-in — a bare
  OpenAI LLM key does NOT count), `ego_cadence_minutes`, and `autonomy_level`
  (shipped config default, not the live earned level). The persistent Overview
  **Readiness panel** that renders the tier rail + these enrichment chips (config-
  framed, refreshed on return to Overview) is **PR-B2b** — shipped.
- **db/ ADMISSION (one seam, quarantine only — read the residual):** every
  open-time connect in `db/connection.py` — `connect_sqlite_rw`, the guarded
  aiosqlite connector, `get_db` (+ its reconnect), `get_raw_db`,
  `open_ro_connection` — calls `db/admission.assert_admitted`, which delegates
  to **quarantine** (`db/integrity.py`, inode-bound, so a verified replacement
  clears it naturally). Script-side raw openers — CC hooks, stdlib-only and
  unable to import `genesis` — consult the same predicate through the
  `scripts/hooks/db_admission_check.py` shim, whose single policy is "any
  failure to establish state reads as FENCED". That shim is a COLOCATED
  helper: `sync-hooks.sh` installs it beside `emit_bugfix_audit.py`, because
  the git hook runs the installed copy out of `$GIT_COMMON_DIR/hooks` where a
  sibling import is the only one that resolves.
  The guarded async factory also accepts `existing_only=True` for recovery
  writers: encoded `mode=rw` refuses a missing database without dropping either
  pre/post-open quarantine check. Inbox hold release uses this opt-in; ordinary
  callers retain create-capable behavior. It is not a replacement/maintenance
  fence and does not pin a database inode across inspection and release.
  Two AST-locked boundaries rather than conventional ones:
  `test_db/test_connection_admission_lock.py` pins the open-time connect set
  (a NEW factory fails until classified — it exists because a hand enumeration
  already missed `get_raw_db`), and
  `test_scripts/test_scripts_opener_admission.py` roots at `scripts/`, which
  the older RW inventory test does not reach.
  **THE PERIMETER IS NOT CLOSED, and a recovery procedure must not assume it
  is.** Both gates check that a fence call is PRESENT, not that it runs before
  the connect or resolves to the real predicate — demonstrated, not supposed:
  a reviewer's script with a stubbed fence placed after the write passed the
  scripts gate. Behaviour replays are the compensating control and cover the
  WRITER scripts only. Separately, ~12 read-only openers under `src/genesis/`
  bypass both gates entirely: the RW-mode ones were fenced individually (both
  MCP health tools, `guardian/watchdog`, the dashboard update route) because a
  read-write open can checkpoint a stale `-wal` into the main file on close,
  but the RO set is tracked in issue #2180, not covered. The older
  `test_rw_connection_inventory.py` cannot catch them — it skips any call whose
  source text contains `mode=ro`, so a NEW read-only opener in `src/` fails no
  test at all.
  A **maintenance fence** (an operator holding the path during replacement)
  was built here and deliberately REMOVED before shipping: its reader and
  writer derived keys independently and could disagree, and the perimeter it
  claimed did not exist. It returns with its write side (`restore.sh`), a
  computed opener enumeration, and shared key derivation. Also still open:
  `SerializedConnection`'s PER-CALL re-asserts, and the fact that quarantine
  is declared only at startup — a live server meeting `SQLITE_CORRUPT` does
  not trip it (the 2026-09-18 log-storm class). Both land with the runtime
  corruption trip.
- **db/ request ownership (internal prerequisite, not activated):**
  `RequestDatabase` supplies a stable facade with one fresh physical connection
  per independent unit, bounded admission, retained cancellation cleanup and
  cursor closure. It preserves explicit CRUD commits and refuses expired scopes;
  it does not provide whole-tool atomicity. Ordinary stdio and in-process MCP
  initialization retain legacy connections; explicit shared startup uses the
  facade. `spawn_database_task` gives scoped detached
  writers their own unit, preserves other caller context, and tracks jobs from
  scheduling through shutdown, including cancellation before start.
  Detached work requires explicit background connection and job-count budgets;
  foreground-only construction allocates neither. Background admission is
  separate from foreground capacity; recall queue pressure falls back inline
  while shutdown refuses new resource work (source checked 2026-11-06).
  `begin_draining`/explicit-grace `drain` extend the same registry; `close`
  initiates zero-grace shutdown and concurrent callers join the first policy.
  `run_in_thread` retains actual synchronous completion independently of an
  asyncio proxy, including joined-child work, before DB finalization/admission
  release. Ambiguous submission/canceled-before-start work retains its claim and
  fails shutdown; dependent provider closure requires positive settlement.
  `run_resource_thread` preserves ordinary legacy thread cancellation by default.
  With `settle_on_cancel=True`, legacy workers settle before returning. These are
  internal prerequisites; the nine memory-consumer thread boundaries use them,
  and the explicit shared factory drains them before dependent provider closure.
  Lease budgets bound database
  connections, not executor items.
  Activity, embedding-heartbeat, deferred-recall, bookmark and proactive tasks use it;
  legacy connections keep ordinary task scheduling. Internal
  `initialize_request_service` bootstraps memory/health/recon/outreach with
  mandatory request middleware even without metrics, awaits outreach schema,
  and refuses a separate memory read pool, an omitted memory bookmark policy,
  a dependency holding another database, and detached work (memory or a
  persisting tracker) without background budgets. Its tracker is bound and optionally
  warmed once by the owning bootstrap; registration cannot rebind pending flushes
  or duplicate history. Scoped health supports the standalone status-file service,
  rejecting runtime snapshot sharing before changing registration. Reinitialization
  replaces obsolete instrumentation in either DB mode. The explicit shared HTTP
  launcher selects it with authenticated request callers and leaves pending
  memory bookmark files for the per-session path. Ordinary stdio and in-process
  initialization retain their existing paths; local bookmark consumption and
  routing activation remain separate work. See
  `docs/reference/request-database.md` for lifecycle and failure semantics.
- **db/**: aiosqlite WAL behind `SerializedConnection` (an asyncio.Lock —
  without it interleaved commits pin `in_transaction` until restart). Every
  statement through a `SerializedConnection` (its cursors' row fetches too),
  and every recall read through the RO pool (`HybridRetriever._ro_read`), in
  any process that uses them, is timed by `db/_slow_log.timed`: one taking at
  least `GENESIS_SQLITE_SLOW_MS` (default 1000, `0` = off) logs one WARNING
  naming the SQL (never its parameters) or read helper, the in-process wait vs
  the run (run includes SQLite's busy-timeout wait and lock-retry backoff), the
  outcome (ok / cancelled / error) and what it was stuck behind — rate-limited
  per label and outcome to one line per 60 s unless a repeat is twice as slow.
  The GAP between statements is timed separately by `db/_txn_hold.py`: a
  `SerializedConnection` write transaction held open at least
  `GENESIS_SQLITE_TXN_HOLD_MS` (default 1000, `0` = off) from its first write
  to its commit or rollback logs `sqlite txn held: …` naming the opening
  statement, the crud site and the non-`genesis.db` origin that issued it, the
  asyncio task, what closed it, and `loop_lag=yes|no` (same rate limit). It
  tests the hypothesis that such gaps are how the server holds the writer slot
  past other processes' 5 s busy_timeout while every statement is fast:
  MEASURED 2026-11-07, the server was the only process holding the slot for
  0.5 s or more (96 of 96 holds in 20 min, max 2.55 s), and its event loop
  stalled 5 s or more 13 times in two days. Under `loop_lag=yes` the opener is
  a bystander and the stalled frame in the `loop-stall` log is the cause.
  Coverage is `SerializedConnection` only: owned `get_raw_db` connections
  (e.g. the knowledge batch's `BEGIN IMMEDIATE` envelope) are not observed, so
  no line does not clear them.
  The same tracker names WHOSE pending writes a rollback took (#4511: the
  connection is locked per statement, so one task's ROLLBACK between another
  task's write and its COMMIT discards that write and the COMMIT still returns
  normally). It credits row changes (the move of the connection's
  `total_changes`, read after every operation, and after a fetch on a
  `... RETURNING` cursor, where that statement's rows land) to the asyncio
  task and call site that made them, and when the transaction ends by anything but a COMMIT
  while it holds another task's changes it logs `sqlite pending writes of
  other tasks: outcome=…`, with no duration threshold: who ended it
  (statement, site, origin, task) and each other task's pending rows with the
  first statement that wrote them (`up to N row(s)` when an `executemany` or a
  script raised part-way: the count then includes what the failing statement's
  triggers did before SQLite undid it). `outcome` is `discarded` (ROLLBACK, close,
  or a reconnect) or `unknown` (ended on another statement, one SQLite
  answered by rolling the transaction back). An `executescript` commits what
  was pending before it runs, whether or not the script then fails, so those
  rows are settled without a line. Tasks are told apart by weak reference,
  since a finished task's address is reused. The first line per (who ended
  it, whose writes) is a WARNING,
  then at most one per 60 s; the ones in between are logged at INFO.
  `GENESIS_SQLITE_TXN_HOLD_MS` does not switch it off. No line does not clear
  a rollback of a write made earlier in the same task, pending DDL, a
  `ROLLBACK TO` a savepoint, or a `... RETURNING` cursor not yet fetched to
  its end. A fetch is credited only what its own cursor's row count grew by,
  so a row another task wrote meanwhile stays that task's; the module
  docstring lists the remaining limits.
  When a lock outlives the retry budget (`DB lock persisted through N attempts
  … giving up`, or a lock error on the unretried `executescript`),
  `db/lock_holders.py` records local failure context, then samples the kernel
  lock table on a worker; these readings do not prove who caused the failure.
  It preserves the SQLite error name (`SQLITE_BUSY_SNAPSHOT` is a stale read
  snapshot that retry cannot refresh), separately from any `lock_table_error`.
  Kernel lines on the database, `-wal` and `-shm` files are matched by inode
  and decoded to SQLite roles (`-shm` byte 120 = writer, 121
  checkpointer, 122 recoverer, 123-127 reader marks, 128 open), each pid
  labelled credential-free (`pid_breakdown.process_label`). SQLite's own
  waiters are INVISIBLE there (non-blocking `F_SETLK`, sleep-and-retry), so it
  retains positive-PID, nonwaiting POSIX WRITE ranges covering byte 120 as
  writer candidates and keeps all other raw rows. POSIX locks are per process,
  so an in-process
  holder shows only as `self`; the snapshot therefore also lists every
  connection of this process on the same database that a factory opened
  (`get_db`/`SerializedConnection`, `get_raw_db`, `connect_aiosqlite_rw`, and
  `connect_sqlite_rw` via a weakref-able `factory=` subclass), each with the
  `module:function` that opened it and `in_transaction` (an implicit write
  transaction holds the write lock until commit with nothing running), plus,
  for a `SerializedConnection`, its asyncio lock state and statement (never
  bound parameters; inline literals can appear). NOT covered: direct
  `sqlite3.connect`/`aiosqlite.connect` calls outside those factories (about
  two dozen sites: attention, eval, browser profile, payments vault, guardian
  watchdog, migrations, integrity and others) and the read-only pool. Task
  names are counted, unnamed `Task-N` folded into `Task-*`. The capture
  call awaits nothing (the in-process state is read on the loop thread, the
  lock table on a worker thread via a tracked task), at most once per
  registered canonical database per process per 60 s, into `~/.genesis/logs/lock_snapshots/`
  (7 days / 20 MB); the warning line names the file or why there is none.
  `GENESIS_LOCK_SNAPSHOT_DISABLED=1` turns it off.
  Not timed: raw `aiosqlite`/`sqlite3` connections and the unlocked
  `db.cursor()` / `cursor.execute()` routes (unused in production). Two
  schema paths coexist: base DDL (`schema/_tables.py`, 117 CREATE TABLE, a count
  that drifts every table-adding PR — re-measure, do not trust) plus versioned
  `migrations/` run ONCE at startup before any
  other init step touches data; a failed migration ABORTS bootstrap. Ids are
  92 FROZEN legacy 4-digit ones (`0001`..`0093`, with a GAP at `0092` from a
  rename) plus new `YYYYMMDDHHMMSS_*.py` UTC timestamps — nobody allocates an
  id any more, which is what removed the cross-branch collisions. The legacy
  set is ENUMERATED in `db/_migration_ids.FROZEN_LEGACY_FILES` (a range cannot
  express the `0092` gap), and discovery REFUSES a directory holding any file
  it cannot classify, because a name matching nothing is discovered by nothing
  and would never run. Discovery enforces RUNNABLE; CI
  (`scripts/check_migration_prefixes.py`) additionally enforces this repo's
  freeze, so a fork's own 4-digit migration runs rather than bricking its boot.
  EVERY table must be in BOTH paths (fresh-install DDL + its numbered
  migration) — a design CONVENTION whose TABLE-set parity is NOT test-enforced:
  `test_db/test_schema.py`'s `EXPECTED_TABLES` allow-list only pins the DDL
  path's table SET (its `db` fixture builds via `create_all_tables` +
  `seed_data`, never the numbered migrations), and no test asserts DDL-vs-
  migration table-set parity (nor declared-TABLES-vs-sqlite_master). The one
  base-path guard that DOES exist (`test_schema_base_path_parity.py`) is
  narrower — every `INDEXES`-referenced column a numbered migration adds must
  ALSO be mirrored into `_migrate_add_columns` (the #1123/#1127 legacy-index
  crash class), not table presence. Migration atomicity is hand-rolled
  (BEGIN IMMEDIATE + a proxy that blocks stray commits/DDL autocommit) with a
  post-commit reconcile and SQLITE_LOCKED retry (2026-06-25 incident guard).
  **DATA migrations (WS-C, `db/data_migrations/`) are the OPPOSITE contract:**
  non-schema backfills (Qdrant payloads, entity graphs) that run POST-boot as a
  background `tracked_task` (kicked from `runtime/_core`), never abort boot, are
  idempotent, and are claimed atomically via the `data_migrations` ledger (so
  server + bridge-fallback can't double-run). `d`-prefixed modules expose sync
  `migrate()`+`verify()` (runner offloads via `to_thread`); `requires_operator`
  ones sit `operator_pending` and never auto-run. Shared file-discovery with the
  schema runner (`db/_migration_discovery.py`), deliberately NOT the atomic-txn
  proxy. Seed `d0001` mirrors SQLite `origin_class` onto Qdrant — idempotent, so
  a lagging install self-heals on next pull+restart with no control plane. Bulk
  write/delete migrations MUST commit in batches (`_util.commit_in_batches`) so a
  big backfill never holds the single WAL writer long enough to starve the live
  server (which waits only briefly for the lock); the runner also retries a
  lock-contended ledger write (#1179 regression guard).
- **runtime/**: sequential bootstrap (secrets → db → … → sentinel);
  each step records ok/degraded/failed in the manifest — only db aborts.
  `~/.genesis/capabilities.json` + `bootstrap_manifest.json` are projected at
  bootstrap tail; readonly probes must never clobber the primary's state.
  New capabilities need `_CAPABILITY_DESCRIPTIONS` registration. Autonomy init
  installs a fail-closed `DenyHighRiskSentinel` FIRST so ctor failures degrade
  to blocking. GROUNDWORK: task-verify (constructed, `.verify()` never called
  — dark), web-dd.
- **resilience/**: RecoveryOrchestrator on a periodic tick (confirmation probes
  before draining); `DeferredWorkQueue` priorities + staleness policies;
  a dead-letter pending count (the queue is a failure record: rows expire by
  TTL on an hourly job, which also deletes finished rows older than 7 days,
  and nothing replays them). The `dream_synthesis_slice`
  worklist is deliberately excluded from the backlog alarm (drift-guard test
  pins it).
  `StatusFileWriter` gathers runtime/DB data on-loop, then publishes immutable
  JSON through one ordered executor job. Cancellation cannot release publication
  admission before the actual file worker finishes. Runtime shutdown cancels the
  minute writer loop and drains its publication before DB teardown, including
  partial bootstrap. The status timestamp describes the collected snapshot, not
  delayed publication; this keeps watchdog freshness checks truthful. This
  protects event-loop responsiveness during slow status-file I/O; it does not
  establish recovery of an independent SSH transport or shared storage.
  `NetworkSentinel` (`network_sentinel.py`) probes the open internet (DNS+TCP to
  public anchors) on a cadence and publishes a 3-state `network` axis
  (NORMAL/DEGRADED/OFFLINE) with asymmetric hysteresis — it OWNS its hysteresis
  and opts out of the state machine's symmetric flap protection. The axis drives
  watchdog zombie-restart suppression (a restart can't fix an ISP outage), the
  `is_any_degraded` recovery gate (at OFFLINE only — don't re-dispatch into a
  dead network), and the dashboard "Internet" light. Two OFFLINE-parking
  consumers (PR-3) gate on `network.parking_mode` (off/shadow/live, default
  shadow) through the shared `network_config.parking_decision()` gate: the
  **CC-invoker network preflight** (`cc/invoker.py::_network_preflight` — raises
  `CCNetworkOfflineError` BEFORE the subprocess spawns for a WAN endpoint,
  turning a `timeout_s`-bounded hang into a sub-second fail; a
  LAN CC peer, classified via `util/netclass.py`, still runs), and the
  **surplus tier filter** (`surplus/dispatch.py::_filter_tiers_for_network` —
  strips cloud compute tiers so internet-dependent tasks stay `pending` instead
  of churning `failed`). The axis stays DELIBERATELY excluded from
  `to_legacy_degradation_level` (broader legacy-level call-site shedding remains
  deferred/tabled). Lever/kill-switch in `network_config.py`
  (`GENESIS_NETWORK_SENTINEL_DISABLED`); window store `~/.genesis/network_state.json`
  (`network_state.py`, stdlib-only, self-bounding). Consumers staleness-check the
  sentinel's own `last_probe_at` and fail toward their safe default.
- **observability/**: event bus dispatches inline AND logs every event;
  persist-queue overflow drops events but emits a rate-limited "dropped"
  meta-event (WS-17). Two health layers (async probes vs systemd shell-out) — a
  probe may HEAL only a breaker that a PROBE downgraded (`probe_suspect`);
  one opened by a real call failure needs a real success, whatever the failure
  category (a models-listing 200 is exactly what a 403-on-use looks like, and a
  false heal resets the outage clock — measured live twice);
  `/health` is a dashboard route, not an MCP tool; `job_health` state machine
  is runtime-owned. `snapshots/deploy_health.py` = merged-vs-deployed drift
  (never does network I/O; host guardian state comes from
  `~/.genesis/host_gateway_state.json`, written by `cc_align_host_sync` on
  every gateway version probe — update.sh and the nightly cc-align timer);
  its `GUARDIAN_HOST_PATHS` must stay in LOCKSTEP with update.sh
  GUARDIAN_PATHS. Its `main_checkout` probe SOURCES
  `scripts/lib/deploy_marker.sh` + `deploy_checkout.sh` on every snapshot
  (listed in deploy_status.sh `_RUNTIME_FRESH_SCRIPTS`), read-only
  (`GIT_OPTIONAL_LOCKS=0`, own process group killed on timeout): do not copy
  the ephemeral-path regex into Python. Its `live` collector runs
  `scripts/lib/live_checkout.py` and `scripts/deploy_candidates list --json` (one
  read-only engine reading: the manifest's state, what it lists, and what `live`
  holds per the engine's `live_set`; the engine is the manifest's reader, nothing
  in src/ reads the manifest), both bounded the same way; on `live` the
  behind-count, tier-2 and host drift are measured from merge-base(HEAD,
  origin/main), because the engine's `switch -C live <sha>` sets no upstream.
  `snapshots/deployed_state.py` = the dashboard's "What this machine runs" card
  (`GET /api/genesis/deployed-state`, Backup & Updates tab, one line on the
  overview): the serving commit and the server's step with the checkout from
  `deploy_code_only.sh status` (its `serving:` line through the engine's
  `parse_serving`, its `bracket:` token), every commit the checkout holds or the
  server runs that origin/main does not (each on disk, running or both, labelled
  with the `live` candidate and PR that carries it, or "live rebuild merge" /
  "local commit"), behind/ahead, origin/main's read time as a lower bound (the
  tracking ref's reflog and a FETCH_HEAD naming main), the engine's listed
  candidates (with `pr`, held or not, and "content already in origin/main" from a
  `merge-tree` against origin/main), a leftover `live` branch, edits and the host
  Guardian through deploy health's own collectors (no Guardian configured reads
  as none here). No network; the only writes are the unreachable objects
  `merge-tree` stores, as deploy health's squash check does. 2-3 s. `collect()`
  reads the reading's `identity()` (HEAD, origin/main, live and local main,
  genesis-server's InvocationID, whether an update's state files exist, the stat
  of the deploy manifest and of the host's state file) before and after it reads:
  equal, the reading is `settled`; unequal, it reads once more; still unequal,
  the server step, behind/ahead, the commits not on origin/main, the live rows and
  the host row read unknown ("the checkout moved while it was read"). The status
  script's HEAD is also compared with the checkout's. The route keeps a settled
  reading 30 s and serves it, queued requests included, only while a fresh
  identity equals the one it read (an unreadable identity leaves it to the TTL;
  worktree edits are TTL-bounded); the page shows the reading's time and applies
  only the newest reply. An engine manifest state other than ok/absent leaves the
  listed candidates unknown. The update check retires the kept reading without
  waiting for a reading in progress. Git reads are typed (a value;
  absent by git's documented rc 1; or failed, with a reason), so a failed read is
  never taken for "not there". An unreadable part is `None` with a reason;
  `verdicts()` gives each card row ok, attention or unknown (ok only for what the
  reading established), and `facts()` computes every count once as a known part
  plus an unknown remainder, with the words the card and the overview show (a
  bare number only when nothing is unknown, "?" when nothing is known, the
  remainder named otherwise); the page renders only verdicts and facts. Detail
  goes to the internal bearer or `is_authenticated` callers (the terminal's door);
  everyone else gets `summary()`: the facts without their reasons, and the verdicts.
  **Total-cessation detection** (`observability/liveness.py`,
  and for outreach a deliberately channel-INDEPENDENT heartbeat in
  `outreach/heartbeat.py`): a subsystem that stops entirely emits nothing, so
  absence-of-signal is itself the signal — the alarm keys on the gap since the
  last pulse rather than on any error, which is what a silent death does not
  produce. The GC that prunes those pulses must retain the latest row per
  subsystem, or a subsystem dead longer than the retention window loses its
  only pulse and reads as never-having-run (false green).
- **security/**: prompt-injection defense + outbound scanning — sanitizer is
  LOG-ONLY for internal sources (perimeter EMAIL/INBOX can block);
  `output_scanner` = deterministic outbound secrets/IP scan (a payment card
  number is a critical finding) plus in-place credential redaction for peer
  replies and remote diagnostics; `credential_shapes` = the shared
  credential-shape table (vendor key prefixes, JWT, Discord webhook URL,
  Telegram bot token; stdlib-only data, recall-first), read by
  `output_scanner` for every shape it does not own in a tighter local form and
  held equal to the hook scrubber's two patterns by
  `tests/test_security/test_credential_shapes.py` until the scrubber loads it;
  `card_shapes` = the one payment-card-number
  detector (ASCII digits, alphanumeric boundary, standard groupings, brand
  prefix + length, Luhn, UUID groups skipped; stdlib-only so scripts load it
  by path), used by the browser tool guards, `reference_store`, reference
  extraction and `output_scanner`; `card_redaction` = redaction built on it
  (result walker incl. JSON text, numbers and cards split across lines or
  values, the `redacted` tool decorator, the `CARD_FILTER` log filter), used by the browser tools; `skill_scan`
  shells to external NVIDIA SkillSpector. NOT auth or secrets storage (that's
  `runtime/init/secrets.py` + `env.py`). **`immunity.py` = the WS-3 kill
  switch + gate policy**: `gate_mode()` re-reads `config/ws3_immunity.yaml` +
  its `.local.yaml` overlay per call (no cache, no restart — the
  `ws3_immunity` settings domain is writable); master `enabled: false`
  short-circuits every gate; `is_blockable()` is the never-block-owner/
  first-party invariant every gate routes through; the gate-time fail-closed
  unknown→external rule lives ONLY in `effective_origin_class()` (store-time
  derivation never fail-closes). Auto-demote state is written INTO the overlay
  so state and behavior share one file. **B1: gate 4 (injection) is LIVE in
  SHADOW** — `immunity_shadow.py` records a would-block into
  `immunity_shadow_events` (migration 0055) at all 8 `wrap_external_recall`
  inject sites + the proactive hook whenever `external_untrusted` content
  reaches an action-capable prompt (observe-only — the item still reaches the
  model; owner/first-party never recorded). The gate set is CI-locked in
  `test_recall_inject_coverage.py` (a new inject site or a removed emit fails).
  **Gate 1 (procedure) is LIVE in SHADOW** — `record_would_block(gate="procedure")`
  fires at the three promotion paths that have a trustworthy SOURCE-origin signal:
  the judge convergence (`judge._store_judged_procedure`, covering BOTH the
  struggle and rebuild callers) classifies by a coarse tool-name ingest scan over
  the real transcript spine (`provenance.origin_from_tool_names` — external-ingest
  tool → `external_untrusted`; over-observes by design since fetched content lives
  in tool RESULTS the spine doesn't carry); the autonomy retrospective
  (`executor/trace.py`) classifies by `initiated_by` (Genesis's own execution =
  first_party/owner; the trace has no source-tool spine); and `procedure_store`
  (`mcp/memory/procedural.py`) classifies by the CALLER session's origin
  (`session_origin_from_env()`, coalesced to first_party when the env is unset —
  an unset env is not a dispatched session; skipped duplicate teaches emit
  nothing). One promotion path remains DEFERRED (classified
  `deferred-with-reason`, no emit): the deprecated auto-extractor (`extractor.py`
  — its only signals are replay tools or a hyphen-truncating prose scrape, both
  undercount). CI-locked in `test_procedure_gate_coverage.py`.
  **Gates 2-3 (identity/autonomy) are LIVE in SHADOW.** Gate 2: the steering
  write (`learning/pipeline.py`) emits with a CHANNEL allow-map origin
  (`_CHANNEL_ORIGIN`: terminal/telegram/whatsapp/web = owner; voice + unknown
  channels fail CLOSED to external_untrusted — the polarity fix for the
  fail-open `_AUTONOMOUS_CHANNELS` deny-list, so a deny-list escape is now
  OBSERVED), and the USER_KNOWLEDGE synthesis (`runtime/init/learning.py`)
  emits with REAL propagated provenance — it aggregates the accepted deltas'
  stored `origin_class` (`external_untrusted` iff ANY contributing delta is
  external, else `first_party`), no longer hardcoding first_party-by-authorship.
  The reflection writer (`perception/writer.py`) stamps each user-model-delta
  observation with `origin_class=run_origin`, a RUN-LEVEL aggregate
  (`reflection_window_origin` → `external_untrusted` iff any external session
  overlapped the window). Residual: provenance is run-level, not per-delta (a
  per-delta signal is still future work); NULL/legacy deltas read first_party.
  Gate 3: the emit lives INSIDE
  `db/crud/capability_grants.py` (record_success/record_correction/apply_event
  — `origin_class` is a REQUIRED kwarg so every future caller must state
  provenance); all six live callers thread owner/first_party → zero rows today
  by construction. Locks: `test_identity_autonomy_gate_coverage.py` pins the
  loader's 4-method write_text surface by set-equality + the dashboard PUT
  writer manually, and discovers grant-mutation callers ALIAS-RESOLVED (bare
  `record_success` name collisions excluded). The legacy `autonomy_state`
  evidence store is a documented out-of-scope exclusion. Auto-demote wired but
  dormant (server + enforce only); retention via
  `scripts/prune_immunity_shadow.py` (disk-hygiene). The shadow log is readable
  via the `immunity_status` health MCP tool (gate-agnostic: per-gate live mode
  + per-site would-block counts — sizes the B4 enforce blast radius).
  **B4: stored-origin recall + enforce for gates 3-4 (shipped shadow; flip is a
  live `settings_update`).** Recall now plumbs the stored `origin_class`
  (migration 0054) end-to-end — `RetrievalResult.origin_class` on both the
  Qdrant and FTS5-only paths (the latter via a `search_ranked` column,
  coalescing SQLite when a pre-backfill payload is None) — so
  `item_is_blockable` is STORED-FIRST (widens to episodic-external rows; fixes
  the first-party-in-KB over-observe). A second CI sweep
  (`KNOWN_QDRANT_READ_SITES`) locks every direct Qdrant `.scroll`/`.retrieve`
  content→prompt surface; it caught `memory_core_facts` (now gated). The
  gate-2 L-tier substrate: `cc_sessions.origin_class` + `observations.origin_class`
  (migration 0057), stamped at registration from the DISPATCH PROFILE (never a
  tool scan); reflection `user_model_delta` writers carry a run-level window
  aggregate (`cc_sessions.reflection_window_origin`), so the identity emit
  derives real provenance instead of hardcoded first_party (gate-2 stays
  shadow). Enforce (gates 3-4 only; procedure/identity rejected by the
  validator honesty guard): gate-4 drops `external_untrusted` from PUSHED feeds
  (`memory_proactive`, `memory_core_facts`; the proactive hook needs no filter —
  dispatched sessions exit it at module import, total absence) ONLY in dispatched
  UNSUPERVISED sessions under enforce — the discriminator is
  `GENESIS_CC_SESSION` present (stamped unconditionally on every CCInvoker
  child) AND `GENESIS_SESSION_SUPERVISED` absent (`CCInvocation.supervised`,
  set only by ConversationManager's owner-attended invocations).
  `GENESIS_SESSION_ID` is attribution only — foreground conversations carry
  one and some autonomy dispatches don't, so it is wrong in both directions
  as a supervision signal. Explicit queries
  (`memory_recall`/`knowledge_recall`/`memory_expand`) and every foreground
  surface keep wrapped external in all modes (`should_enforce_drop`, fail-open);
  gate-3 refuses grant evidence/state writes with a blockable origin — and the
  refusal is read-only (no `ensure_cell` before the guard: external provenance
  can't even seed a NOT_DETERMINED cell). Wrap + provenance labels are
  STORED-FIRST at every inject surface (review round): `wrap_external_recall`
  and `provenance_descriptor(origin_class=…)` key on the stored origin with the
  collection check as fallback, so external EPISODIC rows are delimited/labeled
  external everywhere (MCP recall/expand/proactive, hook `Memory·external` tag,
  context injector, voice, research executor, dashboard) — the wrap is the
  compensating control on the explicit surfaces the enforce cut retains. Every
  drop/refusal still records (the enforce-mode row IS the block ledger).
  Auto-demote now pages a `critical` `infrastructure_alert` when a gate stands
  down, and counts only ENFORCED INTERVENTIONS (`count_enforced_interventions`
  — rows whose detail carries `refused`/`enforced_drops`), never wrap-only
  observation rows, so a normal explicit-recall session can't flip the gate
  back to shadow. Red-team acceptance: `test_redteam_enforce.py` (synthetic).
- **codebase/**: AST indexer (surplus task, set-difference deletes with
  CASCADE) behind the `codebase_navigate` MCP tool.
- **infra_profile/**: the infrastructure body schema — deterministic fact
  collectors (container plane + host plane via the guardian `host-profile`
  gateway verb; a missing guardian or un-redeployed gateway degrades to
  "not visible from this vantage") → per-section hashed `profile.json` +
  rendered `INFRASTRUCTURE.md` under `~/.genesis/infrastructure/`. **The
  facts/metrics split is load-bearing**: only `facts` are hashed; a hash change
  emits a dedup-gated `infrastructure_drift` observation and regenerates that
  section's LLM annotation (call site 46, strong-first — annotations are PINNED
  to source hashes; staleness derived at render, never stored). Consumers: boot
  step (delayed, non-blocking) + daily 06:20 cron + `infrastructure_profile`
  MCP tool (facts-only refresh cross-process, flock-guarded) + sentinel digest
  + the user-CLAUDE.md `container-specs` block (content owner:
  `infra_profile/claude_md.py`; update.sh invokes `--claude-md-block`).
  All three CLAUDE.md block writers (this one, `write_sentinel_block` in
  `scripts/lib/claude_md_blocks.sh`, and host-setup.sh, which ships that
  function into the container) share one rule, pinned by one fixture table in
  `tests/test_scripts/test_claude_md_blocks.py`: a marker is a whole line,
  duplicate well-formed blocks collapse to one, and unbalanced markers leave the
  file untouched with the reason printed (the CLI exits 1).
  Distinct from `observability/snapshots/infrastructure.py` (dynamic health) —
  don't merge them. Memory-resilience invariants are first-class facts:
  container `cgroup_memory_swap_max` (tri-state — "0" IS the 2026-07 wedge
  state) + `oomd_user_slice_kill` (config-plane scan of user.slice.d drop-ins,
  laid down by `scripts/lib/memory_resilience.sh` from install/bootstrap/update) +
  `oomd_active` (`systemd-oomd.service` running) +
  `oomd_user_manager_monitored` (LIVE: `oomctl` lists the user manager's cgroup,
  asked only while oomd runs; a failing `oomctl` keeps the prior facts;
  a config read cannot answer it, since a user daemon-reload silently drops
  PID 1's report, systemd #43174) and
  host-plane `swap_total_kb`, so the annotation layer flags unprotected
  installs (see docs/reference/memory-resilience.md). Default-disabled
  `CODE_INTEL_WORKLOAD_SLICE=1` routes only indexing batch scopes into the dormant
  `genesis-workload.slice`; both launch paths verify actual scope membership before
  execution and retain refusal outcomes. This does not replace broad OOM monitors
  or certify core/recovery exclusion (see docs/reference/index-workload-routing.md).
  Network-resilience
  invariants are first-class too: container `networkd_keep_configuration` +
  `network_watchdog_installed` (any-link/file-present facts for the annotation
  layer) alongside the posture check's *effective* variants
  `networkd_default_route_keepconfig` + `network_watchdog_enabled`, all gated by
  `networkd_manages_default_route` (the applicability gate — networkctl reports
  the default-route link `AdministrativeState=configured`, so the posture check
  stays silent on NetworkManager installs), plus a volatile `watchdog`
  heal-telemetry metric from `/run/genesis-network-watchdog.json` (see
  docs/reference/network-resilience.md). The root Tailscale watchdog
  (`genesis-tailscale-watchdog.timer`) is reported by its effective unit-file
  state—the timer's, or the service's when masked
  (`tailscale_watchdog_unit_state`, beside `tailscaled_loaded`, which gates the
  `tailscale_watchdog_absent` posture rule); its `/run` file is event data for the
  awareness tick (`resilience/tailscale_watchdog_events.py`), never read into
  the annotation prompt.
- **restore/**: thin CLI → `scripts/restore.sh` (counterpart of the 6h
  encrypted `scripts/backup.sh` timer). Normal restore keeps existing SQLite,
  memory, eval, and local config overlay destinations unless forced. Verified
  database-only recovery can replace a quarantined database.
  `db/crud/peer_restore.py` resets peer
  permissions in staged backup restores and update's pre-migration rollback
  candidate: disabled mode, empty grants, renewed epochs; no credential reads.
  A connection-local SQLite authorizer refuses trigger/view execution and writes
  beyond those reset targets; required peer tables must be ordinary tables.
  Guardian snapshot rollback instead warns at its existing action-approval gate
  that approval explicitly reauthorizes saved peers.
  Recovery pins a selected off-site snapshot across retries, authenticates
  legacy and v2 transcript archives, and verifies pooled objects before
  restoring. Verified-format manifests must agree with the selected date,
  source host and COMPLETE generation. Remote object lookups and the
  verified cache use that generation's namespace. Pooled SMB downloads retain the
  backend credential lease until the off-site pull returns; library definitions
  load before that lease.
  Explicit local directories take precedence over
  off-site configuration; independently identified Tier-1 audit records restore
  additively with separate provenance. Cache entry points validate selected identity
  and required component inventory structure,
  and interrupted retirement resumes through fenced tombstones. Identical decoded
  transcript bytes targeting the same path collapse across legacy and v2 formats.
  A matching v2 capture supplies its source timestamp. Distinct decoded copies
  require an explicit encoding choice.
  The standalone transcript capture helper reports an incomplete capture if
  inspection of a selected project fails. A missing optional project is an
  empty input. In opt-in verified mode, `scripts/backup.sh` captures all
  projects locally and attempts the private Git backup before off-site
  transfer. Publication checks each referenced final object, warns about
  conflicting versions and excludes stale named settings and retired SSH
  files from the new date. The selected COMPLETE record carries the fixed
  settings names and the number of SSH omissions across fresh restores.
  Restore reports them without changing an otherwise successful result.
  When the config root is a symlink, verified publication requires a clean
  extra archive of its real target and verifies that archive as core data.
  Older flat config copies stay outside that date.
  See [verified publication](../reference/transcript-restore.md#enable-verified-publication).
  Persistent analytics settings recovery lands separately.
- **util/**: `atomic_write_text`, `tracked_task` (logs swallowed exceptions),
  `process_lock` (the reason bare `python -m genesis serve` blocks systemd),
  tmp discipline (`~/tmp` for large temp — never override TMPDIR),
  `inflight` (the process-local registry of work a restart would cancel:
  every `CCInvoker` call, plus a dispatched session's and a CLI reflection's
  whole life; served at `GET /api/genesis/inflight` for
  `scripts/deploy_code_only.sh`'s restart refusal; a subsystem's own work after
  its invocation returns is not covered — #2917).
- **env.py**: 3-tier resolution (env var → `~/.genesis/config/genesis.yaml` →
  default). **`update_in_progress()` is load-bearing**: the watchdog defers
  restarts during deploys (mid-deploy revival deadlocks bootstrap); fails open
  to "no deploy". A marker or state-file holder counts only while it is running and
  not a zombie (`_marker_holder_live`, mirrored in `scripts/lib/deploy_marker.sh`);
  a reused pid still reads as live until the marker records a start tick (#2535).
  The shell deploys and the dashboard update routes (#2525) check and write the
  marker only while holding `locks/update.lock`; the routes also run the `live`
  check under it and remove a marker only when its holder is dead or theirs.
  Exception: `bootstrap.sh`'s crash recovery still removes it unconditionally.
  `secrets_path()` delegates to the stdlib-only `secrets_location.py`, mirrored
  by `scripts/lib/secrets_path.sh`: `SECRETS_PATH` wins; otherwise an existing
  `~/.config/genesis/secrets.env` wins over the checkout and `~/genesis`
  legacy files. With no file, the default is still the checkout's file; the
  default switch, the unit files and creating the home config are the
  migration's. Missing credentials at startup queue a critical alert. Guardian
  check/restore and passphrase resolution, the graph census proof, disk
  hygiene's store knobs and the eval loaders all take that one answer, and the
  secrets guard protects the home-config file, its folder and their aliases.
- **Managed systemd user units** (deploy scripts, no `src/genesis` module):
  `bootstrap.sh` renders `scripts/systemd/*.template` and `setup-vnc.sh`
  renders `scripts/systemd/vnc/` into `~/.config/systemd/user`, both through
  `scripts/lib/managed_units.sh`. Every render ends with a
  `# genesis-managed v1 sha256=` stamp of its own body
  (`scripts/lib/managed_units.py` holds the grammar), so a later run tells
  Genesis's output from a hand edit: an edited unit is KEPT and named, never
  overwritten. A plain `update.sh` run checks every unit BEFORE it stops
  anything and exits 4 naming the edited ones (on `live`, a unit only the
  rebuilt tip brings is judged after the move, so that exit 4 follows the stop
  and a rollback onto the old tip); `--post-merge` does not refuse
  (its merge already happened), and bootstrap keeps and names the unit
  instead (`--take-template <unit>` installs the template and
  backs the old file up under `~/.genesis/deploy-backups/`, pruned at 90 days by
  `disk_hygiene.sh`); a unit from before stamps is accepted when it matches a
  version of its template in git history. Local unit changes belong in a
  drop-in (`<unit>.d/*.conf`), which nothing here touches. Timers listed in
  `~/.genesis/config/disabled_timers` are not re-enabled (`systemctl mask`
  cannot work on a unit in `~/.config/systemd/user`). The dashboard's update
  card shows edited units (stamp check only). A refusal is recorded in
  `~/.genesis/update_refused.json` (units, commit judged), which every other
  preflight verdict removes; the supervised update's orchestrator removes it
  before tier 1 and never escalates while it stands. `update.sh` prints what bootstrap changed
  outside the checkout at the end of every run, a failed one included. A
  symlinked (masked) unit is replaced only by `--take-template <unit>`, never by
  `--take-templates`. The root-owned files the deploy writes under `/etc`
  (bootstrap's journald and sshd drop-ins, and the memory and network resilience
  drop-ins and watchdog units) carry the same stamp through
  `scripts/lib/managed_etc.sh`: one edited by hand (or a symlink) is KEPT and
  named in the run summary as `kept-etc <path>` (so is one sudo could not
  inspect or read, which is never written), a file from before stamps is
  stamped once without restarting anything (the networkd keep-config drop-in
  and journald: nothing else runs; the memory-resilience drop-ins, oomd's
  config included, and the network watchdog units: a `systemctl daemon-reload`
  only; sshd: `sshd -t` only), and `--take-template <full path>` (or `etc:*`,
  never a bare `*`) replaces one after copying it, mode 0600, to the same path
  under the run's `~/.genesis/deploy-backups/<time>/`. A taken sshd drop-in that
  `sshd -t` rejects is put back from that copy. Unlike units, an edited `/etc`
  file does not make the update refuse yet: each has had one Genesis content
  version, so keeping it loses nothing; the refusal comes with the first content
  change (#3282).
  `--take-templates`.
- **Deployment status** (`scripts/lib/deploy_status.sh`): status captures the
  MainPID, invocation, runtime edits and runtime overrides once for its printed
  fields and bracket calculation. This keeps those fields aligned with the
  token; it does not make separate systemd/git/file reads an atomic snapshot.
  Direct `_bracket` calls without captured arguments retain their own reads.
- **The restart guard, `~/.genesis/update_state.json`** (deploy scripts and the
  dashboard update routes, #3139): `update.sh` writes it at each phase; an
  update that merged code and never activated it, or that stopped on merge
  conflicts, leaves it behind. Whether it still guards is ONE rule,
  `scripts/lib/update_state_guard.py` (stdlib; `safe` / `guards` /
  `conflict_pending` / `mixed_tree` / `holds`, plus the remedy text): a "done"
  state, a plain run's "fetching" at its rollback tag, and a "merging" at the tag
  with no merge residue and no recorded conflict guard nothing. A guarding state
  is one of two kinds (#3532): `guards` (exit 0) is merged code complete on disk
  that bootstrap has not run on, which `--post-merge` finishes; `holds` (exit 6)
  is every state where finishing forward is wrong or unknown (the update never
  changed the checkout, it is not where the update left it, the record cannot be
  trusted or read, a merge is in progress), whose message names the remedy
  (usually: save any edit, Dismiss, run the update again). The state file is
  read only through the guard's `read_state` (#3964): never through a final
  symlink, never blocking on a FIFO, a regular file of at most 1 MiB; anything
  else is "it cannot be read" (`holds`). The live-move repair reads it the same
  way while it holds its locks, and the runtime's readers (`genesis.env`
  `update_in_progress`, which the dashboard's Dismiss asks under update.lock,
  and the update progress route) use `genesis.env.read_update_state`, a mirror
  pinned to the guard's by a parity test. The guard's git calls run with
  `core.fsmonitor=false` and `core.hooksPath=/dev/null` (through
  `GIT_CONFIG_COUNT`), so a repository config naming a program never runs it. HEAD at the update's
  own new code (`own_head`) in any phase is checked for a rollback checkout
  killed partway back to the tag (the two-dot residue back toward the tag),
  main and `live` alike. Merge residue at the tag is `mixed_tree` (exit 4): a half-written
  checkout, whose message lists the paths and says to save, restore and
  Dismiss. Residue counts tracked changes only on the paths the merge
  (`rollback...deploy_head`) writes; a tracked change elsewhere (an indexer's,
  another session's) with nothing merged `holds`, not `mixed_tree`. A "merging" row carrying the live engine's move record
  (`live_move`, #3492) is judged by the TWO-DOT diff a `git switch` writes
  (the old and new `live` tips diverge, so main's symmetric range would miss
  what a dropped candidate had deleted), toward the record's target with HEAD
  at the tag, and back toward the tag with HEAD at the target (a rollback
  checkout killed partway); only tracked changes on the switch's own paths
  count there, one anywhere else (the rebuild having moved nothing) `holds`. A "merging"
  row on `live` whose record update.sh already dropped (it adopted the tip,
  own_head is that tip) is judged the same way toward own_head, so a rollback
  killed partway after adoption is caught too. On a live row the remedy is the
  repair (`scripts/deploy_candidates repair-move`, below) whichever end HEAD is
  at: at the tag, followed by the by-hand steps for when its kit is not
  installed; on `live` at the rebuilt tip (a rollback killed partway), it
  finishes that rollback toward the tag, with `repair-move --explain` as the
  by-hand steps, and never `--post-merge` (Dismissing there leaves code
  bootstrap never ran on). At main's merge, put the paths back and finish with
  `--post-merge`; a main row at the tag keeps the by-hand text (save, restore,
  Dismiss). Both live texts name `repair-move --restore <ts>` as the way back
  for a path that was not the update's. A `live` row in a phase after `merging`
  (bootstrap, migrations, health_check) with HEAD on `live` keeps main's
  verdicts and exit codes but gets its own text (#3722 advice; nothing heals it
  yet): at the rebuilt tip, whole (exit 0) or half-written back toward the tag
  (exit 4), the text says the update was killed in that phase or failed there
  and may have been rolling back, and names `--post-merge` only as a retry of
  the same code whose database snapshot is taken after the migration; back at
  the tag (exit 6), it says the rollback put the checkout there but may not
  have finished the hooks, kit, packages, database or restart, and to Dismiss
  and run the update again. For the half-written case repair-move prints that
  text by command and pages it at boot, remedy first. The dashboard's progress poll returns the guard's remedy
  (`guard_remedy`) and the update card shows it. `deploy_code_only.sh` and the live engine refuse to
  restart or move the checkout while it guards; a plain `update.sh` exits 5
  (before tagging or writing anything), and the dashboard's `/apply` answers
  409 on both paths; `--post-merge` finishes only `guards` (a resolved, committed conflict and a
  merge that landed before update.sh recorded it read so too), and refuses
  (exit 5, main and `live` alike) a `conflict_pending`, a `mixed_tree`, a
  `holds`, a state with nothing to finish, or a guard that could not run, with
  the guard's remedy. Bootstrap's crash recovery and update.sh's kept-state line
  print that remedy too. Only the run
  that wrote the file deletes it on its exits (never a `--post-merge`, never a
  run that had not written yet), a rollback that left merged code keeps it, and
  bootstrap's crash recovery keeps a pending conflict. Bootstrap's crash
  recovery judges liveness by update.lock alone, never the recorded pid (a
  zombie or a reused pid looks alive): held, it goes on only when the state's
  pid is running it, either named in `GENESIS_BOOTSTRAP_UPDATE_PID` (update.sh
  passes its own pid) or as bootstrap's direct parent (`$PPID`, how an
  update.sh from before the token calls it: every install runs that one once,
  against this bootstrap, on the update that brings it in), and refuses
  otherwise, a hand-run bootstrap during a live update (its parent is a shell)
  or an orphaned engine included; free, the update is dead and recovery runs.
  At the tag in "merging" it goes on only on the guard's exit 10, printing
  the guard's message otherwise. The dashboard's progress poll is read-only:
  it reports the verdict and offers Dismiss, the one retirement by hand. The
  residue check is `genesis_merge_residue` in `scripts/lib/deploy_checkout.sh`
  (`--two-dot` for a live row). One exception
  in the engine: the "merging" row of the `update.sh` that is running the
  rebuild (its pid named in `DEPLOY_CANDIDATES_OWN_STATE_PID`, equal to the
  engine's parent, update.lock handed over, a plain run) is neither refused nor
  retired; a run that names a pid whose row is not that run's own refuses.
- **`update.sh`'s rollback lives in `scripts/lib/update_rollback.sh`** (#3844):
  `_do_rollback` and the service, database and history helpers it needs, sourced
  at startup with the other libs. The lib holds definitions, plus two lines safe to
  run twice, so it can be sourced again; `_on_err`, `_on_signal` and the thin
  `_do_rollback` stay in `update.sh`, which keeps its own functions for the whole
  run. So that a rollback fix protects the update delivering it, a plain merge
  update stages the merged `scripts/lib` under `~/tmp` before the stop and checks
  it; after the merge is verified, a failure loads that copy and runs it with `set
  +eu`, because with the traps off a stop would leave the server down. Anything
  wrong falls back to the launched rollback: a file that will not parse or load, a
  different `update_rollback_abi`, a global the lib declares and the launching
  script does not set, nothing merged, or local commits to `scripts/lib`. Activation
  stays on what it launched with, as do `live` and `--post-merge`.
  `~/.genesis/last_rollback_source.json` says which rollback last ran and why
  (a diagnostic, overwritten each time; nothing reads it).
- **`update.sh` on `live`** (#2978, #3370): the merge's place, after the stop,
  is taken by the deploy-candidates engine's rebuild (`scripts/deploy_candidates.py
  rebuild`, the `live-engine` block). Everything else is main's path: one DB
  snapshot and one sample of the running services before the stop, the same
  "fetching"/"merging" rows, the armed rollback trap. Readiness judges the
  checkout the stopped server will start from (both units definitely stopped).
  update.lock is handed to the engine; `update.sh` holds genesis-checkout.lock
  only while it clears the excused local edits, never across the rebuild (the
  engine's move takes that lock itself). A refusal, failure or interrupt of the
  rebuild runs the normal rollback. `update.sh` names the branch and commit it
  verified (`rebuild --expect-branch --expect-head`, #3492); the engine records
  that source (branch ref, HEAD, the `live` ref, no other worktree on `live`, a
  clean tracked tree) once, at the command's start, judges the move's safety
  from that same read (never re-reading it as a new baseline) before it
  fetches, and re-checks all of it in preflight and again under
  genesis-checkout.lock just before its move's first write or its "unchanged"
  result. An on-`live` `drop` writes the manifest under that lock, right after
  that last re-check; a manifest-only `drop` (off `live`, `--no-rebuild`)
  re-checks the branch, HEAD and `live` before writing it. A session commit,
  switch or tracked edit in that window refuses the move with nothing moved
  and no move record (a hand `rebuild`/`drop` without the flags checks the
  source it read itself); a `live` ref update that loses its compare-and-swap
  records `clean` and refuses the same way. Through `update.sh`, a refused
  branch switch is then switched back by the rollback (the session's commits
  survive on their branch; only HEAD moves). A commit or branch switch that
  still slips in after the last re-check is named by a WARNING read from the
  reflogs of `live` and HEAD and kept there (a direct `live` ref update from
  main while `live` already sat at the tip is not seen: git logs nothing
  then). A tracked edit in that last window, before git takes index.lock, is
  not warned about. What the engine did to the checkout is read
  from its move record (`live_move` in update.sh's own "merging" row:
  `{"to", "phase"}` with phase `ref` / `moving` / `partial` / `clean` / `done`,
  written by the engine before and after the move, durably (fsynced) before it,
  and only while the row is still that run's own; a record that cannot be
  written before the move refuses it; the row outlives the run, so a crash
  leaves it for every reader; the old `~/.genesis/live_move.json` side file is
  no longer written or read: no engine ever moved a checkout before it, as
  readiness refuses every move until PR C2's marker exists). A move with no
  calling update.sh (a hand `rebuild`/`drop`, the Guardian's drop) writes a
  row of its own into `update_state.json` at its first record point (it holds
  update.lock and proceeds only when no row stands, after retiring a harmless
  one): `writer: "deploy_candidates"`, phase "merging", `started_at`, a rollback
  tag `live-move-<UTC>-<pid>` it creates at the source head, and the same
  `live_move` record. `clean` and a finished move (after the hook sync, before
  drop's own confirmation) remove the row and the tag; a kill leaves them, so
  every reader of the file treats a killed hand move as it treats a killed
  update, and the boot repair heals it. The shared rule calls a hand row on
  `live` at its target SAFE (a hand move never bootstraps); the repair then
  syncs the hooks to HEAD (a sync that fails pages with the `restore-hooks`
  command, and never keeps the row), clears the row and drops its tag, never
  moving `live` back; a hand-run bootstrap there refuses naming `repair-move`,
  never `--post-merge`, and records no crashed update. Orphan `live-move-*`
  tags are pruned by the next hand move.
  What the engine did is read from that record, never inferred from git: a moved checkout is adopted only when HEAD is on
  `live` at exactly the commit the record names, then moved back to the
  rollback tag with its git hooks restored (`restore-hooks`), and the services
  restart on the old tip. `restore-hooks` exits 1 when a hook could not be
  restored, the hook list could not be read, `sync-hooks.sh` is missing, fails,
  times out or exits non-zero, or afterwards any hook the checkout lists is not
  installed byte-identical and executable (readiness's own check,
  `hook_install_failures` in `deploy_candidates_gate.py`), a hand-edited hook
  included; the rollback then reports itself incomplete (a rebuild or drop,
  past its commit point, only warns). A record that cannot be read, that says
  git wrote part of the tree, or that says the switch began while the two-dot
  residue toward its target is non-empty (HEAD not at the target) means a
  possibly mixed working tree: nothing is restarted, the rollback reports
  itself incomplete, the state is kept with its record, and the guard's
  `mixed_tree` message is printed. A switch that began and wrote nothing
  restarts the old tip. Exit 4 after such a rollback needs it to
  have completed, hook restore, every service restart and a restarted
  genesis-server answering its health endpoint included; that health wait (up
  to 180 s) runs only on the units-refusal path that can exit 4, inside the
  rollback's single verdict, so the history row, `last_update_failure.json` and
  the exit code agree. Otherwise the run exits 1 and leaves no
  `update_refused.json`.
  The rebuilt tip is recorded in the "merging" row as soon as it is adopted.
  **The Guardian's drop** (#4911): `drop <branch> --expect-branch live
  --expect-head <tip> --expect-candidate <pinned head> [--restart-server]`, run
  with the entry's `--wait 0`, does everything in the entry's ONE update.lock
  hold. It refuses by name, nothing changed, when the manifest no longer pins
  the branch at that head (a re-pin since), when the manifest it writes is gone
  or differs in any way from the one it planned `live` from (checked as it is
  written, before the checkout moves; every engine writer of the manifest holds
  update.lock, so only an out-of-band edit trips it), when the expect checks
  fail, or when a move refusal applies. After
  the subtract-only drop it confirms from its own view (`observe()` and
  `observe_moves()`): the branch neither listed nor in `live`'s holds, the
  checkout on `live` at the move's result (`Move.at`), no move refusal; a
  failure (an unreadable view included) exits 1 naming what it saw and that
  the manifest was saved, and restarts nothing. It names `deploy_candidates
  rebuild` only when the branch may still be listed or held; otherwise the drop
  is done and only the restart is missing (rebuild would re-fetch origin/main).
  The confirmation does not cover the git hook restore and sync after the move:
  a failure there is a WARNING and still exit 0. Only after a passing
  confirmation does `--restart-server`
  read `ActiveState` and queue `systemctl --user restart --no-block
  genesis-server` from python (no `pass_fds`, so no child holds the lock fd;
  never from the bash entry, whose fd is inheritable); `activating` queues
  nothing and exits 0 ("a start is already in progress"); a failed read, or an
  enqueue that fails with an answer, exits 4 with the drop done; an enqueue that
  gets no answer in 10 s exits 5 (the restart may have been queued: check
  `scripts/deploy_code_only.sh status` before restarting). The engine exits milliseconds later, so
  the start's boot repair finds the lock free. "Confirmed" holds when the
  restart is queued, not when the server has loaded the tree: the stop can take
  up to 90 s with the lock free, a lock-taking writer in that gap owns its own
  restart, and a lockless one was never covered. Exit codes, in the engine's
  header: 0, 1 (also the entry's refusal whose text carries "holds the deploy
  marker", a wait; "cannot write the deploy marker" is a fault), 2, 4, 5, 97,
  130/143 (which can follow a finished drop and a queued restart: bash runs the
  trap after python returns; the engine view then says whether the drop
  happened, nothing records the restart, and `scripts/deploy_code_only.sh
  status` says what the server runs), 200. Without `--expect-candidate`, `drop` is unchanged; `--restart-server`
  alone is a usage error. The Guardian reads the engine's view through `list
  --json --move-refusals` (adds `checkout: {branch_ref, head}` and
  `move_refusals`). Manifest order is pin order: re-adding a candidate at a new
  head moves it to the end (the same head keeps its place), so the last listed
  is the newest code. A re-pinned candidate therefore also merges last, so on
  a conflict it is the one the next rebuild excludes.
  **The live-move repair** (`scripts/lib/live_move_repair.py`, #3492 PR D1;
  `scripts/deploy_candidates repair-move [--wait N] [--dismiss TS | --restore TS
  [--check]] [--explain]`; `--restore`, below
  runs the installed kit, never the checkout's copy: `scripts/lib/live_repair_kit.py
  install <repo> <home>` (#3492 D2a) writes the files named by `KIT_SOURCES` (one
  literal tuple in the repair module, read with ast) from HEAD's blobs on main or
  `live` into `~/.genesis/lib/live-repair.d/<kit_id>/` with a `KIT.json` of their
  object ids, swaps the `live-repair/current` link by rename, and keeps two kits
  (the prune takes only kit-id names and skips one whose KIT.json is flocked:
  every repair run holds it shared; a symlinked `live-repair.d` or
  `live-repair` is moved aside, never followed; a set-aside kit or `current` is kept a week from the
  move); `status` reports ok,
  missing, foreign, corrupt, partial or stale. bootstrap, `deploy_code_only.sh`
  (past its update-state refusal), the update's rollback (when the code restore
  succeeded) and, on `live`, `update.sh` right before its rebuild (the
  `live-kit-install` block, #3492 D2c) install it, never fatally: the installed kit is HEAD's at the last
  successful install, so it can be newer than the code that wrote the update state
  (an update killed after its bootstrap; a rollback to a tag from before the
  installer, whose install fails and keeps the newer kit), and it must read the
  previous release's state. repair-move resolves `current` physically and runs
  `python3 -I -S -B`, and the module's own directory is a realpath, so a run stays on
  the kit it started from. **At every start** of genesis-server and genesis-bridge
  (#3492 D2a-2) an `ExecStartPre` runs the kit's `live_move_repair.py --boot`
  (`TimeoutStartSec=90`). Its 75 refuses the start, and so does a signal death
  and the 1 of a kit from before this step (no `live_move_boot.py`, e.g. one a
  rollback reinstalled: it exits 1 where this kit exits 75);
  every other outcome starts, with a journal line and, while an update state
  exists, a page keyed `live_move_repair:boot:kit:<rc>:<kit_id>` (no kit or a
  crash). `--boot` first re-hashes the kit against its `KIT.json` (a file
  missing, altered or of another version: exit 3, start and page), then ends
  every child by one deadline 75 s after its start (`live_move_boot.py`: git,
  the guard's git through its `_DEADLINE`, restore-hooks, which ends 10 s early
  so the healed tree is judged in time; a call with no time left never starts;
  the heal's own git ends 5 s early, `END_MARK_S`, and every end mark may run
  into that reserve with a 1 s kill grace, so a crash's mark taken after the
  heal's deadline is still real (#4548; a hung mark early in the run can use the
  heal's time and the reserve, still inside the 90 s pin);
  the pin 5 + 75 + 3 + 1 + 4 <= 90 is tested, and a run past its deadline
  ended `exit-code`, not `timeout`, in a transient unit: measured 2026-11-11
  with a 20 s deadline; T-D34 repeats it only where a user manager exists). A `live` row judged
  half-written that it could not heal keeps the service down (75: unresolved,
  a failure after judging, a backup that cannot be written, the "neither" race,
  a lock held past the budget on such a row); everything else starts (owner
  rulings): a HOLD, GUARDS or CONFLICT_PENDING with a `kept` warning (the
  guard's remedy), a half-written tree it never heals (a main checkout, or a
  `live` rollback stopped after `merging`, whose page carries the guard's #3722 text) with a `mixed`
  critical page, a failure before judging with `skipped`. Each page's key is
  its class, the state's bytes as the run leaves them and an end mark of the
  checkout (HEAD, `status -z`, index.lock, and the lstat identity, ctime
  included, of up to 20,000 listed paths other than the ephemeral ones, so an
  edit to a file that is already modified or untracked moves it; #4548), so a heal that keeps a HOLD and the
  next boot's HOLD page once; a repeat of an unresolved heal (a heal that crashed
  partway, or was killed before it recorded a result, is retried once at the next start: owner
  ruling, its attempts counted from the newest 8 reports among the newest 32 folders on disk; a heal
  writes its first REPAIR.json as it starts, before anything is saved, so one that fails or is
  killed before its backup is complete is counted too (#4548); an end mark the deadline left unreadable
  never counts as a change) with nothing
  changed refuses at once with no new backup, unless another kit is installed
  (its `kit_id` is part of the match). Every run, by command too, holds the kit's
  `KIT.json` shared until it exits, so a reinstall's prune never removes a kit in use.
  The deploy engine guards both halves (#3492 D2c): admission refuses a candidate
  that changes a kit source or either unit template, and readiness
  (`boot_repair_failures` in `deploy_candidates_gate.py`) refuses `live` while the
  kit's status is missing, partial, corrupt or foreign, or cannot be judged (a stale kit is a NOTE: the
  pre-rebuild install heals it), while the LOADED genesis-server unit
  (`systemctl --user show`, with the user-bus variables defaulted as the watchdog
  does) has no refusing `ExecStartPre` naming the kit with `--boot` (each entry judged
  whole: systemd prints a `\n` inside one as a new line), or while its
  `TimeoutStartUSec` is under 90 s; a systemctl that cannot answer refuses too.
  `--explain` needs no kit: with none
  installed it runs the module as HEAD committed it, from memory, never the
  working tree's copy, which may itself be half-written) heals a live row's `mixed_tree`
  toward the rollback tag, never toward the target (with HEAD on `live` at the
  target, a rollback killed partway, PR D1f also finishes that rollback, below;
  HEAD anywhere else off the tag is refused with exit 1): under update.lock and
  genesis-checkout.lock (every git lock a killed switch leaves, `index.lock`,
  `HEAD.lock`, the branch's ref lock and `packed-refs.lock`, is waited for while
  a process holds it, then saved into the backup's `git/` and removed by one
  step, on every path that ends healed; a same-user process whose open files
  cannot be read counts as a holder only if it is a git or the lock is under
  30 s old, is not exiting (the kernel's PF_EXITING flag: such a process
  runs no user code again), and stays the same process, still unreadable,
  across three re-checks about 0.15 s apart, so a git that is passing through
  does not keep a stale lock (#4001; `stale_index_lock.py` applies the same
  rule); a non-git process that cannot be inspected and holds a lock
  longer than that has it judged stale), every path of the two-dot diff, plus
  a symlink or non-directory parent of one (nothing is read or removed through
  such a parent), plus every index entry under one of those and every index
  entry above one (a file entry `sub` where the tag has `sub/`; restoring a
  path drops them; a directory holding a foreign one is foreign too), that is not
  at the tag's bytes is COPIED to
  `~/.genesis/deploy-backups/<ts>-live-move-repair/` (with `REPAIR.json`,
  fsynced, and the new directory's entries in `deploy-backups` and the
  Genesis home fsynced too; a directory row is copied whole, and a row inside
  it points into that copy; `.git/index` is copied byte for byte as `git/index`)
  before anything changes, then restored with `git restore
  --source=<tag>`. A torn index (its trailing checksum fails: git reads it
  unchecked, then cannot write it back) is rebuilt from the tag after that
  copy, and the result says so. Permission bits other than the executable
  bit are not kept by the repair's own restore: git does not track them, and
  `git restore` gives them the umask's, as any checkout does. A path holding what the update did not write (another
  edit, a flag, a staged or unmerged entry, a gitlink, a directory symlink
  inside a target directory, a FIFO, socket or device) is still saved and
  restored, and reported as foreign: a foreign index entry's blob is saved
  under `index-blobs/`; a socket or device holds nothing to save and is
  recorded by type and mode. The writer generates NO shell (#3868, #3869,
  #3492 B2a): `reapply` stays `[]` for older readers, and the report, its
  output and its alert name `scripts/deploy_candidates repair-move --restore
  <ts>` (`--check` first), the restore below (#3492 B2b). Every saved copy is recorded in `SAVED.json` beside `REPAIR.json`
  (which names it as `integrity`): a regular file's sha256 (computed while
  copying; `null` over 256 MiB, the restore check's per-file budget) and the
  mode the checkout had, a symlink's target, a FIFO's mode; bounded at
  32 MiB, past which it records no more and says `complete: false`. A saved file keeps its
  extended attributes. A `deploy-backups` that is a link, another user's or
  writable by others is still saved into (refusing would leave the checkout
  half-written), and the output and the critical alert say the restore check
  refuses reports there. The
  folders are this user's alone: `deploy-backups` is made (an existing one
  of this user's is set) 0700, each report dir 0700, `REPAIR.json` and
  `SAVED.json` 0600, and every saved copy, blob and directory below loses its
  group and world write bits (a restore takes the mode from the record,
  never from the copy). The alert body is cut at 16 KiB, with how much was
  left out and a pointer to `REPAIR.json`, because one argv or environment
  string of 128 KiB or more is E2BIG (MEASURED); a queue that fails is
  logged and never changes the exit code. With HEAD on `live` at the target
  (D1f), after that restore (a prefix of the tag's bytes counting as the
  rollback's own interrupted write) `REPAIR.json` records `hooks: "pending"`,
  then `live` moves from the target to the tag by compare-and-swap (`git
  update-ref`, old value the target; a lost swap is `unresolved`, exit 1, the
  ref untouched), then the tag's own `scripts/deploy_candidates.py
  restore-hooks <target> <tag>` runs with update.lock's fd and under the
  checkout lock, as update.sh's rollback runs it (`hooks` becomes `ok`; a
  failure leaves it `pending`, said in the output, and the alert is
  critical). When restore-hooks fails and the moved-from commit's
  `scripts/hooks` cannot be read (the commit, a tree or a blob there gone: no
  retry could ever restore from it), the repair reinstalls the tag's hooks
  instead: every installed regular-file hook the tag's sync-hooks.sh lists
  whose bytes are not the tag's (a candidate's, or a hand-edited one; a
  symlinked or unlisted hook, or one already the tag's, is left alone) is
  copied into the report's `hooks-before/` (0600, never over an earlier copy,
  made durable; the report dir and `hooks-before/` must be this user's 0700
  directories, on the retry path too, or nothing is touched), the names are
  written to REPAIR.json's `hooks_before` with a note naming the folder ("not
  reinstalled yet"), and only then removed; then the tag's own `restore-hooks
  <tag> <tag>` has sync-hooks.sh install them fresh and judges them as
  readiness does. Between that removal and the install no such hook is
  installed (seconds; accepted: a failure there leaves the record, and the
  next run converges). On its exit 0 `hooks` is `reinstalled` (not pending:
  the hooks count and keep no longer apply), `hooks_note` says so, and the
  output and an alert (critical when hooks were moved aside) name the folder.
  A report whose `hooks_before` is set is kept by the prune and counted in
  `live_repair_hooks_saved:<n>` until `--dismiss` (it may hold a hand edit's
  only copy). A hook only the moved-from commit listed stays installed. With core.hooksPath
  pointing away from `$GIT_COMMON_DIR/hooks` nothing is touched and the hooks
  stay pending (readiness names that setting). Every later run first re-reads
  each pending report (through `load_report`; a DISMISS_MARK folder is
  skipped) under both locks, before its heal, and judges it against the refs
  as it found them: `superseded` once `live` itself left the report's tag;
  owed while `live` is that tag and HEAD is on `live` (HEAD elsewhere: left
  pending; an entry whose commits are not full commit ids: left as it is).
  An owed report's restore-hooks runs only after the heal, and only when the
  tree then reads SAFE (no state, or one the guard calls SAFE), judged again
  first since the heal may have moved `live` (#4367): restore-hooks runs the
  checkout's engine and sync-hooks.sh, which a half-written tree may hold
  another commit's bytes for and a held one a hand edit. A forward heal's own
  restore-hooks runs inside the heal, once the files are the tag's, as
  before. Each retry writes back only `hooks` (0600); a report
  dismissed with `dismissed_at` is still retried while its folder exists
  (dismissal ends only its count and its keep). One report's retry failing
  (its write, say) is logged and never stops another report's retry.
  `--dismiss` and a restore take update.lock too, so neither's field is lost
  (every REPAIR.json writer holds it); with no state file and update.lock
  held it exits 0 at once. At `--boot` restore-hooks is bounded by the boot
  deadline (above), and the reinstall below starts removing hooks only with
  twice `HOOKS_MIN_S` left; by command it is unbounded. With the target's objects gone in
  the forward case, the whole-tree fallback and a torn index's rebuild read
  the tag, never HEAD (the target). After a forward heal HEAD is the tag on
  `live`, so `--restore <ts>` judges its foreign paths as after any other
  repair. A failure before the checkout itself changes exits 0 at `--boot`
  only while no `live` row was judged half-written (after that, a failed backup
  included, 75). The guard then judges
  again and only its SAFE removes the state (byte-identical re-read); `guards`
  or `holds` (an edit off the move's paths) keeps it, its result naming the
  restore before what still holds, and exits 0; a kept "partial" record is
  rewritten "moving" (same byte-identical check), so the guard then reads it
  `holds`, not `mixed_tree` again; anything
  else is `unresolved` (exit 1). A target whose objects are
  gone (its root tree, or any subtree or blob classification reads) is healed
  by the whole tree against the tag and cleared by a clean-tree
  check. A main row is out of scope (exit 3; 0 at `--boot`). The engine
  writes its merges with `core.fsync=committed`. Each repair prints its report
  (the restore command included) and queues an alert (critical when anything was
  not the update's, the index was torn, or it did not heal); `REPAIR.json`
  and `manifests()` are the contract its readers (deploy health, the
  awareness check, the guardian's diagnosis) read. The readers REPORT and
  never judge a path; putting saved paths back is the repair's own job when
  it writes. The deploy-health collector `collect_live_repairs` reads every
  `REPAIR.json` through the repair's one loader, `load_report(dir, checkout)`:
  a report dir not named as `_backup_dir` names it, a symlinked dir, a
  `REPAIR.json` that is not a regular file (opened without following a
  symlink or blocking on a FIFO) of at most 4 MiB holding a JSON object of at
  most 20,000 rows, or a report whose `repo` is not the deploy checkout
  (`repo_root()`; the field must be a string with no NUL whose file-system
  bytes, `os.fsencode`, number at most 4,096, so a non-UTF-8 checkout path the
  writer stored still matches; checked before realpath, and a realpath error
  is a refusal) is refused whole, counted in `live_repair_refused:<n>` and named
  once in the server log; no git runs in a checkout a report names. A dir
  named more than 300 s ahead of the reader's clock (`REPORT_FUTURE_S`) is
  refused too. Only the newest eight report dirs by the loader's
  `report_order` (the ts in their name, then the pid as a number) are read;
  older ones are
  counted in `live_repair_unread_older:<n>`, an informational class (medium
  when alone). Per report the snapshot carries its ts, its backup folder, how
  many paths the update did not write were recorded there (every foreign row
  counts, flag-only and deleted ones too; no other row field is read), a result enum (`healed`,
  `healed-kept`, `unresolved`, `superseded`, `unfinished`, else `unknown`: no
  report string reaches the snapshot, the alert text or the alert key),
  `dismissed`, `unresolved` and `restore_refused` (the parts its last restore
  refused); `live_repair_saved:<n>` sums the reports neither `--dismiss`ed nor
  cleared by a restore (its `restore.restored_at` a string and
  `restore.refused` an int, never a bool, of 0). It loads the repair's module once per snapshot when any
  report dir exists (a module that cannot load, or lacks a name the reader
  uses, reads every report as refused and blanks nothing), and a linked worktree reads none.
  That module is the installed kit's while the kit is `ok`, so the reader
  judges what the writer that runs judged; otherwise the checkout's, which can
  differ (#3492 D2b). Every snapshot also carries the kit's state
  (`live_repair_kit.status`, each of its four git calls on a 5 s budget), report or none,
  and each state but `ok` is a finding, `live_repair_kit:<missing|partial|
  stale|corrupt|foreign>` (the kit read under `$HOME/.genesis/lib`, where every
  installer puts it; a HEAD that cannot be read is no state, never `stale`), whose awareness line names the reinstall:
  `python3 -I -S <repo>/scripts/lib/live_repair_kit.py install <repo> <home>`. The awareness paragraph
  names, per undismissed report with saved paths, its backup folder,
  `scripts/deploy_candidates repair-move --restore <ts>` (once both the
  installed repair kit and `scripts/deploy_candidates` include it; an exit 2
  "not available yet" means an older kit) and `--dismiss <ts>`, says a
  restore leaves uncommitted edits (tracked ones block deploy_code_only.sh and
  update.sh, untracked ones deploy_code_only.sh only under `src/`, `config/` or
  `pyproject.toml`), that a report nobody restored or dismissed is never
  pruned (disk_hygiene's deploy-backups prune asks
  `scripts/lib/repair_report_keep.py`, which keeps exactly what this count
  still counts, an undismissed report whose `hooks` is still `pending` or
  whose `hooks_before` names hooks it replaced, the
  restore run folder holding such a report's in-flight aside, and any report
  it cannot read) while a restored or dismissed report
  and other backups are pruned 90 days after the last write to their folder,
  and, for a report whose last restore refused parts, that its
  output names each and that a part it can never write goes back by hand from
  the folder's `tree/`, then `--dismiss`; the guardian's diagnosis shows the
  newest report's `restore.restored_at` and `restore.refused`, quoted; it escapes any text a database
  column cannot hold rather than losing the alert, and is replaced whenever
  the reports it names change. `GET /api/genesis/health` reduces
  `live_repairs` to an allow-list of its counts for a caller without the
  internal bearer or a verified session. `live_repair_hooks_pending:<n>`
  counts the read, undismissed reports whose `hooks` is exactly `pending` and
  whose `tag` is where the branch `live` points (the writer's own rule: `live`
  moved on means superseded); one `git rev-parse --verify -q
  refs/heads/live^{commit}`, bounded at 10 s, runs per snapshot and only when
  such a report exists, and a timeout or a failing git keeps the count. It has
  its own awareness line (readiness refuses every rebuild until the hooks are
  back) and is in the health route's counts; `live_repair_hooks_saved:<n>`
  counts the read, undismissed reports with a `hooks_before`, its awareness
  line naming each `hooks-before/` folder and `--dismiss <ts>`; each enters the
  alert's identity only when non-zero. A pending report whose commits are not full commit ids
  (a hand edit), or one older than the newest eight reports the reader reads,
  is kept by the prune and counted by no reader (accepted). `live_repair_unresolved` needs the
  newest report to say so (or to have no result after an hour) AND the
  shared guard, run at read time and only then, to call the update state
  `mixed_tree`: a run killed after its restore and before its result leaves
  no result, and only the tree says whether it healed (the next run removes
  a healed state without a new backup). The awareness check words every
  class (never paging).
  `--dismiss TS` and `--restore TS` take only a ts the writer's report name
  rule accepts (`report_ts`; anything else exits 2 before a path is built) and
  read the report through `load_report`; `--dismiss` rewrites `REPAIR.json`
  only under update.lock (30 s wait by default; still held, exit 1 and
  nothing written), so it cannot race a restore's own rewrite. A report
  `load_report` refuses (unreadable, or another checkout's) is dismissed with
  `DISMISSED.json` beside it, only in a real directory of this user's, and
  `REPAIR.json` is left as it is; deploy health, the guardian's pick and the
  deploy-backups prune all skip a folder holding it. `scripts/
  deploy_candidates repair-move --restore TS [--check]` passes through to the
  kit. `live_move_repair.py --restore TS
  --check` (#3492 PR B1) is the read-only judge of what a restore would
  write, in a second kit source, `scripts/lib/live_move_restore.py`, loaded
  from the kit's own directory like the guard. Its report and row rules and
  read budgets live in `live_move_restore_rows.py`, and its run-folder and
  origin rules in `live_move_restore_runs.py`, which loads the rows module;
  both are loaded by path from the same directory, so they ship in the kit
  beside it. It takes the repair's locks in
  the repair's order with a short wait (30 s; `--wait` honoured) and exits 1
  while any is held (naming the pid the update state records, if any), or
  while the guard calls the checkout `mixed_tree` or `guards`. It reaches
  `deploy-backups` by an fd opened from the resolved home without following
  a link and reads everything after through that fd; that folder and every
  node of the report dir (at most 200,000, never through a link) must be
  this user's, and every one but a symlink without group or world write,
  else the whole report is `other:not-owned <path>`, before `REPAIR.json` is
  parsed (a writer with this user's uid is out of scope: it can already edit
  the checkout). It
  first refuses the whole report if a row is not exactly what the writer
  writes (relative paths outside `.git`, at most 4,096 bytes, the sum of
  length x depth over the rows within the report byte cap; git modes and
  object ids; one stage-0 index entry or stages 1-3 once each; blobs only
  `index-blobs/<oid>` of the row's own entries; `saved_as` only
  `tree/<path>`; the writer's flag letters, classes and special shapes; an
  `integrity` other than `SAVED.json`, or a `SAVED.json` that is not a regular
  file of at most 32 MiB holding exactly `{files, complete}` with `tree/<path>`
  keys (a nested checkout's `.git` below a row's path is saved data; a first
  part `.git` is refused) and the writer's three record shapes; a report naming none, written
  before the record existed, is judged as before), or
  if a newer report of this checkout (by its ts, dismissed ones too; one
  naming another checkout is skipped) cannot be read, the newer reports
  together exceed one report's caps (4 MiB of REPAIR.json, 20,000 rows), or
  a ts names no date; the refusal names the newer report. Then, with
  HEAD's tree, the tag's tree and the index read once each, every part of
  every foreign row (its node, only where the repair changed and could reach
  it; its index entries, only where they differ from the tag's; its flag) is
  printed as `as-left` (the tag's state: the repair's), `already-restored`
  (the saved state, every saved copy it compares still the one `SAVED.json`
  records) or `other:<reason>`. A saved copy stands for its record's mode,
  the one the restore writes (a file's executable bit read as the repair reads
  it, S_IXUSR; a FIFO's without setuid, setgid and sticky), never the copy's
  own, so a copy chmodded after the repair changes no verdict. An as-left part counts as restorable
  only while HEAD's entries at, below and above the path equal the tag's
  (`changed-upstream`), the index there equals the tag's except at rows
  already restored (`index-changed`), no index entry sits at a parent, no
  parent is a symlink or a non-directory, and no newer report holds an
  overlapping path. A parent that is this report's own row, already put
  back, refuses none of these for its child (so a restore stopped between
  them still converges); nor does an index entry at a parent that is the
  tag's, as the repair left it, on a row that saved something else there (the
  restore's one index call replaces it, under the footprint check below), or
  a directory row's path still holding the tag's non-directory, for a row it
  covers (index and flag parts only; the restore writes the directory first). A symlinked or
  non-directory parent is decided before anything below it is read, and no
  directory, in the checkout or the backup, is walked through a link. A tag
  directory is compared on the tag's own paths only (an untracked cache in it
  changes no part), and only for a node part; the restore's own gate is
  stricter (it moves the whole directory aside): every other file there must
  be one git ignores (once moved aside, by the rules that moved with it: a
  rule inside the directory decides, read in the aside, else the checkout's
  outside it; and, as git does, nothing below a directory excluded by either
  is re-included by a rule inside it, each directory asked with `--no-index`,
  since one holding tracked files matches no rule otherwise, MEASURED on git
  2.43). A restored directory with extras git ignores (the
  server's `__pycache__`) still reads already-restored. An index part whose blob is
  neither saved (a regular `index-blobs/<oid>` hashing to it) nor in the
  object store is `other:not-saved`. Every file is hashed in 1 MiB chunks
  from an fd opened without following a link or blocking on a FIFO, and only
  while it is still the file its lstat saw. One check hashes no file over
  256 MiB, at most 2 GiB in all, and looks at most at 200,000 nodes; a part
  that would read past that is `other:too-large`. A symlinked or non-regular
  lock file is refused by name, never followed. A directory row's `entry`
  parts are the saved files whose bytes are not the move target's, or whose
  copy is not the one `SAVED.json` records (so a copy changed to the target's
  bytes is staged, and refused, never left out as the update's); only the
  foreign rows themselves when the target cannot be read; sockets
  and devices are `other:cannot-make`. A saved directory whose `SAVED.json`
  says `complete: false` is `other:no-hash`, a part that goes back by hand: a
  copy it never recorded and the backup lost since cannot be seen, so the
  directory could be built without it. Exit 0 only when every part is as-left
  or already-restored. It writes no report and no backup; like the repair, it
  creates `locks/update.lock` and `.git/genesis-checkout.lock` when they are
  missing.
  **The restore** (`--restore TS` without `--check`, #3492 PR B2b, a
  third kit source, `scripts/lib/live_move_restore_write.py`, which uses the
  check's judge; the check stays in `live_move_restore.py`) passes the same gates (and refuses a report
  with no `SAVED.json` whole, `other:no-integrity`, and one with a node part
  below another, `bad-report`), judges every part once under the held locks
  with the stricter gate, and writes only parts judged `as-left`; it never
  restarts anything. Each node part, the one `REPAIR.json` names in flight
  first: STAGE the saved node in a run folder
  `deploy-backups/<UTC time>-<pid>-<report ts>-live-move-restore/new/<path>`
  (made 0700 at the first write and named for its report, #4011, so every
  later run of that report finds it; a run that leaves no aside and no
  index-before.txt removes its folder; each file copied with its sha256 checked against
  `SAVED.json`, else `other:hash-mismatch`, a missing record
  `other:no-hash`, a null hash `other:too-large`; its mode the record's &
  0o777, so setuid, setgid and sticky never come back; a directory row built
  whole without the update's own files; a FIFO from its row's or record's
  mode); record the part in flight; move what is at the path to
  `<run>/aside/<path>` (folders made 0700); judge the aside again, each such
  read on a budget of its own, never the one judging every row spent (a write
  since the judge is put back and the part refused
  `changed-during-restore`); put the staged node in with
  `renameat2(RENAME_NOREPLACE)` through ctypes (the one move it makes, for
  every kind and the put-back, so nothing that appeared meanwhile is ever
  replaced); judge the aside once more (a write through an open fd is named);
  clear the in-flight record. A run killed between the put-in and that
  judgment leaves it to the next: the part `REPAIR.json` names in flight
  reads already-restored only while its aside is still what was moved there,
  else `other:changed`, naming the aside (`--check` too). The in-flight
  record is cleared only once its part is back or its aside holds nothing
  the restore did not move there: while the in-flight part's aside holds
  anything else (a write after the move, through an open fd), unless that
  part read already-restored or as-left by the resume rule (both judged the
  aside itself), the record is kept, and no part at that path, below it or
  above it is written (`other:inflight-unresolved`, naming the aside, in
  `--check` too; the in-flight part too, when its path holds the tag's state
  again); every other part restores (#4025 item 1). Every held aside the run
  folders show covers its path the same way, and so does an aside it cannot
  read or judge, so a hold still covers it after a later part's intent took
  the slot; a hold in a folder named before
  #4011 still stops every part, since only the in-flight slot finds it. So
  every run names it and exits 1 until what is there is moved out. An aside
  still holding the repair's own as-left copy (the part refused by a gate
  after a kill, or a put-back that failed) holds nothing back; that one read
  has its own budget. Moving the content out releases the parts it covers, and
  the in-flight path is then judged by what it holds: the saved node a kill
  after the put-in left there reads already-restored; a path a kill after
  the aside left empty, or one holding whatever appeared there after a failed
  put-back, goes back by hand, or the report is `--dismiss`ed. Every checkout-side call goes through directory
  fds opened one component at a time without following a link; a missing
  parent is made with `mkdir`, one at a time. `EXDEV` refuses the part
  `other:cross-device` and an unsupported RENAME_NOREPLACE (`EINVAL`,
  `ENOSYS`) `other:no-noreplace`, at the aside or the put-in, with nothing
  moved; there is no copy fallback. Then the index parts whose node (if any)
  is back go in ONE `git update-index -z --index-info` call: the saved blobs
  the object store lacks are written back first (each must hash to its
  name), and the whole index is read once right before the call; a part
  whose footprint (its path; for a stage-0 entry also every entry below it
  and a file entry at a parent, git's directory/file rule, MEASURED) holds an
  entry that is not one of this report's rows as the judge read it is
  refused `changed-during-restore`, a stage-0 part with a refused row below
  it `child-refused`, one whose footprint holds a flag (read with the index)
  that the restore does not set again after the call `other:flag-changed`
  (the call re-creates entries unflagged), and the footprint is dropped explicitly. A row
  whose index part is already back can sit in that footprint (an unmerged entry
  below a stage-0 file, which git keeps beside it, MEASURED on git 2.43): its
  saved entries are written again in the same call, never dropped. After the call
  the WHOLE index must be the one expected (those entries included), else every index part
  `index-skipped`, naming `<run>/index-before.txt`, where the footprint's
  entries from before the call were written (0600, `ls-files -s -z` records)
  before it ran; an index part runs only when the node part of its path and of
  every parent is back (`row-refused` otherwise, so a covered child waits for
  its directory row); a failing call (a session's git holding `index.lock`)
  refuses them `index-locked`. Flags go after the call (S skip-worktree, a
  lowercase tag assume-unchanged, s both: skip-worktree first, so the S a run
  killed between the two leaves reads as-left; a failure `flag-failed`), each
  only on the entry the judge read or the index call wrote, the index read
  once right before them (one a session staged since is `changed-during-restore`,
  never flagged; the same milliseconds residual as the index call), then one
  `update-index -q --refresh`, then a second judge that must read
  already-restored for every part written, and for a flag or an index part
  already restored whose entry the index call replaced (else `post-check`).
  Every run (and `--check`) also judges every aside in every run folder
  of the report (#4011, `runs.aside_parts`): an aside holding content the
  restore did not put there is an `aside` part, `other:aside-held`, named and
  counted refused on every run (so `restored_at` stays unwritten and the
  alert stays up; one that cannot be read on its folder's own budget is
  `other:aside-unreadable`); each part is keyed `<run>/aside/<path>`; a run
  folder (or its `aside/`) that is not this user's alone is
  `other:not-owned`, never skipped; a held in-flight record whose whole run
  folder is gone is `other:aside-lost`, said once (the record is then
  cleared), while an aside moved out by hand with its folder still there is
  a release; over 64 run folders refuses the report whole. Each folder's asides are read on
  their own budget (2 GiB, 200,000 entries), so `--check` on a report with many run folders
  costs time, never a wrong verdict. Folders named
  before #4011 carry no ts and are found only through the in-flight record.
  The deploy-backups prune keeps a run folder named for its report for as
  long as that report's folder exists.
  The files git ignores that a tag directory held when it was moved aside
  (a server's `__pycache__`) stay in its aside: a tag directory is a node
  part only where the repair saved a file or a link there (one whose disk node
  is a directory, or nothing, is no node part; its files are rows), so they
  never have a directory to go back to. Every `--restore` names them, from every as-left aside of every run
  folder, so a run killed before naming them loses nothing; they never
  withhold `restored_at`.
  `REPAIR.json` gets a `restore` block, `{inflight: [run, path, "node"] |
  null, refused: <int>, restored_at: <str> | null}` (no per-part list; the
  output carries those), rewritten under update.lock after a re-read;
  `restored_at` only when nothing was refused, and a re-run that changes
  nothing writes nothing. A failure to write it stops the run, naming the
  part in flight and the run folder. The resume rule lives in the judge, so
  `--check` agrees: a node part reads `as-left (interrupted restore ...)`
  when the in-flight record names it, its path is absent, the run folder and
  every folder the restore made under its `aside/` are this user's with mode
  0700 (the aside itself, the checkout's own node, only owned), and the aside
  is the as-left state; an aside that is not names where that newer content
  is. The output gives one line per part (`restored`, `already-restored` or
  `refused:<reason>`, with a note where things are), a summary, the restored
  paths and what they now block (tracked edits: deploy_code_only.sh and
  update.sh; untracked ones: deploy_code_only.sh, only under `src/`,
  `config/` or `pyproject.toml`), the run folder (kept while its report is),
  the ignored files a directory moved aside held, and for a
  part it can never write (`cannot-make`, `target-unreadable`, `too-large`,
  `no-hash`) to put it back by hand from the report's `tree/`, then
  `--dismiss`. Exit 0 when nothing was refused, else 1. Residuals, named: a
  session's git that stages in the milliseconds between that full index
  read and the call (git has no compare-and-swap for the index; owner
  ruling: accepted); disk_hygiene's prune takes no lock, so a report over 90
  days old can vanish mid-restore (reads then fail, each part checks its
  staged copy first, nothing half-written); a same-uid writer can forge a
  report; a filesystem without RENAME_NOREPLACE, or a home on another
  filesystem than the checkout, refuses every node part by name; a resume can
  undo a deletion a person made between the put-in and its record; a
  restored `.gitignore` of `*` hides extras in its directory from the
  already-restored check; a saved directory's empty subdirectories are not
  rebuilt (they stay in `tree/`); a server importing from a directory moved
  aside fails there until it restarts; every git call of the repair and the
  restore runs with `core.fsmonitor=false` and `core.hooksPath=/dev/null`, but
  a clean filter a `.git/config` driver and `.gitattributes` name still runs on
  the closing `--refresh`, as in any git call in that checkout.
  `--post-merge` on `live` never runs the engine. What is recorded and sent to
  the host guardian is the origin/main commit `live` is built on.
- **_config_overlay.py**: `.local.yaml` deep-merge (user config dir first;
  dicts merge, lists REPLACE wholesale); dependency-free by design to stay
  import-cycle-safe.

## 13. Modules, skills & self-extension

The pluggable edges: capability modules, the skill library, and the pipeline
for contributing code upstream.

```yaml subsystem-map
entry: modules-skills
modules: [modules, skills, contribution, bookmark, workflows]
verified: dd9fda6e7 2026-12-21
```

- **modules/**: capability modules are "hands, not brain" — a module may
  observe Genesis but never participates in cognition, and MUST NOT set
  `source_subsystem` on memory writes (test-enforced). Two-phase load
  (config/modules/*.yaml + auto-discovery; YAML wins), enabled-state persisted
  in DB. Shipped: content-pipeline (enabled, ALL auto-features OFF),
  crypto-ops, prediction-markets. GROUNDWORK: autonomous-distribution.
- **skills/**: skills are directories with SKILL.md — registration is catalog
  generation (`scripts/generate_skill_catalog.py` scans `.claude/skills/`,
  `src/genesis/skills/`, `~/.genesis/skill-library/` →
  `~/.genesis/skill_catalog.json`; refresh is prompt-hook-triggered, NOT a
  scheduler — `skill_injection_hook._ensure_catalog_fresh` spawns a detached
  regen when the catalog is missing or >1h stale, `_CATALOG_MAX_AGE_S=3600`,
  serving the next prompt), consumed by the injection hook and by
  autonomous-session resources. The hook scores only whole-word skill-NAME
  tokens and frontmatter `keywords:` (never description prose); everyday words
  in `_NAME_TOKEN_STOPLIST` never score as name tokens, and a library skill in a
  vendor plugin bundle (`skill-library/<vendor>/<bundle>/skills/<skill>`)
  scores only when the prompt names that vendor (`_vendor_of`,
  `_VENDOR_ALIASES`; the stoplist is skipped once it does). Skill refinement is
  propose-only: `learning/skills/applicator.py` STAGES a proposal for human/CC
  review and never writes a skill file. Recording it as a tracked
  cognitive-file modification is DEFERRED — no ledger pre-image is captured
  under propose-only; the apply/resolve path that would create one is a
  follow-up (future WS1 `enforce`).
  Voice-master exemplars are on the contribution FORBIDDEN list.
  Manual-only catalog entries (`disable-model-invocation: true`) receive no
  hook nudge or executor suggestion/assigned/delegated body injection, while
  explicit foreground lookup and the inventory remain available. Usage retains
  them as not nudge-eligible. Activation requires explicit catalog regeneration
  and restarting cached consumers; see `docs/reference/manual-only-skills.md`.
  Run `python3 scripts/export_agents_md.py` in a worktree when skills or MCP
  tools change. Commit the [portable inventory](../reference/capability-surface.md)
  of skills and action tools and any update to its lookup link in `AGENTS.md`.
  The exporter excludes memory and cognitive tools. A plain link keeps the
  inventory outside the [client instruction budgets](../reference/harness-parity.md).
  The skill LISTING Claude Code sends every session has its own budget,
  `skillListingBudgetFraction` in `.claude/settings.json` (0.02; CC's default is
  0.01). The budget in characters is the model's context window × the model's
  characters per token × the fraction, so a smaller window gets a smaller
  listing. Over budget, CC (2.1.299) keeps every skill's name but drops the lower-
  priority skills' descriptions, and logs `Skill listing over budget` only in a
  debug log. MEASURED 2026-10-21 on one install: 122 skills needed 41,712 chars
  against the default's 30,000 for each of the `sonnet`, `opus` and `haiku`
  aliases; at 0.02 none of them warns. A model with a 200k-token window gets
  about a fifth of that, so it still drops descriptions at 0.02. The setting
  applies only to sessions launched at a checkout's root (the main checkout or a
  worktree): CC reads project settings from the launch directory, and a session
  started in `src/` was measured to keep the default. Most dispatched sessions run
  outside the repo (`background_session_dir`, see `cc/invoker.py`) and keep 0.01
  too; `--settings` does not carry this key (#3543). Re-measure
  with `claude -p --model <m> --debug-file <f>` when the catalog or installed
  plugins grow, or for a model with a smaller window.
  The shared guard parser (`scripts/hooks/shell_parse.py`) carries nested
  structural uncertainty and heredoc completeness independently. It reads a
  launcher's payload as a segment of its own, marked `Segment.carried_by`
  (`_launcher_payloads`, #2997): `find -exec/-execdir/-ok/-okdir`, `busybox` and
  `toybox` applets, `flock`, a `-c alias.<sub>=` git alias, `git submodule
  foreach`, `git rebase --exec`, `git bisect run` and a `git-<verb>` binary. A
  payload that runs in another directory adds an ancestor fact the validator
  reads as "directory unknown". A payload only ever adds segments: one that is
  over the per-segment count, over its own work budget, too deep or unreadable
  is dropped alone, never blinding the command, and kept as text on its
  launcher's `Segment.dropped`; a payload's whole subtree runs on its own work
  budget. The push guard refuses a push, merge or PR create found in a payload
  rather than judging it as typed, refuses a dropped payload that names git or
  gh, and refuses a modelled launcher whose text spells a gated operation it
  misread. It directs recognized low-level Git publishing operations to
  `git push` in foreground and dispatched sessions, after enforcing the
  existing subagent publication policy (#5315).
  A program named by a variable stays unread, carried or typed (#4561). Unopened forms (config keys that run a
  shell, `--config-env` aliases, the launchers listed below) are tracked on
  #4561. Proven inert
  fragments retain narrow relief; complex valid heredoc forms can still be
  refused. See `docs/reference/shell-parse-completeness.md` for the boundary.
  For hash-free scanner inputs, its unquoted scanner consumes backslash/non-newline
  pairs as word data. Hash-containing calls keep the earlier backslash handling
  to avoid a comment/quote regression; generic #3257/#3264 remain partial/open.
  A `#` that starts a word at bash's top level opens a comment the scanner skips
  (#3473), except in commands containing `<<`. Comment and double-quoted
  substitution boundaries the legacy scans may misread are refused, never
  accepted (#3713 PR 1; same reference doc).
  Existing continuation, heredoc proof, size bounds and nested refusals remain.
  A word that chooses the program and is written in bash locale quoting
  (`$"…"`) is reported, not decoded: `_BLIND_LOCALE_PROGRAM`, with the
  untranslated reading on `Segment.locale_program` as a candidate that is never
  `exe`. The push guard refuses when that candidate is `git` or `gh`, and
  `unresolved_verb_programs` carries it to the commit and discard guards. A
  shell (`_NESTED`) handed its script, or the `-c` that selects it, in that
  quoting is reported as `_BLIND_LOCALE_SCRIPT`, with the untranslated script on
  `Segment.locale_script` (a candidate, never parsed); `locale_candidates`
  mention-scans it for git and gh, and the push, commit and discard guards
  refuse on that. A body the parse rebuilds from tokens (`case` arm, function
  body, `coproc`) is read the same way one level down (`_plain_reading`).
  `destructive_command_guard` and `protected_paths_guard` refuse on either cause
  when the command names a removal, as on any blind spot. Not reported: the
  same quoting in any other option or operand, or in the payload of a launcher
  the parser does not open (here-string or pipe into a shell, `parallel`,
  `taskset`, `ssh`, `trap`, `at`, `$SHELL -c`, positional-argument or
  substitution-built scripts, variable-named programs). Guards that do not
  read the blind spot (`full_suite_guard`, `worktree_cwd_guard`,
  `pr_open_review_gate`, `issue_premise_gate`) are unchanged by it.
  The Codex review hook in `.codex/config.toml` checks commit and request
  budgets by default. Owner-attended review and multipurpose sessions can
  launch with `GENESIS_CODEX_COMMIT_REVIEW=1` to run the shared commit checker
  with strict worktree markers, review depth and reflection. The primary
  checkout's adapter verifies the target reflog and managed or owner-pinned
  Git callback. The opt-in admits staged-only commit forms and requires
  exclusive worktree use. The pre-execution check cannot lock the index through
  Git execution. Approval requests stop for owner handoff. This covers recognized
  shell actions and adds no lifecycle registration. See `docs/reference/codex-review-stop.md`.
  The shared budget accepts issue-comment churn between its two reads only when
  both complete policy projections are successful and identical. Counts,
  confirmation consumption, findings, reflection keys, marks and reviewer
  attribution participate; real policy changes still return unknown, and an
  exhausted budget still requires approval. Head/review/ancestry checks remain.
  Ordinary Codex 0.173.0 sessions also use `scripts/codex_shared_guards.py`
  for the shared shell safety decisions and file guards on patch targets.
  Completed denials and approval-required decisions stop the tool. Individual
  guard errors and timeouts warn while completed decisions still apply. Native
  dispatcher failures stop the tool. The project loads guard code from the
  primary checkout and passes the native tool's working directory into the
  shared guards. Paired Bash events report tracked changes to the primary
  checkout using the same advisory as Claude Code.
  Ordinary Codex sessions discover the canonical development, spec, build and
  closing skills via repository symlinks. The external-client skill documents
  the current review workflow and the limits of Codex enforcement.
  A separate, inactive `scripts/hooks/codex-validator-adapter` translates native
  validator calls to the existing guards concurrently. It requires an absolute
  Bash cd/exit opener terminated by a newline, confines patches to validator
  scratch roots, translates asks
  to denials and preserves advisories. Six source-bound publishing-allowance
  tests retain direct evidence only; separate independent-state controls verify
  the actual ask/refusal and existing push-cache effects. Its Bash-only role
  guard independently blocks publication, main checkout moves, named live
  service/store writes and protected output paths. Canonical optional parser
  facts retain wrapper, assignment, source-scope and occurrence identity without
  changing existing Segment consumers. Ordinary configuration and launcher
  activation remain separate. See
  `docs/reference/codex-validator-boundary.md`.
  The owner-run `scripts/codex-validator` entry prepares a dedicated private
  Codex home, keeps the project layer untrusted and verifies the enabled trusted
  adapter plus exactly two validator MCP servers through fresh native discovery.
  Check/run compare physical hook and launcher import bytes/types/Git modes to
  an explicit qualified commit, require clean tracked main files and no detected
  deployment, and retire their inspection process group before continuing.
  An explicit owner branch-test mode runs the branch entry with main-root
  policy, guards, MCP servers and cwd. It checks both physical source trees;
  only the two new launcher files are omitted from main's comparison. Flagged
  prepare/login require that same qualification before state changes. Normal
  linked-worktree refusal remains. The model-turn smoke check is owner-run.
  Explicit login accepts `--device-auth` for headless authentication.
  Inspection/run disable account-connected Apps through fixed CLI arguments
  and verify that effective setting, retaining the exact two-server boundary.
  A contained compatibility workflow extends the existing native fixture driver
  for explicitly handled app-server requests and freezes its source/binary/case
  manifest before execution. It checks native command approval, canonical guard
  ask versus denial, resume, required MCP failure, dispatched provenance and
  ready-descendant cleanup with synthetic loopback responses and harmless
  effects. Independent copied-artifact readback refuses incomplete or stale
  evidence; no production provider, native auth, lifecycle enrollment or live
  policy is added. See `docs/reference/codex-native-harness.md`.
  A separate 17-case MCP elicitation experiment has its own frozen manifest and
  reader. Proper approval metadata, data-form controls, request binding and
  physical sink ordering are tested independently; synthetic fixture results
  confer no production action authority or human-frontend qualification.
  Its isolated frontend declares standard form input and a root user thread;
  this permits the data-entry Never control without exempting proper approvals.
  Initial native results were 15 passed / 2 failed; corrected expectations and client
  declarations require a fresh complete run before qualification.
  The elicitation reader checks all retained frames and binds interruption
  server terminals and reader-thread completion receipts to their inputs.
  Normal receipts must follow their own fixture outcome; interrupted completions
  must follow their successful typed interrupt RPC acknowledgement in the raw
  stream, including when completion is received during flush.
  Foreign/stale controls finish on a current decline; EOF requires fresh
  root/writer liveness, same-census ancestry and frozen known-child retirement
  before fallback cleanup. Independent golden replies and atomic provider
  indexing pin these witnesses; final contained verification remains required.
  The managed installer and native qualification share the Codex reference.
  The validator verifies both executable digests before startup and requires
  an explicit one-launch owner override for an unqualified binary. Startup
  inspection checks configuration and discovery. Actual tool decisions are
  exercised during release qualification.
  Release-time native allow/deny controls do not certify future clients.
  It supplies no service/timer wiring, copied credentials, deploy authority or
  lifecycle enrollment. See `docs/reference/codex-validator-launcher.md` for
  operator commands, source inventory, permitted MCP startup effects and races.
  Codex's project config (`.codex/config.toml`) starts all four Genesis MCP
  servers by resolving `scripts/codex_owner_mcp.py` relative to the Git checkout
  root. The launcher reuses the external
  launcher's environment scrub and main-checkout resolution. An unmarked Codex
  run is the owner's: the ordinary bootstrap, every tool, labelled
  `GENESIS_CALLER_PROFILE=codex` (calls logged to `client_tool_calls`); read
  tools are pre-approved in the config and all other tools use its prompt tier,
  including new tools. A run Genesis starts unattended (`util/codex_cli.py` sets
  `GENESIS_CC_SESSION=1`, forwarded through `env_vars`) gets
  `--external-client` and the health/recall floor, and no outreach or recon
  server. Memory initialization skips Claude's pending plan-bookmark file for
  both: the external profile through `process_pending_bookmarks=False`, a
  labelled caller per call. Ordinary Claude Code memory initialization keeps
  that processing enabled.
  The standalone server enforces the `external` or `validator` tool profile
  during discovery and direct calls. External retains its health/recall floor;
  validator additionally admits memory_store, eligible private follow-up CRUD
  and evidence-derived pr_verification_close, gated to preview until calibration
  opt-in. Middleware scopes the role to each call and resets it on exit.
  The existing memory pipeline's partial-write limits remain; these profiles
  add no session lifecycle authority. Other tool bodies remain inadmissible.
  External health initialization skips the LLM router, dispatch queue setup,
  and campaign wiring. Profiles constrain tools, not an operator's host access.
  The separately launched validator can admit one canonical invocation of
  `scripts/codex_validator_request.py` through its native shell hook. Its
  bounded, private UUID request files use strict JSON and a closed operation
  schema. `serving_status` and `serving_verify` project one invocation of the
  existing deployment status tripwire, with bounded collection and scoped SIGTERM
  cancellation through owned-child cleanup. The request CLI sanitizes cancellation;
  these observations are not functional verdicts. Request creation and retirement
  use the admitted workspace patch path. Verification recording is implemented
  behind the calibration preview gate; publication remains GROUNDWORK. This
  boundary has no
  activation wiring in the ordinary project configuration. Its dedicated
  launcher must establish private workspace modes and umask before activation.
  In a linked worktree the launcher sets `GENESIS_REPO_ROOT` to
  the main checkout, which owns the live database and secrets. This gives Codex
  on-demand access without registering its transcript,
  creating a charter, or joining Genesis foreground/background lifecycle
  management. Recall remains read-oriented rather than side-effect-free: its
  normal retrieval-use metadata may still be updated.
  `file_tracker_issue.py --comment-on` adds privacy-scanned issue/PR timeline
  comments through the existing tracker/snapshot pipeline. It submits once and
  reconciles uncertain outcomes by exact-body reads, never an automatic retry.
  `.agents/skills/validating-merges` links to the canonical skill with explicit
  Codex MCP mapping, no lifecycle enrollment and no deploy/fix/push/merge rules.
  Discovery alone does not qualify or activate the dedicated validator.
  Scoped verification at this stamp covers foreground discovery. The
  code-intelligence skill gives explicit lookup routes. Claude's optional
  `.claude/code-intelligence-pilot.json` adds question-specific guidance
  for foreground work and supported exploration subagents. It can point to
  calls in Python text already returned by Read and records private session
  counters. It grants no tools and starts no provider. See
  `.claude/docs/code-intelligence.md` for scope and fallback.
  The disabled Codex GitNexus profile retains a 15-tool rollback allowlist
  through `.claude/mcp/run-gitnexus`, reusing the existing installed-version and
  Node pin checks. It adds no Genesis writers or lifecycle integration. GitNexus
  snapshots can be stale; connection startup does not rebuild an index, and
  source-editing `rename` and group-metadata `group_sync` are excluded. Raw
  Cypher and incidental cache/recovery effects remain; this catalog is not a
  side-effect-free server contract. See
  `docs/reference/codex-gitnexus.md` for native qualification and configuration.
  `web-research` is the shared method for foreground sessions, the
  `genesis-researcher` subagent, and research-profile background sessions;
  task risk and breadth select its depth. Tier-2 `research` resources resolve and
  inject that delegated method before tool-less autonomous API dispatch.
- **contribution/**: `python -m genesis contribute <sha>` — sanitize-then-PR
  upstream, pseudonymous. `sanitize.scan_diff()` is FAIL-CLOSED (8 scanners;
  any finding stops). Its forbidden-globs floor duplicates
  `config/protected_paths.yaml` — keep in sync. **Leak-detection is three-layer,
  no private value hardcoded in tracked source** (a public scanner must not name
  what it redacts): (1) generic CLASS patterns in the tree — all RFC1918, CGNAT,
  fc00::/7 ULA, `/home/<user>` shapes, reusing `scripts/check_portability.sh`
  vocabulary; (2) EXACT install values in the local, generated fingerprint file
  (`~/.genesis/release-fingerprints.txt`, see `contribution/fingerprints.py`) —
  consumed by `_check_fingerprints`, the commit-msg hook, and the pre-push hook;
  (3) the same exact values in the `GENESIS_PRIVATE_PATTERNS` CI secret. CI is
  WARN-not-block on the broad classes (never hard-blocks a contributor's legit
  RFC1918 example); only exact-value matches hard-fail, on canonical non-fork
  PRs and pushes. The CI scan runs on PRs to main and pushes to main
  (`ci.yml`, required check `leak-detector`) AND on every push to every other
  branch (`branch-leak-scan.yml`, advisory check `branch-leak-scan`, which also
  scans the branch's commit history with gitleaks), so a branch with no PR is
  still scanned; both call `scripts/ci/leak_scan.sh`. Scan logs name
  `path:line` only, never the matched text.
  Procedure: `public-repo leak-detection design`.
- **bookmark/**: two-tier session bookmarks stored as episodic memories +
  a lookup table; enrichment runs on surplus compute.
- **workflows/**: YAML DAG executor — GROUNDWORK(workflow-engine), built with
  NO runtime caller. Not live; do not treat as a capability.

## 14. Reflex arc — self-bug detection & repair

The afferent nerve for Genesis's own screaming bugs: detect `task.failed` /
`job.failed` exceptions, fingerprint/dedup them, and (later phases) diagnose →
card → fix under a human-gated tier model. **PR1 (dark) + PR1.5 (observability)
+ PR-2b (job.failed intake) + PR-2c (manual resolve/dismiss with verdict)** —
ingestion, its watch surface, and the human exit lane; no auto diagnose/fix
sessions/LLM yet. Its design spec is an INSTALL-LOCAL doc (design docs are
local, and `docs/superpowers/` was removed from the public tree) — it is not a
path in this repo, so do not send readers to one; the code plus this entry are
the authoritative description here.

```yaml subsystem-map
entry: reflex-arc
modules: [reflex]
verified: 4cc75d50 2026-08-05
```

- **reflex/**: `fingerprint.py` (pure: normalize task name, line-number-free
  frame tail → stable sha, `class_key = ErrorType×subsystem` from the deepest
  genesis frame), `config.py` (`ingest_enabled` gate, default OFF +
  `GENESIS_REFLEX_INGEST_OFF` env kill), `ingest.py` (`ReflexIngestor` —
  bus subscriber ENQUEUES only to a bounded queue; a `tracked_task` worker
  drains + upserts off the event-bus dispatch path). Wired at
  `runtime/init/reflex.py` (after `tasks`), which installs the **default
  event bus** for `tracked_task` (`util/tasks.set_default_event_bus`) ONLY
  when ingestion is enabled — before this, ~63 of 66 `tracked_task` sites
  emitted no failure event.
- **Tables** (`reflex_signals` upsert-deduped by `fingerprint`;
  `reflex_diagnoses`; `reflex_verdicts` = the taste corpus, never pruned).
  Later-phase columns/statuses ship now so the lifecycle CHECK never needs a
  rebuild migration.
- **Afferent sources**: `task.failed` (from `tracked_task`) is the original
  nerve, but it is a near-empty channel — Genesis's background loops catch their
  own exceptions and never reach the `tracked_task` done-callback (0 events in
  108d, verified two installs). The **funnel (2026-07-23)** adds the real
  stream: `runtime/_job_health.record_job_failure` emits a throttled
  `job.failed` for every exception-driven background-job failure (see the
  scheduled-job telemetry entry). **Ingested as of PR-2b**: `ingest.py`
  consumes `task.failed` AND `job.failed`, guarded on `error_type` presence so
  only real exceptions become signals (a reason-only failure has no
  `error_type` and stays in the job-health/Sentinel lane — the
  `failure_details` contract).
- **Trap**: BOTH `task.failed` and `job.failed` are carved out of the ego
  reactive path (`runtime/init/ego._is_reflex_owned_event`) — reflex owns that
  class; the ego's message-keyed dedup can't absorb variable-payload failure
  bursts (a documented storm mode in `ego/cadence.py`).
- **Observability (PR1.5)**: aggregates on `db/crud/reflex_signals`
  (`count_by_status` / `top_class_keys` / `list_recent`) feed four surfaces —
  the `reflex_status` MCP tool (process-portable: config + DB only), the
  in-server health snapshot (`observability/snapshots/reflex.py`, reads live
  ingestor counters via `GenesisRuntime.peek()`, degrades to DB-only),
  a `reflex` block in `status.json` (isinstance-guarded; consumed by the
  standalone health MCP), and a dashboard overview card (`reflexSemantic()` —
  deliberately NOT in `overallHealthSemantic()`: a detected signal is the
  subsystem working, not the system degrading).
- **A4 sweep**: remaining fire-and-forget bare `create_task` sites wrapped in
  `tracked_task` (`cc_fallback_probe`, `escalation` ×2); awaited-elsewhere
  sites (`knowledge/orchestrator` tree_task, `health_data` single-flight,
  `events._db_writer`) stay bare with in-code comments — wrapping would
  double-report exceptions their callers already handle.
- **Human exit (PR-2c)**: `reflex_signal_resolve` MCP tool moves a signal to a
  terminal status — `fixed`→`resolved` (real bug fixed out-of-band, e.g. a
  normal PR; no verdict row, it isn't a card judgment), `not_a_bug`/`wont_fix`→
  `dismissed_*` + a taste-corpus verdict (`db/crud/reflex_verdicts.record`, the
  first writer of that table; `verdict_point='diagnose_card'`). Idempotent on
  terminal signals; the status transition is guarded on the observed status so a
  race is a conflict, never a clobber. Until the auto diagnose lane ships this is
  the ONLY way a signal leaves `new`.
- GROUNDWORK: auto diagnose lane (PR2), fix lane (PR3) — `reflex_diagnoses` has
  no writer yet and the card/gate/dispatch flow is NOT built. `reflex_verdicts`
  is now live (manual dismissals, PR-2c); its diagnose/fix/promotion verdict
  points remain groundwork.

## 15. Work board — Projects v2 front end and open questions

The work board lives on a GitHub Projects v2 board: GitHub owns the cards,
columns, positions and dependencies (native `blockedBy` / sub-issues), and
Genesis mirrors none of them. Genesis keeps three local stores and the glue
around them. **What exists today:**
- the stores, the `board` mode lever, and the open-question tools;
- the Projects v2 adapter and its idempotent setup script;
- promotion of a private record onto the board;
- the reconciler, which reads the board every tick and in `live` fills empty
  Status columns, adds missing open items and records promoted cards' ids,
  and its two read tools;
- the builder launcher, which starts one builder in a tmux slot for a card
  moved to Build, once a hand edit has armed it (off by default).

The bookkeeping move to In Review (#4400 Part 2) and the Genesis status are
follow-on work. The shipped mode is `off`.

- **Reconciler** (`board/reconciler.py`; bootstrap step `board`,
  `runtime/init/board.py`, a 5-min `CronTrigger` on the learning scheduler,
  `max_instances=1`). Each tick:
  - reads nothing while paused, in mode `off`, or with no project configured;
  - otherwise reads the WHOLE project (a short read raises) and the tracker's
    own open totals, and counts cards by Status, Genesis field and kind, plus
    coverage: open tracker issues and PRs on the board against the repo's open
    total;
  - logs one `drag` event per In Progress or Build card per Status change
    (detail `status` names the column), keyed `item@<Status updatedAt>`. That value moves on a real Status change and on
    nothing else (MEASURED 2026-10-04 on a private sandbox, with a control);
  - flags `observed_late` from the clock alone (older than one interval plus
    slack), never from stored state;
  - after a good read, runs the write phase (#4400 Part 1). In `live` only,
    re-checked before each write: records the card id on each `board_links`
    row whose issue now has a card; fills an EMPTY Status (In Review for an
    open PR and for an issue with an open closing PR in the tracker repo from
    a branch of it, else Proposed; each card is re-read just before its write,
    so a card someone moved, even mid-tick, is never touched); and,
    when open repo items are missing from the board (archived cards count as
    on it), lists the repo and adds each one Genesis never added before, so an
    owner's removal sticks (`prune` never deletes `item_added` rows). A listing
    that finds nothing to add is not repeated while the gap holds, for up to an
    hour. Status writes go through `projects_v2.set_status`, an allowlist that
    refuses In Progress, validated before anything is audited or spent. A
    Status write is audited before its request (`<item>:<to>:<tick>`); an add
    is recorded after it succeeds (`<content id>:<tick>`), so a failed add is
    retried. GitHub writes go 1 s apart, at most 16 per tick (what binds on the
    normal schedule) and 200 per rolling hour counted from those rows (what
    bounds extra ticks). A failed request (an HTTP error, a timeout, a rate
    limit) stops the tick's writes; an error about one item skips that item.
    Outside `live` the summary carries would-write counts (`dry_run`) and
    nothing is written;
  - then runs the builder launcher (below) on every tick except a failed pause
    check, with the cards only from a good read; its summary is the
    `launcher` block, and its error is a job failure;
  - ALWAYS emits a `board` heartbeat (DEBUG) carrying the summary, in every mode
    and while paused. So the pulse is not pause-gated and has no enable check,
    and in mode `off` it is effectively a learning-scheduler canary.
  A clean tick records job success, and so does a rate-limited one; a read
  error publishes `last_error` and no counts, and records a failure. Any other
  write failure records a failure too, with the read's counts and the writes
  already made kept. The step raises if the learning scheduler is
  missing or stopped, so the manifest names that cause instead of the board.
- **Builder launcher** (`board/launcher/`, spec E ticket E3a). Armed only by
  `builder_launch: {enabled: true}` (the literal) in `board.local.yaml`, on a
  valid mode other than `off`; `settings_update` refuses the key. Only
  `enabled: false`, the board's own `enabled: false` or the kill switch
  disarms it for good: a session can set `mode: off` back to `propose_only`.
  Each pass with the mode off records `launcher_disabled`, so setting it back
  starts a new cutoff (cards already in Build are listed, never launched). The levers
  beside it (`capacity` 1, `min_free_gb` 4, `login_margin_hours` 6,
  `first_slot` 9) are range-checked (`config.builder_launch_settings`).
  - Arming changes are recorded (`launcher_enabled` / `launcher_disabled`); a
    move not later than the latest enable never launches (a disarm seen
    mid-pass is recorded at once), and the cards in
    Build at enable are listed to the owner once.
  - For each card in Build in the tick's read, keyed `k = item@<Status
    updatedAt>`: absorbs a move for an issue that already has a live builder;
    HOLDS (`launch_queued`, keyed `k#q:<kind>`, one owner line per reason) on
    capacity, free memory, a login expiring within the margin or unreadable,
    a missing prompt template, slot script or builder guard
    (`scripts/hooks/builder_guard.py` named in `.claude/settings.json`), or a
    slot door refusal (retried only once the door's own capacity decision,
    asked live, would admit);
    REFUSES (`launch_refused`, final for k) a card that is not an open issue
    in the tracker repo, an author outside OWNER / MEMBER / COLLABORATOR, an
    edit after the move, incomplete premise checks
    (`scripts/premise_gate.py check`, run with `GH_REPO`), or an open closing
    PR. A failed read is retried next tick, never refused.
  - Then: writes the body snapshot and the rendered `config/BUILDER_PROMPT.md`
    under `~/.genesis/builders/<N>/`; records an approval row
    (`builder_launch`, `costly_reversible`) resolved
    `board:move:unattributed` (classified `unknown` on purpose) and consumed
    BEFORE anything starts; writes `builder_launching` (slot, session id,
    worktree, systemd unit); runs `scripts/cc-slot.sh launch` through
    `systemd-run --user --wait`, which passes the door's exit code through
    (MEASURED: 0, 64, 75). Up = a tmux session carrying the key:
    `builder_launched`. Exit 75 is not a strike; other failures are
    `launch_failed` strikes, and the third stops the move and tells the owner.
    systemd stops the unit itself at `RuntimeMaxSec` (the launch timeout),
    restart or not; an attempt a restart interrupted is settled from tmux and
    the unit's state.
  - Run state is derived, never read from events: a place is a live tmux
    session carrying a key whose issue (`GENESIS_BUILDER_ISSUE`, pinned on that
    session by the slot door) is neither CLOSED nor has an open closing PR, or a
    running `genesis-builder-*` unit (`systemctl list-units`). A session with
    no pinned issue holds its place; an issue whose card left the board is read
    live. The host reads live in `board/launcher/probes.py`.
  - **Watch** (`board/builder_watch.py`, ticket E3b), every pass, armed or not,
    before any launch: a builder whose tmux session is gone is `builder_exited`
    (status from `~/.genesis/logs/cc_exit_<slot>.log`, one owner line, never
    relaunched), or `builder_closed` when its issue has an open closing PR. With
    a good board read, a builder whose card is back in Ready or Proposed (no
    open closing PR) is stopped with SIGTERM to its claude and its session
    closed (`builder_paused`), and one an hour past its PR's creation with no
    client attached is closed (`builder_closed`). A stop writes its row only
    once the session is confirmed gone. A held move whose card left Build is
    `launch_withdrawn`.
  - **Resume:** a Build move for an issue whose newest earlier builder was
    paused or exited (not closed) relaunches it with `--resume` and the same
    session id, when its conversation file
    (`~/.claude/projects/<checkout path>/<id>.jsonl`) and its worktree both
    exist; otherwise it starts fresh and the owner's line says why.
- **`board_status`** reads the stored heartbeats only, never GitHub: the newest
  pulse (alive, mode, error) and the newest SUCCESSFUL read with its age,
  including that tick's `writes` block (None on a summary from before #4400).
  The dashboard's read-only **Board** tab (#4510; `dashboard/routes/board.py`,
  `GET /api/genesis/board`, `partials/tabs/board.html`) returns this same
  function's output unchanged, so the tab and the tool cannot disagree, and it
  never calls GitHub. It fetches on every entry and every 60 s while open,
  shows each count with its denominator and age, renders a missing value as
  "unknown", and shows the newest pulse's age beside an older summary's.
  **`board_item`** reads one issue or PR live (nothing while the mode is
  `off`): its card on the configured
  project (matched by owner AND number), GitHub's blocked-by list (flagged when
  truncated), unverified open questions blocking it, and its promotion link.
  Both are in the reflection read allowlist.

- **Projects v2 adapter** (`board/projects_v2.py`):
  - GraphQL travels over `gh api graphql --input -`, so nothing reaches argv;
  - every `errors` entry raises, so an error is never read as empty data;
  - an items read that comes up short against `totalCount` raises;
  - a single-select options update always re-sends existing option ids, so no
    card loses its value.
  Query shapes are adapted from precursor-kanban (MIT).
- **`scripts/board_setup.py`** (dry run unless `--apply`; `--write-config` lets
  a run that creates the project record `project_owner`/`project_number` in the
  board overlay, the only writer: `settings_update` rejects both keys, as it
  rejects `mode: live`):
  - works ONLY on the project recorded in the board overlay, or one it creates
    and records; it never adopts a project by title, so a same-titled project
    nobody recorded is a refusal (record the one you mean, or rename it); a
    recorded project must exist, be open and belong to the authenticated
    account;
  - a run that CREATES the project records it and stops there, asking for a
    re-run, because project reads lag writes (MEASURED), so nothing it just
    created is checked by the same run;
  - verifies the project is linked to the configured public tracker
    (`github.user`/`github.public_repo`, the repo promotions post to — never
    the checkout's own remote) via `ProjectV2.repositories`, and links it with
    `linkProjectV2ToRepository` when not (shown in the dry run first);
  - Status columns Proposed / Ready / Build / In Progress / In Review / Done
    (Build: a card there approves one builder run, read by nothing yet); an
    option outside them is ALWAYS kept, never deleted (deleting one clears it
    from every card holding it, and no read before the write can prove none
    does at the write);
  - the `Genesis` single-select and `Genesis note` text fields (an existing
    field of the wrong type is reported as a problem, never mutated);
  - deletes the "Pull request linked to issue" and "Item added to project"
    default workflows;
  - requires "Pull request merged" and "Item closed" (there is no API to
    enable a workflow, so a missing one exits non-zero with the UI step);
  - creates the `Active` and `Backlog` views, and puts an existing one with the
    wrong layout back on the board layout;
  - the overlay write loads the overlay the runtime reads now (user dir first,
    then the legacy repo-local `config/board.local.yaml`) and keeps all its
    keys, so writing the user overlay never hides a legacy setting.
- **Promotion** (`board/promotion.py`, MCP `board_promote`):
  - **Refused when:** the board mode is off; no public tracker is configured;
    the source does not resolve, or is closed (a completed/failed follow-up, a
    done/absorbed/dropped ledger row) or tabled (never filed as an issue, by
    the house rule); an UNVERIFIED open question blocks it (the one place a
    block is enforced); it is already linked or pending; the draft already
    carries a board marker (the drain posts a body only with exactly one, its
    own); the privacy scan finds something (the reply names line and scanner
    only); a requested label does not exist on the tracker (checked only after
    the scan passes, since the check sends the label names to GitHub; a repo
    that cannot be read is "could not verify", never "missing label"); or the
    mode changed while it was proposing (the hold is stamped with the mode).
    No project needs to be configured: promotion never places a card.
  - **One precondition function** (`promotion.preconditions`) holds every
    check that can change while a hold waits — the lever, the board store,
    the labels, the source's state, open-question blocks, an existing pointer.
    `propose` runs it before holding; the drain runs it once more immediately
    before `gh issue create`. Each refusal is PERMANENT (source missing,
    closed or tabled; a label the tracker lacks; already linked; an
    unparseable source) or TRANSIENT (the lever, an open question, a label or
    repo lookup that failed, the store unmigrated or unreadable). At post time
    a permanent one ends the hold (`expired`) with the reason logged and a
    `promotion_refused` event, so the owner can re-propose once fixed; a
    transient one leaves it held.
  - **Approval** is per item on the dashboard (Comms) and counted in the
    morning report, like the contributor lane; there is no Telegram prompt.
  - **The public body** carries an opaque marker, a salted hash of `kind:id`.
    The private id never appears. The marker itself is left out of the scan,
    because detect-secrets reads its hex as a secret (MEASURED).
  - **The hold** is a `pending_issue_posts` row with `source='board'`, behind an
    approval that is NEVER self-approved.
- **The shared drain** (`autonomy/contributor_issue_watcher.py`) has one lever
  per lane, and board rows:
  - post only when `classify_resolver` classifies the resolver as "human" (a
    dashboard or Telegram resolution; a system or self approval expires the hold
    unposted). That names a channel, not a person;
  - dedup by marker (recent window + search, any state), adopting a marked
    issue only when this account authored it;
  - count toward the shared daily posting cap (`max_posts_per_day`), like
    contributor posts, for that reason;
  - re-run `promotion.preconditions` immediately before the create (its
    GitHub lookups first, its local reads last, the board lever last of all
    and outranking every other refusal, then the cross-lane check — no GitHub
    await between those and the create, so a kill switch flipped during the
    label lookups still stops the post);
  - expire (never post) a hold whose marked issue another account wrote, or
    whose body does not carry exactly one marker; a failed viewer lookup only
    defers it;
  - record a `promotion_refused` event for EVERY post-time ending of an
    approved board hold (a non-human resolver, a permanent precondition, the
    marker cases above, the other lane having posted), not only a log line;
  - write the `board_links` pointer and its `promotion` event in ONE
    transaction once the issue exists (both or neither, and a retry that finds
    the pointer adds no second event), with each tick re-linking any posted
    row a crash or failed write left unlinked;
  - never touch the project: a promoted issue is created and linked, not
    added to the board. The reconciler's backfill places it in `live`.
- Both lanes can each pass their propose-time duplicate check for one
  follow-up when proposed concurrently; the drain (the only poster, one job,
  rows in sequence) refuses a hold whose follow-up the OTHER lane already
  posted. That record survives: `pending_issue_posts.prune_terminal` keeps
  every posted row naming a follow-up while the follow-up row exists (it
  used to prune adopted rows and rows of resolved follow-ups at 30 days).
  Holds that can never resolve (a create that keeps failing, a saturated
  title search) are still log-only — a saturated search logs a warning naming
  the repo each tick and stays held, never terminal; the alert is #2850. An exact hit inside a full search page counts as found; only "no
  hit" needs a complete page.
- `approve_all_pending` excludes board promotions, because a sweep's resolver is
  human and only the exclusion keeps them per-item.
- The contributor lane's title dedup gained a search read beside its 200-issue
  recent window (the repo had 638 open issues, MEASURED 2026-10-02).

```yaml subsystem-map
entry: work-board
modules: [board]
verified: b67423bd 2026-10-03
```

- **Stores** (`db/crud/board.py`; New-Store justification and retention in
  migration `20261003010926_board_stores`):
  - `board_links` — private ledger row / follow-up -> public issue, written
    only once the issue exists, with the promotion audit (who approved it, the
    privacy-scan receipt, the hash of the body that was scanned);
  - `open_questions` + `open_question_blocks` — local-only owner decisions
    and the work each one blocks (an edge, not a list entry);
  - `board_events` — the append-only event log (pruned at 180 days, except
    `item_added` rows, which the backfill reads as its memory).
  Each vocabulary is enforced in the CRUD module; `board_events.event` has no
  CHECK because SQLite cannot alter one. A partial UNIQUE index on
  `(event, observed_change_key)` dedups a re-read GitHub change.
- **Mode lever** `board/config.py` (`off | propose_only | live`, re-read per
  call; overlay `~/.genesis/config/board.local.yaml`; kill switch
  `GENESIS_BOARD_DISABLED=1`). An invalid value degrades to `propose_only`:
  reads stay on and writes stay off. `writes_allowed()` is the one predicate a
  GitHub writer checks. `live` is OVERLAY-ONLY: the settings validator rejects
  it (the `marketing_outreach` precedent), and it rejects `enabled: true`
  too (that would re-arm a live overlay the owner paused), so a session can
  only turn the board down, never arm it. The master `enabled` fails closed
  unless it is the literal `true`. Board promotion (`board_promote` and the
  drain) reads it on every call, and so do the reconciler and `board_item`.
  The adapter calls nothing uses yet (`issue_node_id`, `set_text`) carry `GROUNDWORK(board-reconciler-writes)` (and the tab's,
  `GROUNDWORK(board-tab)`).
- **Open questions** (`mcp/health/open_question_tools.py`: `open_question_raise`,
  `_resolve`, `_block`, `_list`) — never gated by the board mode, because they
  write only local rows. A target id prefix must resolve uniquely against its
  own table. Every target is validated first. Every WRITE (raise, resolve,
  block add/remove) runs on a connection the tool owns, never the server's
  shared one, because the health MCP middleware rolls the shared connection
  back after any failed tool call and could discard or split a write already
  reported saved. Each write is one `BEGIN IMMEDIATE` transaction (a raise:
  the question and all its blocks, or nothing). Only taking the lock is
  retried, so a write is never repeated; a lock reported after a durable WAL
  commit counts as committed; the read-back runs after the commit and a failed
  one is reported as "saved, not read back". A close is guarded on the
  observed status, so a second answer never overwrites the first, and a closed
  question's edges are history (not removable). Resolving and removing a block
  are owner authority: in `_UNIVERSAL_DISALLOW` for every background profile
  (overlay profiles included) and refused server-side for a dispatched,
  unsupervised session (`guard_human_gate`). Listing is denied on the
  external-ingesting profiles, and raising on the untrusted-inbound perimeter
  and on read-only `observe`.
  `open_question_list` pages (50 default, 200 max, `next_offset`), its
  per-target blocker answer included. Removing an edge accepts a full id even
  when the ledger row or follow-up behind it has since been purged. Card targets
  and stored repo names are lowercased, because GitHub names are
  case-insensitive. A test pins that the module has no GitHub or subprocess
  path. `open_question_list` is on the reflection read allowlist.
  **A block is enforced at promotion** (`board_promote` refuses a blocked
  record) and is advisory everywhere else. The morning report's ground-truth
  section counts unverified questions
  (count and oldest age only, never the text); that line is the push surface
  that keeps a parked question from being a silent drop.
- **Retention:** `scripts/prune_board.py` on the disk-hygiene timer prunes
  closed questions (and their edges) after 90 d and events after 180 d.
  Unverified questions and promotion pointers are never pruned.
- **Do not:** write any card, column or status into a local table (the spec
  allows exactly these three stores), or make Genesis move a card into
  In Progress (only a human starts work).
- **Builder guard** (`scripts/hooks/builder_guard.py`, PreToolUse on Bash;
  spec E ticket E3e). A no-op unless `GENESIS_BUILDER_KEY` is set, which only
  the slot door's builder launch sets. With it set it BLOCKS `gh pr merge`,
  `gh pr review`, every API merge `gh_merge.api_merge_reason` refuses for any
  session, review-thread replies (REST `.../comments/<id>/replies` or
  `in_reply_to`) and the GraphQL `resolveReviewThread` /
  `unresolveReviewThread` / `addPullRequestReviewThreadReply` mutations,
  through `gh` or `curl` / `wget`. An unreadable command that names one of them
  is refused. `curl` / `wget` fail closed: any word naming a merge, review,
  review-comment or GitHub GraphQL endpoint is refused whatever the method, so
  a builder reads those through `gh api`. Why a block: a reply under the owner's login clears a Codex P1
  from the merge gate, and a builder carries no dispatched marker, so the
  merge arm would let it merge once every machine gate is green. `gh pr
  create`, `gh pr comment`, reads and `git push` are left to the other guards.
  A broken `hook_input` blocks every session (the shared degraded contract);
  any other failure blocks a builder only.
- **Measured facts the follow-on PRs depend on** (2026-10-03, private sandbox
  project):
  - on this account, issue timelines carry NO `ProjectV2ItemStatusChangedEvent`,
    for UI drags or API writes alike. Change detection therefore keys on the
    Status value's `updatedAt`, which is why the event log stores an
    `observed_change_key`;
  - a new user project gets a default workflow, "Pull request linked to issue",
    that sets Status to In Progress on its own, and setup must delete it;
  - project reads lag writes briefly.

---

*Maintenance: run `python scripts/check_subsystem_map.py` from the repo root;
CI runs it on every PR. Entry stamps mark the commit each entry was last
verified against — bump them when you re-verify, not when you merely edit
prose.*
