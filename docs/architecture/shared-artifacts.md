# Shared-Artifact Consumer Registry

Some artifacts — credential files, shared config — are read by several modules,
and a doc (usually the writer) describes *who* consumes them. When a new consumer
is added and that doc is not updated, the doc silently **lies**, and a session
that grounds on it can state a false fact about the system.

This registry is the deterministic backstop, enforced in CI by
`scripts/check_shared_artifact_consumers.py`. Each `yaml shared-artifact` fenced
block declares an artifact and its consumers; the guard fails (exit 1) when the
declared `readers` diverge from the code that actually references the artifact
under `src/` and `scripts/`. Fields (`artifact`, `documented_in`, `match_literals`,
`readers`, `allowlist`) and their semantics are documented in that script's module
docstring — read it before adding an entry.

> **Editing note:** the guard scans this file with a raw regex, so it treats every
> `yaml shared-artifact` fenced block as a live entry. Keep this file to real
> entries only — put format examples in the guard script, never here.

`match_literals` carries **two kinds** of signal so both access patterns are seen:
the **filename** literal (direct file access) and the canonical **loader symbol**
(transitive access through the accessor function). Both are plain substrings, so no
LSP or code-graph is needed in CI. Prose is not a consumer and tests reference
artifacts as fixtures, so only `src/` and `scripts/` are scanned. This guards
enrolled artifacts by their consumer set — it is not a general prose↔code checker.

## Registered artifacts

### `cc_oauth_token.env` — fallback CC OAuth setup-token

A `claude setup-token` credential (`~/.genesis/cc_oauth_token.env`, synced to the
host shared mount) injected as `CLAUDE_CODE_OAUTH_TOKEN` when a primary
`claude login` is confirmed dead — with TWO documented exceptions: the
interactive-slot `GENESIS_CC_SLOT_OAUTH=always` lever (see `cc-slot.sh` below)
deliberately injects over a live login too, and the host Guardian's recovery
brain (`guardian/diagnosis.py`) injects it whenever its login is not CONFIRMED
working (logged out, unknown, or a pre-flight that timed out). Written by `scripts/store_cc_token.sh`;
accessed directly by filename *and* transitively via
`credential_bridge.load_cc_oauth_token()` / `login_health.read_fallback_token()`.

```yaml shared-artifact
artifact: cc_oauth_token.env
documented_in: scripts/store_cc_token.sh
match_literals: [cc_oauth_token.env, load_cc_oauth_token, read_fallback_token]
readers:
  - src/genesis/cc/login_health.py
  - src/genesis/cc/login_gate.py
  - src/genesis/guardian/diagnosis.py
  - src/genesis/guardian/cc_canary.py
  - src/genesis/onboarding/floor.py
  - scripts/guardian-gateway.sh
  - scripts/cc-slot.sh
  - scripts/backup.sh
  - scripts/restore.sh
allowlist:
  - src/genesis/guardian/credential_bridge.py
```

- `cc/login_health.py` — injects it into the container's own CC sessions
  (foreground + background) when the container login is hard-expired.
- `cc/login_gate.py` — the interactive-slot decision gate: reads the token (via
  `read_fallback_token`) to decide whether a slot should inject it, applying the
  invoker's fallback exclusions (fail-closed lever, competing-auth, stale-token).
- `guardian/diagnosis.py` — injects it into the host Guardian recovery brain when
  the host's own login is dead (transitive, via the loader).
- `guardian/cc_canary.py` — records whether the synced host copy exists when the
  auth canary runs (an existence check only, never a read), so `canary-status`
  can treat a token removed after a passing run as a change.
- `onboarding/floor.py` — reads it as an auth-present signal at bootstrap.
- `scripts/guardian-gateway.sh` — references the synced host copy (the
  `canary-status` verb stats it for its change time and presence, never reads it).
- `scripts/cc-slot.sh` — on interactive slot CREATE, decides via
  `genesis.cc.login_gate` (a faithful mirror of the invoker's fallback contract:
  fail-closed lever, competing-auth/peer-route exclusion, stale-token exclusion),
  then extracts the token INSIDE the pane shell with the same parser
  (`login_health.read_fallback_token`) and exports `CLAUDE_CODE_OAUTH_TOKEN` so
  the session survives without a re-login prompt. Default `conditional` (inject
  only when the login is dead); `always` overrides a live login (loses Remote
  Control / connectors); `off` disables. Lever `GENESIS_CC_SLOT_OAUTH`.
- `scripts/backup.sh` — reads `~/.genesis/cc_oauth_token.env` (§8) to encrypt it
  into the backup's `creds/` payload, so a rebuild can restore it; it never
  injects the token anywhere.
- `scripts/restore.sh` — places the decrypted `cc_oauth_token.env` back at
  `~/.genesis/cc_oauth_token.env` (§8, mode 0600, keeping existing unless `--force`);
  it never injects the token anywhere.
- `guardian/credential_bridge.py` (allowlist) — the loader/propagator home
  (`load_cc_oauth_token`, `_CC_TOKEN_SOURCE`), not a business consumer.
