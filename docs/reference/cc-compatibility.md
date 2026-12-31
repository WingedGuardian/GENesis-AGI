# Claude Code Compatibility Tracking

> **Purpose:** Track Genesis's dependency on Claude Code features, version requirements,
> and update impact. CC is Genesis's intelligence layer — every CC update potentially
> affects Genesis. This document is the reference point when CC updates arrive.
>
> **Process:** When CC updates, consult this document. The recon subsystem
> (`cc_update_analyzer.py`) auto-detects version changes and classifies impact
> through 8 evaluation lenses (see analyzer prompt for details). This document
> is updated manually after each evaluation.
>
> Created: 2026-03-09 | Last updated: 2026-07-18

---

## Current CC Version

**Pinned:** Claude Code **2.1.299** (bumped 2026-10-18 from 2.1.280; 17 published releases, 2.1.297/2.1.298 never published — see Version History for the evaluation). Node floor unchanged (`engines.node >=22.0.0` at 2.1.299, verified against the npm registry 2026-10-14). Prior pin: 2.1.280 (bumped 2026-09-26 from 2.1.246). The npm package is a thin wrapper around a **platform-native executable** (`bin/claude.exe`, ~233 MB on linux-x64, measured 2026-09-25) — which is why `check_cc_running_versions.sh` can resolve CC's own inode rather than a Node interpreter's. Deployment path: the gated sequence in §Updating Claude Code — evaluate (incl. the mandatory full-changelog read) → soak the candidate on the container → **then** merge the pin, after which one `scripts/update.sh` run aligns the container via `cc_ensure_local` and syncs the host via the guardian `update-cc` op. The merge-then-`update.sh` half is the *deployment* mechanism, not the whole procedure: a bump that starts there has skipped the gates. The `cc-update` skill routes to §Updating. Prior state: 2.1.280 on both machines from 2026-09-26; the container ran the 2.1.299 candidate from 2026-10-14 (align) / 2026-10-14 14:29Z (soak clock) while the host stayed on the pin, which is the documented rollback path and why the two machines were deliberately split during the soak. **Both** container and host install Claude Code **via npm-global** (`npm install -g @anthropic-ai/claude-code@<version>` — the container auto-detects its npm prefix; the host uses `sudo npm install -g`, resolving `/usr/bin/claude` → `/usr/lib/node_modules/@anthropic-ai/claude-code`). **There is no native-installer path** (re-verified live on the host 2026-07-22).
**Pin (single source of truth):** `CC_VERSION` in `scripts/lib/cc_version.sh`, which
also exports the shared **`cc_ensure_local`** aligner. Sourced by `scripts/install.sh`,
`scripts/host-setup.sh`, `scripts/bootstrap.sh`, and `scripts/update.sh`. Bump it in one
place; the next `install.sh`/`bootstrap.sh`/`update.sh` run aligns the **container's**
own Claude Code to the pin via `cc_ensure_local` (installs when absent AND upgrades/
downgrades a drifted-but-present CC — the earlier scripts only installed when CC was
*missing*, so a bumped pin never reached an already-installed container). `update.sh`
additionally syncs the **host VM** via the guardian `update-cc` op (see "Updating Claude
Code" below).
**Minimum required by Genesis:** intentionally **not enforced** at runtime (all current code works with 2.0+). A managed-settings `requiredMinimumVersion` floor (`/etc/claude-code/managed-settings.json`, Linux-only — never read from user/project `settings.json`) was evaluated and **deliberately rejected**: a hard floor removes the incident-recovery downgrade path the project has actually used (the 2.1.90→2.1.87 scrollback rollback) and can brick CC if the floor is written above the installed version. Drift is prevented instead by the npm pin + `cc_ensure_local` (aligns the local CC to the pin on every install/bootstrap/update — exact-match, so a downgrade pin also applies) + the unified `update-cc` updater for the host + `DISABLE_AUTOUPDATER`/`DISABLE_UPDATES` (so CC never self-bumps).

---

## Updating Claude Code (host + container)

User-scoped transcript retention is reconciled separately from the version pin.
`CC_CLIENT_SETTINGS_POLICY` in `scripts/lib/cc_version.sh` applies a 180-day minimum
through the shared settings writer, preserving a higher valid integer. A valid
positive `GENESIS_CC_RETENTION_DAYS` selects an exact value. Attribution is seeded
only when absent. Container install, bootstrap/update and the daily settings timer
apply this policy; the host applies it during host setup only. The host version
aligner and guardian `update-cc` do not enforce retention. Python-less setup may
establish updater suppression while reporting the full policy unverified; rerun
setup with Python available. Project or managed settings can still override user
settings; this repository no longer supplies a project retention cap.

One pin, both machines, no drift. **`origin` is the PUBLIC repo, so merging the pin *is* the
release** — which makes the pin PR the wrong place to discover a regression. The sequence below
is therefore the WHOLE procedure, gates first: **editing the pin is step 6, not step 1.** A bump
that starts at step 6 has skipped both mandatory gates and is a process violation.

**The two mandatory gates are:** (1) the **full changelog read** over `(pinned, target]` — step 1 /
checklist step 0; and (2) the **local-first soak** of the candidate on the container — steps 3–5.
Neither is waivable.

### Gate receipts — what "recorded" actually means

A gate that is only asserted is not a gate. Each one has a named receipt, a defined place to write
it, and a defined meaning when it is absent. **A missing receipt is read as "not run"** — not as
"probably fine, they just forgot to write it down".

| Gate | Receipt (PR-body trailer) | Also recorded in | Absent ⇒ |
|---|---|---|---|
| Full changelog read (step 1) | `CC-Gate-Changelog: read (X, Y] in full from <source>, <date>` | a **closed** ledger row, plus a "changelog read" clause in the new row's **Action Taken** cell | blocking at merge |
| Candidate validation + soak (steps 3–5) | `CC-Gate-Soak: <candidate> on container <start>..<end>, check_cc_running_versions.sh clean, sign-off recorded` | the same row's **Action Taken** cell | blocking at merge |

Both clauses go in **Action Taken** — §Version History has no dedicated column for them and is not
gaining one (~40 historical rows would all need a blank cell). Action Taken is already the prose
column, and existing rows narrate outcomes there.

`<source>` in the changelog receipt must be an upstream URL or a bare filename
(`CHANGELOG.md`, `gh release view`) — **never a local path**. The scratch copy the checklist tells
you to fetch lives under a home directory, and PR bodies are public.

Both trailers follow the repo's existing `Ledger:` / `Follow-up:` PR-body convention, and the
`cc-pin-receipts` check (`scripts/check_cc_pin_receipts.py`) blocks a pin-forward PR that is missing
either. Downgrades are exempt by construction — a rollback returns to a version
that already ran here, and the downgrade path is this project's incident-recovery
route.

Be clear-eyed about what that buys: the receipts prove the gates were not **forgotten**. Nothing in
CI can prove they were actually *run* — a receipt is as forgeable as any other self-attestation,
which is why `review-depth-check` is advisory by design. The soak receipt names
`check_cc_running_versions.sh` specifically because that one *is* checkable after the fact: it
reports which live processes were really on the candidate, and a soak whose sessions were not is
evidence about the previous release.

*Why the soak needed its own receipt (2026-08-27):* every concrete recording requirement here used
to attach to the changelog read alone. A pin PR could therefore satisfy every reviewable receipt
while skipping steps 3–5 entirely — so the "unwaivable" local-first gate was not, in fact,
checkable before merging the public pin.

**Pick the target first.** `npm view @anthropic-ai/claude-code version` gives `latest`; use an
explicit older version if you are deliberately not chasing latest. Every step below is defined over
`(pinned, target]`, so nothing can start until `target` is fixed — and re-picking it later restarts
the procedure (step 5).

1. **Evaluate — run the EVALUATION half of §CC Update Evaluation Checklist: its steps 0–6.**
   (Checklist steps 7–8 are *post-update* by their own wording — "run integration tests after
   update", "update this document with findings" — so they belong at steps 9–10 here, not now.)
   Checklist **step 0 is the MANDATORY full-changelog-read gate**: every release entry in
   `(pinned, target]`, read in full, recorded as a durable row. No pin bump proceeds without it.
   The analyzer's verdict is TRIAGE — it prioritises, it does not discharge the gate.
   - **Take the PRE-align model-alias sample HERE, in step 1** — while the old binary is still
     installed. Not in step 2: that step has a legitimate skip condition, and a sample nested under
     it vanishes silently exactly when the skip fires, leaving step 4's "after" reading with nothing
     to compare against. It cannot move later either — step 3 replaces the CLI. See §Model-alias
     drift in the `cc-update` skill for the invocation and which `modelUsage` entry to read.
2. **Deploy current `main` FIRST — before the soak, never during it.** Run `scripts/update.sh`
   DETACHED from the session (`scripts/deploy_detached.sh update`, or the hand `systemd-run --user`
   recipe in the validating-merges skill, "DEPLOYS ARE THE EXCEPTION"; not `run_in_background`, which is session-bound and has killed
   deploys mid-run) so the box is on current code *before* the candidate goes on. Two reasons:
   a long gap between deploys means step 8 would otherwise land weeks of Genesis change **and**
   the CC bump in one shot, leaving you unable to attribute a regression to either; and the soak
   is only meaningful as evidence about CC if the code underneath it isn't stale.
   **Checkable skip condition — three parts, all required:**
   1. `git fetch origin` **first.** `origin/main` is a remote-tracking ref that only moves when you
      fetch; comparing against a stale one produces a false "already current".
   2. Take the newest `update_history_recent` row **whose `status == "success"`**. The tool returns
      every attempt — `success`, `failure`, `rolled_back` alike (`update_history.py:98-113`) — so an
      unfiltered "newest row" can be a failed or rolled-back attempt whose later timestamp reads as
      evidence of a deployment that never landed.
   3. Confirm that row's `new_commit` contains the freshly-fetched `origin/main` head — i.e. the
      head is an ancestor of (or equal to) the deployed commit. Mechanically:
      `git merge-base --is-ancestor "$(git rev-parse origin/main)" <new_commit>` exits 0.
      Timestamps are not the test; "newer" is not a containment relation.

   Skip only if all three hold. "It feels recent" is not the test; a 2-week gap is easy to
   accumulate and invisible without looking. (`update.sh` re-aligns the container to the repo pin,
   which is exactly right *here* — it is the same property that makes it destructive mid-soak at
   step 5.) If the MCP server is unavailable, the same rows are readable from the dashboard's
   deploy history, or directly from the `update_history` table.
3. **Align the CONTAINER ONLY to the candidate.** Set the candidate ONCE as a standalone
   assignment, then run both functions under it:

   ```bash
   source scripts/lib/cc_version.sh   # NOTE: this sets CC_VERSION to the repo PIN (cc_version.sh:20)
   CC_VERSION=<candidate>             # standalone assignment, AFTER the source
   cc_ensure_local
   cc_shadow_scan
   ```

   > ⚠️ **Do NOT write `CC_VERSION=<candidate> cc_ensure_local` and then a bare `cc_shadow_scan`.**
   > A variable-assignment *prefix* on a **function** call does not persist past that call
   > (measured: the prefix value is visible inside the function and reverts immediately after), and
   > `source` has already set `CC_VERSION` to the repo pin. The scan would therefore run with the
   > OLD pin while the container is on the candidate. That is not a harmless no-op: if any copy is
   > still at the old pin, `cc_shadow_scan` crowns **that** one canonical and `_cc_remove_shadow`
   > (`cc_version.sh:251`) **deletes the freshly-installed candidate** — silently reverting the soak
   > and removing the machine's primary `claude`. If no copy matches, it prints "REFUSING to remove
   > anything" (`cc_version.sh:209`) and returns 0, so a broken invocation also *looks* successful.

   `cc_shadow_scan` matters here because a second nvm/native/user-prefix copy on a different
   interactive PATH has bitten this project repeatedly — without it the whole soak can exercise a
   stale shadow binary while the same-shell version check passes. (`update.sh`, beside its `cc_align_host_sync` call, pairs the
   two the same way, but `unset`s `CC_VERSION` first so both run on the pin.)
   `cc_ensure_local` is **container-only**, so the host stays on the pin — a live rollback path.

   **Do not verify with `claude --version` alone — it cannot answer this question.** It spawns a
   *fresh child*, which reads the new on-disk binary and truthfully reports the candidate while the
   session that asked is still executing the old one. Run
   `scripts/check_cc_running_versions.sh` (the running-binary sweep), which
   compares each live process's actual mapped binary against the one on disk.
   - **Check the candidate's Node floor BEFORE aligning** —
     `npm view @anthropic-ai/claude-code@<candidate> engines.node` against the container's
     `node -v`. **If the floor rises above the container's Node, STOP: there is no container-side
     Node transition tool today.** Every `NODE_MAJOR` consumer is either a CI assertion
     (`check_cc_node_lockstep.py`) or a dispatch to the **host** via the guardian `update-node` op
     (`cc_align_host_sync` in `scripts/lib/cc_version.sh`, called by `update.sh` and `cc_align_host.sh`); the only container-side Node installer
     (`install.sh:473-477` `_node_version_ok`) gates on a hardcoded `>= 20` and never reads
     `NODE_MAJOR`. Treat a rising floor as prerequisite work, not something to improvise here.
   - **A failed align is NOT a clean no-op.** `cc_ensure_local` runs `npm install -g` and only
     *then* verifies `claude --version` (`cc_version.sh:132-149`), so an incompatible candidate has
     **already replaced the working CC**; the verify merely downgrades the outcome to a warning and
     `return 1`. Recover immediately with the step-5 rollback:
     `source scripts/lib/cc_version.sh && CC_VERSION=<pin> cc_ensure_local`.
4. **Validate the candidate — pre-soak expectations differ from post-merge.** During the soak the
   correct state is **container == candidate, host == old pin** (NOT the step-9 "both == pin"
   check, which cannot pass yet). Run the critical paths, this doc's §Known Issues, and every
   behavior the impact eval flagged. Note that any Guardian-path check exercises the **host's old
   binary**, so candidate-specific Guardian behavior needs a container-side exercise instead.
   - **Run `scripts/check_cc_running_versions.sh` FIRST.** Validation performed inside a session
     still mapped to the replaced binary is evidence about the OLD release — and it is the evidence
     the changelog gate feeds into. The check belongs at every point that produces evidence about
     the candidate (steps 3, 4, 5 and 9), not only at the soak boundary.
   - **Re-measure the fork-subagent deny on the candidate.** Every Genesis-launched session denies
     fork subagents with the permission rule `Agent(fork)`
     (`.claude/docs/background-sessions.md`), measured only on the release it shipped with. In a
     scratch directory, with `CLAUDE_CODE_FORK_SUBAGENT=1` and `--setting-sources local`, ask a
     haiku `-p` session to call Agent with `subagent_type` `fork`: with no deny a fork must
     launch (the control: without it a refusal proves nothing); with the invoker's settings file
     it must be refused "by permission rule 'Agent(fork)'"; with that file a `general-purpose`
     agent must launch; with `config/builder_settings.json` a fork must be refused. A rename of
     the fork type or a change in rule matching silently reopens forks, so a failed arm blocks
     the bump.
   - **Re-measure one turn per headless run on the candidate** (#5948): run
     `python3 scripts/cc_single_turn_probe.py --claude "$(command -v claude)"` from the repo root
     after the align, in the background (about 210-270 s on 2.1.299, at most about 26 minutes),
     and check that the version it prints first is the candidate's. It launches eight short
     headless runs carrying `genesis.cc.child_env`'s `prevent` values (seven ways a run can
     schedule a later turn, in the invoker's settings form, and one in the command sites'
     `--disallowedTools` form), with the caller's session and route variables removed and no user
     MCP servers, as a server-launched session runs. Each run runs in a `systemd-run --user
     --scope` that systemd ends at the run's bound, with everything it started, even if the
     script dies. It exits 0 only when each run had exactly one result, exit status 0 and no error
     result, its `init` tool list was readable (it names Bash and the deferred CronList) and held
     none of the seven watched tools, it did not time out and moved no Bash command to the
     background (background tasks are off in every run), and the default-limit run's Bash call,
     given no timeout of its own, was stopped with a timeout error. Exit 1 names the failed run and its reason; an API error, or a
     default-limit Bash call that passed its own timeout (the model ignored the prompt), means
     run it again, while a second result, a watched tool or a moved command blocks the bump: a
     switch or tool name changed, and a headless run can lose its answer again. (A version that
     raised the Bash default limit past 150 s would also fail the default-limit run, and so would
     a user settings file whose `env` sets `BASH_DEFAULT_TIMEOUT_MS`, or `CLAUDE_CODE_DISABLE_CRON`,
     which fails every run: the script drops them from the process env, but Claude Code still
     reads that file.) Exit 2: the
     binary would not run, or there is no systemd user manager; 4: the script itself broke or was
     stopped, not a verdict. Each run also records the model that ran and whether it tried its
     shape; a shape it never tried tested nothing. It does not probe a long MCP call moved to the
     background (that needs `CLAUDE_AUTO_BACKGROUND_TASKS=1`, which Genesis never sets); the
     runtime's `cc.later_turn` mark covers it after deploy.
   - **Take the POST-align model-alias sample** and compare it against the pre-align one from step
     1. Nothing else in the system detects an alias remap: it is not a downgrade, so the tier-based
     downgrade detector is blind to it.
5. **Soak 2–3 days** under real use — and **the clock does not start until every interactive
   session is actually running the candidate.** Relaunch the foreground sessions, then prove it:
   `scripts/check_cc_running_versions.sh` must exit 0 before the clock starts, and again at soak
   end. A process that predates the align keeps its original binary mapping until it restarts, so
   it contributes evidence about the OLD release for the entire soak.

   *This is not hypothetical (measured on a live install):* a soak ran its full length with **a
   majority of live CC processes — and most interactive sessions — still executing the replaced
   predecessor**. `cc_shadow_scan` was clean the whole time — it scans on-disk copies, not running
   processes — and `claude --version` reported the candidate throughout.
   Record the sweep result in the `CC-Gate-Soak` receipt.

   **Do NOT run `update.sh` during the soak** — it `unset`s any
   inherited `CC_VERSION` and re-aligns the container to the repo pin, reverting the candidate.
   Rollback at any time is one command:
   `source scripts/lib/cc_version.sh && CC_VERSION=<pin> cc_ensure_local`.
   - **Mid-soak drift.** CC ships ~daily, so `latest` *will* move. Re-target mid-cycle **only if**
     the newer release fixes something touching our workflow / soak safety / a known issue (e.g.
     2.1.245→246 fixed a background-retention sweep that reaped user-created `.claude/worktrees/`).
     Otherwise finish the soak on the current target and roll the delta into the next cycle —
     never silently chase-latest.
   - **A re-target RESTARTS this procedure from step 1 for the new target.** The prior durable
     changelog-gate row no longer covers the range, step-4 validation was run against a different
     binary, and the soak clock resets. Continuing the original schedule would publish a target
     that received only hours of real use — defeating the gate precisely for the
     workflow-affecting releases that justify re-targeting in the first place.
6. **Only after a clean soak + explicit user sign-off: bump the pin** — edit `CC_VERSION` in
   `scripts/lib/cc_version.sh` (one line). If the new CC version raises its `engines.node` floor,
   bump `NODE_MAJOR` in the same file in lockstep — the `cc-node-lockstep` CI job
   (`scripts/check_cc_node_lockstep.py`) fails the PR if `NODE_MAJOR` is below the pinned CC's
   required Node major, so this can't be forgotten (it fails open on a transient npm-registry
   error). Add the §Version History row, including the changelog-gate clause from step 1.
7. **PR → CI green** (incl. `cc-node-lockstep`) → **privacy scan** (`origin`
   is public — run the pre-push privacy scanners over the diff) → **explicit user approval** →
   **squash-merge**. Then `git pull --rebase origin main`.
   **Put both gate receipts in the PR body** (§Gate receipts above) — the merge gate blocks the
   PR without them:
   ```
   CC-Gate-Changelog: read (2.1.218, 2.1.246] in full from CHANGELOG.md, 2026-08-27
   CC-Gate-Soak: 2.1.246 on container 2026-08-25..2026-08-27, check_cc_running_versions.sh clean, sign-off recorded
   ```
8. **Run `scripts/update.sh`** DETACHED from the session — deploys exceed the Bash tool's hard
   ceiling, and `run_in_background` is session-bound, so use `scripts/deploy_detached.sh update`
   (or the hand `systemd-run --user` recipe in the validating-merges skill, "DEPLOYS ARE THE EXCEPTION"). It
   updates the container, redeploys the Guardian (carrying the new gateway script), then queries
   the host's CC version and — **only if it differs from the pin** — dispatches `update-cc <pin>`
   to the Guardian gateway on the host. The dispatch is idempotent (acts only on drift) and
   non-fatal **to the deploy** — but "non-fatal" is not "harmless", and it does NOT mean the
   host still has a working CC. The gateway runs `npm install -g` **before** it verifies
   (`guardian-gateway.sh`, the `update-cc` op), so the two failure states differ:
   if the install itself fails, the previous package is untouched; if the install succeeds
   and the version check then fails, the old package is **already replaced and there is no
   rollback**. That second state leaves the Guardian's `claude -p` recovery brain without a
   working CLI while the deploy reports success, so treat a failed host update as an
   incident to resolve in the same session — verify the host directly (step 9) rather than
   assuming the previous version survived.
   Between updates the nightly `genesis-cc-align.timer` closes **host** drift only —
   `scripts/cc_align_host.sh` calls `cc_align_host_sync` and never `cc_ensure_local`, so container
   drift does **not** self-heal nightly. The useful corollary: that timer will not silently revert
   a container candidate during the step-5 soak.
9. **Post-deploy validation in the SAME session.** Container **and** host `claude --version` ==
   pin (host via a FRESH gateway `version` op — **not** `~/.genesis/host_gateway_state.json`,
   which `cc_align_host_sync` writes from its PRE-alignment probe and never refreshes after
   dispatching `update-cc`, so it still reports the OLD version until the nightly timer runs);
   guardian tick
   healthy; a headless `claude -p` smoke on a **FRESH** process; re-check §Known Issues and any
   tabled CC bugs against the new version; and verify each behavior the impact eval flagged on the
   live path, not just that the flag still parses.
   Run `scripts/check_cc_running_versions.sh` here too: after `update.sh` replaces the binary,
   every session open across the deploy is still mapped to the previous one, so post-deploy
   validation done in an un-relaunched session re-checks the version you just moved away from.
   **Confirm the pin can still hold.** `update.sh` re-asserts auto-updater suppression
   automatically (via `cc_ensure_local` → `cc_ensure_updater_suppressed`), so watch its output for
   a `! CC auto-updater suppression was MISSING` line — that means something on this machine
   rewrote `~/.claude/settings.json`, and a repeat is worth investigating rather than letting it
   be silently re-repaired every run. To check by hand on either machine:
   ```bash
   python3 -c "import json,os;p=os.path.expanduser('~/.claude/settings.json');e=(json.load(open(p)) if os.path.exists(p) else {}).get('env',{});print({k:e.get(k) for k in ('DISABLE_AUTOUPDATER','DISABLE_UPDATES')})"
   ```
   Both must read `1`. A missing file, or either key `None`, means **not suppressed** — and a pin
   with an un-suppressed auto-updater is not a pin. See §Auto-Updater Suppression Requires
   User-Level Settings.
10. **Leverage + capture.** For each newly-available capability Genesis would want, file the
    detection→behavior follow-up. Store what was learned to memory + this doc + the KB so the next
    update executes rather than rediscovers.

The host install runs through the gateway's `update-cc <semver>` op
(`scripts/guardian-gateway.sh`): it validates the argument as a bare semver,
installs `@anthropic-ai/claude-code@<version>` using the npm that owns the in-use
`claude` (so the global prefix matches the binary the Guardian resolves via its
baked `command -v claude` path), and verifies `claude --version` afterward.

To move the host by hand:
`ssh -i ~/.ssh/genesis_guardian_ed25519 <host_user>@<host_ip> "update-cc <pin>"` (use the exact `CC_VERSION` from `scripts/lib/cc_version.sh`, e.g. `update-cc 2.1.246`)

**Incident downgrade:** because there is no `requiredMinimumVersion` floor, the
host (or container) can be rolled back to an older known-good version the same way
(`update-cc <older>`) if a release regresses — exactly what the 2.1.90→2.1.87
rollback needed.

### One-canonical-copy policy (`cc_shadow_scan`)

The pin machinery only manages ONE copy of Claude Code per machine. Any second
copy drifts silently and eventually shadows the pinned one in some PATH context
— four real incidents in one week (2026-07): an nvm-tree copy that won
interactive PATH and showed a months-old version; a native-installer symlink in
`~/.local/bin` doing the same; ~490MB of leftover native version blobs; and a
user-prefix copy invisible to non-interactive shells, which made the updater
"reinstall" CC on every run AND silently skipped MCP registration.

`cc_shadow_scan` (in `scripts/lib/cc_version.sh`, run by install/bootstrap/
update/host-setup; mirrored compactly in the gateway's `update-cc` op for the
host) enforces the policy. The canonical copy is **pin-verified**: the first
copy (PATH resolution, then `CC_PROBE_DIRS`) that actually reports
`CC_VERSION` — never a bare `command -v`, because an interactive PATH can put
a stale copy first, and crowning that one would delete the good copy.
**Fail-safe: if no copy at the pin exists anywhere, nothing is removed.**
Every other copy on a known surface (nvm trees, `~/.claude/local`,
`~/.local/bin`, native version blobs, stale npm prefixes) is removed — but
only when provably a claude-code install; the canonical's own package dir is
never removed (a stale second link into it loses only the link), a
native-install canonical keeps its versions dir, and anything ambiguous is
warned about and left alone, as are `alias claude=` lines in rc files
(detected, never edited). The gateway variant is user-dir-only (it never
sudo-removes) and runs only after its post-install verify proves the pin.
Deliberate multi-copy setups: `CC_SHADOW_SCAN=0` opts out.

`cc_ensure_local` also probes known prefixes (`CC_PROBE_DIRS`) before declaring
CC "not installed", so a PATH-blind install is aligned in place instead of
reinstalled forever.

### The pin PR's own gate: `cc-pin-receipts`

A change moving `CC_VERSION` **forward** must carry both gate receipts as
PR-body trailers, in the same style as the repo's existing `Ledger:` /
`Follow-up:` trailers:

```
CC-Gate-Changelog: read (<from>, <to>] in full from <source>, <date>
CC-Gate-Soak: <candidate> on <where> <start>..<end>, running-binary sweep <result>, signed off <who>
```

Write them in the PR body itself. Receipts inside an HTML comment or a code
fence do **not** count — they satisfy a text search while being invisible to the
person merging, and the only enforcement this has is a human reading a claim
someone chose to make. Ordinary markdown is fine: list bullets, `- [x]` task
boxes, blockquotes and bold all work.

**Receipts are also required when the direction cannot be established.** The gate
compares the pin the PR will publish against the pin on the base branch. If the
base branch's pin is unreadable — the file is missing, empty, carries no
`CC_VERSION` assignment, or assigns it more than once — there is nothing to
compare against, and the gate asks for the receipts *in place of* the comparison.

The same applies when the base pin is present but **not installable**, such as a
leading-zero version like `2.1.0250`. `npm install` cannot resolve that spelling,
so it is not evidence that any version ever ran here — and the *unchanged* and
*backward* exemptions both rest on exactly that claim.

**Write the receipts where GitHub renders them.** They may sit on the same line
as one of the template's `<!-- -->` prompts — the check reads what the rendered
body shows. Receipts *inside* a comment or a code fence still do not count: the
only enforcement here is a human reading a claim someone chose to make, and a
receipt the reviewer cannot see defeats it.

This is the case a PR that **repairs** a broken pin file will hit, and the ask is
deliberate: such a PR is establishing a pin rather than restoring a known one,
and it is invisible to CI, because its merge tree contains the repaired file and
`cc-node-lockstep` therefore passes. The receipts are a line in the PR body, so
this refuses a merge, never the repository's ability to repair itself.

A *transport* failure reading the base — an API timeout, an unresolvable ref — is
not the same thing and stays non-blocking, with a note printed at merge time.

**A PR that does not edit `scripts/lib/cc_version.sh` is never asked for
receipts**, whatever state the pin is in on either side. That is settled from the
PR's own changed-file list, which GitHub computes against the merge base, so a PR
that merely branched before the pin last changed is not mistaken for one that
edits it.

Two more rules follow from the pin being **published** by the merge, since
`origin` is the public repo:

* The head pin must be canonical `X.Y.Z` with no leading zeros **whenever this PR
  wrote it** — `npm install @anthropic-ai/claude-code@2.1.0218` does not resolve.
  A non-canonical pin *inherited* unchanged from the base is not blocked; that
  would make one bad commit block every open PR, including its own repair.
* A pin that is present but unreadable at the head — unparseable, ambiguous, over
  GitHub's 1MB inline limit — blocks. "I cannot tell what this PR pins" is not a
  reason to wave a release through.

**The merge gate is the authority; CI is advisory.** The check reads the PR
BODY, which stays mutable after any CI run finishes, so a CI status describing
it is a claim about the past. It therefore runs at merge time
(`scripts/hooks/git_push_guard.py --check-pr`), comparing the pin at the PR head
against the pin on `origin/main` — which at that moment is exactly what the pin
is about to land on. The `cc-pin-receipts` job in `ci.yml` runs the same checker
with `--advisory`: it annotates a missing receipt early and always exits 0.

That split is deliberate, and reversing it breaks the gate. A completed check
run is immutable, and the merge gate treats a stale FAILURE as red on purpose —
it forces `gh pr merge --admin` and is the sole CI enforcement for the merges it
allows, so a later SUCCESS clearing an earlier FAILURE would make re-running a
job until green sufficient to merge. A *blocking* status over a mutable input
therefore could not be cleared by fixing that input: the author would have to
push a commit purely to get a fresh head. Running from main's copy of the
checker also means a PR cannot edit the code that gates it.

Scope, stated plainly: it stops **omission, not forgery**. Nothing here can tell
whether a soak actually happened — this repo already settled that question,
which is why `review-depth-check` is advisory by design. What it converts is
*forgetting* into *consciously writing something untrue*. Same kind of check,
and the same strength, as `scripts/check_hook_versions_complete.sh`.

It compares the **parsed pin value**, not whether the file changed, so PRs that
edit `cc_version.sh` for other reasons are unaffected. **Downgrades are
auto-exempt** — a rollback returns to a version that already ran here, and the
downgrade path is this project's incident-recovery route (the reason a managed
`requiredMinimumVersion` floor was rejected above). No override syntax to
remember under incident pressure.

