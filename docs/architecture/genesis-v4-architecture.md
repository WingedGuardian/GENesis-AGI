# Genesis V4 Architecture

**Status:** Designed, scope revised | **Last updated:** 2026-12-06 | **Tracking:** #5402

> V3 built the organs. V4 makes them one mind, and measures whether it worked.

---

## 1. What V4 is

V3 delivers a complete autonomous agent: perception (the awareness loop),
cognition (the reflection engine and two egos), learning (the self-learning
loop), outreach, four-layer memory, self-healing infrastructure, and earned
autonomy through L4. It runs.

What it does not yet have is a single point of view. The subsystems act
independently: reflections and surplus research produce findings, outreach
sends them, the egos propose work, and nothing holds a shared picture of what
Genesis is focused on right now. The result is capable parts rather than one
mind, and when something adapts, nothing measures whether the adaptation made
it better.

V4 is **one coherent mind, measured, on a single install**:

1. **A shared workspace.** A small, capacity-limited picture of what Genesis is
   attending to, written by the ego's attention step, broadcast to every
   session and subsystem, and fed by one propose path.
2. **Adaptation that actually learns.** Signal weights tuned from graded
   outcomes inside the bounded learned-settings registry that already exists,
   and drive weights that settle instead of saturating, then tune on outcome
   quality.
3. **Judgment that is graded.** Ego proposals presented in order of how well
   that kind of proposal has actually turned out.
4. **Six measurable markers** that say whether the architecture is working.

And one prerequisite: **a software factory by a strict definition** (section
3, "Prerequisite"). V4's own items are built by that factory, so it has to
work as a standing process first.

V4 does not add new principles. It makes the existing ones work together.

### What V4 is not

- **Not multi-agent.** Coordination between Genesis instances (shared intent
  summaries and leases so only one instance acts on a shared item) is a V3.x
  item built on the existing A2A peer layer, which already handles identity,
  credentials, transport and privacy between owners. V4 is single-install.
- **Not self-modification.** L5-L7 autonomy and source-code self-evolution are
  V5.
- **Not identity evolution.** SOUL.md changes stay user-initiated.
- **Not these earlier V4 candidates**, retired by ruling on 2026-12-06:
  meta-prompting and DSPy prompt optimization, the MANAGER/DIRECTOR strategic
  roles (their questions fold into the two existing egos), and the
  research-driven capability set (largely superseded by Claude Code's own tool
  search, capability modules and MCP).

---

## 2. Global Workspace Theory: the unifying framework

### The cognitive science

Global Workspace Theory (Baars, 1988) models how coherent behaviour emerges
from specialised, parallel processes. Many specialised modules run at once,
but experience is unified. GWT proposes that integration happens through a
**broadcast mechanism**: modules compete for access to a shared workspace of
limited capacity, and the winners are broadcast to every module.

The key properties:

- **Competition, not consensus.** The workspace has limited capacity. Strong
  signals win; weak signals wait. This stops the system attending to
  everything at once.
- **Broadcast, not polling.** What wins is pushed to every module. Modules do
  not have to check whether something important happened; they are told.
- **Capacity limitation.** The workspace holds a small number of items. A
  workspace that holds everything prioritises nothing.

### The LIDA cycle

The LIDA architecture (Franklin et al.) turns GWT into an eight-step cycle:

```
SENSE -> PERCEIVE -> ATTEND -> BROADCAST -> PROPOSE -> SELECT -> ACT -> LEARN
```

| Step | Function | Cost model |
|------|----------|------------|
| **SENSE** | Collect raw signals | Programmatic, free |
| **PERCEIVE** | Interpret signals, flag patterns and anomalies | Cheap LLM |
| **ATTEND** | Run the salience competition for the workspace | Cheap LLM |
| **BROADCAST** | Push workspace contents to every module | Programmatic, free |
| **PROPOSE** | Modules submit action proposals | Parallel cheap LLMs |
| **SELECT** | Evaluate proposals, resolve conflicts, decide | Capable LLM plus owner approval |
| **ACT** | Execute approved actions | Variable |
| **LEARN** | Track outcomes, update weights, calibrate | Existing loop |

