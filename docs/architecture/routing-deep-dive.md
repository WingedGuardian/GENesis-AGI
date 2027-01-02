# LLM Routing: How It Works

Multi-provider routing with circuit breakers, rate gates, and a dead-letter record of failed calls.
20+ providers. Zero single-provider dependency.

---

## Why this subsystem exists

Any system that depends on one LLM provider is one outage away from total failure.
Genesis makes 100+ LLM calls per day across triage, reflection, memory extraction,
surplus compute, and outreach. A provider going down can't cascade into system-wide
failure — which means routing can't be an afterthought.

---

## Architecture

```
route_call(call_site_id, messages)
          │
          ▼
  [Degradation check] — skip non-critical call sites if system is stressed
          │
          ▼
  [Budget check] — skip paid providers if daily/weekly/monthly limit hit
          │
          ▼
  [Fallback chain: provider_1, provider_2, ...]
          │
    ┌─────┴────────────────────────────────────┐
    ▼                  ▼                        ▼
[Circuit breaker] [Circuit breaker]    [Circuit breaker]
    │                  │                        │
[Rate gate]        [Rate gate]            [Rate gate]
    │                  │                        │
[Retry loop]       [Retry loop]          [Retry loop]
    │                  │                        │
    └─────────┬─────────┘────────────────────────┘
              │
    Success → return result
    All fail → dead-letter queue
```

---

## Circuit Breaker

Three states. Transitions are automatic, state persists to disk across restarts.

```
CLOSED ──[3 consecutive failures]──► OPEN
   ▲                                    │
   │                              [wait duration]
   │                                    │
   │                                    ▼
   └──[2 consecutive successes]──── HALF_OPEN
                                        │
                              [1 failure in HALF_OPEN]
                                        ▼
                                      OPEN (duration doubles)
```

**Escalating backoff on repeated trips:**

| Trip | Open Duration |
|------|---------------|
| 1 | 120s |
| 2 | 240s |
| 3 | 480s |
| 4 | 960s |
| cap | 1800s (30 min) |
| quota exhaustion | 14400s (4 hours) |

On restart, trip count caps at 3 — prevents week-spanning lockouts from an
extended outage.

---

## Error Classification

Not all failures are the same. `classify_error()` in `retry.py` maps a status
code and error text to an `ErrorCategory` (`types.py`), and the router decides
two things from it: whether to retry the same provider, and whether the
failure counts against that provider's circuit breaker.

```python
_TRANSIENT_CODES = {500, 502, 503, 504}  # retry with backoff
_RATE_LIMITED_CODES = {429}              # backpressure: fail fast, no breaker record
_BAD_REQUEST_CODES = {400, 422}          # our payload: fail fast, no breaker record
_TIMEOUT_CODES = {408}                   # hung provider: fail fast
_PERMANENT_CODES = {401, 404}            # fail fast
_QUOTA_CODES = {402}                     # always quota
_MAYBE_QUOTA_CODES = {403}               # entitlement, quota or permanent, by message
```