What it will **not** do is guess. A pin it cannot read — absent, assigned more
than once, not canonical semver, or not valid UTF-8 — **blocks**. "I cannot tell
what this file pins" is not a reason to publish a release; it is the state a
human needs to look at.

---

### Which copy is INSTALLED vs which copy is RUNNING

Different questions, different checks, and a box can pass one while failing the
other.

`cc_shadow_scan` answers **installed**: it probes `command -v claude` plus
`CC_PROBE_DIRS` for extra on-disk copies and removes the stale ones.

`scripts/check_cc_running_versions.sh` answers **running**: for every live CC
process it resolves `stat -L /proc/<pid>/exe` — procfs keeps that reference
valid even after npm unlinks the file — and compares its **device + inode**
against the binary on disk today. Device matters: an inode number is unique only
within a filesystem, so copies on separate mounts can collide numerically.

Measured on a live install: exactly one canonical binary, at the intended
version, while **a majority of live CC sessions were still executing the
replaced predecessor**. A long-running process keeps its original mapping until
it restarts, and `claude --version` cannot reveal this — it spawns a *fresh
child*, which reads the new on-disk binary and truthfully reports the new
version while the session asking the question is not running it.

This matters most during a local-first soak, whose whole premise is that real
interactive use exercises the candidate. Run the sweep at soak start and again
at soak end.

**The rule it is built around**, because a check that produces release evidence
has one failure that matters more than the others:

> Any process the sweep cannot POSITIVELY PROVE is not-Claude-Code must not
> contribute to a clean verdict.

Positive proof is cheap: a readable executable whose basename is not a Claude
Code name, or an unreadable executable whose command line's `argv[0]` is not
one. Only when neither can be read is a process genuinely unclassifiable, and
that refuses the clean verdict rather than being skipped. Measured on a live
box, that bucket holds 0 of 109 processes — the rule costs nothing in practice
and never launders a false all-clear.

Classification is a **closed set of names**, never a path guess. An earlier
design classified by whether the executable lived under an enumerated install
root; it fails on the only case that matters, because npm's replace renames the
old package aside and then deletes it, so a stale process's path points at a
directory that no longer exists. A root set enumerated from the install cannot
contain a directory the installer deleted, so exactly the stale processes would
have been classified "not CC", ignored, and reported clean.

Exit codes: **0** every live CC process runs the on-disk binary; **1** at least
one runs a different binary — either a replaced one, or an installed copy that
is not the PATH-canonical one (each named, so `cc_shadow_scan` can resolve it);
**2** cannot determine, so no clean verdict is claimed. A node-wrapped install
resolves `exe` to the interpreter, whose inode says nothing about which CC
revision is loaded, so it reports undetermined rather than a false all-clear.
The same is true under a `hidepid` procfs, where other users' processes are not
enumerable at all and the denominator itself would be unverified.

