# Config Sources — where a setting comes from, and what wins

A routing map for agents: which surface holds a setting, which process reads it,
who wins when two surfaces disagree, and when a change takes effect. It points at
code rather than copying it — when this page and the code disagree, the code is
right and this page is stale.

| Kind of setting | Lives in | Primary reader |
|---|---|---|
| API keys, tokens, env-style toggles | resolved `secrets.env` (the checkout file; a home-config file is read first when present) | process environment |
| Per-install identity (timezone, GitHub, local-inference URLs, a few flags) | `~/.genesis/config/genesis.yaml` | `genesis.env` helpers |
| Subsystem policy (levers, modes, knobs) | `config/<name>.yaml` + a `<name>.local.yaml` overlay | per-domain config modules |
| Peer mode, identities, grants, legacy allowance field and service URL | `genesis.db` peer tables | local `genesis peers` CLI / `genesis.peers.registry` |
| Peer messages awaiting collection and ACK anchors | `genesis.db` `peer_outbox` | governed agent channel / authenticated peer polling; normal SQLite backup, no automatic purge |
| Model routing | `config/model_routing.yaml` + `config/model_routing.local.yaml` | `genesis.routing.config` |
| Paths, tuning, kill switches | process environment only | `genesis.env`, per-domain modules |
| Prompts and persona | `src/genesis/identity/*.md` | identity loader, CC prompt assembly |
| Claude Code harness | `.claude/settings.json`, `~/.claude/settings.json` | Claude Code itself |

---

## 1. `secrets.env`

Path: `genesis.env.secrets_path()` — nonempty `SECRETS_PATH` is exclusive;
otherwise prefer an existing `~/.config/genesis/secrets.env`, then
`<repo_root>/secrets.env`, then `~/genesis/secrets.env`. If none exists, the
default is still `<repo_root>/secrets.env`: nothing creates the home-config
file until the migration moves an install's file there, so no install holds two
files the services would have to choose between. The systemd units load ONE
file, the one `genesis_secrets_path` picks when bootstrap or install renders them
(`EnvironmentFile=-__SECRETS_FILE__`, resolved with `SECRETS_PATH` unset; when the rendering shell or the systemd user manager sets `SECRETS_PATH`, bootstrap and install warn that the units do not follow it), so a home-config file created by hand is
picked up by the units at the next bootstrap. The dashboard edits the file but
never creates it (409, "run bootstrap"); only bootstrap, install and restore
create it. Legacy fallback is permanent.
`repo_root()` is `GENESIS_REPO_ROOT` or the checkout the imported `genesis` package
lives in, never the CWD. Gitignored; seeded from `secrets.env.example`.

### Who loads it, and how

