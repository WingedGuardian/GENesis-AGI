# Changes to scripts/edit_failure_sensor.py

## Feedback-Driven Changes

### 1. Fix `sys.path` issue at top of hook
- **Before**: `_import_constants()` imported `ROW_RETENTION_DAYS, SNIPPET_RETENTION_DAYS` from `db.crud.tool_call_outcomes`; `_import_scrub()` imported `scrub_text` from `transcript_analytics.scrub` at module level. Both could mutate `sys.path` and expose `mcp`/`memory` as top-level modules, breaking the stdlib-only, never-raises contract.
- **After**: Constants copied directly (`ROW_RETENTION_DAYS = 180`, `SNIPPET_RETENTION_DAYS = 90`). `_scrub_text` obtained via `_lazy_scrub_text()` which does a guarded, fail-open lazy import from `genesis.transcript_analytics.scrub` inside a `try` block — no `sys.path` mutation at module level.

### 2. Store parsed UTC timestamp in extended ISO form
- **Before**: The raw timestamp string from the transcript was stored directly.
- **After**: `parsed_ts.isoformat()` at line 478 stores the timestamp in extended ISO 8601 format (e.g., `2026-12-13T12:00:00+00:00`) — "instead of the raw string."

### 3. Compact-ISO timestamp test
- `tests/test_scripts/test_edit_failure_sensor.py:197` — `test_compact_iso_timestamp_does_not_abandon_the_batch` already tests that a compact ISO timestamp like `"20261212T120000Z"` parses correctly via `_parse_ts`'s `value.replace("Z", "+00:00")` before `fromisoformat()`. No new test file needed; the existing test validates the behavior.