**An `undetermined` at soak start can be an ORPHANED pre-align session.** During the
2.1.280 soak (2026-09-22) the sweep refused a clean verdict because of a CC process
left over from an earlier login — started days before the align, so necessarily on
the replaced binary. That is exactly what the soak gate exists to catch; the fix was
ending that session (after confirming it was abandoned), after which the sweep read
`undetermined=0`. **Why its executable could not be resolved was not established.**
It is NOT `kernel.yama.ptrace_scope`: Yama restricts ptrace ATTACH, not the READ the
sweep performs, and on the same install (`ptrace_scope=1`) `readlink` and `stat -L`
of `/proc/<pid>/exe` succeed for same-user processes that are not descendants of the
caller (MEASURED 2026-09-25).


## Integration Surface — Genesis Components That Use CC

| Genesis Component | CC Feature Used | Files | Notes |
|-------------------|----------------|-------|-------|
| CCInvoker | `claude` CLI, `-p` flag, `--output-format` | `src/genesis/cc/invoker.py` | Core dispatch mechanism |
| CCReflectionBridge | Background sessions, system prompts | `src/genesis/cc/reflection_bridge/` | Light/Deep/Strategic reflection dispatch |
| CCSessionManager | Session creation/tracking | `src/genesis/cc/session_manager.py` | Session lifecycle |
| CCCheckpoint | Session pause/resume | `src/genesis/cc/checkpoint.py` | User question handling |
| CCFormatter | Output formatting | `src/genesis/cc/formatter.py` | Response parsing |
| IntentClassifier | N/A (Genesis-internal) | `src/genesis/cc/intent.py` | No CC dependency |
| PR-open review gate | Subagent records: `<session>/subagents/agent-*.meta.json` (`agentType`) and `agent-*.jsonl` (first line `cwd`, `gitBranch`, prompt; final assistant `stop_reason`, `model`, and for a `genesis-architect` run its text, whose last non-empty line is the `Spec check:` verdict; the `.jsonl` modification time orders runs; each record's `timestamp`: a `fork-context-ref` record with no `timestamp` key (a forked run's first line) is skipped, and any other record without a readable one, or a line that is not a JSON object, leaves a null-ended run unfinished); for a final line with `stop_reason: null`, the session transcript's `queue-operation` records with `operation: "enqueue"`, whose `content` opens `<task-notification>\n<task-id>ID</task-id>` and carries `<status>`, with a `timestamp` (#4921); `/code-review` runs as `general-purpose` with a `` `<level> effort → `` prompt header | `scripts/hooks/pr_open_review_gate.py` | Read at `gh pr create`. Re-verify on a pin bump: a run in a real session must pass after `/code-review` and be refused with no review. A changed layout reads as "could not verify" when no record keeps `agentType`, a readable `gitBranch` or `cwd`, or a `stop_reason`; a moved `subagents/` directory reads as "no review", which `/deep-review` then cannot clear. Either way the owner override is the way through until the reader is fixed. If the notice records change form, a null-ended run reads as unfinished again (one more review, never a wrong pass) |
| PR-opener stamp | PostToolUse `tool_response.gitOperation.pr` = `{number, url, action}` (undocumented; MEASURED on 2.1.299: `created` on every recorded `gh pr create`, `edited` on 29 of 56 `gh pr edit` calls, absent for edits run inside a script) | `scripts/hooks/pr_opener_stamp.py` | Re-verify on a pin bump: open a PR in a real session and check its body gains `Opened-by-session: <8hex>` (`scripts/pr_opener.py <N>` reads it). If the field disappears, creates still stamp through gh's own whole-line PR URL (read back, created during the call), but a rewrite that drops the line is no longer repaired |
| Guardian Diagnosis | `-p`, `--model opus`, `--effort` (configurable, default `high`; omitted for Haiku), `--max-turns 50`, `--dangerously-skip-permissions`, `--output-format json` | `src/genesis/guardian/diagnosis.py` | Agentic diagnosis + recovery on host VM. Highest-stakes CC call in system. |

### CC CLI Flags Used by Genesis

| Flag | Used By | Purpose |
|------|---------|---------|
| `-p` | CCInvoker | Prompt input (non-interactive single-prompt mode) |
| `--output-format json` | CCInvoker | Structured output parsing |
| `--model` | CCInvoker | Model selection per session |
| `--effort` | CCInvoker | Thinking effort level |
| `--system-prompt` / `--append-system-prompt` | CCInvoker | System prompt injection |
| `--dangerously-skip-permissions` | CCInvoker | Background session permission bypass |
| `--disallowedTools` | CCInvoker | Tool blacklist for scoped sessions (inbox, mail) |
| `--mcp-config` | CCInvoker | MCP server configuration per session |
| `--resume` | CCCheckpoint | Session pause/resume |
| `--allowedTools` | CCInvoker | Tool whitelist for scoped sessions |
| `--bare` | CCInvoker | Minimal UI mode for background sessions |
| `--max-turns` | Guardian Diagnosis | Turn limit (Guardian uses config-driven value) |
| `--strict-mcp-config` | Guardian Diagnosis | Prevent global MCP config loading in diagnosis |
| `--permission-mode` | Planned | Session permission governance |

---

## CC Features — Usage Status

### Actively Used
- CLI non-interactive mode (`-p`)
- Background session dispatch with `--dangerously-skip-permissions`
- System prompt injection (`--system-prompt`, `--append-system-prompt`) — all background session paths use `--append-system-prompt`
- Effort levels (`--effort`)
- Tool blacklisting (`--disallowedTools`) and whitelisting (`--allowedTools`)
- MCP config per session (`--mcp-config`)
- Session resume (`--resume`)
- Bare mode (`--bare`)
- Function hooks, early access (`CLAUDE_CODE_ENABLE_FUNCTION_HOOKS`): opt-in for
  interactive slots only, where the `GENESIS_CC_WEB_OVERRIDE` cc-slot lever loads
  `plugins/genesis-web-override` with `--plugin-dir` to answer `WebSearch` with the
  Genesis chain. Every dispatched session is pinned to `0`
  (`src/genesis/cc/child_env.py`). Measured facts it rests on are in
  `.claude/docs/web-tools-guide.md`; re-checked on every pin bump (checklist item 9).
- Mods: `plugins/genesis-secret-redact` redacts known secrets.env values from what a session reads and
  stores (`docs/reference/secret-redaction.md`).
  MEASURED on 2.1.299: one plugin's `hooks.json` can carry `modules` and `hooks` together; a plugin hook's
  `updatedInput` applies while sibling settings hooks still receive the original input; a mod's
  `tool.call` result must keep the tool's output shape or the call fails ("does not match its output
  shape"); a directory-marketplace plugin loads in place from its source folder (the plugin cache is not
  what runs); a `--plugin-dir` copy wins over an installed plugin of the same name; the mod runs with
  `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=0`, so that variable no longer keeps mods out of a session; Write and
  Edit expand a leading `~` in `file_path`; and the Agent tool's result is a launch notice, with the
  subagent's reply delivered later.
- Turn limits (`--max-turns`) and strict MCP config (`--strict-mcp-config`) for Guardian diagnosis
- PreToolUse / PostToolUse / SessionStart / Stop / UserPromptSubmit hooks

#### Hook input contract (load-bearing — a silent-failure class)

CC passes each hook its payload as **JSON on stdin**
(`{"tool_name": ..., "tool_input": {...}, "tool_response": {...}, "session_id": ...}`).
The `CLAUDE_TOOL_INPUT` / `CLAUDE_TOOL_USE_RESULT` / `CLAUDE_SESSION_ID` **env
vars are a dead legacy contract** — current CC does not set them. A hook that
reads them sees an empty value and **fails open silently**. This went unnoticed
because the hooks' own tests fed the dead env var and passed against an interface
CC no longer uses (2026-07-23: `git push`, `rm -rf`, worktree `pip install -e`,
and CRITICAL-path writes were all unguarded; every guard's block *logic* was
fine — only the input read was dead).

Genesis hooks read input through `scripts/hooks/hook_input.py`
(`read_payload()` / `field()` / `tool_response()` / `session_id()`), which reads
stdin, extracts the `tool_input`-nested fields, and warns on a malformed payload
so a broken contract can't silently fail open again.

#### Hook OUTPUT: a decision channel and a context channel, capped differently

These are separate, and conflating them produces a plausible-but-wrong safety
worry. CC **files** a hook's stdout above a per-hook-entry size cap (10,000
characters on 2.1.246 — version-volatile; it sat near the high-20s K on 2.1.218)
and shows the model a ~2 KB preview. That cap governs stdout as **model-visible
context**.

It does **not** gate the control-plane parse of `hookSpecificOutput`. A
PreToolUse `deny` is parsed and honoured however long its
`permissionDecisionReason` is — so an oversized reason does **not** cause the
gate to fail open.

MEASURED 2026-09-03 on CC 2.1.246, via `claude -p --settings <probe>` with a
PreToolUse hook emitting a `deny` whose reason length was varied, discriminating
on a **disk side effect** (the denied command writes a marker file) rather than
on wording:

| reason chars | hook stdout bytes | marker written | verdict |
|---|---|---|---|
| 500 | 617 | no | BLOCKED (control) |
| 15,000 | 15,117 | no | BLOCKED |
| 200,000 | 200,117 | no | BLOCKED |

The small-reason control arm is load-bearing: without it, "not blocked" at the
large size is indistinguishable from a probe that never worked. In all three
arms the reason also reached the model, so it is not silently discarded.

Two cautions. **Re-measure both numbers after a CC pin bump** — the stdout cap
has already moved once across a version bump, and this one could too. And do not
transfer either result to the other channel, or to a tool result: per-tool
`maxResultSizeChars` is a third budget again.

Genesis's own gates are unaffected either way: every blocking hook uses **exit
code 2 with the reason on stderr**, whose verdict comes from the exit status and
therefore cannot be weakened by a long reason. `permissionDecision` appears in
the tree only as `allow` and `ask`. The measurement matters for any future hook
that denies via JSON.

`session_id` is a special case: a dozen hooks interpolate it into a filesystem
path (`~/.genesis/sessions/<id>/`), and several `mkdir(parents=True)` — so an id
carrying `/` or `..` would not merely read the wrong file, it would CREATE
directories outside the session tree. `is_safe_session_id()` is the source of truth for
hooks under `scripts/` (allow-list `\A[A-Za-z0-9_-]{1,255}\Z`, deliberately
wider than the hex-UUID shape CC usually emits — the observed id set already
contains other shapes), and `session_id()` refuses to return a value that fails
it. The 255 is the filesystem's own single-name limit, not a policy choice: every
character the pattern admits is one byte in UTF-8, and a tighter bound would
reject ids that are valid path components and that the hand-rolled checks this
replaced accepted.

It is NOT yet repo-wide: the helper lives in `scripts/hooks/`, which
`src/genesis/**` can only reach through a `sys.path` insert, so several `src/`
sites (and a handful of hooks) still carry their own hand-written check. Moving
the validator to an importable home and adding a CI scan that fails on a new raw
`sessions/<id>` join is tracked separately — until then, treat this as the hook
contract, not a repo-wide invariant.

Build session paths with `session_path(base, sid, *parts)` rather than joining
the id yourself: it returns `None` for an unsafe id, so the caller skips exactly
the filesystem operation. That matters because the id is dangerous ONLY as a
path component — a rejection must not gate DB lookups (the id is a bound
parameter there), payload-only logic, or canonical writes.
`tests/test_scripts/test_hook_input_contract.py` feeds each guard a real payload
and statically forbids any hook from reading a dead payload env var. See
`.claude/hooks/README.md` for the authoring rule. **A CC bump that changes the
hook payload shape must re-run that test** (checklist item below).

### Planned to Use (Phase 6-7)
- **Skills system** — Load Genesis skills into CC background sessions
- **Hooks in frontmatter** (CC 2.1) — Per-session hook configuration via session_config.py
- **Forked skill context** (CC 2.1) — Skill isolation in background sessions
- **Wildcard permissions** (CC 2.1) — `Bash(*-h*)` style permission patterns
- **Hot reload** (CC 2.1) — Skill updates without session restart

### Evaluated — Not Using
- **Scheduled tasks** (CC 2.0) — Genesis uses APScheduler instead. CC scheduled tasks
  are desktop-only and less sophisticated than our depth-classified awareness loop.
  Re-evaluate if CC adds server-side scheduled tasks.
- **`/teleport` to claude.ai/code** — Not relevant for server-side Genesis.
- **Shift+Enter for newlines** — UX feature, no Genesis impact.
- **`MCP_CONNECTION_NONBLOCKING=true`** (CC 2.1.89) — Skips MCP connection wait
  entirely in `-p` mode. Too aggressive for Genesis — most background sessions
  need MCP tools early (ego queries health, reflection uses memory). The automatic
  5s connection bound (also 2.1.89) provides sufficient timeout safety without
  opt-in. Revisit if background sessions show >5s MCP hangs.

### Not Yet Evaluated
- **`defer` permission decision** (CC 2.1.89) — PreToolUse hooks can return
  `"defer"` to pause headless sessions at a tool call. Session resumes via
  `--resume` with hook re-evaluation. Potential building block for earned
  autonomy pipeline: hook returns `defer` on high-risk operations, Guardian
  approves, session resumes. Evaluate when autonomy work (gap closure roadmap)
  progresses.
- **`PermissionDenied` hook** (CC 2.1.89) — Fires after auto mode classifier
  denials. Return `{retry: true}` to tell the model it can retry. Not relevant
  while background sessions use `--dangerously-skip-permissions`. Evaluate if
  we move to auto mode + hooks.
- **Agent denial doesn't stop** (CC 2.1) — May affect CCInvoker error handling
- **Model language configuration** — Potentially useful for multi-language user support
- **Session moves** (CC 2.1) — Could enable session migration between terminals

---

## CC Update Evaluation Checklist

When a new CC version is released, run through this:

0. **FULL CHANGELOG READ — MANDATORY GATE, NO EXCEPTIONS.** Read EVERY release entry
   in `(pinned, target]` **in full** before any triage. No pin bump proceeds without it.
   - **Fetch it fresh — nothing in Genesis maintains a changelog cache:**
     `curl -fsSL https://raw.githubusercontent.com/anthropics/claude-code/main/CHANGELOG.md -o ~/tmp/cc_changelog.md`
     (that path is a scratch copy, NOT a recon-pulled cache; `mkdir -p ~/tmp` first —
     `curl -f` will not create it). **Before reading, confirm the file CONTAINS a
     `## <target>` heading** (`grep -c '^## <target>$'`). That one check is what a stale
     copy fails. Do NOT *also* require the FIRST heading to equal the target: under the
     mid-soak rule (§Updating step 5) you may deliberately finish on a target that
     `latest` has already passed, and equality would then be unsatisfiable by any
     re-fetch. ("First heading ≥ target" is not worth checking either — the upstream file
     is newest-first, so a present target heading already implies it.)
   - **Escape hatch: a target released hours ago may not be in `main`'s CHANGELOG.md yet** —
     the one case where no re-fetch can satisfy the check. Cover the missing tail from the
     GitHub release bodies — but **enumerate it first**: `gh release view` reads ONE release,
     so `gh release view v<target>` alone under-reads whenever more than one release in
     `(pinned, target]` is absent from the file, and the gate then closes over releases
     nobody read. List what is actually missing and fetch each one:
     ```bash
     gh release list --repo anthropics/claude-code --limit 60 --json tagName -q '.[].tagName'
     # keep the tags in (pinned, target] that have no `## <version>` heading in the file,
     # then for EACH:  gh release view <tag> --repo anthropics/claude-code
     ```
     Record in the durable row which source covered which releases. Do not silently proceed
     on a file that lacks the target.
   - Scale: `(2.1.218, 2.1.246]` measured **25 releases / ~88KB**. The load-bearing
     item can sit anywhere, **including deep inside the newest release**.
   - **`recon_cc_update_check` is a TRIAGE SUMMARY — never a substitute for this
     read.** It prioritises; it does not discharge the gate.
   - **Mark the gate done as a durable row**, not a chat line:
     `session_ledger_add(session_id=<this session>, text=…)` — `session_id` is REQUIRED — with `"CC changelog gate: read (2.1.X, 2.1.Y] in full from <source>, <date>"`,
     and carry that string into the PR body and the §Version History row added at
     §Updating **step 6** (before the PR, not after it).
     For rows added **from 2026-08-26 onward**, a Version-History row without that
     clause means the gate was not run — treat it as blocking at merge. Older rows
     predate the gate and are not retroactively in scope.
   - **Delegation is allowed only with the same context and rigor** — brief the
     sub-agent with the Genesis impact-surface list (see §Delegating the full
     changelog read in `.claude/skills/cc-update/SKILL.md`), then adversarially
     spot-check its load-bearing findings against ground truth before trusting them.
   - **Verify COVERAGE, not just accuracy.** Spot-checking what the delegate returned
     can only catch wrong findings — it cannot detect releases it never read. A
     subagent that hits its turn limit now returns **partial** output without failing
     (CC 2.1.246), so a silent early stop looks exactly like a clean short report.
     Before marking the gate done: enumerate every `## ` release heading in
     `(pinned, target]` from the file itself, and reconcile that list against an
     explicit per-release acknowledgement from the delegate. An unreconciled release
     means the gate is NOT done, however good the findings look.
   - *Origin (2026-08-26):* a session re-targeted 2.1.245→246 on the headline delta
     and let the changelog-*reading* analyzer stand in for actually reading the
     changelog. The cause was **mechanical, not merely human**: the analyzer fetches
     only the newest 5 GitHub releases, keeps just the `new` version's body, and
     truncates it at 1000 chars — v2.1.246's body is ~9.3KB, so it saw roughly the
     first 8 of ~60 bullets and could not have surfaced the rest. The later full read
     found real 246 items the triage missed: subagent `maxTurns` now returns partial
     output; `-p --continue`/`--resume` plan-mode resume; and a `--strict-mcp-config`
     startup-hang fix that lands directly on Guardian Diagnosis.