| Process | Mechanism | Inherited env vs file |
|---|---|---|
| `genesis-server` (systemd) | `EnvironmentFile=-<the resolved file at render time>` in `scripts/systemd/genesis-server.service.template` (a missing file does not stop the unit, so the startup credential restore can run; if after bootstrap the file is missing, unreadable, or present but unloadable (Guardian's `validate_bytes`: empty, NUL bytes, not UTF-8, no key; or a byte-order mark or any line python-dotenv cannot parse), the server entrypoint exits 1 before serving, because the dashboard's password lives in this file and no password means auth disabled) **and** `load_dotenv(..., override=True)` in `src/genesis/runtime/init/secrets.py` during bootstrap (runs after the credential-integrity self-heal step, before DB init/migrations) | **file wins** |
| `agent-zero` unit | the same rendered file, with no `-` (a missing file stops the unit), then `load_dotenv(secrets_path(), override=True)` in `az_plugins/genesis/extensions/agent_init/_10_initialize_genesis.py` | file wins |
| `genesis-bridge` (legacy fallback) | no `EnvironmentFile=`; runtime `load_dotenv(override=True)` | file wins |
| Ordinary MCP children (`scripts/genesis_mcp_server.py`) | `main()` copies an **allowlist** (`_MCP_VARS`) and only for keys NOT already in the env; then the health/memory/outreach/recon lifespans call `create_standalone_router()`, whose builder runs `load_dotenv(override=True)` on the **whole** file (`src/genesis/routing/standalone.py`) | net effect: **file wins, whole file** (discord-bot: allowlist only) — EXCEPT values read at module import, before either load: the database path (`_DEFAULT_DB` via `genesis_db_path()`) is fixed then, so a `GENESIS_DB_PATH` that exists only in `secrets.env` never reaches the MCP servers of a foreground session (an MCP child of a server-dispatched session inherits it from the server's environment) |
| Dispatched CC sessions | `CCInvoker._build_env` (`src/genesis/cc/invoker.py`) copies the server's `os.environ` | inherit the server's snapshot |
| External/validator health and memory MCP | Startup freezes the server dependency key set in `routing.standalone`; startup and every router retry use its shared filtered loader on the selected file. Canonical session markers and process path selectors are excluded. | **inherited env wins**, including empty values and interpolation. Absent empty file values are inserted; bare names are skipped; `PYTHON_DOTENV_DISABLED` is honored. No new tool authority. The pre-existing import-time `_DEFAULT_DB` timing above is unchanged. |
| CC hooks (`proactive_memory_hook.py`, `genesis_session_context.py`, `genesis_urgent_alerts.py`) and `scripts/gmodel` | shared stdlib path resolver, then `load_dotenv(...)`, default `override=False` | **inherited env wins** |
| `eval` harnesses (`reflection_golden_set`, `longmemeval.client`) | `secrets_path()` includes the worktree fallback; `os.environ.setdefault` | inherited env wins |
| One-off scripts (`reindex_fts_to_qdrant`, `backfill_session_memories`, `migrate_reference_data`, `mine_references_from_history`, `eval` CLI) | `load_dotenv(override=True)` | file wins |
| `wing_backfill`, `wing_payload_resync`, `ambient_replay` | `load_dotenv(...)`, default | inherited env wins |
| Inbox sync (`scripts/inbox_sync.sh`, through `genesis.inbox.sync_config`) | `secrets_path()`, only `GENESIS_INBOX_PATH` and `GENESIS_HOME`, so `rclone` inherits no secrets | file wins, as for the server |
| Shell (`backup.sh`, `restore.sh`) | `scripts/lib/load_secrets.sh` — literal, never expanded or executed | exported |
| Guardian credential bridge (`credential_bridge.py`, awareness tick) | reads `secrets_path()` by name to propagate the Telegram, provisioning and backup credentials to the shared mount | not loaded into the env |
| Credential-integrity check (`guardian/cred_integrity.py`, `cred_selfheal.py`) | standalone stdlib copy of the same order under the target `--home`, defaulting to `$HOME/genesis/secrets.env` (or `GENESIS_REPO_ROOT`'s) as before; explicit `SECRETS_PATH` remains exclusive | not loaded into the env |
| `scripts/disk_hygiene.sh` store knobs (`_load_store_knob`) | shared Bash path resolver, read by name | exported to that run |
| `python -m genesis.db.migrations --apply` (update path) | does **not** load it (see `db/migrations/0086_seed_timezone_config.py` docstring) | — |

| Host guardian | its own file: `GUARDIAN_SECRETS` (`src/genesis/guardian/config.py`) | separate |

Guardian path overrides must be present in its target command's environment.
The host check uses `su -` inside the container and does not automatically
receive a server-only `SECRETS_PATH` or `GENESIS_REPO_ROOT` setting.

### When a change takes effect

- `load_dotenv` and `EnvironmentFile=` are **boot-time snapshots into `os.environ`**.
  Editing the file changes no running process. Server: restart. MCP children: next CC
  session. Hooks: next hook invocation (fresh process).
- Dashboard **Provider Keys** editor (`PUT /api/genesis/secrets`,
  `src/genesis/dashboard/routes/secrets.py`) writes the file atomically **and** sets
  `os.environ` in the server process only; it returns `needs_restart: true`. Code that
  reads env per call in the server sees the new value; anything that captured it at
  construction does not. CC sessions the server dispatches AFTER the edit inherit it
  (`CCInvoker._build_env` copies the server's environment), and so can their MCP
  children; already-running processes, foreground sessions and their MCP servers keep
  their snapshot.

### The registry role of `secrets.env.example`

The dashboard parses `secrets.env.example` once at import (`_parse_example_file`):
`# ─── Group ───` → group, `# --- Label ---` → label, `# Used by:` → description,
`# Signup:` → a rendered `https://` link, `KEY=` → a key, `# KEY=` → an *optional
override* (clearable to unset; the editor comments the line out rather than writing
`KEY=`). The parsed set is the whitelist: `PUT` rejects any key not in it.
`USER_TIMEZONE` and `GENESIS_TIMEZONE` are deliberately hidden (`_HIDDEN_KEYS`). A
missing `secrets.env` is created from the example on first `PUT`. Contract tests:
`tests/test_dashboard/test_secrets_registry.py`, `tests/test_dashboard/test_timezone_settings.py`.
Consequence: **adding or removing a key in the example changes the dashboard.**

---

## 2. `~/.genesis/config/genesis.yaml`

**Created by:** `scripts/setup-local-config.sh` (run by hand — no installer script
calls it), the dashboard timezone control (creates the file if absent), and migration
`0086` (one-time timezone seed). Template: `config/genesis.yaml.example`.

**Read by:** `genesis.env._local_config()`. Path is `Path.home()/.genesis/config/genesis.yaml`
— **not** `GENESIS_HOME`. Parsed once and **cached for the process lifetime**; the only
invalidations are the dashboard timezone route and migration `0086`. A non-mapping
root ignores the whole file (warning); a non-mapping section ignores that section
(`_local_section`, warning). Strings in yaml booleans go through `_yaml_bool`
(`"false"`, `"no"`, `"0"`, `"off"`, and empty all mean false).

### Precedence per helper (`src/genesis/env.py`) — they differ

| Helper | 1st | 2nd | Default | "env set" means |
|---|---|---|---|---|
| `user_timezone()` | yaml `timezone` (valid IANA) | env `USER_TIMEZONE` (valid IANA) | `UTC` | **yaml first** |
| `ollama_url()` | env `OLLAMA_URL` | yaml `network.ollama_url` | `http://localhost:11434` | non-empty |
| `lm_studio_url()` | env `LM_STUDIO_URL` | yaml `network.lm_studio_url` | `http://localhost:1234/v1` | non-empty |
| `lm_studio_health_url()` | env `LM_STUDIO_HEALTH_URL` | derived from `lm_studio_url()` | — | present (empty → `""`) |
| `qdrant_url()` | env `QDRANT_URL` | *(no yaml layer)* | `http://localhost:6333` | present |
| `ollama_enabled()` | env `GENESIS_ENABLE_OLLAMA` | yaml `network.ollama_enabled` | `False` | non-empty |
| `embed_priority_tier()` | env `GENESIS_EMBED_PRIORITY_TIER` | yaml `memory.embed_priority_tier` | `True` | non-empty |
| `embed_local_first()` | env `GENESIS_EMBED_LOCAL_FIRST` | yaml `memory.embed_local_first` | `False` | non-empty |
| `embedding_cache_size_bytes()` | yaml `memory.embedding_cache_size_bytes` | default | `1000000000` | positive integer |
| `build_lane_enabled()` | env `GENESIS_BUILD_LANE_ENABLED` | yaml `build_lane.enabled` | `False` | **present** |
| `models_md_synthesis_enabled()` | env `GENESIS_MODELS_MD_SYNTHESIS_OFF` (inverted) | yaml `models_md_synthesis.enabled` | `True` | present |
| `github_user()` | env `GENESIS_GITHUB_USER` | yaml `github.user` | `""` | non-empty |
| `github_public_repo()` | env `GENESIS_GITHUB_PUBLIC_REPO` | yaml `github.public_repo` | `GENesis-AGI` | non-empty |

"Present" means `os.environ.get(...) is not None`: `KEY=` (empty) **counts as set** and,
for the three boolean helpers marked in bold, reads as **true** (`""` is not a falsey
token on the env branch, unlike `_yaml_bool`).

**Timezone specifics.** The dashboard control (`/api/genesis/settings/timezone`,
`src/genesis/dashboard/routes/state.py`) writes the file, invalidates the cache and
reloads `genesis.util.tz` — display updates live, but every
`CronTrigger(timezone=user_timezone())` is bound at registration, so **schedules
re-time on restart**. Migration `0086` copied a non-UTC `USER_TIMEZONE` into the file
once; after that, `USER_TIMEZONE` is consulted only when the file has no valid
`timezone`. Installers still write `USER_TIMEZONE` into `secrets.env`.

**Other readers of the same file** (outside `env.py`, own parsers, no shared cache):
`scripts/hooks/git_push_guard.py` and `scripts/review_scope.py` (`merge_gate.*`, env
seams such as `GENESIS_MERGE_GATE_DOC_FINDINGS` first); `src/genesis/contribution/fingerprints.py`
(`timezone`, `github.public_repo`, `github.private_repo`). Backed up by `scripts/backup.sh`;
restored by `src/genesis/guardian/cred_integrity.py`.

**Routing sees it too.** `${VAR}` placeholders in `model_routing.yaml` for
`OLLAMA_URL`, `LM_STUDIO_URL`, `LM_STUDIO_HEALTH_URL`, `GENESIS_ENABLE_OLLAMA` resolve
through the `genesis.env` accessors (`_ENV_ACCESSORS` in `src/genesis/routing/config.py`);
every other placeholder is env → inline `:-default` → left literal.

---

## 3. `config/*.yaml` and `.local.yaml` overlays

Validator verification recording has a strict calibration gate in
`session_awareness/codex_validator_config.py`. The tracked
`config/codex_validator.yaml` must contain only `dry_run_only: true`; invalid
base or overlay forces preview. A fresh user-first strict overlay is read on
every request, and only its exact boolean false enables writes. The existing
`codex_validator` settings domain supplies the later operator lever; validator
clients cannot change settings. No overlay is cleared by installation or by a
tool argument. See `docs/reference/codex-validator-writers.md`.

The domain validator also checks the strict base and prospective effective
overlay before settings reports success or writes. Unreadable/corrupt inputs
refuse without replacing the selected overlay. Rejecting a proposal preserves
any valid pre-existing opt-in; invalid on-disk state forces preview.

Base files in `config/` are tracked upstream defaults. Four patterns exist. Each
describes the default path; the exceptions known when this was written are listed
with it, and the code is the authority where the two disagree.

**A. Standard settings domain** — `genesis._config_overlay.merge_local_overlay`, used by
43 modules under `src/` plus two hook scripts. Effective value:
`code DEFAULTS ← config/<name>.yaml ← overlay`. The overlay path is resolved
**user-dir first**: `~/.genesis/config/<name>.local.yaml` if it exists, else the repo
sibling `config/<name>.local.yaml` (gitignored). **Only one of the two is read.**
Deep merge; lists replace. An unparseable or non-mapping overlay is ignored with a
warning (once per file mtime); an empty file or an explicit `null` is treated as no
overrides, without a warning. A broken BASE file is not uniformly safe: some loaders fall back to `DEFAULTS`, while others (e.g. `src/genesis/resilience/config.py`, `src/genesis/inbox/config.py`) call `yaml.safe_load` unguarded and raise, which stops the initialization path that loads them.
Many loaders re-read on every call (e.g. `src/genesis/session_awareness/pr_watch_config.py`);
the domain's `needs_restart` flag is the stated contract.

- **Writers:** `settings_update` MCP tool and the dashboard Settings tab (same backend,
  `src/genesis/mcp/health/settings.py`). Per-domain validator where one exists →
  atomic write to
  `~/.genesis/config/<name>.local.yaml` with a `# set-by: <actor> @ <utc>` provenance
  header. The write starts from whichever overlay the resolver found, so the first
  save copies a repo-sibling overlay into the user dir, which then shadows it.
  `outreach` and `confidence_gates` have no validator, so their values are written
  unchecked (#2446).
- **Concurrent saves:** the MCP settings tool, dashboard Settings and Surplus
  endpoints, and Board setup acquire an exclusive advisory lock at
  `~/.genesis/.config-write.lock` before reading the overlay they will update.
  The lock lives alongside the config tree and outside its backup inventory.
  A waiting save can be cancelled, and the lock wait is limited to five seconds.
  Board setup publishes the new project number only after re-reading the
  overlay following GitHub project creation. If another project was recorded
  meanwhile, setup leaves the recorded project and reports the new project number.
- **Ego settings:** when `~/.genesis/config/ego.yaml` exists, it is the base.
  The runtime and both settings surfaces use the overlay selected for that
  base, so a save cannot activate a repo-local value the Ego was ignoring.
  The dashboard saves continuous-window keys only when they were edited, and
  unattended MCP callers cannot write those keys. Both settings writers reject
  unreadable or non-mapping Ego inputs before replacing an overlay.
- **Backup:** `scripts/backup.sh` §6g encrypts every file in `~/.genesis/config/`
  (except `genesis.yaml`, which §8 covers) and `scripts/restore.sh` §4e puts them
  back; the repo-sibling `config/*.local.yaml` overlays are §6 / restore §6.
- **Registry:** 55 domains in `_DOMAIN_REGISTRY`. `readonly` domains refuse writes;
  `recon_*` route to the `recon_config` tool; disabling
  `autonomous_cli_policy.manual_approval_required` needs `confirm_disable_approval_gate`.
- **Takes effect:** per the domain's `needs_restart` flag. Restart-required today:
  `resilience`, `inbox_monitor`, `autonomy`, `guardian`, `content_sanitization`,
  `surplus`, `ego`, `channels`, `observability`. The rest are flagged no-restart,
  but `outreach` is not live either: the running pipeline keeps its policy until a
  restart unless the change goes through the `outreach_preferences` tool (#2446).
  Two writable domains never take effect through this path: `contribution` (the
  post-commit hook reads only the repo's `config/contribution[.local].yaml`) and
  `observability` (`span_config.py` reads only the tracked `config/observability.yaml`).
  A save to either is reported as applied and never read (#2436).
- **Kill switches:** env-only `GENESIS_<DOMAIN>_DISABLED` / `_OFF` (39 distinct names),
  which override the yaml (example: `src/genesis/memory/integrity_config.py`, truthy
  tokens `1`/`true`/`yes` — check each module's own token set). **None is in
  `secrets.env.example`**, so none is settable from the dashboard. A switch read by the
  server takes effect from `secrets.env` after a restart. A switch read by a Claude Code
  hook (for example `GENESIS_PR_WATCH_DISABLED` in `scripts/surface_pr_updates.py`) does
  not: the hook launcher does not load `secrets.env`, so set it in the environment Claude
  Code is started from.

**B. Model routing** — `src/genesis/routing/config.py::load_config` reads only the
**repo sibling** `config/model_routing.local.yaml` (never `~/.genesis/config/`). Dashboard
call-site edits (`update_call_site_in_yaml`) write there. The overlay is sanitized:
call sites absent from the base are dropped, and chain entries naming a provider absent
from the **base** `providers:` are dropped — an overlay cannot add a usable provider.
Provider keys resolve dynamically as `API_KEY_<TYPE>`, `<TYPE>_API_KEY` or
`<TYPE>_API_TOKEN` (`_resolve_api_key` in `src/genesis/routing/litellm_delegate.py`).

**C. Whole-file user override** — outreach: `~/.genesis/config/outreach.yaml`, if present,
**replaces** `config/outreach.yaml` as the base (`src/genesis/outreach/config.py`,
written by `save_outreach_config`); the overlay is merged on top of whichever won.

**D. Raw file editor** — dashboard `PUT /api/genesis/config-files/<name>`
(`src/genesis/dashboard/routes/config.py`) writes the **tracked base** `config/<name>.yaml`
directly (read-only list excepted). The edit dirties the checkout and is shadowed by any
overlay key. It also lists and writes any existing repo-sibling `config/*.local.yaml`,
which is an overlay rather than a base, and the read-only list matches exact file
names, so an overlay of a read-only file is editable (#2446).

---

## 4. Other sources

- **Contained peer CLI environment** — `cc/peer_segment.py` filters inherited
  values to provider identity and connectivity, including proxy/bypass and CA
  paths. The invoker reapplies instruction, memory and attachment suppression
  plus an absolute PATH outside the peer cwd after login fallback. GitHub
  credential variables stay present and empty under the existing launch guard.
  Fixed auth/version helpers use the same policy; no configuration file is changed.

- **Process env only** (no file layer): paths — `GENESIS_REPO_ROOT`, `SECRETS_PATH`,
  `GENESIS_DB_PATH`, `GENESIS_HOME`, `VENV_PATH`, `CLAUDE_HOME`, `GENESIS_PLANS_DIR`,
  `GENESIS_OUTPUT_DIR`, `GENESIS_CC_PROJECT_ID`; tuning — `GENESIS_DB_BUSY_TIMEOUT_MS`
  (MCP children default it to 15000), read-pool sizes, `GENESIS_RECALL_RERANK_RPM`,
  `GENESIS_SQLITE_SLOW_MS` (slow-statement log threshold, default 1000, `0` = off),
  `GENESIS_SQLITE_TXN_HOLD_MS` (held-write-transaction log threshold, default 1000, `0` = off).
  All in `src/genesis/env.py`. They reach a process via the unit, `secrets.env`, or the parent.
  Outside `env.py`: `GENESIS_MCP_LOG_DIR`, the directory of `mcp_health.log` and
  `turnstile_debug.log` (default `~/tmp`), read when `genesis/mcp/health/browser.py` is
  imported. Set it in the process environment before import; this knob does not
  load itself from `secrets.env`. Relative values are anchored to HOME, tilde
  forms are expanded, and writers and rotation use the same absolute selection.
  An unusable directory or handler disables optional file logging without a
  fallback directory. Nothing creates the destination automatically. The hygiene
  timer needs the same environment value and writable access to that directory;
  its existing `ProtectSystem`/`ReadWritePaths` confinement is unchanged, so an
  external destination requires separate operator provisioning.
- **The update remote** — which git remote `scripts/update.sh` fetches `main` from, and
  which the version collector compares against. Chosen by `src/genesis/util/update_remote.py`:
  env `GENESIS_UPDATE_REMOTE` (one run), then the checkout's own git config
  `genesis.updateRemote` (read with `--local`; a global or system entry is ignored), then
  `origin`. `update.sh` pins `origin` there on first use, so a remote added later (a
  contributor's fork fetched for review) cannot move it. When `origin` does not name
  `github.public_repo` but another remote does, it refuses until that key is set by hand.
- **`~/.genesis/resource-budget.env`** — optional `KEY=VALUE` file for the resource-budget
  levers (`GENESIS_RB_*`), read by `genesis.hostmetrics`; the process environment wins over
  it. Details: `docs/reference/resource-budget.md`.
- **`env.example`** — a template of deployment/topology env vars. Runtime entries belong
  in `secrets.env` (the file `genesis.env.secrets_path()` resolves and systemd units load
  via `EnvironmentFile=`) or the unit environment; nothing in `src/` or `scripts/` loads
  a repo-root `.env`. Install-time entries
  (`VENV_PATH`, `AZ_ROOT`) are read from the shell running the installer while service
  templates are rendered, and neither script reads `secrets.env` first, so export them
  before running it. `install.sh` honours both; `bootstrap.sh` always uses
  `$GENESIS_ROOT/.venv` and honours only `AZ_ROOT`.
- **Identity** — `src/genesis/identity/*.md`. Tracked prompts, plus gitignored per-install
  files: `USER.md` (user-edited, seeded from `USER.md.example`) and runtime-generated
  `USER_KNOWLEDGE.md` and `TRIAGE_CALIBRATION.md`. `IdentityLoader` caches each
  instance's resolved text and refreshes it when the source files change.
  `src/genesis/cc/system_prompt.py` reads the current files on each call. Every reader resolves
  `SOUL.md`/`VOICE.md`/`CONVERSATION.md`/`STEERING.md` through
  `src/genesis/identity/paths.py`: SOUL and VOICE read `<name>`, else `<name>.example`;
  CONVERSATION and STEERING read the tracked file with a per-install `<stem>.local.md`
  appended after a `---` (a local file whose first line is `<!-- genesis: replace -->`
  replaces the tracked text, and the result opens with a line saying so). Owner
  edits control `STEERING.local.md`. Captured learned rules use the database
  and per-scope files described below. The dashboard file editor
  may edit these, and may create one only where a `.example` exists. For
  CONVERSATION.md and STEERING.md it shows the resolved text and saves an edit
  into `<stem>.local.md` (an append layer when the edit only adds after the
  shipped text, otherwise a replace layer). The dashboard serializes identity
  writes with its directory lock and refuses a save against an older version.
  The generic file browser (`dashboard/routes/files.py`) does the same for those
  two files in the server's own identity directory, refuses a direct write,
  create or rename of a `.local.md` there, and saves any other tracked file of a
  main checkout with a warning that the deploy will refuse the dirty tree.
- **Learned rules** — `config/learned_rules.yaml` + overlay (`mode` off/shadow/live,
  `max_new_per_day`), read live by `genesis.learning.learned_rules_config`; an invalid
  mode or an unreadable file reads as off. The rules, the owner words they rest on and
  their history live in `genesis.db` (`learned_rules`, `learned_rule_evidence`,
  `learned_rules_history`; `genesis.db.crud.learned_rules`).
  The rendered files live in `$GENESIS_HOME/learned/` (`GLOBAL.md` and `DEV.md`).
  The default directory is `~/.genesis/learned/`. `identity.learned_read.learned_text`
  returns a scope's file only in `live`. In `live`, Genesis chat, Deep/Strategic
  reflection and perception add the rendered global rules after STEERING.
- **Claude Code** — `.claude/settings.json` (tracked, hook wiring, ships to every clone);
  `.claude/settings.local.json` (gitignored); `~/.claude/settings.json` (user level;
  `scripts/setup_claude_config.py --global` applies `config/cc-global-settings.yaml`, and
  `scripts/cc_settings_align.sh` re-asserts the auto-updater keys daily). How they merge is
  Claude Code's rule, not Genesis's. `.mcp.json` is rendered from
  `config/mcp.json.template` by `scripts/setup_claude_config.py`, minus the servers only a
  dispatch profile uses (`INTERACTIVE_EXCLUDED_SERVERS` there, today `discord-bot`): the
  template stays the single source, and dispatched sessions get their servers from it
  through `cc/session_config._MCP_PROFILES`. `install.sh` leaves an existing file alone;
  `scripts/bootstrap.sh` runs the same script, which MERGES by server name: the servers the
  template defines (plus `INTERACTIVE_EXCLUDED_SERVERS` and `RETIRED_SERVERS`) belong to
  Genesis and are replaced by the render, while every other server (your own, and the
  `serena` entry bootstrap registers) and every other top-level key is kept. When the file
  changes, the old one is saved under `~/.genesis/deploy-backups/<UTC time>/` and the run
  names the servers it updated, added, removed or kept. The rewrite goes through a symlink
  and keeps the file's mode, owner, group and ACL. A changed file with multiple hard links
  is left unchanged so every alias keeps the same contents. The file
  is left as it was, and the run says so, when it cannot keep those, cannot make a backup,
  cannot read or write it, finds something other than a regular file, or the file changed
  while the merge ran; `--mcp-only` then exits 1. A file that is not valid JSON is
  backed up and replaced by the render. Edit a Genesis server in place and the next
  bootstrap puts the template's version back (from the backup you can recover the edit);
  give a changed copy its own name instead. A Genesis server you delete comes back at the
  next bootstrap; to drop one for good, remove it from the template. Its Genesis servers carry
  no `env` block, so they get env from the CC process plus `secrets.env` (section 1).

---

## Traps

1. **The dotenv snapshot.** Editing `secrets.env` changes nothing that is running. A
   docstring saying a switch works "without a restart" means it is read per call, not
   that anything re-reads the file (`daily_budget_disabled`, `memory_rerank_off`,
   `skill_gate_off` in `src/genesis/env.py` have no in-process setter).
2. **Empty is not unset.** `KEY=` in `secrets.env` shadows `genesis.yaml` for every
   "present" helper, and turns `GENESIS_BUILD_LANE_ENABLED` **on**. To defer to the
   yaml, comment the line out. The embedding-chain levers (`GENESIS_ENABLE_OLLAMA`,
   `GENESIS_EMBED_PRIORITY_TIER`, `GENESIS_EMBED_LOCAL_FIRST`) are the exception: they
   are "non-empty" helpers, because the memory MCP child drops empty values before
   they reach its environment, and the server and the child must agree.
3. **Timezone is inverted.** `genesis.yaml` beats `USER_TIMEZONE`; changing the env var
   on an install whose file has a valid zone does nothing.
4. **The overlay is not always where you think.** Settings domains read
   `~/.genesis/config/<name>.local.yaml` first and ignore the repo sibling when it exists;
   routing reads only `config/model_routing.local.yaml`; outreach may read a whole-file
   `~/.genesis/config/outreach.yaml`. `settings_get` shows the domain-standard merge, which
   for `model_routing` and `outreach` is not necessarily what the runtime loads.
5. **`GENESIS_HOME` does not move config.** Host `scripts/uninstall.sh` uses the
   container user's default `HOME/.genesis` unless `--container-genesis-home`
   explicitly designates an external container coordination namespace. Host
   `GENESIS_HOME` is not copied across login; the explicit path is assigned after
   login initialization. Direct container cleanup retains its process environment.
   `genesis.yaml`, the overlay user dir, and the
   settings writer all use `Path.home()/.genesis/config`.
6. **Ordinary health, memory, outreach and recon MCP children get the whole file.** External/validator processes use the filtered policy above throughout router retries. The ordinary
   `_MCP_VARS` allowlist in `scripts/genesis_mcp_server.py` is superseded by the
   standalone router's full `override=True` load, so a value the parent put in the
   child's env is overwritten by any same-named key in `secrets.env`. The discord-bot
   child never builds that router and keeps the allowlist, and neither does the
   health child when its database is missing: that degraded path returns before the
   router is built, so file-only keys are absent there. An observe-only recorder logs
   names-only reads of undeclared `secrets.env` keys to
   `genesis_home()/logs/mcp_env_reads.jsonl` as evidence for narrowing the allowlist;
   set `GENESIS_MCP_ENV_RECORDER=0` to disable it.
7. **`EnvironmentFile=` beats `Environment=`** regardless of order (measured note in
   `scripts/systemd/genesis-disk-hygiene.service.template`): a `PATH` or `TMPDIR` in
   `secrets.env` replaces the server unit's pinned value.
8. **Never put a CC OAuth token in `secrets.env`.** It would reach every dispatched CC
   session via the server's env; it has its own file (`src/genesis/guardian/credential_bridge.py`).
9. **The raw config-file editor edits tracked files.** Prefer `settings_update`, which
   writes an overlay that survives `git pull`.

## Peer front door

`genesis peers configure` explicitly selects disabled, fallback or SAM mode and
persists the owner-configured HTTPS service URL. SAM pins the local realm; each
relationship pins a remote node and optionally its delegated principal. Registry
changes take effect on the next request. Tokens use `genesis.env.bearer_token`
against the server environment; no endpoint loads `secrets.env` or credential
files. A cleared value refuses access; file edits require the approved restart
path. Backend and peer values must differ from other surface credentials,
the dashboard password and the app's loaded active/fallback session-signing
keys. Request checks use loaded signing authority without reading its file;
boot diagnostics receive the actual app explicitly.
Authenticated health is available in the registry foundation; the Agent Card
returns `503 not_ready` until the task transport is installed.
