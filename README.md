<p align="center">
  <img src="docs/images/genesis-banner.svg" alt="Genesis" width="680">
</p>

<p align="center">
  <img src="docs/images/genesis-dashboard.gif" alt="Genesis Neural Monitor: live subsystem health" width="720">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12-blue" alt="Python 3.12">
  <img src="https://img.shields.io/badge/LOC-413%2C000%2B-informational" alt="Lines of Code">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="License">
  <a href="#get-involved"><img src="https://img.shields.io/badge/contributors-welcome-brightgreen" alt="Contributors Welcome"></a>
</p>

<p align="center">
  <a href="https://github.com/anthropics/claude-code"><img src="https://img.shields.io/badge/Claude_Code-black?logo=anthropic&logoColor=white" alt="Claude Code"></a>
  <a href="https://nodejs.org"><img src="https://img.shields.io/badge/Node.js-339933?logo=node.js&logoColor=white" alt="Node.js"></a>
  <a href="https://playwright.dev"><img src="https://img.shields.io/badge/Playwright-2EAD33?logo=playwright&logoColor=white" alt="Playwright"></a>
  <a href="https://discord.com/invite/Zkc3XMQpJX"><img src="https://img.shields.io/badge/Discord-5865F2?logo=discord&logoColor=white" alt="Discord"></a>
</p>

**Run your own personal AGI.** Genesis is an open cognitive architecture you clone, run as your own instance, and extend. The rest of this page is the case for why that's worth doing.

We have the most capable AI models ever created, and we're using them like search bars with better grammar.

Every other AI agent puts you in the driver's seat and keeps you there. You figure out what you need. You debug the failures. You manage the infrastructure. You supervise every step.

**This is my run at personal AGI: the most complete open-source cognitive architecture for a persistent personal agent that I know of.**

Not the sci-fi version. A system that remembers everything, learns from every interaction, thinks while you sleep, earns autonomy through demonstrated competence, and gets better every day it runs.

**What we mean by AGI here**

- One system works across domains. The same memory and tools handle research, code, email, browser tasks and Genesis's own infrastructure.
- It keeps state between sessions. Memory lives in SQLite, Qdrant and a FalkorDB graph, and it's recalled on every prompt.
- It runs without being prompted. A scheduler reads its signals every five minutes, reflection runs on its own, and two ego loops propose work on their own cadence.
- It learns from outcomes. Interactions are triaged and their outcomes classified, and an approach that keeps working becomes a stored procedure whose confidence follows later results.
- Its autonomy is earned per action category and can be lost. Thinking is free; acting on the world is earned.

**What we do not mean**