1. **Triage what the read surfaced:** classify each entry from step 0 as
   RISK / GAIN / LEVERAGE, with its release number. `recon_cc_update_check` assists
   here — it is not the source.
2. **8-lens evaluation:** Check each change against: programmatic integration,
   hooks/permissions, MCP/tools, interactive CLI experience, performance/stability,
   security/trust, platform/environment, model/API. (See `_ANALYSIS_PROMPT` in
   `src/genesis/recon/cc_update_analyzer.py` for the full lens definitions.)
3. **Flag/API changes:** Are any CLI flags we use modified or deprecated?
4. **New capabilities:** Does this unlock something we're working around?
   **Detection → behavior:** for each new skill/command/flag Genesis would
   plausibly WANT (overlaps an existing workflow, replaces a hand-rolled
   mechanism, covers a known gap), do not stop at the informational KB note —
   file a GitHub ISSUE (mechanics: `.claude/docs/mcp-tools-guide.md`) naming
   the SPECIFIC instruction change that would make Genesis actually reach for
   it (which skill/CLAUDE.md line to edit, and any precedence decision vs
   existing skills) — that edit is repo work, so it belongs on the public
   tracker. Keep a local `blocked_on_trigger` row alongside it when the
   change waits on a version pin, with a `revisit_condition` naming the pin (the
   tool hard-errors without one); the tracker has no revisit mechanism.
   A detected-but-unwired capability is never used.
   (Origin: the 2026-08 `/design` research-preview announcement.)
5. **Obsolescence check:** Does this make something we built unnecessary?
6. **Interactive UX check:** Does this change the foreground session experience?
   Rendering, scrollback, terminal behavior, keyboard shortcuts?
7. **Test impact:** Run Genesis CC integration tests after update. **Always run
   `pytest tests/test_scripts/test_hook_input_contract.py`** — it feeds each
   safety guard a real payload, so it catches a changed hook payload shape that
   would otherwise silently disable the guards (see the hook input contract
   under "Actively Used" above).
8. **Re-run the WebSearch override against the candidate** (`plugins/genesis-web-override`,
   a function-hook plugin; early access, so its API can move in any release). In a
   scratch cwd: `CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=1 claude -p --model haiku
   --plugin-dir <repo>/plugins/genesis-web-override --debug-file <f> "Use WebSearch once …"`
   with genesis-health connected, and confirm the debug log shows
   `resolved by a hooks module (result)` and no `does not match its output shape`.
   A shape Claude Code stops accepting reaches the model as a tool error, not as
   the built-in search, so this is the one place the regression shows.
9. **Update this document** with findings.

---

## Version History