### Mapping LIDA to Genesis

Most of the cycle already exists in V3 under other names. The gap is the
coordination between the steps.

```
SENSE     -> Awareness loop signal collectors                 (exists)
PERCEIVE  -> Micro/Light reflection                           (exists)
ATTEND    -> Ego focus selection, extended to write the
             workspace                                         (W1, W2)
BROADCAST -> Session-start injection (foreground and
             dispatched), extended with the workspace;
             subsystems read it                                (W3)
PROPOSE   -> Ego proposals, extended so surplus, reflection
             and outreach propose instead of acting            (W4)
SELECT    -> Owner approval, ordered by calibration            (W5)
ACT       -> Claude Code dispatch, outreach pipeline          (exists; W4 routes it through SELECT)
LEARN     -> Self-learning loop, fed by Claude Code sessions
             and a grading lane for attention decisions        (F1, A1-A4)
```

### The workspace state

The workspace state is what Genesis is attending to right now:

```
Workspace
+-- Focus items (3-7 active, ranked by salience)
|   +-- source signal, salience, entry time, expiry
|   +-- rationale: why this entered the workspace
|
+-- Active decisions (what SELECT decided and why)
|   +-- action, rationale, confidence
|   +-- expected outcome (graded later)
|
+-- Pending proposals (awaiting SELECT)
|   +-- source module, action type, content, urgency
|
+-- Open questions (carried forward)
|
+-- State flags (health, budget, active blockers)
```

Design decisions:

- **Capacity-limited.** At most 7 focus items. A new winner evicts the
  lowest-salience entry. This forces real competition.
- **Expiry-based eviction.** A focus item expires if it is not renewed within a
  set number of cycles, so the workspace cannot become a stale todo list.
- **Decisions carry rationale.** The next cycle reads "I decided X because Y",
  which gives continuity of intent across cycles.
- **Dual format.** Backed by database tables for querying and measurement,
  rendered as structured markdown for injection into sessions.

### Cycle cadence

- **SENSE and PERCEIVE** run on the existing 5-minute awareness tick.
- **ATTEND** runs on each ego cycle, on the ego's adaptive cadence (which
  already backs off when idle), and at once on a high-urgency signal. It writes
  the workspace.
- **BROADCAST** delivers the most recently written workspace: to every session
  at its start, and to subsystems when they next act.
- **PROPOSE through ACT** run only when proposals exist. No proposals means no
  action and no wasted compute.

### Foreground conversation

When the owner opens a conversation, that session has full decision authority
for its duration. Owner actions bypass the proposal cycle: user sovereignty is
absolute. The session still receives the workspace, so it knows what Genesis is
focused on and what has been decided.

### Degraded mode

If the ego or its model provider is unavailable, the cycle degrades:

- SENSE and PERCEIVE continue, and the last workspace keeps being broadcast;
  expiry keeps it from going stale indefinitely.
- ATTEND and PROPOSE through ACT pause: no autonomous action is taken.
- LEARN continues: outcomes of already-approved actions are still tracked.

A system that cannot make coherent decisions should not make incoherent ones.

---

## 3. The V4 items

Each item is tracked under the V4 tracking issue. Dependencies are stated per
item. Every workspace (W) and adaptation (A) item ships in shadow
first, on a validation install, with shadows running in parallel; each goes
live only on the owner's approval.

### Prerequisite: a software factory, by a strict definition

A software factory is a repeatable production system that turns incoming work
into deployed, verified software, with agents doing the work at each stage and
humans keeping intent and the approval gates. The definition used here is drawn
from how vendors and practitioners used the term in 2026, and is distinct from
the earlier process sense (the Japanese software factories of the 1970s and
1980s) and the 2000s tooling sense. It has twelve parts:

1. **Intake:** work arrives from the owner and from the system itself (defects,
   stranded work), each item with a stated problem and acceptance.
