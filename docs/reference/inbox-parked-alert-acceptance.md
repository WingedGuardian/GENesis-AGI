# Inbox parked-alert delivery acceptance (#2533, tracked by #4530)

Status on 2026-12-12: tiers 1 and 2 below are MEASURED by automated test at
commit `b812f89`. Tier 3 is NOT evidenced yet and stays open. Nothing in this
file claims a Telegram message was sent or rendered.

## What #2533 declared

PR #2533 ("name stopped items by host and line, with no path text") declared:

> E2E: after merge and deploy, queue a labelled test parked-item alert and
> confirm the Telegram message shows host, line and `url#` id, with no path
> text.

That installed, recipient-visible check is the acceptance #4530 carries.

## Receipt recovery search (2026-12-12)

Searched for a retained deployed-revision queue/delivery receipt:

- PR #2533 discussion: 9 comments and 25 reviews read; they record code
  review rounds only. No queue record, delivery status or Telegram rendering
  receipt appears in them.
- Issue #4530: no comments at search time.
- This repository: no occurrence of `2533` or `4530` in `src/`, `tests/` or
  `docs/` before this change.

Result: no attributable complete installed receipt was recovered. The prior
validation cited by #4530 (377 passing inbox tests, 633 independent
observations, durable-queue records in owned temporary roots that were never
drained) proves serialization and formatting only.

## Evidence tiers

The three claims must not be conflated:

| Tier | Claim | Evidence | State |
|---|---|---|---|
| 1 | A local durable queue record exists with the expected host, line and `url#` id, and no path/query/fragment/userinfo text | `test_parked_alert_text_survives_the_drain_handoff_unchanged` and `test_path_text_never_reaches_the_alert` (`tests/test_inbox/test_drop_dispatch.py`); queue write at `src/genesis/inbox/monitor.py` `_flush_park_alerts` | MEASURED 2026-12-12 |
| 2 | The installed drainer hands that exact text to the outreach boundary; a transient failure keeps the entry, a terminal status unlinks it | Same test, through `src/genesis/runtime/init/alert_drain.py` `_make_drainer` with a scripted pipeline stub | MEASURED 2026-12-12, with scripted statuses only |
| 3 | The recipient's Telegram message actually shows host, line and matching `url#` id, with no path, query, fragment or userinfo text | Requires an operator-authorized test on an installed server | NOT EVIDENCED; deferred, see below |

Tier 2's scripted `DELIVERED` is a stub return value. It proves the handoff
contract (byte-identical title and body, `signal_type="queued_alert"`,
topic `alert:<dedupe_key>`, terminal unlink). It is not a delivery receipt
and must never be reported as one. A tier 1 queue record, or tier 2 handoff,
is likewise never a delivered message.

Measured locally on 2026-12-12 (Python 3.12, minimal test venv):

- `tests/test_inbox/test_drop_dispatch.py`, `test_monitor.py`,
  `test_url_failures.py`, `test_scanner.py`: 377 passed before the new test
  below was added (re-measuring the 377 cited by #4530 at the then-current
  tree), 378 passed with it.
- The new tier 1/2 test passes, including the previously unasserted
  userinfo and fragment carriers: the synthetic URL on file line 3 carries
  markers in userinfo, path, query and fragment, and none of them appear in
  the queued record, the handed-off text, the request context or the topic.

## Synthetic input used for tiers 1-2

All markers are fake by construction and safe to publish:

- Host: `synthetic-host.example`, on inbox file line 3.
- Markers asserted absent: `synthuser`, `SYNTHUSERINFOSECRET`,
  `SYNTHPATHSECRET`, `readable-slug`, `SYNTHQUERYSECRET`,
  `SYNTHFRAGSECRET`.
- Expected label: `synthetic-host.example`, line 3, and
  `_coverage_url_label(url)` (`src/genesis/inbox/url_coverage.py`), i.e. the
  opaque `url#` id is the first 12 hex chars of the SHA-256 of the full URL.

## Declared limits (preserved, from #2533)

- Hostnames are shown verbatim. A token inside a subdomain (a tunnel or
  bucket host) remains visible; only path, query, fragment and userinfo are
  withheld.
- Line resolution is a send-time view: labels are resolved when the alert
  flushes (`_resolve_park_labels` reads the file once per file at flush), so
  an edit between parking and alerting can move the line. The `url#` id
  still matches the coverage log.

## Tier 3: bounded operator runbook (the remaining receipt)

Authority for this tier must be obtained for the operator action itself;
#4530 grants none, and an earlier unrelated live-test approval does not
carry over. This change queues nothing, sends nothing, edits no native
inbox content, and deploys and restarts nothing.

An authorized operator with the actual queue and recipient:

1. Records the deployed revision the server is running (for example the
   deploy status token from `scripts/deploy_code_only.sh status`, or the
   serving commit record), with date and time.
2. Adds ONE synthetic inbox item (synthetic host and contents only, with
   unique fake markers in userinfo, path, query and fragment) in a way that
   parks it, without touching real inbox items.
3. Captures the tier 1 record: queue entry filename, `dedupe_key`, title
   and body. Confirm host, correct line and `url#` id; confirm every marker
   absent.
4. Captures the tier 2/3 delivery record: the outreach row for
   `signal_type="queued_alert"` and topic `alert:<dedupe_key>` showing
   status, channel and delivered-at, plus the Telegram message id.
5. Captures the rendered recipient message itself (screenshot or exact
   text excerpt): host, line and `url#` id visible; no marker text from
   path, query, fragment or userinfo.
6. Removes the synthetic item and confirms the queue entry is gone
   (drained), leaving no residue.
7. Attaches the complete receipt (steps 1-6, synthetic values only) to
   #2533's verification obligation, referencing #4530. Full private file
   paths, real inbox text and token-bearing links must not appear in the
   public receipt.

Until steps 1-7 exist for a named deployed revision, tier 3 remains open
for that revision. A local fixture, a queue file alone, or a scripted
pipeline status cannot close it.

## Explicit defer disposition

Tier 3 is deferred pending the operator-authorized installed test above.
Applicable scope: installs running the container alert queue
(`~/.genesis/alerts/queue`, resolved by `genesis.env.alert_queue_root`)
with the awareness-tick drainer wired. The deferral is per installed
revision: this file evidences tiers 1-2 of the code at `b812f89`, and an
operator receipt must name the revision it actually ran against.

## Out of scope here

The cross-reason label-reservation correction (items parked under two
different reasons in one file resolving labels independently) is separately
scoped by #4530 and is not addressed or claimed here. No runtime code was
changed for this acceptance task, per #4530 premise check 6.