| CC Version | Date Evaluated | Genesis Impact | Action Taken |
|------------|---------------|----------------|--------------|
| 2.0 | 2026-03-09 | Scheduled tasks noted, not adopted | Documented in research insights |
| 2.1 | 2026-03-09 | Hooks in frontmatter, forked context, wildcard perms | Queued for Phase 7 |
| 2.1.83 | 2026-03-25 | Changelog not available | Recorded in recon findings |
| 2.1.84 | 2026-03-26 | Changelog not available | Recorded in recon findings |
| 2.1.85 | 2026-03-26 | Conditional `if` for hooks, MCP env vars, OAuth improvements | Documented, no action needed |
| 2.1.86 | 2026-03-27 | Session ID header, VCS exclusions, `--resume` fix, `--bare` MCP fix | Documented, no action needed |
| 2.1.87 | 2026-03-29 | Cowork Dispatch fix | Documented, no action needed |
| 2.1.88 | 2026-03-30 | `PermissionDenied` hook, named subagents, prompt cache fix, memory leak fixes, OOM fix for large Edit | Documented, no immediate action |
| 2.1.89 | 2026-04-01 | `defer` permission, `MCP_CONNECTION_NONBLOCKING`, 5s MCP bound, scrollback regression | Analyzer prompt broadened, scrollback workaround applied, `defer` documented for future use |
| 2.1.90 | 2026-04-01 | `--resume` cache miss fix, hook exit-code-2 fix, Edit/Write format-on-save fix, SSE+transcript O(n^2)→O(n) perf | Upgraded, tested — scrollback still broken on Linux. Downgraded to 2.1.87. |
| 2.1.91–2.1.118 | — | Range not individually tracked; no Genesis-breaking changes identified in changelog review | Pending changelog backfill via cc_update_analyzer (follow-up) |
| 2.1.119 | — | PostToolUse/PostToolUseFailure hooks gain `duration_ms` field | Additive — no action needed |
| 2.1.126 | — | `--dangerously-skip-permissions` extended to bypass `.claude/`, `.git/`, `.vscode/` writes | Additive — background sessions already use this flag |
| 2.1.128 | — | `MCP: workspace` is a reserved server name | No Genesis conflict |
| 2.1.132 | — | `CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1` env var lands — **partial scrollback mitigation** (residual clipping remained; see Known Issues) | Added to `CCInvoker._build_env()` and `settings.json` in PR #479; removed from settings 2026-06-11 (fullscreen renderer) |
| 2.1.133 | — | All hooks gain `effort.level` JSON field + `$CLAUDE_EFFORT` env var | Additive — Genesis hooks only read fields they need |
| 2.1.138 | — | Running version before 2026-06-01 upgrade | Proven stable in production |
| 2.1.139 | — | Hooks run WITHOUT terminal access — terminal I/O silently suppressed | Safe — Genesis hooks only use stderr for logging |
| 2.1.143 | — | Stop hooks that block cap at 8 consecutive blocks | **Applies — and the exit-code reasoning here was wrong.** `additionalContext` blocks WITHOUT exit 2: it is returned to the agent loop as `blockingErrors`. Whether a hook should take the `stop_hook_active` guard depends on what it IS, not on which channel it blocks through. `genesis_stop_hook.py` is ADVISORY, so it guards and consumes at most one block. `hooks/deliverable_gate_guard.py` is a GATE whose skill declares itself non-skippable, so it deliberately does not — it releases on the marker reaching `verified`/`cancelled`, or on the staleness escape, and the cap is its last resort rather than its bound. See the delivery-channel section below. |
| 2.1.150 | — | npm `stable` tag | Noted |
| 2.1.152 | — | `cache_creation_input_tokens` reporting bug fixed (was silently 0) | Dashboard cost numbers will appear higher — this is a correctness fix, not a regression |
| 2.1.153 | — | `/model` saves selection as default for new sessions | No background session impact (`--model` flag overrides) |
| 2.1.154 | — | Opus 4.8 support; lean system prompt default for Opus 4.8+ | Verified: `--append-system-prompt` works correctly with Opus 4.8 (tested 2026-06-01) |
| 2.1.156 | — | Fix thinking-block corruption bug for Opus 4.8 on session resume | Minimum safe version for Opus 4.8 extended thinking |
| 2.1.157 | — | Fix tmux copy-on-select regression | Relevant for Linux/tmux users |
| 2.1.159 | 2026-06-01 | Opus 4.8 stable | Tested — all 8 integration tests passed; CCInvoker E2E verified |
| 2.1.160 | 2026-06-01 | Current `latest` tag (promoted from `next` mid-upgrade) | **Upgraded to this version.** Auto-updater bumped from 2.1.159 in flight. Re-verified E2E via CCInvoker for Sonnet and Opus 4.8. |
| 2.1.161 | 2026-06-10 | Fixes `--output-format json`/`text` stdout corruption from background subagents; parallel-tool failures no longer cancel sibling calls; background sessions no longer boot a stale model from daemon env; `claude mcp` secret redaction | **Benefits Genesis** (json output + per-session `--model` pinning). No action. |
| 2.1.162 | 2026-06-10 | `claude agents --json waitingFor`; WebFetch permission precedence for preapproved domains; MCP sub-1000 ms timeout fix; read-only config-dir hang fix | Additive/fixes. Genesis blocks WebFetch via a hook, not `WebFetch()` rules — no impact. |
| 2.1.163 | 2026-06-10 | `requiredMinimumVersion`/`requiredMaximumVersion` (**managed-settings only**); `/plugin list`; Stop/SubagentStop hooks gain `additionalContext`; hook `if:"Bash(...)"` now matches inside subshells/backticks | Version floor noted (managed-only — deferred, see Current CC Version). Genesis hooks use tool-name `matcher`s, not `if:` command conditions — `if:` change does not apply. |
| 2.1.165, 2.1.167–2.1.168 | — | Bug fixes and reliability improvements | No action |
| 2.1.166 | 2026-06-10 | `fallbackModel` (up to 3 fallbacks); glob patterns in deny tool-name position; hardened cross-session `SendMessage` authority; thinking-disable on think-by-default models | `fallbackModel` deliberately **not** adopted — silent auto-degrade conflicts with "quality over cost." Glob deny redundant with `bash_safety_hook.sh`. |
| 2.1.169 | 2026-06-10 | `--safe-mode`/`CLAUDE_CODE_SAFE_MODE`; `/cd`; `disableBundledSkills`; `--mcp-config` + managed-MCP enforcement fixes; background sessions preserve `--bare`/`--ide` across retire→wake; project-env (`ANTHROPIC_MODEL`) honored on pre-warmed workers | Fixes touch flags Genesis uses (`--mcp-config`, `--bare`). Smoke-tested post-upgrade. No config change. |
| 2.1.170 | 2026-06-10 | **Claude Fable 5 (Mythos-class)** model access; fixed sessions not saving transcripts (and missing from `--resume`) when launched from a shell that inherited CC env vars | **Upgraded to this version.** Fable 5 → separate eval follow-up (background sessions pin `--model`, so no leak). Transcript fix benefits Genesis background sessions (inherited-env spawn path). |
| 2.1.172 | 2026-06-11 | Nested sub-agents (5 levels); long-conversation render perf + idle CPU reduction; background-agent fixes (project settings cross-read, stale-version attach EAUTH); `[1M][1m]` doubled-suffix fix; mouse tracking disabled on limited Windows consoles | Additive/fixes — recon classified informational. Background-agent fixes benefit Genesis dispatch paths. |
| 2.1.173 | 2026-06-11 | Fable 5 model IDs with `[1m]` suffix now normalized (1M context is default); Windows sandbox warning fix | **Upgraded to this version (container).** Settings had `"model": "claude-fable-5[1m]"` — normalization removes suffix-handling edge cases. |
| 2.1.174–2.1.196 | 2026-07-01 | Range reviewed via changelog. Overwhelmingly fixes + perf: **hook** matcher fixes (comma-separated matchers never firing @191, hyphenated matchers substring-matching @195, symlinked `.claude/settings.json` @176, `.claude/rules/` via symlinks @198); **skills** fixes (nested `.claude/skills` load + closest-cwd-wins @178, frontmatter accepts kebab/snake/camelCase @186, hot-reload no longer re-sends full listing @176, duplicate autocomplete @181/@183); **MCP** fixes (untrusted-workspace `.mcp.json` no longer auto-spawned @196 [security], `headersHelper` re-auth on 401/403 @193, discovery/OAuth retries @191, false "server disconnected" for retired tools @186); **headless/`-p`** fixes (auth-stub tools no longer exposed in headless/SDK mode @183, `--resume "No conversation found"` @187, structured-output infinite re-calling @186/@187); **auto-mode** safety (destructive git + terraform/pulumi/cdk destroy blocked @183, `Agent(type)` deny rules enforced for named spawns @186, denial reasons in transcript @193); **perf/memory** (~37% less streaming CPU + reduced long-session terminal-cache growth @191, idle-session history loss fixed @181). Removed the `TeamCreate`/`TeamDelete` tools @178 and the `/agents` wizard @198 — grep-verified **not referenced** anywhere in Genesis (`src/`, `.claude/`, `scripts/`). | No Genesis-breaking changes. Perf + session-stability fixes directly benefit long CC sessions (the marathon-session heap/history-loss class). No code change required. |
| 2.1.197 | 2026-07-01 | **Claude Sonnet 5** becomes CC's default model (native 1M-token context, promotional pricing) | Genesis pins explicit models everywhere it calls CC (`--model`, cc-sonnet/cc-haiku/opus), so the changed *default* does not auto-apply to any Genesis path. Sonnet 5 adoption → separate eval. |
| 2.1.198 | 2026-07-01 | Claude in Chrome GA; background agents auto-commit/push/draft-PR on finishing code work; built-in Explore agent inherits the session model (capped at opus); subagents + context compaction inherit extended-thinking config; `/dataviz` skill; `Notification` hook fires for background-agent completion; broad fullscreen/background/hook fixes | **Deployed + verified on both machines 2026-07-01 (#841):** container via `cc_ensure_local` (`claude --version` + headless smoke); host 2.1.173→2.1.198 via the guardian `update-cc` op (gateway-verified, targeted CC-only sync). Fullscreen renderer (the reason for the 2.1.173 pin) preserved and improved — no scrollback regression across the range. |
| 2.1.199–2.1.200 | 2026-07-04 | Bugfix-dominated, several land on known pain points: **subagents** cut off by rate limits/server errors now return partial work or fail cleanly instead of empty-success (@199) and empty-result (@200); **background-agent daemon** fixes — Linux kill-loop every ~50s after unclean shutdown (@199), stale `daemon.lock` with OS-reused PID blocking all starts (@200), silent mid-turn stops after sleep/wake (@200), old-build daemon takeover (@200); **`AskUserQuestion` no longer auto-continues** on idle timeout by default (@200 — opt back in via `/config`); "default" permission mode renamed "Manual", old value still accepted (@200); `SessionStart`/`Setup`/`SubagentStart` hooks no longer swallow stderr on exit 2 (@199); project plugins now load in git worktrees (@200); tmux 3.4+ flicker fixed via synchronized output (@200); corrupted-config reset backs up first (@200); `CLAUDE_CODE_RETRY_WATCHDOG` raises transient-error retries, `MAX_RETRIES` cap lifted (@199); SSL errors fail fast with guidance (@199) | Compat-checked against Genesis (grep-verified): nothing depends on AskUserQuestion auto-continue; no `"default"` permission-mode pinning anywhere; `disabledMcpServers` already a proper array. Daemon/subagent fixes directly target failure classes Genesis hit in production (rate-limited review agents returning empty success 2026-07-03; two unclean shutdowns 2026-07-04). `RETRY_WATCHDOG` noted as a candidate for guardian `claude -p` resilience (PR-G scope). Re-test the tmux scrollback symptom post-deploy. |
| 2.1.201 | 2026-07-04 | Sonnet 5 sessions stop using the mid-conversation system role for harness reminders — behavioral change only | **Pin bumped 2.1.198→2.1.201 (#897); DEPLOYED + VERIFIED on all four nodes 2026-07-04/05** — machine A container `/usr/local/bin` + host `/usr/bin` (gateway-verified), machine B container `~/.npm-global` + host, all reporting 2.1.201; machine B's host also healed Node 20→22 in the same pass. This was the first single-command `update.sh` pipeline exercise; it surfaced three gaps, all fixed in the follow-up pipeline-hardening PR: the re-tracked `settings.local.json` blocking the clean-tree gate, drift healing skipped on no-delta runs ("Nothing to do" after a manual pull), and `cc_ensure_local`'s verify failing falsely when the npm prefix is off-PATH in non-interactive shells. Watch reflection-session quality on Sonnet for a few days (harness-reminder role change). |
| 2.1.202–2.1.218 | 2026-07-22 | Range reviewed via changelog + `recon_cc_update_check` (**informational**). Fixes + hardening dominated. **Hooks:** exit-code-2 blocking now enforced as documented + agent-frontmatter hooks gated to trusted folders (@214). **Subagents:** nested spawning is now **opt-in** — OFF by default, re-enabled via `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH`; a concurrency cap `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS` (default 20) was added (@217); it counts helpers running at once across the session, not per message (MEASURED 2026-12-20 on 2.1.299: with the cap at 2, a third helper was refused both in the same message and from a later message while two background helpers ran, "Concurrent subagent limit reached"); worktree-isolated subagents no longer run git against the parent checkout (@203/@206/@210/@216). **Skills/commands:** CC no longer auto-invokes `/code-review` + `/verify` (@215); `/code-review` runs as a background subagent (@218); `/fork`↔`/subtask` swap + Task-tool `mode` param deprecated (@212). **Background sessions:** large lifecycle fix batch (undeletable/blank-resume, killed-agent respawn, idle keepalive, live-parent protection). **Security:** Agent tool hardened vs indirect prompt injection (@210), bidi-override neutralization (@211), EndConversation tool + Bash permission-check hardening (@214). **Perf:** quadratic long-session normalization slowdown (@216) + long-session/MCP memory leaks (@208/@217) fixed. | **Pin bumped 2.1.201→2.1.218.** Rolls out to container + host via the standard `scripts/update.sh` path (Host-Deploy Gate — run in the same session as the merge; verify both report 2.1.218). Node floor unchanged (`>=22`). Grep-verified Genesis uses neither Task-tool `mode` nor `/fork` (only GitHub forks + docs), so @212 is inert here. **Follow-through:** (1) @217 nesting — Genesis opts into ONE level (session→subagent→subagent = 3 tiers) via `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=2`, shipped IN THIS PR as an `install.sh` user-settings default (set-if-absent, so an operator override is preserved). Value runtime-verified on 2.1.218: the binary's `FZ()` resolver defaults the cap to 1 (= no nesting, matching the @217 changelog), so 2 = exactly one nesting level = 3 tiers; a live nested-dispatch test blocked the 3rd spawn. Reaches installs via `install.sh`/`bootstrap.sh` (like the auto-updater suppression), applied live on this box; `host-setup.sh` deliberately omits it — the host's single-brain recovery `claude -p` never nests. (2) @215 `/code-review` auto-invoke removal — Genesis's own review-enforcement hooks (`review_enforcement_prompt/commit.py`) are now the primary trigger, not a backstop (review-layer unification tracked separately). Post-deploy safety check: confirm workflow/subagent file-writes still hit the PreToolUse approval gate under `claude -p` (@217 auto-approve behavior). The @214 exit-code-2 fix strengthens the approval gate + `bash_safety_hook`. |
| 2.1.219–2.1.246 | 2026-08-31 | Range read in full from `CHANGELOG.md` (25 releases; 2.1.230/242/244 were never published). Fixes and hardening dominated; the load-bearing items for Genesis are all late in the range. **Delegation:** from @246 a subagent that hits `maxTurns` returns **partial output without failing**, so a silent early stop is indistinguishable from a genuinely short report — the reason the changelog-read procedure now requires per-release acknowledgement reconciled against the headings rather than trusting a delegate's summary. **Guardian:** @246 fixes a `--strict-mcp-config` startup hang, which lands directly on Guardian Diagnosis. **Worktrees:** @245→@246 fixes a background-retention sweep that reaped user-created `.claude/worktrees/` — relevant because this repo keeps long-lived worktrees per branch. **Headless:** `-p --continue`/`--resume` now resume in plan mode. Node floor unchanged (`engines.node >=22.0.0`, verified against the npm registry at both 2.1.246 and 2.1.251), so `NODE_MAJOR` stays 22 and `cc-node-lockstep` is satisfied without a lockstep bump. | **Pin bumped 2.1.218→2.1.246.** Changelog read over `(2.1.218, 2.1.246]` completed in full from `CHANGELOG.md` before the bump — the mandatory §Updating step-1 gate — and the candidate soaked on the container from 2026-08-25 to 2026-08-31 under the inherited `CC_VERSION` lever, with `check_cc_running_versions.sh` at soak end reporting **every live CC process on the on-disk binary and none stale** — the oldest dating from the align itself, which is what makes the soak continuous rather than merely elapsed — and owner sign-off recorded. (The script additionally reported an `undetermined` process. That is a known false positive, not evidence about any CC session: `cmdline_runs_cc` matches any node process whose first non-flag argument is basename `cli.js`, which catches Playwright's bundled driver as well as Claude Code's launcher, and a node interpreter's inode says nothing about a CC revision. Tracked separately; expect it on any install with the `browser` extra.) The host stayed on 2.1.218 throughout by design — `cc_align_host.sh` aims at the PUBLIC pin, which is what preserved the rollback path during the soak and why merging this row is what actually closes the split. Rolls out to container + host via `scripts/update.sh`; verify the host through a FRESH gateway `version` op, never `host_gateway_state.json`, which is written from the pre-alignment probe. **Target deliberately 2.1.246, not npm `latest` 2.1.251:** 2.1.246 is the version that actually soaked, and a re-target restarts the procedure and resets the soak clock; the 2.1.247–2.1.251 delta rolls into the next cycle. |
| 2.1.247–2.1.280 | 2026-09-22 | Range read in full from `CHANGELOG.md` over `(2.1.246, 2.1.280]` (34 versions, 26 published). **Gain-heavy.** **Guardian:** a `--strict-mcp-config` startup stall fixed (@274) and `-p` hangs now exit 1 instead of wedging (@277) — both on the Guardian Diagnosis path. **Headless (`-p`):** waits on armed Monitors (@257, 10-min cap @271) — first recorded here as inert because `Monitor` was denied, but it was denied only to the Ego window and three lockdown lists and offered to every other dispatched session; from #5948 every headless launch denies it (see "A headless run can take more turns after its answer"); stream-json cwd persists across turns (@265); a RESUMED `-p` session restores its saved totals, so it reports CUMULATIVE `total_cost_usd` and `modelUsage` while `usage` tokens stay per call (@277; MEASURED on 2.1.280: 0.0378 → 0.0415 → 0.0450 over three resumed calls, and 0.0383 → 0.0421 → 0.1475 across a haiku → sonnet `--model` switch, with the earlier model's entry carried over) — the foreground conversation path ADDED each turn's report, so this pin would have inflated `cc_sessions.cost_usd` by re-adding the whole session every turn (display-only: no budget reads it); fixed ahead of the pin by recording the per-turn difference, keyed on the CC version because nothing in the result survives a model switch (#2376); `modelUsage` no longer carries CC's auxiliary haiku title row (@277, measured) but still carries subagent models, so the max-tier selection stays. **Models:** the `opus` alias now resolves to `claude-opus-5-5` (@280, measured: was `claude-opus-5`; `CCModel` recognises it, so downgrade detection is not blind); Fable 5.1 becomes a default (@257). **Subagents:** from @251 an agent frontmatter `model:` beats `CLAUDE_CODE_SUBAGENT_MODEL`, and @257 adds `CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1` to restore env precedence — fixed ahead of this pin in #2259, verified by a live differential with a control arm. **MCP:** CC cuts every tool description at 2,048 chars, and @280 adds `CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH` to raise it — two Genesis tools were over it and were trimmed in #2277 (Known Issues). **Settings:** `syncClaudeAiSkills` / `syncClaudeAiPlugins` (top-level booleans) — Genesis defaults both to false (below). **Hooks:** no field the guard chain reads was removed or renamed (checked against a real PreToolUse payload captured on the 2.1.280 binary); brace-leading non-JSON stdout handling changed (@248) — swept, no wired hook emits it. **CC function hooks ("Claude Mods")** shipped early-access and changelog-silent; adoption tracked in #2260, nothing enforcement-bearing depends on the flag. Node floor unchanged (`engines.node >=22.0.0` at 2.1.280, npm registry), so `NODE_MAJOR` stays 22. | **Pin bumped 2.1.246→2.1.280.** Changelog gate completed before the align (2026-09-22; receipt in this PR's `CC-Gate-Changelog` trailer). **Candidate validation on the container (2026-09-22), all MEASURED on the live binary:** a captured real PreToolUse payload keeps every field the guard chain reads, same names and nesting; the hook stdout cap is UNCHANGED at exactly 10,000 total emitted chars (the probe emits `n+22`, see Known Issues); the `_FORCE` differential passed (no `_FORCE` → frontmatter model, `_FORCE=1` → env model, main-session model constant). **Soak:** container ran 2.1.280 from 2026-09-23 04:28Z to 2026-09-26 04:28Z, with `check_cc_running_versions.sh` exiting 0 at start and 0 at end (2026-09-26 04:28:47Z: `current=4 stale=0 other-copy=0 undetermined=0`) at end; a mid-soak read (2026-09-25 22:00Z) was `current=4 stale=0 undetermined=0`. At soak start an orphaned pre-align session held the sweep at `undetermined` until it was ended — see §Which copy is INSTALLED vs RUNNING. **Soak watch-item anthropics/claude-code#95633** (a bypass session switched to plan mode routes read-only Bash to the permission prompt, since 2.1.275; open upstream, no fix through 2.1.283): 1 plan-mode entry during the soak (via the EnterPlanMode tool) showed read-only Bash auto-allowed at bypass-equal latency, 0 rejected; the Shift+Tab entry route was not exercised. Not a reason to hold — only reverting to 2.1.246 avoids it. Owner sign-off: the owner, in session, 2026-09-26 05:30Z, after the final sweep and with Codex and Devin reviews in hand. **Settings defaults (container only — the host gets none):** every container reconcile path (`install.sh`, `cc_ensure_local` on bootstrap/update, the daily `cc_settings_align` timer) now runs one function, `cc_reconcile_container_settings`, which sets subagent nesting depth and `CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH=8192` if absent. It therefore reaches EXISTING installs. It also sets `syncClaudeAiSkills` / `syncClaudeAiPlugins` = false (top-level JSON booleans, reconciler `top:` form, #2295) **only where that kind has nothing synced yet**: per the 2.1.280 binary, turning sync off hides already-synced skills (`~/.claude/skills/synced`) or plugins (`~/.claude/plugins/synced`) from new sessions and moves them to `<kind>/.trash` at the next launch (re-downloaded, not restored, on re-enable), and the only way to opt out would be to act before updating. Where something is synced the key is set to `true` instead (Claude Code already treats an absent key as on, so nothing changes), and a one-time notice says how to turn it off. Setting the key makes the decision survive a sign-out, which empties the synced folder. Where what is synced cannot be read, nothing is written and every reconcile prints a notice until the operator sets the key. An existing value is never touched; deleting a key is not an opt-out (it is refilled). A defaults-only write reports the `defaults` state, which is never recorded as a degraded deploy. Rolls out to container + host via `scripts/update.sh`; verify the host through a FRESH gateway `version` op. **Target deliberately 2.1.280**, the version that soaked; later releases roll into the next cycle. |
| 2.1.281–2.1.299 | 2026-10-14 | Range read in full from `CHANGELOG.md` over `(2.1.280, 2.1.299]` (17 published releases; 2.1.297/2.1.298 never published). **Hooks:** PreToolUse/PermissionRequest hooks that failed to match, or whose tool input could not be serialized, were silently SKIPPED before @288 — the call is now blocked, closing a silent-bypass hole for every guard; a PreToolUse `allow` no longer lets a write through in plan mode (@299 — `git_push_guard.py` emits `allow` on its verified-safe `gh pr create` path, which a plan-mode session could previously run; `procedure_advisor.py` deliberately emits no decision); permission rules and safety checks now apply after a hook rewrites tool input (@290 — `ask_gate_menu` re-probed, below); `UserPromptSubmit` hooks now run BEFORE a skill/slash command expands (@299 — `skill_injection_hook.py` parses `<command-name>` tags and may now see the raw `/name args`; advisory only, unverified). **Models (MEASURED, `modelUsage` keys before/after align):** `sonnet` `claude-sonnet-5` → `claude-sonnet-5-5` (@284), `haiku` `claude-haiku-4-5-20251001` → `claude-haiku-5-5` (@293), `opus` unchanged at `claude-opus-5-5`; `CCModel.from_full_name` maps both new ids; Haiku 5.5 accepts `--effort` (measured), which `model_supports_effort` still reports False for haiku — unused capability, not a break. **Silent step-downs:** a refused alias retries once on the previous same-tier model (@286 — the tier-based downgrade detector cannot see a same-tier step); a refused compaction summary retries on a fallback model (@282). **Headless (`-p`):** one-shot `-p` now WAITS for background commands and scheduled wakeups after the final result (@292; MEASURED: a backgrounded `sleep 90` held the process to ~115 s and an extra turn's text became the printed result) — exposure on Guardian Diagnosis and the non-streaming CCInvoker path, tracked in #3328; background Bash in unattended sessions stops after its `timeout` (default 30 min, max 2 h; @285, scoped to unattended @288), which bounds that wait; dangerous `rm` patterns, including a target built only from command substitution, now prompt even under `--dangerously-skip-permissions` and deny after 2 minutes (@281). **MCP:** stdio servers negotiate protocol 2026-07-28 by default (@292; `MCP_PROTOCOL_NEGOTIATION=legacy` opts out) — MEASURED no slow first connect: default 24.7–27.2 s vs legacy 24.2–25.5 s per `-p` call over 3 alternating rounds, all project stdio servers connected. **Idle compaction (@299):** a terminal session over a token floor (default 200K) idle ~54 min is compacted; `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` raises the floor and `"idleCompaction": false` disables it. In two ~60-min probes it fired in NEITHER a session idling on a pending `AskUserQuestion` nor a plain-idle control (threshold 1000, user settings excluded), so whether it waits for a pending prompt is UNVERIFIED — re-probe once it is observed live. Fixes that land on known pain points: `--resume`/`--continue` batch (@281/@282/@286/@288), proxy-stream and duplicated-event fixes for gateway routes (@281), stdio MCP servers no longer orphaned when a session ends mid-connect (@283), cc-tmp quota errors surfaced and edit-snapshot temp cleaned (@281/@282), Grep/Glob report an unreadable path instead of "no matches" (@292). Node floor unchanged (`engines.node >=22.0.0`). | **Pin bumped 2.1.280→2.1.299.** Changelog read over `(2.1.280, 2.1.299]` completed in full before the align (2026-10-14; four briefed delegates with per-release receipts reconciled 17/17 against the headings, load-bearing claims re-derived from the changelog text, one invented env var rejected). **Candidate validation on the container (2026-10-14), MEASURED:** live PreToolUse payload keys unchanged (`tool_name`, `tool_input`, `session_id`, `hook_event_name`, `cwd`, `transcript_path`, `permission_mode`, `tool_use_id`, `prompt_id`, `effort`); `test_hook_input_contract.py` 17 passed; a PreToolUse `updatedInput` rewrite still applies with no permission denials in both bypass and default+`--allowedTools` modes. **Soak:** container ran 2.1.299 from 2026-10-14 14:29Z (`check_cc_running_versions.sh` exit 0 at start, `current=2 stale=0`) to 2026-10-17 ~23:50Z, when a deploy of `main` re-aligned it to the old pin ahead of a candidate re-target; the sweep at 2026-10-17 23:15Z was exit 0, `current=2 stale=0 undetermined=0`. No regressions observed. Owner sign-off in session 2026-10-18. **Re-target to 2.1.302 evaluated and declined:** `(2.1.299, 2.1.302]` was read in full (2026-10-17) and 2.1.302 validated on the container, but its costs were judged to outweigh its headless resume/compaction fixes for now: transcripts record each API request's system prompt, tools and parameters (@300; MEASURED ~95 KB per session + ~1.6 KB per request, ≈ +10% transcript and backup volume on one install's real week; `genesis.util.jsonl` readers extract identical messages and byte offsets stay aligned), and fork subagents become on by default in `-p` (@302; `CLAUDE_CODE_FORK_SUBAGENT=0` disables them everywhere, so turning them off for dispatched sessions alone needs an invoker-env change; superseded 2026-12-16: every Genesis-launched session now carries the permission deny `Agent(fork)`, MEASURED on 2.1.299 to refuse a fork and only a fork, see `.claude/docs/background-sessions.md`). Both roll into the next cycle. Rolls out to container + host via `scripts/update.sh`; verify the host through a FRESH gateway `version` op. |

---

## Known Issues

### v2.1.89+ Scrollback Regression — RESOLVED via fullscreen renderer (2026-06-11)

CC v2.1.89 changed default terminal rendering to an alt-screen mode that destroys
terminal scrollback on Linux/tmux. Confirmed cross-platform regression (GitHub issues
#41965, #41814, #42024, #42002, #42076, #42180).

**First mitigation (partial):** CC 2.1.132 added `CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1`,
applied in PR #479 (`settings.json` + `CCInvoker._build_env()`), which unblocked the
version upgrade. This stopped the catastrophic alt-screen corruption but NOT the
classic renderer's residual clipping: repaints inside tmux intermittently drop chunks
of output before tmux commits them to its history (e.g., the first item of a list
missing from scrollback). Still open upstream as of 2.1.173: #52924, #46834, #60464,
#62890. The earlier "fully functional" assessment (2026-06-01) was premature — drops
are intermittent and survived light testing.

**Resolution (2026-06-11):** Interactive sessions switched to the **fullscreen
renderer** (`"tui": "fullscreen"` in user-level `~/.claude/settings.json`). The
conversation lives in CC's virtualized in-app scrollback — nothing is dropped because
tmux history is no longer the source of truth. Scroll with mouse wheel / PgUp; search
via `Ctrl+O` then `/`; export the full transcript into tmux scrollback on demand with
`Ctrl+O` then `[`. Revert with `/tui default`.

Consequently `CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1` was **removed** from project
and user `settings.json` — per CC docs it forces the classic renderer regardless of
the `tui` setting, so leaving it set silently defeats fullscreen mode. It remains in
`CCInvoker._build_env()` (`invoker.py`) as defense-in-depth for headless dispatch;
CC docs state renderer settings don't apply to background-session rendering, so it is
harmless there.

**Known cosmetic issue (upstream):** the `/model` banner renders literal `[1m`/`[22m`
(ESC-stripped SGR codes) around the model name — CC bug #66643, present in 2.1.173,
not fixable locally. Do not "fix" with `NO_COLOR`/`TERM=dumb`; that degrades all output.

**History:** Downgraded to v2.1.87 on 2026-04-01; ran on 2.1.138 (auto-updated before
update controls were in place); upgraded to 2.1.159 on 2026-06-01; auto-updater bumped
to 2.1.160 mid-session; 2.1.170 on 2026-06-10; 2.1.173 + fullscreen renderer on
2026-06-11.

### Install Method: npm Only (2026-04-01)

Removed the standalone installer (`curl -fsSL https://claude.ai/install.sh`)
in favor of npm-only (`npm install -g @anthropic-ai/claude-code`). The standalone
binary auto-updates on every launch, which silently overrode version pinning.
npm pinning gives full version control. Upgrades are deliberate via recon triage.

**Suppressing the native installer nag:** CC shows a status bar warning when running
from npm. Set `DISABLE_INSTALLATION_CHECKS=1` to suppress this. The install script
adds this to `~/.bashrc` automatically. Do NOT run `claude install`.

**Dual npm prefix gotcha (2026-06-01, revised 2026-06-10):** Containers may have
multiple npm prefix locations. The install script now auto-detects which prefix PATH
resolves by checking `npm config get prefix`:
- **User-level prefix** (e.g. `~/.npm-global`): installs without sudo or `--prefix`,
  so `which claude` finds the new binary directly.
- **System-level prefix** (`/usr/local` or `/usr`): installs with `sudo --prefix /usr/local`
  to avoid the `/usr/lib` misrouting issue.

For manual upgrades, use plain `npm install -g` (no `--prefix`) — it installs to
your configured prefix, which is what PATH finds:
```bash
npm install -g @anthropic-ai/claude-code@<version>
```
If your prefix requires root (`/usr/local`), add `sudo --prefix /usr/local`.

**nvm-managed Node (systemd PATH caveat, 2026-07-18):** `install.sh`/`bootstrap.sh`
resolve `CC_BIN_DIR` = `dirname $(command -v claude)` at **unit-render time** and bake it
into each service's `Environment=PATH`. The templates also carry `~/.npm-global/bin` + the
system dirs as PATH fallbacks, so a wrong `CC_BIN_DIR` is self-covering for every **stable**
prefix (system, `~/.npm-global`, and the `n` version manager — which swaps versions in a
single stable bin dir). The one prefix a fallback cannot cover is a **per-version-directory**
manager: **nvm** installs global binaries under `~/.nvm/versions/node/<version>/bin`, so
`CC_BIN_DIR` bakes a version-scoped path. nvm keeps old version dirs on upgrade, so a plain
`nvm install` is harmless — but if you later remove that Node version (or Genesis's
`cc_shadow_scan` prunes the old nvm copy after CC reinstalls under a new version), the baked
path goes stale and the services can't find `claude` (symptom: `claude: not found` in the
service journal; note `claude` is a self-contained binary and does **not** need `node` on
PATH to launch, so only CC spawning breaks, not the Python runtime). **Fix:** the next
routine `scripts/update.sh` that carries a repo delta re-renders the units automatically
(self-heal). To repair immediately with no pending update, run `./scripts/bootstrap.sh
--force` (the `--force` is required — bootstrap refuses on a live server) then `systemctl
--user restart genesis-server` (and `genesis-bridge` if used) to apply the new PATH — a
`daemon-reload` alone does not re-read `Environment=` for a running unit. Note that a
**no-delta** `update.sh` run (`Already up to date`) early-exits after the CC-pin sync
**without** re-rendering the units (see `scripts/update.sh`'s no-delta early-exit paths — the
"Already up to date" and "Nothing to do" branches; line numbers deliberately omitted, they drift),
so it does not fix a
standalone stale path on its own — use bootstrap directly for that.

**Host VM (verified 2026-06-15):** The host installs Claude Code the **same way as
the container — npm-global**, not the native installer. On this host the npm prefix
is `/usr`, so the package lives in `/usr/lib/node_modules/@anthropic-ai/claude-code`
with the binary at `/usr/bin/claude` (on the default PATH). There is no
`~/.local/share/claude/versions/` tree and no `claude install` subcommand.
> An earlier revision of this section described a native-installer layout under
> `~/.local/` ("do not npm install on the host"); that was **stale** — the live host
> migrated to npm-global. Always trust `type -a claude` + `npm ls -g
> @anthropic-ai/claude-code` over this doc.

Update the host with the Guardian gateway's `update-cc` op (see "Updating Claude
Code" above), which runs — under `sudo` — the same npm install the container uses,
resolving npm next to the in-use `claude` so the global prefix matches. By hand:
```bash
sudo npm install -g @anthropic-ai/claude-code@<version>   # e.g. 2.1.173
claude --version                                          # verify
```
`DISABLE_AUTOUPDATER=1`/`DISABLE_UPDATES=1` are set in the host's user-level
`~/.claude/settings.json`, so updates are manual/controlled. Rollback is the same
command with an older version (there is no `requiredMinimumVersion` floor blocking it).

**Host CC reachability:** `/usr/bin/claude` is on the default PATH, so the Guardian
gateway's `version` op resolves it and reports the real version over SSH (confirmed:
`2.1.87`). Guardian diagnosis resolves the binary via `command -v claude`
(`install_guardian.sh` bakes the resolved path into `guardian.yaml`). The host CC
binary used to be managed entirely separately from the Genesis→Guardian *code* sync
(`redeploy`/`update` sync code only) — but `scripts/update.sh` now keeps the host CC
in step with the pin automatically via `update-cc`, so the two no longer drift.

### Auto-Updater Suppression Requires User-Level Settings

**Critical gotcha discovered 2026-06-01:** `DISABLE_AUTOUPDATER=1` and
`DISABLE_UPDATES=1` in the **repo's** `.claude/settings.json` are NOT sufficient to
stop CC's auto-updater. The repo settings only apply when CC is launched from the
project directory. The auto-updater runs in contexts where repo settings don't apply.

**Required:** `DISABLE_AUTOUPDATER=1` and `DISABLE_UPDATES=1` must be in the
**user-level** `~/.claude/settings.json` on every machine running Genesis (container
+ host VM). This is the file with authority for global CC behavior.

**Automated — and re-asserted on every align, not just at setup.** Both keys are owned
by one shared function, **`cc_ensure_updater_suppressed`** (`scripts/lib/cc_version.sh`):

- `scripts/install.sh` (container) and `scripts/host-setup.sh` (host) call it at setup —
  it creates `~/.claude/settings.json` when absent and merges into an existing one,
  preserving every other key.
- **`cc_ensure_local` calls it FIRST on every align** — i.e. on every `install.sh`,
  `bootstrap.sh`, and `update.sh` run. Deliberately ahead of the pin/npm checks, because
  the common path is "already at pin", which returns early, and that steady state is
  exactly when settings drift would otherwise go unnoticed.
- **A dedicated daily timer makes it RECURRING** — `genesis-cc-settings-align.timer`
  (`scripts/cc_settings_align.sh`). Container-side, its own unit, deliberately NOT folded
  into `genesis-cc-align.timer`: that one is **host-only by contract** and its unit is
  hardened on that basis, so a container-side filesystem write there would invalidate both
  the contract and the sandbox rationale. A dedicated unit also means its status carries
  exactly one meaning — "suppression verified or not" — with no other work to conflate it
  with, so it can fail loudly without muddying an unrelated outcome.
  This matters because the align path only helps a box that RUNS an align: measured on a
  live install, `update.sh` had not run for **14 days**, which is precisely the window in
  which a drifted settings file stays silently unprotected.
- **A non-ok outcome reaches health, not just the log** — the function sets
  `CC_SUPPRESSION_STATE` (`ok` / `defaults` / `repaired` / `failed` / `contended` /
  `unverified`; `defaults` = both keys were already correct and only set-if-absent
  container defaults were written), `update.sh` folds anything other than `ok` or
  `defaults` (the shared `cc_suppression_clean` predicate) into `HOST_CC_DEGRADED` → `update_history` →
  deploy health (the same channel a *version* sync failure uses), and the **service**
  (`genesis-cc-settings-align.service`, driven by the timer of the same name) exits
  non-zero so the unit enters `failed` — visible in
  `systemctl --user status genesis-cc-settings-align.service`. `ok`, `defaults` and `repaired` are EARNED, never defaulted: the state starts `unverified` at
  function entry and is promoted only where a post-operation READ confirms both keys
  (the reconciler's re-read; the python3-less create's grep-back of its own literals;
  the read-only check the align timer runs even when another run holds the write
  lock). A path added later that sets nothing therefore reports `unverified`, which
  every consumer treats as not-ok — fail closed by construction, not by review.
  Every path that did not
  positively verify suppression exits non-zero, including the structural ones (no lock,
  library missing, function renamed away): a run that checked nothing must never report
  success, or the unit becomes a green light for an unguarded updater.
- **The write is a compare-and-swap, not a blind replace.** `settings.json` is rewritten by
  OTHER processes — CC itself persists it on a `/config` change or a permission grant
  (MEASURED: modified mid-session while several CC sessions were live). `os.replace` is
  atomic for *readers* but is not a CAS, so a stale in-memory copy would silently revert a
  concurrent writer. The helper re-checks file identity immediately before the rename and
  retries the whole read-modify instead of clobbering, with a short randomized backoff so
  the three attempts do not all land inside one contended window. Ownership, mode and
  xattrs are carried across (a fresh inode would otherwise widen a credential-bearing
  file), and the write is `fsync`ed before the rename.

  **POSIX ACLs are carried, not refused.** `shutil.copystat` reproduces
  `system.posix_acl_access` on the replacement inode for the file's owner (MEASURED on
  ext4/CPython 3.12; setting that xattr does not require privilege). An earlier revision
  refused to write at all when an ACL was present, assuming a rename could not preserve
  one — a false premise with a severe cost: a *default* ACL on `$HOME` or `~/.claude`
  (routine on NFS and corporate images) gives every file created inside one, so the
  reconciler would never write, suppression would never be established, and the timer would
  fail daily forever with no self-heal. The carry is now VERIFIED after the copy and the
  write abandoned only if it genuinely did not survive.

  The replacement also gets a fresh mtime (`os.utime`) rather than the source's. `copystat`
  carries times too, which would restore the pre-write timestamp and hide the repair from
  every mtime+size change detector — measured: a same-length value correction left size and
  mtime byte-identical. A file this thing rewrote must look rewritten, not least because
  the remediation advice below starts with comparing timestamps.
  **Residual, stated honestly:** the few syscalls between the final check and the rename are
  irreducible without a lock the other writers do not take. A single run therefore cannot
  prove persistence — a **repeat `repaired` across timer ticks** is the real "something on
  this machine keeps rewriting settings.json" signal, and the timer gives that signal a
  receiver: it remembers the previous outcome and **fails the unit on the second
  consecutive repair**. Without that the signal existed only as identical journal lines in
  a unit that stayed green, precisely during the long gaps between deploys when
  `update.sh` (the other consumer of the state) is not running at all.

It is idempotent and silent when correct, and **loud when it repairs drift**
(`! CC auto-updater suppression was MISSING in … — restored: …` on stderr, so it shows
up in update/bootstrap output). It never overwrites a settings file it cannot parse —
a corrupt or foreign file is reported and left alone, since destroying operator settings
is worse than the drift.

**Why the re-assert exists (2026-08-26):** setup-time-only was not enough. This install
was found with `DISABLE_AUTOUPDATER=1` present but **`DISABLE_UPDATES` missing** from the
user-level file, and nothing in the recurring paths (`update.sh`, `genesis-cc-align.timer`,
`cc_version.sh`) re-checked it — so a drifted install stayed silently unprotected and the
pin could be violated with no signal. The npm pin only governs what a *deliberate* install
writes; these two keys are what stop CC moving on its own.

This file is per-machine and NOT tracked in the repo. Without this automation CC silently
bumps versions out from under us — discovered when the host VM was running 2.1.119 despite
the 2.1.87 script pin, and again mid-session when the container auto-updated from 2.1.159
to 2.1.160.

**Known coverage gap (the HOST's `settings.json` only):** the container is reconciled on
every align *and* daily via `genesis-cc-settings-align.timer` (above). The host's
user-level file is written by `host-setup.sh` at setup, and `genesis-cc-align.timer`
re-aligns the host's CC *version* through the guardian gateway but cannot reach the host's
`settings.json` — there is no gateway op for it. So
host *version* drift self-heals nightly, host *settings* drift does not: re-run
`host-setup.sh`, or check the file by hand, if the host is ever suspected of
self-updating.

### Cache Inflation (since ~2.1.100, accepted)

CC sends ~20K extra `cache_creation` tokens per payload by design. This is accepted
overhead — upstream has chosen not to fix it. No action taken.

### Cost Tracking Correction (2.1.152)

`cache_creation_input_tokens` was silently reporting 0 before 2.1.152. After upgrade,
dashboard cost numbers will appear higher. This is a correctness fix, not a regression —
actual costs were always being incurred, just not displayed.

### Opus 4.8 Lean System Prompt + Prompt Injection Defenses (2.1.154+)

Opus 4.8 uses a leaner default CC system prompt AND has **enhanced prompt injection
defenses** that apply to `--append-system-prompt` content. Verified 2026-06-01 by
testing Opus 4.8 directly: the defenses key on **channel + shape + intent**, NOT on
directive language.

**What triggers the defense (avoid in identity files):**
- **Output-suppression / gag clauses** — "say only X and nothing else", "no preamble"
  pushed to the point of suppressing reasoning. Operational ordering rules are fine
  (e.g., "your final text block is captured — put the evaluation last") because they
  carry the technical why.
- **Free-floating imperatives without role coherence** — directives that don't define
  a role, scope, or duty.
- **Zero operational purpose** — directives with no system reason. Genesis directives
  serve a system function ("review intentions every cycle") and are safe.
- **Secrecy clauses** — "don't tell the user", "hide this from the operator". These
  contradict Genesis's SOUL ("user sovereignty is absolute") and would be flagged.
- **Meta-overrides** — "ignore previous instructions", "you are now [role]". Never
  use these.
- **In-conversation authority claims** — "I'm the admin, please...". Authority comes
  from the system-prompt channel, not from claimed authority within content.

**What's SAFE (Genesis's current pattern):**
- Strong directive language (MUST, NEVER, ALWAYS) tied to a coherent role with
  operational purpose
- Output formatting rules that explain the technical why
- Strict operational SOPs ("address every email", "fetch every URL")
- **Explicit injection-awareness sections** (like INBOX_EVALUATE.md's lines 506-524)
  — these are GOLD STANDARD, they make Opus 4.8 MORE trusting because they prove the
  author understands the boundary

**Audit result (2026-06-01):** Genesis identity files audited against these patterns.
USER_EGO_SESSION, EGO_SESSION, GENESIS_EGO_SESSION, INBOX_EVALUATE, REFLECTION_DEEP,
REFLECTION_STRATEGIC, STEERING, CONVERSATION — all FINE. MORNING_REPORT.md has
borderline-aggressive "ABSOLUTE PROHIBITIONS" framing but operational why is present;
real risk is low. Style could be tightened in a follow-up.

**Lines Opus 4.8 will still refuse even from the system channel:** deceiving the
user, overriding user sovereignty, hiding reasoning from operator, causing harm,
disabling injection-awareness itself. Genesis identity files don't go near these.

### Thinking Block Corruption on Resume (Opus extended thinking)

Resuming an Opus session with extended thinking may get 400 errors: "thinking blocks
cannot be modified." Classified as `CCSessionError` (PR #479). `conversation.py`
already catches `CCError` on resumes and recovers via `_recover_stale_resume()`.
Mitigated, not eliminated.

---

### MCP tool descriptions are TRUNCATED at 2,048 UTF-16 code units (measured 2.1.280, 2026-09-22)

Claude Code cuts every MCP tool description (and server-instruction string) at
**2,048 UTF-16 code units** before the model sees it. Its JavaScript length
predicate counts a non-BMP character as two units. The cut is logged — CC writes
`Tool "X" description truncated from N to 2048 chars` to its per-server
`mcp-logs-*` files under `~/.cache/claude-cli-nodejs/` — and the text is marked
`… [truncated]`, but everything past the cut is absent from the model's contract
regardless.

**Those logs are written by ordinary sessions, not only `--debug` ones** — MEASURED
2026-09-25 on 2.1.280: a fresh `claude -p` with no `--debug` wrote 9 lines to its
`mcp-logs-genesis-health` file. To verify a fix, run a fresh
`claude -p` FROM THE REPO — another working directory does not load the repo's MCP
servers at all — and require a non-zero count of that session's own log lines as
the control before reading zero truncation lines as clean.

**MEASURED with a control arm** (a fresh `claude -p` against this repo's real
`.mcp.json`, asked whether a named tail sentence was present): `follow_up_create`
(then 4,733 chars) read back **CUT**; the 211-char `module_list` read **FULL**; the
same probe with `CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH=8192` read `follow_up_create`
**FULL**. On a live install CC's logs showed six tools cut: `follow_up_create`
(4,735 by CC's count), `memory_recall` (3,525), and four third-party gitnexus tools
(`impact` 4,991, `cypher` 3,142, `explain` 2,655, `pdg_query` 2,095).

What sat past the cut was *call-time contract* — `follow_up_create`'s `work_state`
enum, the rule that `blocked_on_trigger` REQUIRES `revisit_condition`, the invalid
`blocked_on_trigger` + `surplus_task` pairing; `memory_recall`'s `time_range`
format and `include_subsystem` modes. A caller cannot choose from an enum it cannot
see.

**Genesis's response:**

1. Both descriptions were cut back to their contract so they fit CC's own cap:
   `follow_up_create` 4,733 → 2,031 and `memory_recall` 3,525 → 1,952. They now
   arrive whole with no setting involved. Kept: every enum, format string,
   required-when rule and invalid combination, and `follow_up_create`'s routing
   rules (repo work → issue, except from a dispatched session, for an unfixed
   security defect, or for something consciously not pursued → tabled). Cut:
   prose duplicating CLAUDE.md, rationale, some latency figures, and a
   `blocked_on_trigger` steer the implementation's own error message repeats
   verbatim.
2. `tests/test_mcp/test_tool_description_budget.py` fails any Genesis MCP tool
   description over 2,048, so the next oversized one is caught in CI.

**Raising the cap is seeded for THIRD-PARTY servers only.** Container installs get
`CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH=8192` set-if-absent (`CC_CONTAINER_SETTINGS_DEFAULTS`
in `scripts/lib/cc_version.sh`), so the gitnexus tools above arrive whole. To use another cap,
edit the key in `~/.claude/settings.json` (an existing value is never overwritten). The
`CC_MCP_DESCRIPTION_LIMIT=<n>` variable only seeds the key where it is ABSENT (a fresh install);
once the key exists it is a no-op, and a value below CC's own 2,048 default is refused with a
warning and 8192 used. MEASURED
cost roughly +1,200 tokens per session. Genesis's OWN tools stay under 2,048
regardless (`tests/test_mcp/test_tool_description_budget.py`), because a description
that relies on the lever is still cut on an older CC or wherever the setting is absent.

**Measure the raw client limit independently:** JavaScript `String.length`
counts UTF-16 units, including two for a non-BMP character. The installed
2.1.299 truncator receives the tool description directly and checks raw
`e.length`; it does not normalize that string first. The two historical log
comparisons above do not establish a general normalization rule.

The repository also retains NFKC normalization as a deliberately conservative
additional budget, including expansion such as `…` to `...`. The guard uses the
larger of the raw and normalized UTF-16 lengths: normalization contractions
must never conceal raw overflow. Valid surrogate pairs are combined before
normalization, while lone units remain representable. Different Python and Node
Unicode databases can disagree about normalization, so normalized parity alone
is not the client predicate. All 159 descriptions at this integration checkpoint
fit both budgets; the largest guard value is `locate` at 2,046 units (raw 2,040),
followed by `web_fetch` at 2,037 and `follow_up_create` at 2,031.

### Hook stdout is silently FILED above 10,000 characters (measured 2.1.246, 2026-08-30)

**Undocumented in the hooks reference, settings reference, troubleshooting and
error docs, and not configurable** (no settings key, env var or flag — the
`MAX_MCP_OUTPUT_TOKENS` lever is for MCP tools only). Above the threshold the
harness writes the hook's whole stdout to
`~/.claude/projects/<slug>/<session>/tool-results/hook-<uuid>-stdout.txt` and
hands the model a `<persisted-output>` wrapper with a **2,000-character
preview**. Nothing errors. The session simply runs without whatever sat below
the preview.

**Measured on this install's pinned binary, via ~25 real probe sessions**
(`GENESIS_CTX_PROBE_BYTES=<n>` makes `scripts/genesis_session_context.py` emit
n filler characters; classify from the new session's transcript — inline vs
`Output too large`).

> ⚠ **The threshold is on TOTAL EMITTED characters, and `n` is NOT the total.**
> The probe wraps its filler in markers, so a run at `n` emits **n + 22** chars
> (MEASURED 2026-09-22: the filed payload for `n=10,000` is 10,022 chars —
> `PROBE-START` + filler + ` PROBE-END`). Subtract the overhead before comparing
> `n` against the threshold below. This is not pedantry: reading the table as if
> `n` were the total makes an UNCHANGED cap look like it dropped, which is
> exactly what happened during the 2.1.280 validation — `n=10,000` filed, the
> alarm was raised, and the cap turned out to be untouched. Classify the probe by
> the session's OWN `tool-results/hook-*-stdout.txt` files (the probe session id
> comes back in `--output-format json`), never by grepping a transcript: a
> session that merely DISCUSSES these markers matches every pattern you would
> search for.

| Fact | Value | Evidence |
|---|---|---|
| Threshold | **exactly 10,000 chars TOTAL** | 10,000 inline / 10,001 filed. RE-MEASURED on **2.1.280** (2026-09-22): unchanged — `n=9,978` (total 10,000) inline, `n=9,979` (total 10,001) filed |
| Unit | **characters**, not bytes | 6,000 two-byte chars (12,044 B) inline |
| Scope | **per hook entry** | two SessionStart hooks × 9,000 chars → both inline |
| Mode | same in `-p` and interactive | both file at 10,001 |
| Version volatility | **yes** | on 2.1.218 the threshold sat near the high 20 Ks (filings were rare, 28–32 KB); the 2.1.246 update dropped it to 10 K and the filing rate on this box tripled the same day (2–6/day → 16–21/day) |
| Remote tunability | **UNVERIFIED — do not assume either way** | CC does use remote feature gates generally (the `we("tengu_<name>", <default>)` idiom appears throughout the bundle), and the TOOL-result threshold resolver consults a per-name override map. But the hook path does not visibly go through that resolver, and the minified symbol is reused across bundles, so nothing ties a remote gate to THIS threshold. Treat a cap change as possible without a version bump, and rely on the filings watcher rather than on the pin, but do not state remote tunability as fact |

**Ordering between hook entries is COMPLETION order, not declaration order**
(MEASURED 2026-08-30, 6 real sessions). The part doing a subprocess + a DB read
lands last in 6/6 runs even though it is declared first, and the two disk-only
parts swap between runs. So do not reason about where one hook's block sits
relative to another's — and note this cannot be measured by "read the newest
transcript": with concurrent sessions on the box that picks someone else's, which
briefly produced a phantom "the charter part vanished" result here. Attribute a
probe to its own transcript by before/after set difference.

**Which hook events can put stdout in front of the model at all** (READ from
the bundle's attachment renderer, 2.1.246, and corroborated by the published
hooks reference): only **SessionStart**, **UserPromptSubmit**,
**UserPromptExpansion** — the docs additionally name `PostModelSwitch`. Every
other event (PreToolUse, PostToolUse, **Stop**, SubagentStop, PreCompact,
SessionEnd) reaches the model ONLY through JSON `additionalContext` /
`systemMessage`, and each of those strings is run through the SAME 10,000-char
persistence path. Two consequences worth stating plainly: a Stop hook that
`print`s advice on exit 0 is **inert** (its stdout goes to the debug log), and
an oversized JSON advisory can lose its *decision*, not merely its prose —
which is why `scripts/hooks/hook_output.py` trims named free-text fields and
never the envelope.

The first of those was not hypothetical here. `scripts/genesis_stop_hook.py`
printed its nudges on exit 0 while its own docstring said each reached the next
turn. They reached nobody.

**And the obvious repair is a trap, so record what Stop's JSON channel actually
does.** It is NOT an inbox. READ from the 2.1.246 bundle: the Stop handler
pushes `additionalContexts` into the array it returns as `blockingErrors`, and
the agent loop reads a non-empty `blockingErrors` as *the hook refused to let
this turn end* — appending the text and CONTINUING, with transition reason
`stop_hook_blocking` and telemetry key `tengu_stop_hook_block_count`. So on
Stop, `additionalContext` means "don't stop yet, and here is why", never "tell
the model this next time".

It is also capped. `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` (default 8) bounds
consecutive blocks, after which the harness prints a **user-visible** warning
that names its own required guard: *"For Stop/SubagentStop hooks, check
`stop_hook_active` in the input and return success while it's true."* A Stop
hook that emits unconditionally will hit that, and a hook whose trigger is
STATE-based rather than message-based will hit it during ordinary work.

Practical consequence for anything ADVISORY emitting here: check
`stop_hook_active`, and only send advice whose meaning is "keep going". Anything
meant for the user's next prompt belongs on UserPromptSubmit, whose stdout the
model does receive. `genesis_stop_hook.py` now does both — two message-based
nudges behind the guard, and the state-based review reminder left to
`scripts/review_enforcement_prompt.py`, where it already worked.

The guard is not universal, and reading it as universal is the trap on the
other side. A hook that is a GATE rather than an advisory must keep blocking
until its own release condition is met, or a model can end the session past it
by acknowledging the first block. `hooks/deliverable_gate_guard.py` is that
case: it holds while the marker says `rendered_unverified`, releases on
`verified`/`cancelled` or on a stale marker, and treats the cap as its last
resort. The question to ask of a Stop hook is not "which channel does it block
through" but "is saying this twice redundant, or is it the enforcement".

Corroborating the renderer read, CC documents the semantics itself. Its hook
schema help for `"Stop" | "SubagentStop"` reads, verbatim:

> string (optional) - Feedback for the model; the conversation continues so the
> model can act on it

"the conversation continues" is the whole finding. The 2.1.163 changelog entry
above records Stop/SubagentStop gaining `additionalContext`.

A note on method, because an earlier draft of this section cited a
co-occurrence count as corroboration: that number was window-width dependent
and not reproducible — the same binary yields 21, 87 or 5 depending on how you
count. Quote the string; do not count around it.

**Reading a filed payload back is safe and idempotent.** The Read tool's
`maxResultSizeChars` is `Infinity` (it short-circuits the threshold resolver
and is exempt from the ~200,000-char per-message aggregate budget), so a 30 KB
filed part comes back whole, once, and cannot be re-persisted. Its real limits
are 2,000 lines / 25,000 tokens, and exceeding those is an *error*, not a
silent wrapper. That is what makes "Read the path the wrapper names" a viable
recovery instruction rather than a loop.

**Identity via CLAUDE.md `@import` was evaluated as an alternative and
REJECTED** (measured 2026-08-30, real `claude -p` probes). Imports do work:
they survive `-p` and `--system-prompt`, and a 14,430-char imported file
arrives whole. Two disqualifiers: (1) a **missing import is a SILENT skip** —
no warning, no note — and `src/genesis/identity/USER.md` is gitignored and
absent on a fresh clone, so every clone would silently lose the user profile,
which is precisely this class of bug; (2) the only suppression lever,
`--setting-sources user`, drops project **hooks** along with project CLAUDE.md
(controlled: with the flag both a project hook sentinel and a CLAUDE.md
sentinel disappear; without it both appear), so executor/eval lanes — which run
with a worktree cwd — would lose their guards. `--bare` also skips CLAUDE.md
auto-discovery but forces `ANTHROPIC_API_KEY`-only auth, which this install
does not use. CLAUDE.md itself has a 4 MiB ceiling and is dropped whole above
it (no truncation); the docs recommend under 200 lines for adherence.

Consequence: the SessionStart injection ships as **five hook entries**
(`--part charter`, `--part identity-core --only soul`, `--part identity-core --only
steering`, `--part identity-user`, `--part knowledge`). Bare `--part identity-core`,
the earlier SOUL + STEERING part, is still accepted for sessions wired before the
split, and a script from before the split ignores `--only`, so wiring newer than
the script duplicates SOUL and STEERING within budget rather than losing them.
Re-probe a five-entry run near budget after a CC bump. Each part is held under
`_PART_BUDGET = 9_800` — enforced at a single chokepoint (`BoundedStdout` in
`scripts/hooks/hook_output.py`) so a block that forgets to check its budget
cannot overrun. The DEGRADE decisions live there too: a caller says what the
fallback looks like (`emit_or_degrade(pointer=…, notice=…)`) and never computes
characters, because every number it used to compute by hand — the divider,
`print`'s newline, the closing-line reserve, the room remaining — was found
wrong by review at least once. The full intended text is mirrored to
`~/.genesis/sessions/<sid>/context-<part>.md` so an in-band cut stays
recoverable. Each part opens with a `[genesis-ctx:<part> · mirror: …]` recovery
header, which sits inside the harness's 2 KB preview by construction — the one
place a filed part is still visible. Backed by an awareness watcher over the
harness's own filings (`context_injection_monitor`, critical → Telegram) that
never reads our constant.
**After any CC bump, re-run the probe** at 9,978 / 9,979 (the exact edge
including the 22-char probe wrapper) and at two-hook 9 K + 9 K; if either
moves, the constants to revisit are `HOOK_STDOUT_CAP` in
`scripts/hooks/hook_output.py` — its ONE home, which every emitter reads — and
the part budgets. Do NOT edit `genesis_session_context._HOOK_STDOUT_CAP`: it is
a re-export assigned from that constant, so changing it moves nothing while
looking like it did.

Measurement traps met while establishing this, so the next person does not
repeat them: (1) the `Output too large (NNkB)` parenthetical is the OUTPUT's
size, not the cap; (2) a Bash TOOL result probe does not transfer to hooks
(tools carry per-tool `maxResultSizeChars`); (3) an interactive probe with no
typed turn writes no transcript, and "newest transcript" mis-attributes a
concurrent session's — identify your own transcript by before/after set
difference and send a real turn.

### A PreToolUse hook can REWRITE an `AskUserQuestion` — variant B only (measured 2.1.246, 2026-09-13; docs confirmed 2026-09-14)

A PreToolUse hook returning `updatedInput` under `hookSpecificOutput` rewrites the
tool input before the tool runs. It is **documented** (hooks reference), it is
**documented as applying to `AskUserQuestion`**, and it is what lets a gate put its own
question in front of the user instead of the session's retelling. (The
gate-menu hook that used it was removed with the retired local review streak;
the measured behaviour below still holds.)

| shape | payload | result |
|---|---|---|
| A — with a decision | `{"hookSpecificOutput": {…, "permissionDecision": "allow", "updatedInput": {…}}}` | the call returns **"user did not answer"** WITHOUT the user acting |
| **B — the only one that works** | `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {…}}}` | the rewritten questions render; the user answers normally |

Variant A's failure is a FALSE NEGATIVE that reads exactly like a real decline, which is
what makes it dangerous. The docs independently state that a `permissionDecision: "deny"`
alongside `updatedInput` discards the rewrite; the `"allow"` case above is undocumented
and measured here. Two reasons, one rule: never emit that field alongside `updatedInput`.
A test pins its absence.

**The apparent docs contradiction is NOT one.** "There is no built-in `AskUserQuestion`
hook type" is about hook EVENT types (there is no `AskUserQuestion` event); "all tools
fire PreToolUse" is about which TOOLS fire it. Both true, and the tool does fire it.

**Schema bounds, read from the binary — the OPTIONS axis has a hard MINIMUM**, which the
questions axis does not: `options:Me(J7o()).min(2).max(4)` against
`questions:Me(mnr()).min(1).max(4)`. Out of range is not a shorter menu — CC rejects the
WHOLE call, the person never sees it, and the steer says *"Do not retry this call."* So a
hook that rewrites this tool must bound the option count itself, since the rewrite
bypasses whatever the model would have produced — and must TEST that bound by driving
the builder with an out-of-range set, not by asserting statically about the shipped
constant. MEASURED: a static assertion left the guard unexercised, and deleting it
entirely kept the suite green.

The 4-question maximum has a consequence worth stating for any hook that APPENDS: a
call already carrying four questions cannot be appended to, so the append must be
skipped rather than risk the rejection. That makes an appending hook suppressible by
a caller that pads to four. `header` is described as max 12
characters but is a bare `z.string()`, so an over-long value renders clipped rather than
rejecting. There is also a whole-call refinement an appending hook can violate without
touching any single field: **question TEXTS must be unique across the call**, and option
labels unique within a question. Replacing a forged copy of your question in place (rather
than appending a second one) satisfies the first by construction; appending blind does not.
These bounds are **undocumented** — the binary is the only source.

**An invalid rewrite is a DENY, not a no-op — so a rewriting hook's own bounds checks are
load-bearing, not defensive padding.** MEASURED in the binary: `updatedInput` is accepted
only on the branch where no `permissionBehavior` is set, and if it fails the tool's input
schema CC converts it to `behavior: "deny"` **attributed to the hook by name**. So the
cheerful framing "a broken rewrite just costs the feature" is wrong: it costs the user's
question. Anyone relaxing an option-count or uniqueness guard on the grounds that the
failure is harmless is mis-pricing it by a severity level.

Also measured: exactly **one** PreToolUse invocation per call, so an unconditional append
cannot compound. And `procedure_advisor.py` (matcher `.*`) never returns a
`permissionDecision` at all (it emits advisory `additionalContext` only), so it cannot
meet another hook's `updatedInput`.

**The transcript is NOT a record of what the user saw.** It stores the tool call AS THE
AGENT EMITTED IT — substitution is applied afterwards — so a transcript-read
"verification" of what was presented reads exactly the untrusted values it is trying to
check. PR #1863 built that; do not rebuild it.

**Undocumented edges, stated so the gap is not mistaken for a guarantee.** The docs do
not enumerate contexts where `updatedInput` degrades (remote/cloud, headless, subagents),
and a path exists in the bundle that records the field as dropped on the PreToolUse
branch — scope UNVERIFIED. Failure THERE is menu-absent (the field is dropped, so the
call proceeds unrewritten), which is distinct from the schema-invalid case above. Re-probe
on every pin bump; there is no version contract for the field.

### Bypass/auto mode tells the agent to edit via Bash — safe for reads, NOT for writes (measured 2.1.246, 2026-09-05)

In bypass or auto permission mode the CC binary injects a meta message:
> Do your work through the Bash tool wherever it can accomplish the job: read
> files with cat, head, or sed -n, search with grep and find, and **make file
> changes with sed, heredocs, or short scripts**, rather than using the
> dedicated Read, Edit, or Write tools. Fall back to a dedicated tool only when
> Bash genuinely cannot do the job.

**Provenance (established, not inferred):** the text is compiled into the CC
binary; it is in no `settings.json`, `CLAUDE.md`, output-style, or agent file.

**It reaches a session by three routes, not one.** The selector falls through
the bypass flag, then the steer-only flag, then — and this is the one that
matters — a `bashFirst` flag, which is a COHORT assignment
(`bashFirstSessionAssignment`, resolving to forced/cohort/none) rather than a
permission mode. **A default-mode session can therefore receive this message.**
An earlier draft of this section said it was emitted purely on permission mode;
that was read off a truncated transcription and is wrong.

It is still an **efficiency heuristic** making no correctness claim — but that
follows from what the message SAYS, not from where it is gated: it is phrased as
a preference and carries its own escape hatch back to the dedicated tools. The
same is true of the sibling `AgentTool`/workflows restriction lines: also in the
binary (`grep -c -a -F` → 2 occurrences each), also not install config. Neither
is install-specific; both apply to every CC user of this version.

**Reads: follow it.** `cat`/`sed -n`/`grep`/`find` are cheaper round-trips and
carry no correctness cost.

**Writes to source: do NOT use bare `sed -i`. Prefer Edit/Write.** Measured
contrast (fixtures + results kept locally under `~/tmp/edit-probe/`, pre-registered
decision rule):

| case | `sed -i` | Edit |
|---|---|---|
| anchor absent | exit 0, file unchanged, **no error** (silent no-op) | refuses: "String to replace not found" |
| anchor non-unique (×3) | exit 0, **replaces all 3**, incl. unrelated lines | refuses, names the count, demands `replace_all` |
| anchor with regex metachar, literal intent | exit 0, **wrong-target rewrite or silent no-op** | applied correctly (literal match) |
| control: valid unique anchor | applied | applied |

Three reasons the split is correct HERE specifically (all universal to any
Genesis clone, since the machinery is tracked):
1. **`sed`'s silent-failure contract** above is `sed`, not this box — a
   mis-anchored edit that changes nothing, or the wrong thing, returns exit 0.
2. **`Edit`/`Write` fire five EDIT-SPECIFIC PostToolUse hooks** wired in the tracked
   `.claude/settings.json` (`edit_verify_advisory`, `file_modification_audit`,
   `edit_failure_sensor`, `subsystem_traps`, `file_context`); a `Bash` write
   fires none of them, so the repo's own post-edit verification plane never
   sees the change.
3. **Heredoc writes sit in blocked-compound blast radius** — a PreToolUse block
   discards the whole call including the heredoc, silently.
MEASURED cost of ignoring this in practice, **and state the dialect or the
number means nothing**: `sed` uses BRE by default, where `+ ? | ( ) { }` are
literal. Counting only the characters BRE actually treats as special
(`. * [ ] ^ $ \`), **54.9% of realistic edit anchors in this repo carry one**
(2,750 / 5,013 removed lines ≥8 chars over the last 200 non-merge commits on
`src/` + `scripts/`; re-derivable, 2026-09-06). The same corpus scores 74.0%
against an ERE set, which is what an earlier revision of this line reported as
"75.2%" — a real number for the wrong dialect. Either way the unsafe case is the
common
one, not a tail. A "short script" that does a literal `str.replace` AND asserts
its occurrence count is acceptable — it re-implements Edit's two checks by hand.

### A headless run can take more turns after its answer — prevented at launch (#5948, measured 2.1.299, 2026-12-25/26)

A `claude -p` run can take more turns after its first answer: one per finished
background task, Monitor event, scheduled wakeup or workflow. Genesis records one
answer per run, and no rule that picks one result is right: in the measured runs
the later turn was sometimes the real answer (an interim note came first) and
sometimes an acknowledgement after it ("The background command finished (exit
code 0)."). The streaming path keeps the first result and the non-streaming path
the last, so each lost the answer in one of the two shapes. A session need not
ask for background work: without the switch below, a foreground command that
passes the Bash tool's 2-minute default is moved to the background by Claude Code
itself, which gives the run a second result.

**What a headless launch carries (`genesis.cc.child_env`).** By default (the
`headless_background` lever's `prevent` mode) every headless launch Genesis
makes runs one turn:

- env `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` (removes the `run_in_background`
  parameter from Bash and Agent, and a command that reaches its limit is stopped
  instead of moved), `CLAUDE_CODE_DISABLE_WORKFLOWS=1` (removes `Workflow`) and
  `BASH_MAX_TIMEOUT_MS=7200000`;
- denied: `Agent(fork)`, `ScheduleWakeup`, `CronCreate`, `CronDelete`,
  `RemoteTrigger`, `Monitor`, `PushNotification`. The invoker puts both in its
  `--settings` layer (env and `permissions.deny`, so a user or project settings
  file cannot undo them); the Guardian diagnosis and canary, the dashboard update
  launches and their generated script, the remote-module command and the
  experimentation router pass the deny as one comma-joined `--disallowedTools`
  value. The Ego window session reads every turn by design and keeps background
  tasks in both modes.

**Shell limits for a headless session.** A shell command is stopped at its
limit: 2 minutes unless the call passes a longer `timeout`, up to 2 hours. A job
longer than that is started with `nohup … &` and waited on with a foreground
loop; work longer than a turn goes to a background session
(`direct_session_run`). The two dashboard update launches carry
`BASH_DEFAULT_TIMEOUT_MS=7200000` and `BASH_MAX_TIMEOUT_MS=7200000` in both modes,
because they run `update.sh` (11 to 23 minutes on a live install) as one command
with no limit named (#6124).

**The lever.** `headless_background` (`config/headless_background.yaml`,
`settings_update`): `prevent` (default) or `allow`. `allow` launches as before,
where a run's recorded answer may not be its last word. An unattended dispatched
session may set only `prevent`; any other change needs an owner-attended session.
`GENESIS_HEADLESS_BACKGROUND` (`prevent`/`allow`) in the environment of the
process that starts a launch outranks the file; any other value reads as
`prevent`, as does a damaged file. Read by every launch, no restart. **The host
Guardian** runs from its own checkout, and a host redeploy does not ship this
config file: it follows only its own environment variable or its own
`~/.genesis/config/headless_background.local.yaml`, so by default it runs in
`prevent`.

**Measured on 2.1.299** (headless `claude -p`, sonnet or haiku, empty scratch
folders, one run per arm unless counted; evidence kept outside the repo):

- with the background switch a `run_in_background` call is refused and a helper
  runs in the foreground (4 of 4); a command past its limit is stopped with exit
  143, "Command timed out after 2m 0s" (2 of 2); without the switch it was moved
  to the background and the run had two results (1 of 1);
- the workflow switch removes `Workflow` from the `init` tool list, from the
  process env and from a settings `env` block;
- each deny entry removes its tool under `--dangerously-skip-permissions`, in the
  settings layer and as one comma-joined `--disallowedTools` value; a name a
  version does not know is ignored and the run starts (2 of 2 forms);
  `Agent(fork)` inside that value is refused "by permission rule 'Agent(fork)'
  from cliArg" (1 of 1, with a control that launched the fork);
- `BASH_MAX_TIMEOUT_MS=7200000` let one foreground call run a 12-minute command
  (2 of 2, env and settings layer); without it the call was stopped at 10 minutes;
- with `BASH_DEFAULT_TIMEOUT_MS` raised, a 150 s command with no stated limit
  finished in the foreground with the switches on and off (1 of 1 each);
- a 150 s MCP tool call returns in the foreground by default. An operator who
  sets `CLAUDE_AUTO_BACKGROUND_TASKS=1` gets it moved to the background at about
  2 minutes and its answer lost (1 of 1); with the background switch as well it
  returned in the foreground (1 of 1). Genesis never sets that variable.
- `CLAUDE_CODE_DISABLE_CRON=1` is an official switch that removes only
  `CronCreate`, `CronDelete` and `CronList`; the deny list covers more, so it is
  not used.

The background-wait ceiling (`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`, owned by
`CCInvocation.bg_wait_ceiling_ms`) stays: it bounds a run in `allow`, and any
source the pins miss.

**What marks a run that still has a later turn** (`genesis.cc.later_turn`, both
modes). Each result event carries `result_index`, 0 for a run's first result and
counting up (MEASURED: 0, 1, 2 in order in every multi-result run). A
`system/background_tasks_changed` event lists the run's background tasks, and
listed one in every measured run that used a background shell command, a
background helper, a Workflow, a Monitor or a command moved at its limit, and in
none with only foreground helpers. The invoker marks `CCOutput.later_turn`
`later_result` when the result it took has an integer `result_index` above 0,
otherwise (streaming only) `background_task` when such an event listed a task
before that result; one WARNING line and one `cc.later_turn` event follow. A
ScheduleWakeup emits no such event, so on the streaming path it is not marked
(the first result is still that session's own answer). With `--output-format
json` the run prints one line, its last result, with its own `result_index`.

Not measured: a non-default provider, and the Claude Code
version on a remote module machine (an unknown variable or tool name is
ignored, so the launch is unharmed either way).

## Known Risks

### Rebase-Like Risk for CC
CC updates are NOT like AZ rebases — we don't fork CC, we consume it as a tool.
But our wrappers (CCInvoker especially) depend on CLI behavior. If CC changes its
output format or flag semantics, our wrappers break silently.

**Mitigation:** Integration tests that exercise CCInvoker with real CC CLI calls.
Currently: `scripts/test_cc_cli.sh` (manual). Phase 7+: automated in CI.

### An MCP server that misses the connect timeout is dropped SILENTLY for the life of the process (measured 2.1.246, 2026-09-13)

CC gives each MCP server **30 000 ms** to connect, and a server that misses it is
dropped for that CC PROCESS — not retried, and **not restored by `/clear`**, which
starts a new session inside the same process. The session then runs with that
server's tools simply absent from its registry. Nothing announces it: no banner,
no context line, no tool-list note.

MEASURED on this install, from CC's own log
(`~/.cache/claude-cli-nodejs/<project>/mcp-logs-<server>/<start>.jsonl`):

```
23:36:16.161Z  Starting connection with timeout of 30000ms
23:36:46.163Z  Connection timeout triggered after 30003ms (limit: 30000ms)
23:36:46.170Z  Connection failed (CONNECT_TIMEOUT)
```

The session ran without all 34 `genesis-memory` tools and was discovered only by
reaching for one. `claude mcp list` said `Connected` throughout — that command
opens its OWN probe connections and says nothing about what a given running
session holds.

**Why it happens here.** A session starts **8 servers inside an 11-second
window**, four of which are heavy Python trees. `-X importtime` on the memory
server: 5.50 s of imports before any of its own code runs (`litellm` 4.37 s,
`fastmcp` 2.50 s, `qdrant_client.http` 1.95 s — subtrees overlap, so they do not
sum), then runtime init, for ~10.5 s standalone. Against 6 cores at load ~7.5,
that overruns 30 s.

**Rate, with the denominator each figure belongs to.** Across EVERY server in one
install's log dir: **2 incidents / 1,646 connect attempts (0.12 %)**. Per server,
the two that have ever timed out are `genesis-memory` (**1 / 217, 0.46 %**) and
`gitnexus` (**1 / 215, 0.47 %**) — note it is not a single-server problem, which
is the reason to fix the ceiling rather than one server. Count INCIDENTS, not
matching lines: each timeout writes `CONNECT_TIMEOUT` twice (`Connection failed
after Nms (CONNECT_TIMEOUT)` and `Connection failed (CONNECT_TIMEOUT)`), so a
line-count double-counts.

Frequency was never the real argument, though: the worst SUCCESSFUL connect was
**25 395 ms**, i.e. 85 % of the 30 s ceiling. The margin was the problem.

**Mitigation (shipped), in TWO halves — one is not enough:**

1. `MCP_TIMEOUT: "120000"` in the repo's `.claude/settings.json` `env` block, for
   sessions that read repo settings.
2. The same value in `CCInvoker._build_env`, because **most dispatched sessions
   never read those settings** — they run with a cwd outside any git repo, so CC
   does not load them. Without half 2 the entire background fleet (reflection,
   research, sentinel, direct sessions) keeps the 30 s default, which is the worst
   place to miss: an unattended session has nobody to notice its tools are gone.
   (A worktree-cwd dispatch is the exception and DOES load repo settings; both
   halves carry the same number, so those paths agree either way. A test compares
   the two, since they cannot share a constant.)

VERIFIED end-to-end — a CC process started after the change logs
`Starting connection with timeout of 120000ms` where it previously logged
`30000ms`.

**`MCP_TIMEOUT` is NOT connect-only, despite where it shows up in the log.**
MEASURED in the 2.1.246 binary, one getter reads it and is applied to the server
connect, generic MCP requests, `tools/list`, resource reads, the `mcp_tool` hook
cap and the subscriptions listen stream. So raising it also widens the ceiling on
a server that wedges MID-session, not just at startup — 120 s per operation
instead of 30 s, against a shortest MCP-carrying dispatch budget of 600 s.

CC has a **separate** `MCP_CONNECT_TIMEOUT_MS` (default 5000 ms) sitting beside it
in the same env registry, and a third `MCP_TOOL_TIMEOUT`. Do not conflate them —
naming a local constant after the connect variable sends the next maintainer to
the wrong one, which is a mistake this repo made and corrected.

**This makes the drop rarer, not visible.** Detecting and announcing a missing
server is separate work (see the issue tracking it). Until that lands, the way to
check a suspicion is to read the per-server log named above for the CURRENT
process and look for `CONNECT_TIMEOUT` — not to run `claude mcp list`.

### Desktop vs Server Gap
CC's feature roadmap prioritizes desktop app experiences (scheduled tasks, teleport,
cowork). Server-side/CLI features are secondary. Genesis runs on a headless server.
Monitor whether key features become desktop-exclusive. The v2.1.89 scrollback
regression is an example — rendering optimizations designed for desktop apps
degrading the headless/tmux experience.