| Category | What triggers it | Same-provider retry | Breaker records it |
|----------|-----------------|---------------------|--------------------|
| TRANSIENT | 500, 502, 503, 504; a statusless error naming a connection; anything unrecognised | Yes, with backoff | Yes |
| DEGRADED | A statusless error naming a malformed, partial or truncated response | Yes, with backoff | Yes |
| TIMEOUT | 408; a statusless error naming a timeout | No | Yes |
| RATE_LIMITED | 429 | No | No (the rate gate is the brake) |
| BAD_REQUEST | 400, 422 | No | No (the payload's fault) |
| PERMANENT | 401, 404; a 403 with neither an entitlement marker nor a quota keyword | No | Yes |
| NOT_ENTITLED | A 403 whose message carries an entitlement marker (checked before the quota keywords) | No | Yes, on the 4-hour cap |
| QUOTA_EXHAUSTED | 402; a 403 whose message carries a quota keyword; a 400/422 whose `error.type` or `error.code` is a balance token | No | Yes, on the 4-hour cap |

The last trigger exists because an empty prepaid balance can reach the router
as a client error: litellm raises its bad-request exception for any response
whose body says `invalid_request_error`, whatever the HTTP status, and the
delegate reports that exception as 400 unless it carries 402. The token is
matched as a field of the JSON body, not as words anywhere in the message, so a
400 that echoes request or generated text stays BAD_REQUEST. A 429 that names
a daily quota is handled separately: the daily budget ledger deselects the
provider until the reset the vendor gave, without a breaker record.

A provider that keeps answering 429 is not retried on every call either. The
same ledger holds it, in process memory, and the chain walk skips it with the
reason `rate-limit hold`:

- **By count:** 3 or more 429s in a row with no success between them, the
  first at least 60 seconds ago, hold the provider for 15 minutes. The first
  attempt after a hold decides, however long after it comes: a success clears
  everything, another 429 holds again at once for twice as long, up to 6 hours.
  A run of 429s only ends on a success, never with age, so three 429s inside a
  minute start no hold by themselves, but they still count toward a later one.
- **By the provider's word:** a 429 whose response headers carry `Retry-After`
  (seconds), or a rate-limit header stating a limit of 0, holds at once for
  that long, at most 6 hours.

A success ends every hold. A 429 still never trips the circuit breaker. The
hold is not persisted: a restart clears it, and each process keeps its own.
`GENESIS_DAILY_BUDGET_DISABLED` turns it off with the rest of the ledger (the
server reads its environment at startup, so the switch takes effect at the
next restart).

---

## Rate Gate: Thundering Herd Prevention

When a primary provider fails, every call site simultaneously falls back to the
same alternatives. Without per-provider rate limiting, the fallback gets hit with
10x traffic and rate-limits immediately — cascading the failure forward.

```python
class ProviderRateGate:
    def __init__(self, provider: str, rpm: int):
        self._interval = 60.0 / rpm  # 30 RPM → 2s between requests
        self._lock = asyncio.Lock()

    async def acquire(self) -> float:
        async with self._lock:
            elapsed = time.monotonic() - self._last_call
            wait = max(0, self._interval - elapsed)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()
            return wait
```

The asyncio lock naturally serializes requests. No distributed coordination needed.

**Configured limits:**

| Provider | RPM | Interval |
|----------|-----|----------|
| Mistral Large | 4 | 15.0s |
| Groq | 30 | 2.0s |
| OpenRouter | 20 | 3.0s |
| Cerebras | 10 | 6.0s |

---

## Retry Policy

Exponential backoff with jitter prevents synchronized retry storms across callers.

| Attempt | Base Delay | With ±25% Jitter |
|---------|------------|------------------|
| 0 | 500ms | 375–625ms |
| 1 | 1000ms | 750–1250ms |
| 2 | 2000ms | 1500–2500ms |
| 3 (max) | 4000ms | 3000–5000ms |

Hard cap at 30s delay. Max 3 retries per provider — 4 total attempts. Combined
with the fallback chain: worst case is `3 providers × 4 attempts = 12` attempts
before dead-lettering.

---

## Dead-Letter Queue

When every provider in a chain fails, the failed call is recorded rather than
dropped silently. The queue is a record of failures, not a retry mechanism:
nothing re-dispatches a row. A replayed call's answer had no route back to the
caller that wanted it, so a caller that needs a retry keeps its own and passes
`suppress_dead_letter=True`.

```
All providers exhausted
    │
    ▼
[Enqueue] — operation_type "chain_exhausted:<call site>", payload,
            failure_reason, status: "pending"
    │
    ▼ (hourly expiry job, `dead_letter_expiry`)
    └── older than its TTL → status: "expired"
        (1h for judge calls, 6h for other exhausted chains, 72h otherwise)
    │
    ▼ (same job, after expiry)
    └── finished ("expired" or "replayed") and written more than
        FINISHED_RETENTION_DAYS (7) days ago → row deleted
        (batches of 200, secure_delete on; pending rows are never deleted)
```

Each row holds the failed call's full prompt, so finished rows are deleted
after a week rather than kept for good. Seven days matches the widest range
of the dashboard's Errors view, which lists rows of any status.

Pending rows feed the health snapshot: the queue depth, the "stuck" alert
(rows pending past their TTL) and the enqueue-rate storm alert. The recovery
orchestrator reports the pending count and does nothing else with the queue.

**Orphan cleanup** runs after `router.reload_config()`. A pending item whose
`target_provider` is no longer in `model_routing.yaml` expires immediately
(exhausted-chain items carry the sentinel `all` and are kept).

---

## Call-Site Outage Page

The provider-outage page sees only providers whose circuit breaker trips, and a
429 never trips one. So an outage where every provider of a call site answers
"too many requests" reached no notification channel. `routing/exhaustion_notify.py`
closes that: the awareness tick (5 min) reads each call site's attempted calls
from the router's `llm.call` spans (`otel_spans`, only spans carrying
`attempts`, so shed, cancelled and raising calls count as neither outcome) and
pages ONCE per outage:

```
failing (busy) = in the last 60 min: >= 3 attempted calls, >= 80% exhausted,
                 latest failure < 15 min ago, earliest >= 45 min ago
failing (rare) = the latest attempts within 24 h are a run of >= 3 failures
                 spanning >= 45 min from first to last (one quick burst is not
                 an outage); the run ends at the first success, or when its
                 attempts are a day old; a site attempted fewer than 3 times a
                 day never counts
                 (in both cases the site is in the routing config with a keyed
                  provider in its filtered chain)

a site failing  → one open record (critical → one Telegram); text kept current:
                  count, start, every site name, then each site's providers
                  from the all_exhausted event of its latest failed call
                → over a day old: one reminder a day (best effort; the sweep
                  retries an hour after a failed send)
none failing    → the cool-down runs: nothing changes until no site has been
                  failing for 24 h (cooldown_hours). Failing again inside it is
                  the same outage. There is no "still out" rule: providers that
                  return for an hour and fail again made every such rule flap.
cool-down over  → the record ends; if its page reached the owner, one message:
                  "no call site has met the failing rule for 24 hours"
restart         → the last failing moment is found again in the spans, at
                  five-minute steps and by today's eligibility
mode change     → the other mode's record ends; sites failing then get a fresh
                  record in the new mode (live pages once)
spans off       → nothing changes, and the cool-down does not run
```

Settings domain `callsite_outage_notify` (`off | propose_only | live`, plus the
window, minimum calls, share, recency and cool-down), env kill switch
`GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED`.

---

## Budget Tracking

Three independent periods checked before every paid provider attempt:

```python
async def check_budget(self) -> BudgetStatus:
    daily = await self._sum_period(start_of_day, now)
    weekly = await self._sum_period(start_of_week, now)
    monthly = await self._sum_period(start_of_month, now)
    # returns worst status across all three
```

When `EXCEEDED`: paid providers are skipped (free tier always available).
`budget_override=True` exists for critical operations.

Why three periods: a single monthly limit can be exhausted on day one.
Three periods prevent daily spikes while preserving monthly capacity.

The periods sum `cost_events`, so the gate sees only what was recorded. A paid
call is priced in this order (`LiteLLMDelegate._price_paid_call`): the amount
the provider reports it billed (OpenRouter returns it on every response; on a
bring-your-own-key call, OpenRouter's fee plus the upstream provider's bill),
recorded as billed unless it is $0 for a call that used tokens; otherwise
litellm's price, when it is a positive finite number; otherwise the provider's
model-profile rates, when they give a positive price. With none of those, or
with no usage object to count tokens from, the cost is recorded as unknown,
which still writes a `cost_events` row and logs a warning (the router's
`provider.cost_unknown` event fires when the call reports output tokens). A
paid call records a known $0 only when it used no tokens; a provider marked
`free` always records $0 (#6261).

---

## Degradation Levels

When multiple providers are down, the system adapts rather than grinding:

| Level | Condition | Behavior |
|-------|-----------|----------|
| L0 NORMAL | All healthy | Full operation |
| L1 FALLBACK | 1 paid provider down | Use fallback chains |
| L2 REDUCED | 2+ paid down | Skip surplus, morning reports |
| L3 ESSENTIAL | All paid down | Only triage, embeddings, tagging |

The L2/L3 skip logic prevents burning free-tier rate limits on non-critical
work when the system is already under stress.

---

## Key Files

| File | Purpose |
|------|---------|
| `src/genesis/routing/router.py` | Main orchestrator, fallback chain iteration |
| `src/genesis/routing/circuit_breaker.py` | State machine, escalating backoff, persistence |
| `src/genesis/routing/retry.py` | Error classification, backoff computation |
| `src/genesis/routing/rate_gate.py` | Per-provider RPM enforcement |
| `src/genesis/routing/cost_tracker.py` | Budget periods, cost recording |
| `src/genesis/routing/dead_letter.py` | DLQ: enqueue, expiry, orphan cleanup |
| `src/genesis/routing/degradation.py` | Degradation levels, call-site filtering |
| `config/model_routing.yaml` | Provider config, call site chains, RPM limits |

---

## Design Decisions

**Why fallback chains over a single smart router?**
Any single aggregator (even OpenRouter) has its own outages. The router treats
every provider, including aggregators, as unreliable.

**Why circuit breakers over simple retry?**
Retrying a dead provider wastes time and burns rate budget. Circuit breakers skip
known-broken providers immediately, falling through to healthy alternatives.

**Why per-provider rate gates?**
Asyncio serialization is cheap. Without it, thundering herd after a primary failure
cascades to every fallback simultaneously. One failing provider becomes three.

**Why DLQ over drop?**
A failure that leaves no trace cannot be counted or alerted on. The DLQ keeps a
record of every exhausted chain for a week, long enough for the health
snapshot's alerts and the dashboard's Errors view, and then deletes it. It does
not keep the work for later: nothing replays a row.

---

## V4 Targets

- **Latency-aware routing**: dynamic reordering based on recent p95, not static chain position
- **Output quality scoring**: track not just success/failure but instruction-following quality;
  route complex tasks toward higher-quality providers
- **Cross-call-site coordination**: shared awareness of "Groq is slow right now"
  across all call sites simultaneously