2. **Spec:** each change is shaped into a document a build is checked against.
3. **Plan:** each build has an approved plan.
4. **Build:** agents build in isolation from the main line.
5. **Verification the builder cannot game:** tests plus checks the builder never
   sees (holdout scenarios).
6. **Independent review:** a reviewer that is not the builder, and not the same
   model.
7. **Gated merge:** a merge only when every check and review passes.
8. **Deploy:** the merged change reaches the running system through a locked,
   reversible path.
9. **Post-deploy verification:** the change is checked in the running system,
   not only in CI.
10. **Defect feedback:** what escapes becomes new intake automatically.
11. **Records and metrics:** every stage leaves a record, and the factory
    measures itself (lead time, the rate of defects that escape).
12. **A defined human role:** the owner sets intent and approves at stated
    points, and nowhere else is a person required to move work along.

Genesis has most stages in some form (spec, build and review sessions, a
cross-model review gate, a merge gate, holdout scenarios, post-merge
verification obligations); defect intake ships off and no factory metric is
computed yet. What it lacks above all is the standing process: a person
still starts most sessions and walks work between stages. The gaps, each
tracked: a defect detector that feeds intake (#1741, with #4731, #4732 and
#1988), the work board with write-back and plan approval (#4400, #5033, #5124,
#5125), standing sessions with keepalive for building, closing and validating
(#3618), holdout scenarios bound to the spec a change was built from (#5034),
a deny on merges started by background sessions (#1672), deploy after merge
(#5414), and factory metrics (#5415).

### Foundations

**F1. Learning from Claude Code sessions.** The triage, outcome and attribution
pipeline runs on work Genesis's own runtime hosts (channel conversations such
as Telegram and the dashboard, and its own triage paths), not on terminal
Claude Code sessions, where most of the work happens (#4713). Every adaptive
item below would be starved of data. Done when Claude Code sessions produce
triage outcomes the A items can consume.

**F2. Drive weights that settle instead of saturating (#5382).** Today each
outcome adds a fixed step with no pull back toward a baseline, so the weights
walk to their bounds. Done as #5382's acceptance states: weights stay inside
their bounds under a realistic outcome mix and drift back when evidence stops.
Marker 6 depends on it.

### The workspace

**W1. The workspace object.** The persistent, capacity-limited set of focus
items described in section 2. Today the ego picks one focus per cycle from a
signal queue.

**W2. Attend.** Each ego cycle writes and updates the workspace instead of a
one-shot focus. Needs W1.

**W3. Broadcast.** A workspace section in the session-start injection, in both
of its forms: essential knowledge for foreground sessions and the
cognitive-state block for dispatched ones. The subsystems that act (surplus,
reflection, outreach) read the workspace before acting. Needs W1.

**W4. One propose path.** Surplus, reflection and outreach stop initiating
actions and submit proposals to the ego's propose step. Needs W1.

What gets retired: reflections and surplus delivering findings directly, and
any subsystem deciding on its own to reach the owner. What gets reframed: deep
reflection and surplus become PROPOSE sources.

Expanded outreach lands here, as proposal producers rather than senders:

| Category | Source | Example |
|----------|--------|---------|
| **Finding** | Recon plus a salience threshold | "A new framework relevant to your project" |
| **Insight** | Pattern detection in reflection | "You have built three similar pipelines; template?" |
| **Opportunity** | User model plus new information plus capabilities | "Given your skills and goals, an idea worth your time" |

The `outreach_history` category set already accepts `finding`, `insight` and
`opportunity`; the outreach code's own category list does not yet. Volume grows
only on evidence: before a category sends more, its engagement data has to
support it, and a sustained drop in engagement steps it back down, with the
reason announced.

**W5. Calibrated select.** Owner approval stays the select step. The
arbitration discount (`config/ws2_ledger.yaml`, `arbitration: shadow`) moves to
enforce. It reads the graded track record of each proposal's class
(`calibration_cells`, domain `ego.<action_type>`, shared by both egos), and
under enforce it orders the proposals you see by calibrated confidence. It
never suppresses one.

### Adaptation

**A1. A grading lane for attention decisions.** Grade whether a
signal-triggered reflection or focus was worth it: after each deep or strategic
reflection, classify its output as actionable (its observations were later
used) or noise, and credit or debit each signal that contributed. The same
question applies to a workspace focus item: was it acted on, and did the action
turn out well? This is the data source the learned-settings trigger waits for.
Needs F1.

**A2. Signal weights adapt.** The deferred trigger of the learned-settings
registry (`ledger/learned_knobs.py`, #1595) fires on A1's grades. The registry
already bounds every change to at most 5% of baseline per step and 20% in
total, and writes through a ledger that can roll it back.

**A3. Drives adapt on outcome quality.** Needs F2 and A1. The design intent
(the earlier "Loop 9"): periodically compute, per drive, what fraction of
drive-aligned actions turned out well, and move the weight accordingly, more
slowly than signal weights because drives are more fundamental, with one
writer only. Whether this runs through the learned-settings registry is the
design question for its issue: the registry would mean adding a fourth knob
group, narrowing drives to 20% of a baseline instead of today's 0.10-0.50
bounds (with a decision on what the baseline is, since live weights may already
sit far from their initial values), and routing each change through an
owner-approved proposal (#1595) instead of per-outcome updates.

**A4. Procedural confidence decay.** Procedure confidence today is
Laplace-smoothed success and failure counts with no time dimension, so a
procedure that worked six months ago and has not been used since keeps its
confidence forever. A4 adds exponential time decay, computed at query time as a
pure function of base confidence, last use and now (no batch job):

```
decayed_confidence = max(floor, base_confidence * decay_rate ^ weeks_since_use)
```

With a decay rate of 0.95 a week and a floor of 0.1, a procedure starting at
0.80 is at about 0.65 after 4 weeks unused, 0.43 after 12, 0.21 after 26 and at
the floor after a year. Use resets the clock; a failed use still lowers base
confidence through the counts. The floor keeps every procedure revivable.

Decay is maturity-gated: on a young install (under roughly 50 procedures) it is
off or very slow, because a system has to accumulate knowledge before it can
afford to forget. What counts as "use" is a decision for its issue: today
`last_used` moves on every retrieval, not only on an outcome (#3925), which
would make decay rarely bite.

### Measurement: the acceptance test

**M. The six markers**, computed, stored and charted on the dashboard:

1. **Global availability:** more than 50% of sessions reference the current
   focus. Needs W3.
2. **Functional concurrency:** more than 2 subsystems active at once.
3. **Coordinated selection:** more than 40% of workspace entries acted on before
   they expire. Needs W1 and W4.
4. **Capacity limitation:** the workspace stays within 3-7 focus items. Too many
   means loose competition; too few means over-aggressive filtering. Needs W1.
5. **Persistence with controlled update:** turnover of 20-40% per cycle. Below
   20% is stale; above 40% is thrashing. Needs W1.
6. **Goal-modulated arbitration:** a positive correlation (above 0.2) between
   drive weights and the category mix of workspace entries. Needs F2.

These are diagnostic criteria, not aspirations: they say whether the
architecture is working.

### Definition of done

V4 is done when the software factory meets the twelve-part definition above,
W1-W5 and A1-A4 are live, and all six markers hold their target bands on the
validation install.

---

## 4. Shadow mode

Every W and A item runs in shadow before it takes over:

1. The new behaviour runs alongside the existing one.
2. Both produce outputs; only the existing behaviour is acted on.
3. The outputs are compared: is the new one equal or better?
4. The owner reviews the comparison and approves the cutover.

Shadows run in parallel on a validation install whose ego, triage and
calibration loops are active, so the markers have real data. Shadow mode is a
quality gate, not a schedule.

---

## 5. Groundwork already in place

### Schema

- `signal_weights` has `last_adapted_at` and `adaptation_notes` columns, unused
  until A2.
- `drive_weights` stores bounded weights (0.10-0.50).
- `depth_thresholds` stores each reflection depth's threshold with a time floor
  and a rate ceiling.
- `autonomy_state` accepts levels 1-7; V3 caps at L4 in code, not in the schema.
- `outreach_history.category` already accepts `finding`, `insight`,
  `opportunity` and `digest`.

### Subsystems

- **The learned-settings registry** (`ledger/learned_knobs.py`): a closed set of
  three knob groups (signal weights, depth thresholds, the memory activation
  blend), a bounds validator (at most 5% of baseline per step, 20% in total),
  a ledgered write path that can be rolled back, and a startup applier. Its
  trigger is deferred (#1595).
- **The prediction ledger and calibration cells**: falsifiable predictions,
  graded mechanically, Brier-scored. The calibration cells for each ego
  proposal class (`ego.<action_type>`) feed the arbitration discount (shadow).
- **The ego loop**: signal queue, focus selection, context assembly, proposals
  with owner approval, adaptive cadence.
- **The session-start injection**: essential knowledge for foreground
  sessions, a cognitive-state block for dispatched ones. The broadcast channel
  W3 extends.
- **Procedural memory**: Laplace-smoothed confidence, tiers, quarantine, and
  last-use tracking that A4 builds on.

### Tagged groundwork in code

`GROUNDWORK(<id>)` tags mark infrastructure built for later features. Tags
relevant to V4 include `v4-surplus-tasks`, `v4-parallel-dispatch` and
`v4-rate-tracking`. Tags are protected: they are removed only when the feature
they support is live.

---

## 6. Resilience and failure modes

### Ego and workspace failure

- **ATTEND failure:** skip to the next tick. The previous workspace stays valid;
  expiry-based eviction means a missed cycle leaves it slightly stale, not
  corrupted.
- **SELECT failure:** proposals stay queued for the next cycle.
- **Provider down:** the cycle degrades to perception and broadcast only (see
  "Degraded mode").

### Proposal queue

- The queue is bounded. Today the ego caps pending proposals (15 by default,
  `max_pending_proposals`) and tables the oldest unranked ones on overflow,
  sparing anything under 24 hours old. When W4 routes surplus, reflection and
  outreach into the same queue, the cap and its eviction order need revisiting.
- A proposal that is never selected should leave the queue rather than wait
  forever, and a run of such expiries flags a cadence mismatch.

### Integration with existing resilience

The cycle sits on V3's resilience layer: the composite state machine, the
deferred-work queue, circuit breakers and dead-letter recovery. Perception
continues, action pauses, learning persists.

---

## 7. Earlier design notes

Two design sections from the March and April 2026 versions of this document
have since been built or overtaken:

- **Fire alarm taxonomy (what wakes the pilot)** was implemented as the
  Sentinel, Genesis's container-side guardian (`src/genesis/sentinel/`).
- **Ego context redesign (pilot, not dashboard)** was partly implemented and
  then carried forward by the ego's later work. The current state of the ego,
  Sentinel and Guardian is recorded in
  [`CURRENT.md`](CURRENT.md), the living subsystem map.

---

## 8. References

### Genesis

- [`README.md`](../../README.md), "Where it's headed": the public statement of
  the roadmap this document details.
- [`CURRENT.md`](CURRENT.md): what each subsystem is for and how mature it is.
- [`genesis-v5-architecture.md`](genesis-v5-architecture.md): what follows V4.
- [`genesis-v3-vision.md`](genesis-v3-vision.md): core philosophy, the four
  drives, the identity model.
- [`genesis-v3-autonomous-behavior-design.md`](genesis-v3-autonomous-behavior-design.md):
  the primary V3 design and loop taxonomy.

### Research

- Baars, B.J. (1988). *A Cognitive Theory of Consciousness.* Cambridge
  University Press.
- Franklin, S. et al. *LIDA: A Systems-level Architecture for Cognition,
  Emotion, and Learning.*
- Ye et al. (2025). CogniPair: a computational GWT implementation for LLM
  agents.
- *Evaluating GWT Markers in LLM Systems* (2026). Preprints.org.
- Lambert, N. "Lossy Self-Improvement." Interconnects AI (2026).