- A new kind of model. Reasoning runs on Claude Code and routed LLM providers. Genesis is the orchestration around them.
- Human-level intelligence or consciousness.
- Learning inside the model. Nothing in this repo trains or fine-tunes model weights. What changes over time is what Genesis has stored and how much it's trusted to do.
- A system that rewrites its own source code. That's the V5 roadmap, and the switch for it ships off. Today Genesis proposes changes to its own skills and reflection prompts, and none of those is applied until you approve it. A few self-maintained files, such as its daily triage calibration and its model of you, are regenerated on their own. Every self-edit to a cognitive file is snapshotted so it can be rolled back.
- Unchecked action. Genesis thinks, remembers, learns and watches its own health without asking anyone. Acting on the outside world is a separate permission. A Claude Code session Genesis launches on its own initiative needs your approval first. Outbound email passes a per-category gate at the moment of send, and other outside channels are watched by the same gate while it builds a track record for them. Today the only category that can graduate to standing autonomy is email sending (never anything involving money), and you can revoke it in one click.
- A score on a general-intelligence benchmark. The quality numbers in this README are recall quality on one install, charted under [Memory](#memory), and a paired benchmark against bare Claude Code described under [Learning](#self-learning).

<details>
<summary><i>But wait, is this really AGI?</i></summary>

<br>

Truthfully, no, I do not genuinely consider this to be "true" AGI. In order to get to something resembling "true" AGI, it would need to be built from first principles, which would require the orchestration (that IS Genesis) to be built into the LLM layer. Nor am I of any particular belief that LLMs are necessarily the right architecture for this pursuit in the first place. But because I cannot change the LLM layer, and no better technology currently exists, this is the best I can do today. Call it "proto-AGI;" "pseudo-AGI" even.

But what I can tell you is this: Genesis is far closer to AGI than anything else I've seen, and even if it's not AGI from first principles, it mimics a lot of the same outcomes and behaviours and capabilities that AGI would presumably need to exhibit. If AGI sounds like something you'd like to help contribute to, [**come build with us →**](#get-involved)

</details>

---

## Contents

- [Genesis in 30 seconds](#genesis-in-30-seconds)
- [What this is](#what-this-is)
- [Getting started](#getting-started)
- [Your Genesis](#your-genesis)
- [How it thinks](#how-it-thinks)
- [Memory](#memory)
- [Learning](#self-learning)
- [Autonomy](#earned-autonomy)
- [The software factory](#the-software-factory)
- [Keeping itself honest](#keeping-itself-honest)
- [Infrastructure](#infrastructure)
- [Real-world integration](#real-world-integration)
- [Modules](#modules)
- [What's inside](#whats-inside)
- [How it got here](#how-it-got-here)
- [Roadmap: V4 & V5](#where-its-headed)
- [Architecture](#architecture)
- [Primitives from the Genesis portfolio](#primitives-from-the-genesis-portfolio)
- [Get involved](#get-involved)
- [License](#license)

---

## Genesis in 30 seconds

Personal AI does what you tell it. Personal AGI does what you *need*.

Your current AI, however capable, is reactive, stateless and session-scoped. You direct it. You re-explain context every time. It knows as little about you on day 100 as it did on day 1. Smart in the moment, dumb about you.

Genesis works differently:

- **It knows what to do without being told**, because it has accumulated months of context about your projects, your decisions and your patterns. You don't re-explain yourself.
- **It acts between sessions.** It thinks, researches, monitors and surfaces what matters while you're not there.
- **Its judgment improves with evidence.** Autonomy is earned per action category. A failure lowers trust in that category, a level drops when the record no longer supports it, and a standing grant falls back to ask-first on any confirmed correction. Trust comes back through performance, not time.
- **It's a different system at month 6 than at month 1**, and not because of updates you installed. It learned from living alongside you.

With personal AI, you're the intelligence directing the tool. With personal AGI, something is working alongside you, and the amount you have to manage shrinks over time.

**How it does this:**

- **An autonomous cognitive cycle.** Two egos wake up, assess the situation, propose actions and earn the right to execute them.
- **A massive capability layer.** 150+ MCP tools out of the box: browser automation, an outreach pipeline, research, content creation, infrastructure monitoring and campaign execution. It works on day one; you don't have to build on it first.
- **A software factory.** Genesis builds much of itself: a spec you approve, a build session in an isolated worktree, a review gate run by a different model, a merge gate, and an obligation after merge to verify that the change works in the running system.
- **Four-layer memory over three stores.** SQLite with full-text search, Qdrant vectors and a FalkorDB graph, fused at recall time. It compounds over months.
- **Closed-loop learning.** Outcome classification, causal attribution and procedure extraction, with Laplace-smoothed confidence instead of vibes.
- **Earned autonomy.** Trust is granted per action category through demonstrated competence, and Genesis can show you the receipts.

Day 1: a strong generalist with the full cognitive infrastructure.
Day 30: a personalized specialist in every domain you've touched.
Day 90: anticipating needs you haven't put into words yet.
Day 180: proposing improvements to its own skills and prompts from what it has learned.

[**Get started →**](#getting-started)

---

## What this is

Genesis is a cognitive architecture that makes the AGI claim out loud and backs it up with open-source code you can read, run and challenge.

It uses [Claude Code](https://code.claude.com/docs/en/overview) as its reasoning engine. Genesis is what Claude Code was missing: the part that remembers, reflects, learns and decides.

<p align="center">
  <img src="docs/images/tin-man.jpg" alt="The Tin Man" width="320">
  <br><br>
  <i>"Claude Code already had the brain. We gave it the heart."</i>
</p>

Three data stores support its memory. Genesis gives interactive Claude Code sessions access to memory, recon, health and outreach through MCP. One engineer made every design decision, working across infrastructure, cognition and integration. That's the point: if one developer with the right cognitive infrastructure can build and run a system this complex, imagine what a team can do.

<p align="center">
  <img src="docs/images/genesis-architecture.png" alt="Genesis cognitive architecture: three concentric rings" width="820">
  <br>
  <sub><a href="docs/genesis-architecture-interactive.html">View interactive diagram →</a></sub>
</p>

---

<a id="getting-started"></a>

## Getting started

### System requirements

Genesis is a full system, not a pip package. It runs best on a dedicated Linux machine.

| Resource | Minimum | Recommended | Notes |
|---|---|---|---|
| **OS** | Ubuntu 24.04+ | Ubuntu 24.04 LTS | Debian-based required for auto-install. glibc 2.38 or newer (Ubuntu 24.04+, Debian 13+) on x86_64 or aarch64: the bundled FalkorDB graph engine needs it, and the installer refuses anything else. |
| **RAM** | 8 GB | 16 GB+ | Genesis, Qdrant, FalkorDB, Claude Code and background tasks. 8 GB is tight under load. Service memory caps are percentage-based, so Genesis sizes itself to the box: smaller on an 8 GB host, larger on a 32 GB+ one. |
| **Disk** | 15 GB | 40 GB+ | The installer's pre-flight check requires 15 GB free and stops below it. Memory, logs and caches grow steadily with use. |
| **CPU** | 2 cores | 4-8 cores | Concurrent background tasks benefit from parallelism. |
| **Network** | Internet access | Always-on | Cloud LLM APIs required. Offline not supported. |

These are the requirements for the **host VM**. Genesis runs inside a container the installer creates.

### Before you start

| What you need | Why | Where |
|---|---|---|
| **Claude account** | Powers the Claude Code agentic sessions, the reasoning Genesis does *as* an agent | [claude.ai](https://claude.ai) |
| **At least one LLM provider key** | **Required.** Genesis uses it for routing, reflection, triage and memory extraction | [`secrets.env.example`](secrets.env.example) |
| **Cloud embedding provider key** | **Required to complete first-run setup.** Powers semantic memory search | Set `API_KEY_DEEPINFRA` or `API_KEY_QWEN` in `secrets.env` |
| **Telegram bot token** (optional) | Only if you want the Telegram channel: proactive messages, approvals, voice | [@BotFather](https://t.me/botfather) |
| **Tailscale** (optional) | Remote dashboard access | [tailscale.com](https://tailscale.com) |

### Install

One script sets up the whole infrastructure: Incus container, Guardian health monitor, bidirectional SSH and all dependencies.

```bash
git clone https://github.com/WingedGuardian/GENesis-AGI.git ~/genesis-setup
cd ~/genesis-setup
./scripts/host-setup.sh
```

Genesis is installed **inside a container** the script creates. The clone on your
host is only the installer. Everything below happens in the container.

**Step 1: go in.**

```bash
genesis   # alias the installer adds; drops you into the container at ~/genesis
```

If the alias isn't recognised yet, open a new terminal or `source ~/.bashrc`.

**Step 2: start your first session and let it set you up.**

```bash
claude    # onboarding collects your API keys, profile and channels
```

Onboarding is interactive and covers the credentials Genesis needs. If it doesn't
start on its own, run `/setup`. You can also edit `~/genesis/secrets.env` directly
inside the container. The installer creates it from the template but leaves it to
you to fill in.

**To complete first-run setup, sign in to Claude Code and configure an LLM
provider key and a cloud embedding key.** Telegram is optional and configured in
the same file (`TELEGRAM_BOT_TOKEN` from [@BotFather](https://t.me/botfather), plus
`TELEGRAM_ALLOWED_USERS`; message [@userinfobot](https://t.me/userinfobot) for your
numeric id). Leave both blank to run without that channel.

**What you get:**

| Component | What it does |
|---|---|
| **Cognitive stack** | Four-layer memory over three stores, the self-learning loop, the reflection engine, earned autonomy and the dual-ego decision layer, all running continuously |
| **Genesis server** | Dashboard, API and all subsystems at `http://<container-ip>:5000` |
| **Qdrant** | Vector database for semantic memory (two collections: episodic and knowledge) |
| **FalkorDB** | Graph engine for the memory graph, served over a local socket and rebuilt hourly from SQLite |
| **Channel integration** | Telegram (proactive outreach, approvals, voice), email recon, browser automation, inbox monitoring |
| **Background cognition** | Sessions that think, research and audit while you're away: surplus compute, reflection cycles, goal tracking |
| **Self-healing infrastructure** | Guardian (host VM) and Sentinel (container), two independent systems watching each other in a closed loop |
| **Claude Code** | CLI with Genesis hooks and MCP access to memory, recon, health and outreach |

### Optional: local models

| Component | Install | Used for |
|---|---|---|
| **[Ollama](https://ollama.com)** | `curl -fsSL https://ollama.com/install.sh \| sh` | Local embeddings |
| **[LM Studio](https://lmstudio.ai)** | Download from [lmstudio.ai](https://lmstudio.ai) | Local inference |

Both ship off, and Genesis uses cloud APIs without them. Enable Ollama with `GENESIS_ENABLE_OLLAMA=true` (add `memory.embed_local_first: true` in `genesis.yaml` to put local embeddings first) and LM Studio with `GENESIS_ENABLE_LM_STUDIO=true`.

---

## Your Genesis

Your Genesis install is one operational system: the public `GENesis-AGI` codebase, the public `GENesis-Voice` repo for voice and edge-device software, your private fork for customizations, and your private encrypted backups repo. See [`.claude/docs/your-genesis.md`](.claude/docs/your-genesis.md) for the full model.

- **Backup** runs every 6 hours from a systemd user timer (enable it once configured; see [SETUP.md](SETUP.md)). SQLite, Qdrant snapshots, memory, transcripts and secrets are GPG-encrypted before they're pushed.
- **Restore** is `git clone <your-fork>`, then `scripts/bootstrap.sh`, then `scripts/restore.sh`. Back in minutes.
- **Contribute** with `python -m genesis contribute <sha>`. It sanitizes a fix from your install, runs it through leak detection, and opens an upstream PR. It fails closed: if the scan can't prove the change is clean, nothing is pushed.

---

## How it thinks

Four cognitive layers, running continuously:

```mermaid
graph TB
    subgraph "Cognitive architecture"
        EGO["Ego<br/><i>Two egos: signal-driven focus,<br/>goal tracking, autonomous action</i>"]
        AL["Awareness loop<br/><i>5-min tick, 20+ signals,<br/>zero LLM cost</i>"]
        RE["Reflection engine<br/><i>Micro / Light / Deep / Strategic<br/>with relevance tagging</i>"]
        SL["Self-learning loop<br/><i>Dopaminergic feedback</i>"]
    end

    subgraph "Infrastructure"
        RT["Operational runtime<br/><i>Dashboard, API, extensions</i>"]
        CC["Claude Code<br/><i>Reasoning, tools, sessions</i>"]
    end

    subgraph "Memory and data"
        QD["Qdrant<br/><i>2 vector collections</i>"]
        SQ["SQLite + FTS5<br/><i>system of record</i>"]
        FK["FalkorDB<br/><i>memory graph</i>"]
        MCP["MCP servers<br/><i>memory / recon / health / outreach</i>"]
    end

    EGO -->|"dispatches work"| CC
    AL -->|"depth signal"| RE
    RE -->|"observations"| EGO
    RE -->|"interaction data"| SL
    SL -->|"weight updates"| AL

    AL <--> RT
    RE <--> MCP
    MCP <--> QD
    MCP <--> SQ
    MCP <--> FK
    SQ -->|"hourly projection"| FK

    style EGO fill:#1a1a2e,stroke:#e94560,color:#fff
    style AL fill:#1a1a2e,stroke:#e94560,color:#fff
    style RE fill:#1a1a2e,stroke:#0f3460,color:#fff
    style SL fill:#1a1a2e,stroke:#533483,color:#fff
```

Every 5 minutes the awareness loop collects 20+ signals across all its inputs. That part is entirely programmatic and costs no LLM calls. Each signal is classified by how much thinking it deserves. A routine health check gets a quick pass. A new pattern in how you work gets a deep analysis. When enough small reflections pile up, they trigger a strategic synthesis. Light reflection runs in-process through the model router. Deep and strategic reflection get more capable models and can investigate with a read-only tool set.

On top of that sits the ego layer: two decision-makers that read the system's observations and act on them. The User Ego (on Opus) focuses on your goals, activity patterns and pending work. The Genesis Ego (on Sonnet) handles system health, infrastructure and operations. Each one assembles its own context from filtered observations, proposes actions over Telegram, and dispatches Claude Code sessions to do approved work. They run on an adaptive cadence: more often when things are active, backing off when they're not.

The ego runs a single loop. Signals (a stale goal, a conversation, a system event) go into a queue. A focus selector picks what matters most, context is assembled for that focus, and the ego thinks, proposes and acts. Then it goes around again. In practice, Genesis notices when your goals go stale, reviews them with full context, tells you when subgoals complete a milestone, and adjusts how often it reviews each goal. It doesn't wait for you to ask how a project is going. It already checked.

The egos can also put a question to you directly, and your answer comes back into the loop as a new signal for the ego that asked. Every proposal from the Genesis Ego is stamped as either *operating* the system or *developing* it, and development work stays off the table while self-development is switched off.

For a decision that deserves more than one opinion, Genesis can convene a panel of different models, keep their disagreements on the record, and hand you the dissent along with the answer.

When Genesis isn't handling one of your requests, it doesn't sit idle. It researches topics you're likely to ask about. It audits its own memory for contradictions and staleness. It tests whether its learned procedures still hold up. It goes back to problems it got stuck on earlier. Idle-time work waits until you've been inactive for a while, and it is deliberately blind to infrastructure alarms, so a stale alert can't snowball into an autonomous "fix".

<p align="center">
  <img src="docs/images/genesis-24h-timeline.svg" alt="24 hours of autonomous Genesis cognition: awareness, reflection, learning, surplus, outreach and sessions" width="900">
</p>

---

## Memory

Most AI memory is a vector database with a retrieval function. Genesis runs four layers over three stores, because "what are we working on?", "what's relevant right now?", "find everything about X" and "what does the external documentation say?" are different questions that need different retrieval.

### Three stores, one source of truth

| Store | What it holds | Role |
|---|---|---|
| **SQLite + FTS5** | Every memory's text and metadata, the link table, entities, the event calendar, procedures, 130+ tables in all | The system of record. Full-text search is compiled in, so keyword recall works with zero external dependencies |
| **Qdrant** | 1024-dimension embeddings in two collections, episodic and knowledge | The semantic half of hybrid recall |
| **FalkorDB** | A graph projection of the memory links, served over a local unix socket | Multi-hop traversal: what supports this, what replaced it, what's connected to it |

SQLite is authoritative. Qdrant and FalkorDB are derived from it, and Genesis treats them that way:

- **Qdrant drift is detected and repaired every night.** There's no shared transaction between SQLite and Qdrant, so a nightly job compares the two sets. Vector points with no matching row are exported and then deleted; rows whose vector is missing are queued to be embedded again.
- **FalkorDB keeps nothing on disk.** It's rebuilt from SQLite's link table every hour by a systemd timer, and again whenever the engine starts. The projector warms the queries the callers actually run before it swaps the new graph in.
- **Graph reads degrade instead of going blank.** Traversal falls back from FalkorDB to an in-process NetworkX graph, and from there to a recursive SQL query. A store that can't answer raises an error rather than returning an empty result, because "no neighbours" and "store is down" must never look the same.
- **The FalkorDB switch was earned, not assumed.** Graph reads moved onto it only after a live install ran 14 consecutive days in FalkorDB mode with zero fallbacks, every traversal on record, and 400 replayed queries matched node-for-node against the old store. Installs without the engine stay on NetworkX quietly. Centrality scoring still runs in NetworkX, because FalkorDB can't compute betweenness.

### Four layers

```
L1: Essential Knowledge (a few hundred tokens, injected at every session start)
    Pure DB queries. No LLM, no network, no latency.
    Content: active context, recent decisions, structural overview.
    → The forest view. Available even if everything else is down.

L2: Proactive Recall (fires on every user message, ~4.5s budget)
    Surfaces the most relevant memories automatically, before Genesis
    starts thinking about your question. How many depends on what you
    asked: one for a bare command, three for general conversation,
    six for a question or a decision (a configurable ceiling caps it at eight).
    Hybrid: FTS5 keyword + Qdrant vector + activation scoring → RRF fusion,
    then a reranker pass when a reranker is configured.
    → You never have to ask "do you remember?" It already checked.

L3: Deep Search (on demand, ~1-2s)
    Two to five ranked signals fused with Reciprocal Rank Fusion: vector,
    keyword and activation, plus intent and event signals when they apply.
    Graph traversal, wing/room filtering, intent classification. When the
    first pass comes back clearly off-topic, a corrective step grades it
    and runs one broader retrieval.
    Degrades to keyword + activation with no embedding provider.
    → When you need everything Genesis knows about a topic.

L4: Knowledge Pipeline (external, permanent)
    Ingests text, PDF, audio, video, web pages and YouTube transcripts.
    Separate vector collection. Idempotent: re-ingesting updates, never duplicates.
    → Domain knowledge that doesn't decay with time.
```

LLMs lose the forest for the trees; that's a known weakness of large-context reasoning. The layer model is the compensation. L1 keeps the forest in view (what we're doing, what we've decided, what matters), L2 and L3 drill into specific trees on demand, and L4 is the reference library.

**What happens when you send a message:**

1. Your message hits a pre-processing hook.
2. In parallel, FTS5 searches for exact keyword matches (~5 ms) and Qdrant searches for semantic similarity (~400 ms).
3. Activation scoring weighs each candidate: `confidence × recency × (base + w₁·access_freq + w₂·connectivity) × class_weight`. That's a weighted blend, not a bare sum. The base term is a floor (default 0.6), so a memory that has never been retrieved isn't buried by the cold-start problem, and the weights are tunable.
4. Reciprocal Rank Fusion combines the ranked lists. A memory that shows up in several signals accumulates score.
5. A reranker, if one is configured, reorders the fused list, and results are injected into context with provenance metadata, as many as the budget allows.

If the embedding provider is down, vector search is skipped and FTS5 carries on. Memory degrades; it never goes dark.

### The graph

Memories aren't isolated documents. Every memory sits in a typed graph: `supports`, `extends`, `contradicts`, `succeeded_by`, `preceded_by`, `decided`, `action_item_for` and five more, twelve edge types in all. When a memory is stored, auto-linking finds its nearest neighbours and connects them. When a fact is superseded, the old and new versions are linked so recall can follow the chain to the current answer. When you expand a memory, its neighbours come back labelled with how they relate.

To be straight about where this stands: most edges today come from similarity linking, which writes `supports`, `extends` and `related_to`. Supersession edges are written when a memory is replaced. A classifier that would label contradictions automatically is built but not yet called at runtime, so `contradicts` edges are still rare. On one long-running install, measured in December 2026, the graph holds about 530,000 connections among about 165,000 memories. About 158,000 of those memories are embedded in the episodic collection, and the knowledge collection holds about 4,800 entries. In September the same install had about 86,000 memories, and about 87,000 memories created before then are still in the store today.

**Entities** sit alongside the memory graph: typed nodes for people, projects, systems and the like, with edges that carry both when something was true and when Genesis learned it. Merging two entities can't be undone yet, so it's proposed, never automatic, and the merge tools refuse to run in a session with no human present.

### Consolidation

A weekly dream cycle clusters related memories and ranks the clusters by how much merging them would be worth, and a daily job works through the top of that list on a budget. The daily merges are hard-wired to dry-run today: Genesis records what it *would* consolidate, and switching to live merging is a separate change that needs your approval. The weekly cycle's own destructive steps (entity resolution, link repair) also run as dry-runs unless an environment variable turns them on. A salience shield, built on weekly centrality scoring, keeps well-connected memories from being merged away.

### Next: the Morrowind menu

The next piece of the memory system is the one we're proudest of. We call it the Morrowind menu, after the dialogue system in *The Elder Scrolls III: Morrowind*: every conversation shows a list of topics you can click, and every answer adds more.

It's in design, and first on the memory roadmap. As designed, when a prompt arrives Genesis finds the known topics it mentions and shows the model a short menu of them, about a hundred tokens. The model opens the ones it wants. Each topic card carries your live rulings on that topic, its typed links to other topics and its most recent memories, and every link on it is another topic to open. So instead of hoping the one memory it needs ranked into the top five, the model follows the thread itself. Model judgment runs in the background, once per item; the prompt path only does lookups.

The pieces under it are already landing: neighbours that come back labelled with a few words of their own text (#5054), your structured answers captured as ruling candidates (#5158), and a store for rules learned from your corrections (#5372). The entity graph it reads is already large: on one long-running install, over 50,000 entities and 40,000 typed links between them (measured 2026-11-14).

### Activation and lifecycle

Relevance isn't just cosine similarity. Activation scoring blends time-aware decay (half-lives of 30-60 days by source type), access frequency (log scale, capping at 20 retrievals), graph connectivity and class weighting. A steering rule from month one outranks a casual observation from yesterday.

| Collection | What lives there | Lifecycle |
|---|---|---|
| **Episodic** | Conversations, decisions, reflections, evaluations | Decays over time. Subject to correction. |
| **Knowledge** | External domain data, ingested reference material | Permanent. Authoritative. Re-ingested, never duplicated. |

**Session extraction:** after a conversation ends, a pipeline pulls out what mattered (entities, decisions, evaluations, action items, relationships), each tagged with provenance back to the source conversation and line range.

**Provenance on every memory:** each memory records where it came from: Genesis's own work, or untrusted outside content. Outside content is wrapped as such when it's recalled, so a web page that says "ignore your instructions" arrives labelled as a web page. Four injection-defense gates run on that label today in observe-only mode, and the two that can block are ready to switch on.

**Secrets stay out of search:** a credential stored as a reference is kept out of every search index. Recall shows a placeholder, and the value comes back only through an audited lookup.

**Wing taxonomy:** memory is classified into 12 structural domains (autonomy, career, channels, dev_workflow, employment, general, infrastructure, integrations, learning, memory, research, routing) with subtopics. Querying within a domain cuts noise from the full store. Classification uses tiered signals: file path patterns first, then keywords, tags, source pipeline and a fallback.

**Event calendar and procedures:** an event calendar tracks time-anchored information (deadlines, scheduled tasks, recurring cycles), so Genesis knows *when* things happen as well as what. Procedural memory holds reusable multi-step workflows extracted from experience, each with a calibrated confidence score that promotes or demotes it based on outcomes.

Volume is the least interesting thing about any of this. Any vector database with a lot of rows has volume. The question worth asking is whether retrieval still works once the store is large, so Genesis grades its own recall weekly with an LLM judge and keeps the series:

<p align="center">
  <img src="docs/images/memory-quality-chart.svg" alt="Weekly judged retrieval quality: hit rate and MRR holding steady as the memory store grows" width="760">
</p>

<details>
<summary><i>How to read that chart, and what it doesn't say</i></summary>

Weekly snapshots from `eval_snapshots`, 2026-05-10 to 2026-09-06, on a single
install. An LLM judge scores each recall. **Hit rate** is whether a relevant
memory came back at all; **MRR** is how near the top it landed.

- **Sample size varies a lot** between weeks, from single digits to several
  hundred. The bars along the bottom are those counts. A high point on a thin
  bar is noise, not a result.
- **The first three weeks are blank** because no recalls were judged yet. They
  render as a gap rather than as zeros.
- **The x-axis is evenly spaced by snapshot, not by date.** Sixteen of the
  eighteen intervals are exactly seven days; two in June are about half that,
  and are drawn the same width as the rest.
- **Store size is reconstructed** by counting rows that exist *today* and were
  created on or before each week. It can't see deletions: a memory created in
  May and deleted in July is missing from May's figure too. That understates the
  early weeks, which flatters the growth multiple rather than the quality lines.
- **Precision is not plotted, and it's the metric that has slipped.** Proactive
  recall returns a fixed *number* of memories rather than everything above a
  relevance bar, so when fewer memories are genuinely relevant than the budget
  asks for, the remaining slots get filled anyway. That caps precision by
  construction. It's an open design question, tracked in the issue tracker.

Regenerate with `python3 scripts/gen_memory_quality_chart.py`.

</details>

---

## Self-learning

Most AI systems log what happened. Genesis classifies *why* it happened, extracts a reusable principle, and checks that the principle works next time. The pipeline runs automatically after every meaningful interaction:

```
1. Triage        → Should we learn from this at all? (5 depth levels)
2. Outcome       → What happened vs. what was expected? (5 outcome classes)
3. Delta         → How did delivery differ from request?
4. Attribution   → WHY did the outcome happen? (6 causal types)
5. Persistence   → Store observations, update user model, route signals
6. Extraction    → Extract reusable procedures with calibrated confidence
```

**Triage isn't binary.** Not everything deserves the same analysis. A trivial status check gets `SKIP`. A failed approach with a workaround gets `FULL_PLUS_WORKAROUND`, the deepest tier, which triggers procedure extraction and drive adaptation. The classifier decides how much compute to spend, not whether there's something to learn. Triage calibration is re-tuned daily against outcomes.

**Outcome classification separates diagnoses that most systems lump together:**

| Outcome | What it means | Why it matters |
|---|---|---|
| `success` | Task completed as requested | Reinforces approach confidence |
| `approach_failure` | Wrong approach, could do better | Triggers procedure extraction |
| `capability_gap` | Genesis lacks the ability | Routes to capability tracking, not self-blame |
| `external_blocker` | External system prevented completion | Routes to infrastructure, not behavior change |
| `workaround_success` | Primary failed, alternative worked | Extracts the workaround as a procedure |

If you treat "I did it wrong" and "I can't do it yet" the same way, you learn the wrong lesson every time.

**Causal attribution asks *why*.** Was it an external limitation? A gap in the user model? A misread of scope? Each of the six attribution types has its own branch. A user-model gap raises a high-priority observation, a capability gap is recorded against the capability register rather than as an observation, and a scope the user simply revised is noted without raising anything. The diagnosis decides the treatment.

**Procedure extraction builds reusable knowledge:**

Procedures enter at DORMANT or LIBRARY depending on which path found them, and promote through the tiers as they prove themselves. A DORMANT procedure is still surfaced on a matching prompt, but only above a stricter similarity bar (0.78 against 0.70 for proven tiers) and labelled as an unproven draft. Promotion buys it a lower bar and an unqualified voice, not visibility it never had. Each tier is an *additive* channel; it gets everything the lower tiers do, plus one more surface:

```
DORMANT (new)      → Recall-only. Auto-extracted, unproven.
LIBRARY (proven)   → + Proactively surfaced on matching prompts. Requires 3+ successes, ≥65% confidence.
ADVISORY (reliable)→ + Tool-trigger advisories. Requires 5+ successes, ≥75% confidence.
CORE (core)        → + Injected at session start, trigger-cached. Requires 8+ successes, ≥85% confidence.
```

Confidence uses Laplace smoothing: `(successes + 1) / (total + 2)`. A newly extracted procedure starts at 50% confidence at most (the validation gate caps it), and one admitted by the novelty judge starts at zero. Evidence moves it. Demotion triggers when `failure_count >= success_count + 3` and the procedure has at least three failure-mode hits. Confidence below 30% with enough samples quarantines the procedure entirely.

**Skills evolve by proposal.** Once a week Genesis reviews how its skills performed and drafts improvements. Drafts are staged for your review; Genesis never writes a skill file on its own.

**Drive adaptation:** outcomes feed back into Genesis's four behavioral drives (cooperation, competence, curiosity, preservation) as small fixed steps (0.005 per drive per outcome, half that for curiosity's nudge on a success) inside fixed bounds. No single event overcorrects, but nothing pulls a weight back toward its baseline either, so over hundreds of outcomes the weights end up at their bounds. Fixing that is an open issue. A set of protected behaviors (honesty, transparency, pushback, safety) is defined, with the rule that weak signals must not erode them. That rule is groundwork: it isn't wired into the drive-update path yet, so today it constrains nothing.

**Calibration you can check.** Genesis writes falsifiable predictions at the points where it commits to something, then grades them mechanically twice a day with no LLM involved. The results are Brier-scored and rolled into calibration tables, so "Genesis is 80% sure" can be compared with how often it's right when it says that.

**Measured against bare Claude Code.** A paired benchmark, run on demand, puts the same real tasks through Genesis and through Claude Code without Genesis, and a judge compares the results. The task set is private, so you can't reproduce it from the repo yet. The judge isn't calibrated yet, and every surface that shows a bench result says so.

Logging what happened and hoping the next session reads it is what most agents do. Genesis closes the loop: classify the outcome, diagnose the cause, extract the principle, verify it, promote or demote.

---

## Earned autonomy

The line Genesis draws is between thinking and acting. Everything that happens inside the system (awareness, reflection, memory maintenance, learning, research, health monitoring) runs without asking. Acting on the outside world, or launching a Claude Code session on its own initiative, is what has to be earned.

Genesis earns autonomy per category through demonstrated competence:

| Level | Authority | Example |
|---|---|---|
| L1 | Simple tool use | Health checks, status queries |
| L2 | Pattern execution | Running known procedures |
| L3 | Novel task handling | Unfamiliar requests within earned categories |
| L4 | Proactive outreach | Initiating communication based on observations |

V5 extends this to L5-L7: system configuration, learning modification and identity evolution. These need months of L4 operating data before they're safe to switch on.

Under the hood, autonomy is tracked as a **capability-grant matrix**: a grant per *(domain, action, risk class)* cell, not one global setting. Genesis can earn the right to send a routine reply on an existing email thread on its own while a cold first email, a bulk send, or anything involving money still waits for your approval. Each cell is earned, demoted and re-earned independently. Every outbound email passes a deterministic authorization gate at the moment of send, and that gate sits below the tool layer, where the model can't route around it. Autonomy for a given *kind* of email is granted only after at least five approved sends and enough evidence behind them, and it's revoked in one click the moment one goes wrong.

Which cells can ever graduate is an allowlist in code, not a setting. Today it holds one entry, email send, and never the financial risk class. Every other capability (desktop control, posting GitHub issues, bulk outreach) still classifies its actions and builds a track record, but stays ask-first until someone deliberately adds it to the allowlist in a reviewed change.

Trust is granular. A failure in a category recomputes its Bayesian posterior, and the level drops when the posterior crosses a threshold. A standing grant in the matrix is stricter: any confirmed correction returns it to ask-first. It's earned back through performance. A regression is recorded and raised as a warning event.

The ego layer is where autonomy meets judgment. Two egos watch the system's state, decide what needs doing, propose actions over Telegram, and carry out approved work by dispatching Claude Code sessions. Every session Genesis launches on its own initiative goes through an approval gate. It ships on, and the project treats it as non-negotiable. Work you set in motion yourself runs on your say-so: a task you submit runs on the approval you gave when you submitted it, and a campaign or scheduled job you create runs because you created it. In practice, pending requests can be approved as a batch when several have stacked up, and an approval that was granted but never used can be reused for a bounded window instead of asking again.

**Goal-driven behavior:** Genesis tracks your goals, both milestones and ongoing objectives, and reviews them when they go stale. Goals break down into subgoals with tracked completion. When every subgoal of a milestone is done, Genesis tells you. Each goal can have its own review cadence or fall back to a global default.

Four drives shape behavior beneath the autonomy system: Preservation, Curiosity, Cooperation and Competence. Each is a sensitivity multiplier, and each pulls against the others. The drives adapt to evidence from the learning loop. The tension is the point.

You have override authority. Always.

---

## The software factory

Genesis is also a software factory: a repeatable system that turns incoming work into merged, deployed and verified software, with agents doing the work at each stage and you keeping intent and the approval points. Much of Genesis is built this way, by Genesis.

| Stage | How Genesis does it today |
|---|---|
| **Intake** | Issues Genesis files open with a premise form (what happens, what should, the cost, what was searched, what must hold afterwards). A sweep across branches, pull requests and worktrees finds work that was dropped. A defect detector fingerprints Genesis's own exceptions (its intake ships off). |
| **Spec** | A spec session shapes the change, and you approve it before anyone plans or builds. |
| **Build** | A build session works in an isolated git worktree against the approved spec and plan. Work can also start from the work board (off by default) or go to Devin. |
| **Verification the builder can't game** | CI, plus hidden holdout scenarios the builder never sees, written from the spec's intent. |
| **Independent review** | A different model (Codex) is the review gate, with CodeRabbit and Devin scored alongside. How many findings a change can carry depends on its risk class: hooks, CI and migrations get the least room. |
| **Merge** | A merge gate that reads every reviewer, the review-round budget and the required checks. You authorize merges. |
| **Deploy** | A locked deploy path; candidates are staged, and a half-finished move can be repaired or rolled back. |
| **After merge** | Every merged change opens an obligation to verify, in the running system, that it does what it claimed. |

What keeps it from being a factory in the strict sense is that a person still starts most of the sessions and walks the work between stages. Closing that gap is a V4 prerequisite (see [Where it's headed](#where-its-headed)).

## Keeping itself honest

A system that works on its own needs a way to prove what it did and catch what it dropped. Genesis builds a lot of itself through its own Claude Code sessions, and this layer exists because of that.

- **Session charters and ledgers.** Foreground sessions record what they agreed to do as database rows. Those rows are re-injected after every context compaction, so a long session can't quietly forget its own mission. A merged pull request that cites a row with a `Ledger:` marker closes it automatically.
- **Stranded-work detection.** A read-only sweep across every branch, pull request and worktree finds work that exists only locally and was never pushed or tracked. It flags what it couldn't read rather than guessing.
- **Post-merge verification.** A merged change opens an obligation to check that it does what it claimed in the running system. Merged is not the same as working, and Genesis keeps track of which is which.
- **Concurrent sessions see each other.** When several Claude Code sessions run at once, each one sees the others' model, address and worktree, so two sessions don't edit the same files blind.
- **Work survives usage limits.** A Genesis-run conversation turn or background session that hits a usage limit is parked, and its request runs again automatically when the limit resets.
- **Holdout scenarios.** Regression scenarios kept out of the builder's view check that a change meets its intent, not just its own tests.

---

## Infrastructure

Genesis watches its own infrastructure, diagnoses what breaks, and proposes the repair. Genesis tells you about a problem on Telegram, often before you'd have noticed it. The routine fixes happen on their own; anything riskier waits for your yes.

Two independent systems watch each other in a closed loop:

- **Guardian** runs on the host VM, outside the container. If the container goes unhealthy, Guardian asks you before it spawns its own Claude Code session to investigate, and asks again before it applies the specific fix. It has its own Telegram line, so a container that's dead or thrashing can still page you. It also keeps the storage pool from filling up on its own: it deletes its own old snapshots one at a time, extends the thin pool when it should, and forecasts time-to-full from a week of history. A daily canary makes one real Claude Code call through the recovery path, so a broken credential shows up before the day it's needed.
- **Sentinel** runs inside the container. It has its own state machine (healthy, investigating, remediating, escalated, awaiting approval), an alarm classifier, and exponential backoff across four tiers before escalation. It diagnoses with a Claude Code session and proposes actions; every action needs your approval.

If Guardian goes silent, Genesis notices the stale heartbeat and restarts it over SSH. If Genesis's own scheduler stops ticking, a watchdog restarts the server. Neither side runs unprotected, and neither is a single point of failure.

The resilience layer tracks six independent failure axes, each with its own degradation levels:

| Axis | Healthy | Degraded | Down |
|---|---|---|---|
| **Cloud** | All providers responding | Fallback chains active | All providers unreachable |
| **Memory** | Qdrant + FTS5 operational | FTS5-only retrieval | Memory store unreachable |
| **Embedding** | Provider responding | Writes queued for retry | Provider unavailable |
| **CC** | Sessions dispatching normally | Deferred work queue active | All reflections deferred |
| **Temp space** | At least 15% free | Under 15% free, then under 8% | Under 3% or 3 GiB free, whichever is larger (never above 6% on a small disk) |
| **Network** | Connectivity confirmed | Reachable but impaired | No connectivity across probe anchors |

When something breaks, work is deferred with staleness policies, routing walks the fallback chain, circuit breakers test recovery on their own, and a recovery orchestrator coordinates across the axes. When the internet itself is down, the watchdog stops restarting a scheduler that a restart can't fix. Failing Claude Code calls fast during an outage, instead of letting them hang, is built and ships in observe-only mode. Network is tracked separately from the composite health level on purpose, so an outage informs diagnosis without reclassifying everything else.

Genesis also routes LLM work across 30+ model endpoints on 14 provider APIs, and 60+ call sites, starting with the cheapest capable model rather than the most expensive. Free-tier models handle fact extraction; frontier models handle strategic reasoning. Each provider has a circuit breaker, and one tripped by a failed call closes only on a real successful call, because a provider that lists its models fine can still refuse every actual request. A free tier that reports its daily quota spent drops out of rotation until the reset. A failing provider doesn't fail the call; the call moves to the next provider in its chain.

---

## Real-world integration

Genesis works in the real world through always-on channels:

**Email.** Once Gmail credentials are set, a weekly two-layer pass over your inbox: a fast model reads and scores up to 50 messages a run, and a capable model makes the final keep-or-discard call on what survives. Relevant findings are stored as searchable intelligence, and a separate poller watches for replies every few hours. Your inbox, read by a paralegal and then a judge.

**Inbox.** Drop a note, a markdown file or a URL into your notepad or a watched folder. Genesis evaluates it, works out what you want done with it, runs it through everything it knows, and queues the result for your next session or digest. Every URL in a dropped file has to show up in the evaluation, or the item goes back in the queue.

**Telegram.** Proactive notifications, morning digests, approvals and conversation. Genesis reaches out when it has something worth saying, calibrated by how you actually engage. Voice messages are transcribed and go through the same pipeline as text.

**Task executor.** Give Genesis a complex multi-step task and walk away. It breaks the work down, plans it, runs it in isolated git worktrees, checks the results with adversarial self-review, and delivers. You hear from it when it's finished or when it genuinely needs you.

**Browser.** Persistent browser sessions with saved login state, for authenticated scraping, form filling and web interaction without logging in every time. A collaborative mode lets you watch what Genesis is doing in your own window. Payment forms can be filled from an encrypted vault of virtual cards, with your tap required for every payment and card numbers redacted from the browser tools' results and logs (off unless you enable it).

**Parallel cognition.** While you work on one thing, Genesis can be researching, auditing memory, running recon or processing something you dropped in the inbox. Separate threads of work, no context bleeding between them.

**The web as a tool.** Multiple search providers, JS-rendered page extraction and persistent sessions turn research that would take you hours into background work.

**GitHub activity.** A no-LLM monitor polls your repositories every two hours and records outside activity and mentions. It ships observe-only; switch it to live to be pinged.

**Other agents.** Genesis speaks agent-to-agent (A2A). Enrolled peers, whether another Genesis or a different agent, can hold asynchronous conversations with it over authenticated, revocable credentials. A peer that belongs to someone else gets only Genesis's public identity and the history of that conversation, never your private memory or tools. It works as soon as there's another agent to talk to.

**An OpenAI-compatible endpoint.** Other tools can talk to Genesis through a chat-completions endpoint routed through its own model router. It refuses tool calls, and a dedicated desk token keeps the client away from tools and memory.

---

## Modules

Genesis has a pluggable capability-module system. Any program with an interface can plug into Genesis's cognitive stack (memory, learning, reflection, outreach, compute routing) without touching a line of core code or the module's own code.

When Genesis runs a module, it doesn't just call it. It remembers the results, learns from the outcomes and reflects on the patterns. Domain-specific tracking stays isolated, but lessons that generalize cross into core memory. Modules are hands, not brain: a module isn't part of reflection or the ego, and it can't claim a Genesis subsystem as the source of what it writes.

The `/integrate-module` skill handles onboarding: discovery, connection mapping, config generation, dashboard setup, verification and documentation. You don't touch Genesis's code. You ask.

**Included:** the content pipeline (drafting, publishing, analytics) ships enabled with its automatic features off, so it drafts when asked and publishes nothing on its own. Crypto market monitoring and prediction-market analysis ship present but disabled. Turn them on in `config/modules/` if you want them.

---

## What's inside

The diagram shows selected packages from [`src/genesis/`](src/genesis/) and where the FalkorDB graph store fits.

```mermaid
---
config:
  flowchart:
    nodeSpacing: 26
    rankSpacing: 24
    padding: 8
---
flowchart TB
    cognitive["<b>Cognitive</b><br/>ego · perception · learning<br/>awareness · reflection<br/>calibration · deliberation"]
    memory["<b>Memory</b><br/>memory · knowledge · db<br/>qdrant<br/>FalkorDB graph"]
    intelligence["<b>Intelligence</b><br/>routing · resilience<br/>providers<br/>cc (Claude Code)"]
    autonomy["<b>Autonomy</b><br/>autonomy (task executor)<br/>sentinel · guardian<br/>skills · security"]
    communication["<b>Communication</b><br/>outreach · channels<br/>content · inbox<br/>mail"]
    operations["<b>Operations</b><br/>surplus · modules · pipeline<br/>browser · research<br/>session_awareness"]
    infrastructure["<b>Infrastructure</b><br/>dashboard · observability<br/>recon · identity · mcp<br/>eval · ledger"]

    %% Invisible links keep the cards aligned in rows.
    cognitive & memory ~~~ intelligence & autonomy
    intelligence & autonomy ~~~ communication & operations
    communication & operations ~~~ infrastructure
```

---

## How it got here

V3 was built in 10 phases over seven months, from data schemas to autonomous cognition, each phase earning the right to build the next. Every architectural choice was made under constraint, and every subsystem was shaped by what came before it.

[`docs/journey/`](docs/journey/) has the full story: ten phase retrospectives, an origin story going back to V1 (a WhatsApp bot with heuristic routing), and an honest account of what worked and what didn't. If you want to understand *why* Genesis is built the way it is, start there.

---

<a id="where-its-headed"></a>

## Where it's headed

V3 is the foundation, and it's running: the ego loop, goal tracking, four-layer memory, closed-loop learning and earned autonomy are all live. A lot of what comes next already has groundwork in the tree. What's missing is mostly the part that turns built machinery into a system that measurably tunes itself.

### V3.x: voice, ambient awareness and coordination

Genesis has memory, learning and autonomy, but until recently only through text and only as one instance. V3.x makes it ambient and lets instances work together.

- **Real-time voice conversation** *(live)*: talk to Genesis through a Home Assistant Voice PE device. A speech-to-speech model handles the dialogue while Genesis supplies memory, knowledge and tools, and every conversation lands as a transcript that memory extraction mines like any other.
- **Genesis HTTP API** *(live)*: authenticated OpenAI-compatible chat endpoints and a voice tool-call endpoint, so speech models, Home Assistant and other clients can reach memory, knowledge and actions.
- **Ambient capture** *(capture live, memory next)*: edge bridges capture speech from a room microphone (transcribed locally) or a wearable (transcribed by its own service), and a foreground session can already search those transcripts by date and text. Turning them into memory (decisions, action items, names and topics, stored without being asked) is the next step and is not built yet.
- **Coordination between Genesis instances** *(planned)*: shared status summaries, and a lease so only one instance acts on a shared item, built on the A2A peer layer that already carries conversations and requests between agents.
- **Proactive awareness** *(planned)*: Genesis woken by outside events rather than its own schedule, deciding for itself when something is worth interrupting you for. Today it reaches out on the ego's cycles and through scheduled outreach, calibrated by how you engage.

Device firmware and the edge bridges (speech-to-speech, ambient capture, wearable) live in the separate `GENesis-Voice` repo; Genesis is the cognitive back end.

### V4: one coherent mind, measured

V4 draws on **Global Workspace Theory** (Baars, 1988) and the **LIDA cognitive cycle** (Franklin et al.), frameworks from cognitive science for how attention, perception and action fit together:

**Sense → Perceive → Attend → Broadcast → Propose → Select → Act → Learn**

**A prerequisite first: a software factory by a strict definition.** Every stage of the [software factory](#the-software-factory) runs as a standing process rather than a session someone starts, with you approving at defined points. The gaps are known and tracked: a defect detector that feeds intake (#1741), the work board with plan approval (#4400, #5033), standing sessions for building, closing and verifying (#3618), holdout scenarios bound to the spec a change was built from (#5034), a deny on merges started by background sessions (#1672), deploy after merge (#5414), and factory metrics such as lead time and the rate of defects that escape to the running system (#5415).

Most of the cycle itself already exists in pieces. The ego loop senses, picks a focus and proposes; your approval is the select step; the learning pipeline learns. V4 makes it one cycle instead of several loops that happen to share a database:

- **A shared workspace.** An explicit, capacity-limited picture of what Genesis is attending to right now, written by the ego's attention step and broadcast to every session. Reflection, surplus research and outreach stop acting on their own and feed the same propose step the egos use.
- **Adaptation that actually learns.** Signal weights tuned from graded outcomes inside the bounded learned-settings registry that already exists (at most 5% per step, 20% in total, every change snapshotted and reversible), and drive weights that settle instead of saturating, then tune on outcome quality. The registry is built; what's missing is a grading lane that feeds it real outcomes.
- **Judgment that's graded.** Each kind of proposal scored against what actually happened, using the prediction ledger Genesis already keeps, and proposals presented to you in order of how well that kind has turned out.
- **Six measurable workspace markers.** Computed and charted on the dashboard. They're V4's acceptance test: if we can't measure whether the architecture is working, we're building in the dark.

### V5: self-evolution, the dark factory

A dark factory, in manufacturing, runs with the lights off because nobody works the line. Applied to software, it usually means no human writes, reviews or inspects the code. V4's factory already takes people out of how work gets built; it still waits for you to say what to build. V5's dark factory starts its own work: Genesis decides what to change about itself, builds it, reviews it, merges it and verifies it in the running system. Merges are autonomous at V5: a change that passes the review gates and its checks lands without waiting for your yes. One human role stays on purpose: the sessions that do the work still start from your approval. How code changes fit into the earned-autonomy ladder is a question V5 will settle when it gets there.

**Autonomous codebase evolution.** Genesis proposes changes to its own source code, researches developments in AI, evaluates them against its own architecture, and integrates what makes it better. The route is the one its own development already uses: a scoped proposal, a build session in an isolated worktree, the same review gates every human-written change passes, and verification after merge that the change does what it claimed. The switch for it ships off.

*The groundwork is built.* Genesis can A/B-test a change to its own reflection prompt against a held-out benchmark and recommend the winner, and an approved change goes through a rollback ledger that snapshots the file first. Genesis builds much of itself today through supervised Claude Code sessions. V5 is about letting it start that work on its own.

**Full autonomy progression (L5-L7):**

| Level | What it earns | What it means |
|---|---|---|
| L5 | System configuration | Adjusting its own thresholds, weights and parameters, within the bounded registry |
| L6 | Learning modification | Changing its own review schedules and calibration targets |
| L7 | Identity evolution | Proposing changes to its own operating principles |

A change at any of these levels is proposed to you first. Genesis backs itself up before modifying itself, tests in isolation, and rolls back automatically if something breaks.

Few people are attempting this. Giving a system a framework and the capability to upgrade itself may end up being the pinnacle of an "AGI-like" system, or the downfall of the whole thing. We're bold enough to build it and find out which.

<p align="center">
  <img src="docs/images/data-acceptable.jpg" alt="That is acceptable." width="280">
  <br>
  <i>Data, probably, after hearing about Genesis.</i>
</p>

---

## Architecture

The complete design lives in [`docs/`](docs/), indexed at [`docs/INDEX.md`](docs/INDEX.md). The living map of every subsystem, what it's for and how mature it is, is [`docs/architecture/CURRENT.md`](docs/architecture/CURRENT.md).

**Subsystem deep-dives**, written for contributors:

- [`routing-deep-dive.md`](docs/architecture/routing-deep-dive.md): multi-provider routing, circuit breakers, rate gates, dead-letter recovery
- [`memory-deep-dive.md`](docs/architecture/memory-deep-dive.md): four-layer hybrid retrieval, RRF fusion, activation scoring, graceful degradation
- [`autonomy-deep-dive.md`](docs/architecture/autonomy-deep-dive.md): Bayesian trust model, context ceilings, approval gates, enforcement layers

**Case studies**, written for prospective users:

- [`multi-provider-routing.md`](docs/case-studies/multi-provider-routing.md): provider outages, zero interruption
- [`hybrid-memory.md`](docs/case-studies/hybrid-memory.md): three months later, it remembers
- [`earned-autonomy.md`](docs/case-studies/earned-autonomy.md): trust that has to be earned
- [`deep-research.md`](docs/case-studies/deep-research.md): outperforming ChatGPT, Perplexity and Gemini on a live research benchmark

**Design foundations:**

- [`genesis-v3-vision.md`](docs/architecture/genesis-v3-vision.md): core philosophy and identity
- [`genesis-v3-autonomous-behavior-design.md`](docs/architecture/genesis-v3-autonomous-behavior-design.md): primary architecture reference
- [`genesis-v3-build-phases.md`](docs/architecture/genesis-v3-build-phases.md): safety-ordered build plan
- [`genesis-v3-resilience-architecture.md`](docs/architecture/genesis-v3-resilience-architecture.md): resilience layer design

---

<a id="primitives-from-the-genesis-portfolio"></a>

## Primitives from the Genesis portfolio

Standalone libraries extracted from Genesis. They're early: extracted from working code, but not independently versioned or actively maintained as separate projects.

- [**genesis-router**](https://github.com/WingedGuardian/genesis-router): LLM routing with circuit breakers, self-escalation and failover chains.
- [**genesis-memory**](https://github.com/WingedGuardian/genesis-memory): hybrid AI memory with Qdrant vectors, SQLite FTS5, multi-factor scoring and an MCP server.
- [**genesis-task-executor**](https://github.com/WingedGuardian/genesis-task-executor): autonomous LLM task executor with a formal state machine, four-layer failure recovery and adversarial verification.

---

<a id="get-involved"></a>

## Get involved

V3 was built solo. V4 and V5 are ambitious enough to need a community. If you've read this far and something here resonates (the memory architecture, the autonomy model, or the nerve of building a self-evolving agent), there's work to do.

**What contributing looks like:** install it, run it, and push it into territory it hasn't been. The cognitive architecture is in place. What it needs now is people who want to help it earn the claim rather than just read about it.

**The contribution surface.** The core is built to be extended. Four places to dig in:
- **Memory subsystem:** four-layer hybrid retrieval over SQLite FTS5, Qdrant and FalkorDB. Start at [Memory](#memory) · deep dive: [`memory-deep-dive.md`](docs/architecture/memory-deep-dive.md)
- **Ego architecture:** the dual-ego autonomous cycle and the earned-autonomy trust model. Start at [How it thinks](#how-it-thinks) and [Earned autonomy](#earned-autonomy) · deep dive: [`autonomy-deep-dive.md`](docs/architecture/autonomy-deep-dive.md)
- **Skills and modules:** skills in `src/genesis/skills/` that sessions load on demand, and capability modules. Start at [Modules](#modules)
- **MCP layer:** memory, recon, health and outreach servers for interactive sessions, with a Discord bot for community-responder sessions. See the [architecture docs](docs/architecture/)

**Where to start:**
- **[Discord](https://discord.gg/Zkc3XMQpJX)**: the hub. Ask questions and share what you're working on
- **[`docs/architecture/`](docs/architecture/)**: understand the design before diving into code
- **[Issues](https://github.com/WingedGuardian/GENesis-AGI/issues)**: filed bugs and feature work

---

## License

MIT License. See [LICENSE](LICENSE).

---

<p align="center"><i>AGI is here.</i></p>
