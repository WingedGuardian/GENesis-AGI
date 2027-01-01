<!-- This file is the model catalog — what's available and what each model is good at.
     For which model is assigned to which call site, see config/model_routing.yaml.
     The design reasoning is in docs/architecture/genesis-v3-model-routing-registry.md.
     Read by the task decomposer and routing registry.
     Updated weekly by ModelsMdSynthesisJob (Sunday 8am UTC, after model intelligence recon). -->

# Model Pool

## Automated CC fallback

The automated roster is configured in `config/cc_roster.yaml` plus the local
`cc_roster.local.yaml` overlay. Only credentialed roster members enter failover;
the foreground-only `gmodel.models` catalog is separate. Model catalog presence
does not prove current credentials, entitlement, quota, or tool compatibility.

Managed agent turns use tool-disabled readiness checks to select a provider
before executing work once. Ordinary background parking and conversation
failover retain their existing policies. Checks consume quota and may incur
provider fees; actual task failure after selection does not trigger replay.
The **Fallback** neural-monitor entry shows observed execution provider/model
and outcome without private response content. See
[managed-session selection](native-managed-sessions.md#provider-selection-before-work).

## THE HEAVY LIFTERS

Specialized for reasoning, systems architecture, and deep technical logic.

### GLM 5.1

- **API ID:** `z-ai/glm-5.1` (OpenRouter) / `glm-5.1` (Z.AI direct)
- **Role:** Autonomous Workflow & Agentic Coding
- **Context:** 200k tokens
- **Intelligence Tier:** S (Elite, Agent-focused)
- **SWE-Bench:** 77.8%
- **Cost:** $1.40/$4.40 per MTok (input/output)
- **Free Tier:** Z.AI/BigModel — 20M free tokens for new users (api.z.ai); also on Nvidia NIM (5,000 credits, 40 RPM)

**Best At:**
1. Agentic Coding: Built specifically for planning multi-step changes across multiple files.
2. Autonomous Workflow: Best model for agents that need to plan and execute independently.
3. Root Cause Analysis: Tracing intermittent bugs across distributed systems.

**Worst For:**
- Response Speed: High latency due to internal "thinking" cycles.
- Creative Tone: Output is often dry, academic, and purely utilitarian.
- Massive Repos: 200k limit is tight for ingesting multi-gigabyte codebases.

### DeepSeek V4

- **API ID:** `deepseek/deepseek-v4` (OpenRouter)
- **Role:** Hardcore Dev / Math
- **Context:** 128K - 512K tokens
- **Intelligence Tier:** S (State-of-the-Art Logic)
- **SWE-Bench:** ~75%+
- **Cost:** $0.27 (cache) / $2.00 (input) / $4.50 (output) per MTok
- **Free Tier:** DeepSeek V3.2 available on Nvidia NIM (5,000 credits, 40 RPM)

**Best At:**
1. Raw IQ: Highest raw intelligence and best one-shot coding logic.
2. Math & Algorithms: Top-tier algorithmic density; wins on pure syntax accuracy.
3. Multi-file Reasoning: Handling logic that spans dozens of files simultaneously.

**Worst For:**
- Formatting Stubbornness: Can be stubborn with specific formatting instructions.
- Natural Prose: Writing can feel slightly robotic or "translated."
- Censorship: Heavily filtered on sensitive political or cultural topics.

### GPT-5.3 Codex

- **API ID:** `openai/gpt-5.3-codex` (OpenRouter)
- **Role:** Agentic Code Debugging
- **Context:** 400k tokens
- **Intelligence Tier:** S (Autonomous Agentic)
- **Cost:** $1.75/$14.00 per MTok (input/output) — ~$7.80 blended. Expensive.
- **Free Tier:** None

**Best At:**
1. Terminal Autonomy: Can independently run and fix code in a live terminal.
2. Zero-Shot Accuracy: Highest "first-try" success rate for fixing complex bugs.
3. Technical Recall: Zero degradation of memory across its 400k window.

**Worst For:**
- Budget Work: Expensive for routine scripting.
- Creative Brainstorming: Extremely literal; lacks the "creative spark" of Claude.
- Multilingual Coding: Heavily optimized for English-language documentation.

### Claude 4.6 Opus

- **API ID:** `anthropic/claude-opus-4-6` (OpenRouter)
- **Role:** Weekly Comprehensive Review
- **Context:** 1M tokens
- **Intelligence Tier:** S (Philosophical/Moral reasoning)
- **Cost:** $5.00/$25.00 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Strategic Synthesis: Summarizing 50+ mixed documents into a high-level strategy.
2. Moral/Creative Nuance: Catching subtle "vibe" or ethical issues in team comms.
3. Trustworthiness: Lowest rate of "hallucinated" logic on the market.

**Worst For:**
- Speed: The slowest frontier model available; agonizes over its output.
- Operational Cost: Not for high-volume automation.
- Refusal Rates: Highly sensitive safety filters can trigger on benign requests.

---

## THE ALL-ROUNDERS

The daily drivers for professional productivity and general intelligence.

### Claude 4.5 Sonnet

- **API ID:** `anthropic/claude-sonnet-4-5-20250929` (OpenRouter)
- **Role:** Good overall model
- **Context:** 1M tokens
- **Intelligence Tier:** A (Professional Utility)
- **Cost:** $3.00/$15.00 per MTok (input/output) — long context >200k: $6.00/$22.50
- **Free Tier:** None

**Best At:**
1. Professional Writing: Best "corporate-safe" tone out of the box.
2. Visual Reasoning: Exceptional at reading complex charts and UX screenshots.
3. Consistency: Very low variance in quality between different API calls.

**Worst For:**
- Pure Logic Puzzles: Can struggle with the "trick" math that Opus handles.
- Speed: Slower than "Flash" models for simple, repetitive chat tasks.
- Risk Aversion: Often refuses tasks that require "playing devil's advocate."

### MiniMax 2.7

- **API ID:** `minimax/minimax-m2.7` (OpenRouter)
- **Role:** Fast Agents / Chatbots / Scale & Speed
- **Context:** 200k tokens
- **Intelligence Tier:** A (GPT-4o class)
- **SWE-Bench:** ~55-60%
- **Cost:** $0.30/$1.20 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Economics: 70-80% cheaper than alternatives while maintaining 90% of the intelligence.
2. Speed: Noticeably fastest TTFT (Time to First Token), making UIs feel snappier.
3. Value: Exceptional capability-to-cost ratio for high-volume automation.

**Worst For:**
- Obscure Facts: High hallucination rate on niche historical or legal details.
- Coding Security: Often generates working code that contains security vulnerabilities.
- Conversation Length: Tends to lose focus after 20+ turns of dialogue.

### Kimi K3

- **API ID:** `moonshotai/kimi-k3` (OpenRouter). The routed `kimi` provider follows `~moonshotai/kimi-latest` with this profile.
- **Role:** Code auditing / long-context analysis
- **Context:** 1M tokens
- **Intelligence Tier:** A
- **Cost:** $3.00/$15.00 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Code auditing and review.
2. Long-context analysis.
3. Multimodal input (text, image, video).

**Worst For:**
- Bulk work, on cost against the DeepSeek flash tier.

These figures are from `config/model_profiles.yaml` (`kimi-k3`, reviewed 2026-09-21).

### Kimi K2.6

No routing provider uses this profile today; the routed `kimi` provider carries the K3 profile above.

- **API ID:** `moonshotai/kimi-k2.6` (OpenRouter)
- **Role:** Research / Long Docs
- **Context:** 2M tokens
- **Intelligence Tier:** A
- **SWE-Bench:** ~62%
- **Cost:** $0.60/$3.00 per MTok (input/output)
- **Free Tier:** None currently free — a 2026-08 routing probe found NIM's free Kimi (`moonshotai/kimi-k2.6`) returns 404-for-account and it was retired from Genesis routing.

**Best At:**
1. Needle in a Haystack: Specialized architecture for searching its own memory — king of long-context retrieval.
2. Research Synthesis: Synthesizing massive amounts of raw research from 500+ page documents.
3. Human-like Reasoning: More "human-like" and conversational; better for creative writing and nuanced feedback.

**Worst For:**
- Single-Thread Speed: Slower than Gemini Flash for simple, direct Q&A.
- Mathematical Precision: Weaker than DeepSeek on pure arithmetic calculation.
- Hallucination: Other models hallucinate significantly past 100K tokens; Kimi handles it better but isn't immune.

### Mistral Large 3

- **API ID:** `mistralai/mistral-large-latest` (OpenRouter)
- **Role:** Low Hallucination / High Reliability
- **Context:** 128k tokens
- **Intelligence Tier:** A (Enterprise Compliance)
- **Cost:** $2.00/$6.00 per MTok (input/output)
- **Free Tier:** Mistral free tier, 2 RPM; which models are included varies by account (see Mistral Free Tier)

**Best At:**
1. JSON Instruction: Follows strict formatting and data schemas perfectly.
2. Multilingual Mastery: Superior nuance in French, German, and Spanish.
3. Data Privacy: The gold standard for secure, on-prem enterprise setups. Mistral trains on API input by default (see Mistral Free Tier for the console opt-out).

**Worst For:**
- Creative Flourish: Output is often "boring," dry, and overly utilitarian.
- Context Size: 128k is now considered small compared to the 1M+ standard.
- Narrative Flow: Struggles with long-form storytelling or creative prose.

---

## THE SPECIALISTS

Optimized for specific tasks: speed, video reasoning, and massive memory ingestion.

### Gemini 3 Pro

- **API ID:** `google/gemini-3-pro` (OpenRouter) / `gemini-3-pro-preview` (Google AI)
- **Role:** Multimodal Reasoning Agent
- **Context:** 2M tokens
- **Intelligence Tier:** S (Multimodal Reasoning)
- **Cost:** $2.00/$12.00 per MTok (≤200k) — $4.00/$18.00 (>200k)
- **Free Tier:** Gemini API free tier — see Free Tier Terms below

**Best At:**
1. Video/Audio Intel: "Watching" a 1-hour meeting and identifying key moments.
2. Native Integration: Seamlessly reasoning across images and text simultaneously.
3. Live Search: Best-in-class integration with real-time Google search data.

**Worst For:**
- Text-Only Price: Too expensive (~$7 blended) if you aren't using the multimodal features.
- Verbosity: Has a habit of being overly wordy and "preachy" in its advice.
- Sycophancy: Persistently agreeable even when explicitly told not to be. Will validate
  weak reasoning rather than challenge it. Do not use for critical review or adversarial
  analysis — it will confirm your biases instead of exposing them.
- Code Logic: Can be inconsistent with complex software architecture.

### Gemini 3 Flash

- **API ID:** `google/gemini-3-flash` (OpenRouter) / `gemini-3-flash-preview` (Google AI)
- **Role:** Codebase Ingestion & Speed
- **Context:** 1M tokens
- **Intelligence Tier:** B/A (A if thinking mode)
- **Cost:** $0.50/$3.00 per MTok (input/output)
- **Free Tier:** Gemini API free tier — see Free Tier Terms below

**Best At:**
1. Speed: Nearly instant "first token" response even with huge context.
2. Bulk Summarization: Cleaning up and indexing 100k+ lines of code for pennies.
3. Extraction: Pulling specific data points out of massive unorganized logs.

**Worst For:**
- Complex Logic: Fails at multi-stage math or "System 2" thinking puzzles.
- Emotional Intelligence: Misses subtle sarcasm or subtext in human chat.
- Sycophancy: Same as Gemini 3 Pro — validates premises instead of challenging them.
  Observed even with explicit counter-instructions. Factor this into any task requiring
  critical analysis or design review.
- Software Design: Great at reading code, but bad at writing it from scratch.

### Llama 4 Scout

- **API ID:** `meta-llama/llama-4-scout` (OpenRouter)
- **Role:** Infinite Memory / Library Ingestion
- **Context:** 10M tokens
- **Intelligence Tier:** B (Memory Optimized)
- **Cost:** $0.18/$0.63 per MTok (OpenRouter) — as low as $0.11 blended via Groq
- **Free Tier:** Free on OpenRouter (free tier variant); Nvidia NIM (5,000 credits, 40 RPM)

**Best At:**
1. Library Ingestion: Loading entire software documentation sets in one pass.
2. Deep Recall: Finding a needle in a haystack within 5,000+ pages of text.
3. Local Deployment: High performance-per-parameter for self-hosted setups.

**Worst For:**
- Middle-Context Accuracy: Precision can dip slightly in the 5M-8M token range.
- Reasoning Density: Not as "smart" as Opus or GPT-5 for creative strategy.
- Conversational Flow: Can feel verbose and repetitive in casual chat.

### Claude 4.5 Haiku

- **API ID:** `anthropic/claude-haiku-4-5-20251001` (OpenRouter)
- **Role:** "Human Sounding" Small Model
- **Context:** 200k tokens
- **Intelligence Tier:** B (Empathy & Speed)
- **Cost:** $1.00/$5.00 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Conversational Tone: Warm, empathetic, and indistinguishable from a human.
2. Formatting Cleanup: Turning messy raw text into beautiful Markdown.
3. Cost/Speed: Perfect for high-traffic customer support or basic chat bots.

**Worst For:**
- Hard Sciences: Fails at complex physics, chemistry, or math proofs.
- Factuality: Higher hallucination rate than Sonnet or Opus on obscure facts.
- Large-Scale Systems: Struggles to design full backend architectures.

### Grok 4

- **API ID:** `xai/grok-4` (xAI direct)
- **Role:** Adversarial Analysis & Devil's Advocate
- **Context:** 256k tokens
- **Intelligence Tier:** S (Unfiltered Reasoning)
- **Cost:** ~$3.00/$15.00 per MTok (estimated)
- **Free Tier:** None

**Best At:**
1. Contrarian Analysis: Willing to argue the unpopular position convincingly.
2. Unfiltered Output: Fewer safety refusals than Claude or GPT on legitimate tasks.
3. Technical Debate: Strong at finding flaws in reasoning and design.

**Worst For:**
- Consistency: Output quality variance is higher than Claude or GPT.
- Structured Output: Less reliable at following strict JSON schemas.
- Enterprise Compliance: Not suitable for regulated environments.

### Grok 4.1 Fast

- **API ID:** `xai/grok-4.1-fast` (xAI direct)
- **Role:** Speed-Optimized Adversarial
- **Context:** 256k tokens
- **Intelligence Tier:** A (Fast Reasoning)
- **Cost:** ~$1.00/$5.00 per MTok (estimated)
- **Free Tier:** None

**Best At:**
1. Quick Counterarguments: Faster alternative to Grok 4 for simpler reviews.
2. Bulk Analysis: When you need adversarial review at higher throughput.

**Worst For:**
- Deep Reasoning: Trades depth for speed compared to Grok 4.
- Same consistency issues as Grok 4.

### GPT-5.4

- **API ID:** `openai/gpt-5.4` (OpenRouter)
- **Role:** Long-Context Agentic Work & Computer Use
- **Context:** 1M tokens
- **Intelligence Tier:** S (Agentic Reasoning)
- **Cost:** ~$2.50/$12.00 per MTok (input/output, estimated)
- **Free Tier:** None

**Best At:**
1. Computer Use: First mainline model with built-in computer-use capabilities (build-run-verify-fix loop).
2. Compaction Training: Purpose-built for context compression during long agent trajectories — preserves key info while reducing token count.
3. Tool-Heavy Workloads: Measurably better token efficiency on multi-step tool calling vs predecessors.
4. Long-Context Agent Trajectories: 1M context + compaction = can run extended autonomous sessions without degradation.
5. Factuality: 33% fewer false claims than GPT-5.2 (measured on user-flagged error prompts).
6. Agentic Web Search: Multi-source synthesis, especially for hard-to-locate information.

**Worst For:**
- Creative Writing: Less distinctive voice than Claude.
- Cost: Expensive for bulk background work.
- Interactive Thinking: Plan-alteration UX requires human-in-loop, irrelevant for autonomous use.

**Genesis Relevance:**
- Strong candidate for **computer-use tasks** that Genesis dispatches (browser automation, desktop interaction).
- **Co-orchestrator potential**: For tasks requiring extended agentic trajectories (multi-hour research, complex multi-step execution), GPT-5.4's compaction training could outperform Claude on token efficiency.
- **Disagreement gate partner**: Different training data and reasoning patterns from Claude. Useful for V4 disagreement-based verification (two models must agree on high-stakes decisions).
- Route via OpenRouter alongside existing model pool.

### GPT-5 Nano

- **API ID:** `openai/gpt-5-nano` (OpenRouter)
- **Role:** Ultra-Cheap Paid Fallback
- **Context:** 128k tokens
- **Intelligence Tier:** B (Budget Reasoning)
- **Cost:** ~$0.05/$0.20 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Cost: Cheapest viable paid fallback for background extraction work.
2. Speed: Very fast inference.
3. Structured Output: Reliable at simple schema-following tasks.

**Worst For:**
- Complex Reasoning: Not suitable for judgment calls.
- Nuance: Misses subtlety in analysis tasks.

### GPT-5 Mini

- **API ID:** `openai/gpt-5-mini` (OpenRouter)
- **Role:** Mid-Tier Paid Fallback
- **Context:** 256k tokens
- **Intelligence Tier:** B+ (Capable Budget)
- **Cost:** ~$0.15/$0.60 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Value: Strong capability-to-cost ratio for moderate tasks.
2. Larger context than Nano for tasks needing more input.

**Worst For:**
- Same limitations as Nano, slightly less severe.

### Qwen 3.5 Plus

- **API ID:** `qwen/qwen3.5-plus` (Alibaba Cloud)
- **Role:** Cost-Effective Judgment & Agent Tasks
- **Context:** 128k tokens
- **Intelligence Tier:** A (Agent Optimized)
- **Cost:** $0.40/$2.40 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Agent Benchmarks: Top scores on agentic task completion.
2. Value: Strong reasoning at fraction of Sonnet/Opus cost.
3. Structured Output: Reliable JSON and schema compliance.

**Worst For:**
- English Nuance: Occasional awkward phrasing in natural language.
- Creative Tasks: Functional but uninspired output.

### Qwen3-Max-Thinking

- **API ID:** `qwen/qwen3-max-thinking` (Alibaba Cloud)
- **Role:** Deep Reasoning Alternative
- **Context:** 128k tokens
- **Intelligence Tier:** S (Chain-of-Thought)
- **Cost:** $1.20/$6.00 per MTok (input/output)
- **Free Tier:** None

**Best At:**
1. Mathematical Reasoning: Strong chain-of-thought on complex problems.
2. Multi-Step Planning: Good at decomposing complex tasks.

**Worst For:**
- Speed: Thinking mode adds latency.
- Cost: Expensive for its tier if not using reasoning capabilities.

---

## Selection Cheat Sheet

Loose guidance — not prescriptive. Use your judgment based on the task requirements.

- **The Architect:** GLM 5.1 / Opus
- **The Programmer:** DeepSeek V4 / Codex
- **The Autonomous Agent:** GLM 5.1
- **The Economist:** MiniMax 2.7
- **The Librarian:** Kimi K2.6
- **The Researcher:** Gemini 3 Flash / Llama 4 Scout

---

## Free Tier Terms

### Gemini API (Google AI Studio)
- **Endpoint:** `generativelanguage.googleapis.com` (NOT Vertex AI)
- **Setup:** Get API key from ai.google.dev — no payment required
- **Rate limits** (as of Feb 2026, may change without notice):
  - Gemini 2.5 Flash: 10 RPM, 250 RPD, 250k TPM
  - Gemini 2.5 Pro: 5 RPM, 100 RPD, 250k TPM
  - Gemini 3 Flash: 1500 RPD, 15 RPM (used by dream cycle with thinking enabled)
  - Gemini 3 Pro: check ai.google.dev/gemini-api/docs/rate-limits for current limits
- **IMPORTANT:** Free tier data MAY be used for model training
  - Paid tier (Tier 1+, requires Cloud Billing) guarantees data is NOT used for training
  - If sending proprietary/sensitive data, use paid tier
- RPD reset: MEASURED 2026-10-07 at **00:00 UTC**, not midnight Pacific (38 of 38 logged free-tier `gemini-3.8-flash` 429s, limit 20/day: each one's "retry in" time, added to its timestamp, ends at 00:00 UTC; the full bodies checked carried a matching `RetryInfo` delay). Routing does not assume either: a daily-quota 429 deselects the provider until the reset the 429 itself names (`routing/retry.daily_quota_reset_s`).
- EU/EEA/UK/Switzerland restricted on free tier
- Full 1M token context window available on free tier
- Free tier limits can change without warning (Google cut limits 50-80% in Dec 2025)

### Nvidia NIM
- **API endpoint:** `https://integrate.api.nvidia.com/v1`; model cards at build.nvidia.com.
- **2026-12-30:** in no shipped chain; the providers stay defined so a local overlay
  can add one to a job's chain.
- **Health evidence:** the checker uses `GET /v1/models` with the existing NVIDIA key convention. The catalog also answers without authentication, so a listing proves endpoint reachability and model membership, not credential validity, completion entitlement or remaining trial credits. NVIDIA catalog probes are observational: they do not suspect or heal breakers, including operator and ambiguous legacy holds. A configured provider whose probe target is unsupported falls back to breaker-based display instead of being labeled as missing credentials; genuinely absent keys remain disabled.
- **Access:** NVIDIA developer trial access; credits and rate limits depend on the account. Genesis retains a conservative local 20 RPM cap; this is not a measured account quota or availability guarantee.
- **2026-10-01 live checks:** `deepseek-ai/deepseek-v4.1-flash`, `z-ai/glm-5.3`, `z-ai/glm-5.3-flash`, and `moonshotai/kimi-k3` returned the requested JSON with the install's credentials. Genesis's existing `nvidia-nim-deepseek` alias now selects V4.1 Flash.
- **2026-10-07 (one install's account; MEASURED):** V4.1 Flash accepted requests and never answered — plain, streaming (no first byte), thinking-off and reasoning-effort-none probes all timed out at 45 s, and of 26 production calls in `activity_log`'s retained window (10-06 18:02 to 10-07 18:03 UTC) 0 succeeded, 25 hit the 120 s timeout and 1 got a 404 — while other NIM models answered on the same key in 0.4-38 s. Of the 50 chat models `/v1/models` listed, 6 answered, 4 hung, 38 returned 404 "Function ... Not found for account" (a per-account entitlement), and 2 returned 503. A listing or a past success is therefore not evidence of service. Genesis took `nvidia-nim-deepseek` out of every chain; its rung is now `deepseek-flash` (DeepSeek's own API) then `openrouter-deepseek-flash`.
- **Structured-output limitation:** a V4.1 Flash probe using `response_format=json_object` returned its JSON in `reasoning_content` with empty answer content. The same prompt without that option returned usable JSON. Current Genesis routing callers request JSON in their prompts and do not send this option; do not infer support for forced JSON mode from the prompt-based probes.
- `deepseek-ai/deepseek-v4-flash-0731` returned HTTP 410, reporting retirement on September 21. The previous August repoint to this model is no longer usable.
- The authenticated catalog listed 81 models and no Xiaomi/MiMo model. Nemotron 3.5 Lightning was listed but its bounded probe timed out; a catalog entry alone does not prove working inference.

### DeepSeek V4.1 Flash 1017 routing

DeepSeek's native `deepseek-flash` resolves to V4.1 Flash 1017. The shipped
`openrouter-deepseek-flash` alias pins `deepseek/deepseek-v4.1-flash-1017` and
excludes DeepInfra, including its endpoint variants. The previous OpenRouter
slug identifies the September 10 snapshot. NVIDIA's deprecated Flash endpoint
remains outside the shipped chains. Historical qualification reports retain
the model and source recorded at acquisition.
[DeepSeek API model mapping](https://api-docs.deepseek.com/quick_start/pricing/) ·
[OpenRouter 1017 endpoints](https://openrouter.ai/deepseek/deepseek-v4.1-flash-1017/providers)

### October 2026 public routing refresh

The stable `openrouter-mimo` alias now selects `xiaomi/mimo-v2.6-pro` for eight ordinary DeepSeek Pro chain references, including executor quality review and Desk's primary route. Both Fusion panels use this model too. The novelty-suppression route and evaluation judge retain their DeepSeek Pro baseline pending separate qualification with independently labeled cases; the reflection golden set alone cannot establish replacement accuracy.

OpenRouter's catalog on October 1 listed MiMo at **$0.435 input / $0.87 output per million tokens**, versus DeepSeek V4.1 Flash at $0.03 / $0.50. MiMo is therefore substantially more expensive for uncached input, despite remaining inexpensive in absolute terms. JSON output worked through the Genesis delegate; tool/schema support and the 1,050,000-token context are catalog metadata, not workload-quality or full-context measurements. Historical profiles remain available for local overrides, which can supersede shipped defaults.

Sources: [OpenRouter model catalog](https://openrouter.ai/api/v1/models), [MiMo model page](https://openrouter.ai/xiaomi/mimo-v2.6-pro), [NVIDIA API reference](https://docs.api.nvidia.com/nim/reference/llm-apis), and authenticated completion probes on October 1.

### Z.AI / BigModel (GLM-5)
- **Endpoint:** api.z.ai (international) / open.bigmodel.cn (China)
- **Setup:** Register at z.ai — no payment required for free credits
- **Free allocation:** 20 million tokens for new users
- After free credits: pay-as-you-go at $0.80/$2.56 per MTok
- Also available: Puter.js integration (free, no API key, no usage restrictions)
- Note: GLM-5 may not yet be on OpenRouter — use z.ai API directly

### Mistral Free Tier
- **Endpoint:** `api.mistral.ai`
- **Setup:** Create account at console.mistral.ai — no payment required
- **Access:** which models a free account may call varies by account; on one
  measured account Mistral Large answered "not available in your subscription".
- **Rate limits:** 2 RPM
- **Privacy:** Mistral trains on API input by default. The account's console has
  an opt-out for API data, separate from the chat app's. Genesis ships the
  Mistral free providers with `data_policy: trains`, so their calls are scrubbed
  first; an install whose account has opted out may set that provider's
  `data_policy` to `no_train` in its local overlay
  (`config/model_routing.local.yaml`, beside the shipped file). A hosted free provider's
  calls are scrubbed whatever its `data_policy`; the value will order chains
  (no-training providers first) once that ordering ships.

### Groq Free Tier
- **Endpoint:** `api.groq.com`
- **Setup:** Create account at console.groq.com — no payment required
- **Models Genesis uses:** `openai/gpt-oss-120b` (`groq-free`), `qwen/qwen3.8-27b`
  (`groq-qwen-free`), `openai/gpt-oss-20b` (`groq-oss20b-free`, the session
  observer's own lane, so the observer leaves the other two to reflection and the
  small jobs).
- **Rate limits:** 10 requests a minute and 100 a day per model, and 200,000
  tokens a day, which is per model as far as Groq's refusals show (each names the
  model), so each model has its own provider entry.

### OpenRouter Free Tier
- ~17 models available as free variants (`:free` suffix) on OpenRouter
  (down from ~26 in mid-2026 — the free-variant pool contracted sharply, then kept
  churning; automated inventory reported 17 free as of Aug 2026)
- **Base rate limits:** 20 RPM, 200 RPD (shared across all free models)
- **With $10 balance:** 1,000 RPD (5x increase, balance is not consumed by free models)
- Includes Llama 4 Scout, DeepSeek-R1, Gemma 4 31B, Gemma 4 26B A4B,
  Nemotron 3 Ultra 550B, OpenAI gpt-oss-20b, various community models
- **Free Models Router** (`openrouter/free`, 200k context) — a meta-endpoint that
  auto-routes across the current free pool. Useful as a churn-resistant free fallback:
  it tracks whichever free variants are live, so it survives individual delistings.
- Note: DeepSeek V4 Flash free variant removed as of June 2026; Kimi K2.6 and
  GLM-4.5-Air free variants removed June 2026; Nex-N2-Pro (`nex-agi/nex-n2-pro:free`)
  removed June 2026; Poolside Laguna XS 2 (`poolside/laguna-xs.2:free`) removed July 2026.
  Seven more free variants delisted July 2026: Qwen3-Coder (`qwen/qwen3-coder:free`),
  Tencent Hy3 (`tencent/hy3:free`), Qwen3-Next 80B (`qwen/qwen3-next-80b-a3b-instruct:free`),
  Hermes 3 Llama 3.1 405B, Llama 3.3 70B and Llama 3.2 3B (`:free` OpenRouter variants —
  Groq's Llama 3.3 70B is unaffected), and Dolphin-Mistral 24B Venice.
- Recently-appeared free variants (Aug 2026 scan): Poolside Laguna S 2.1
  (`poolside/laguna-s-2.1:free`) and Laguna XS 2.1 (`poolside/laguna-xs-2.1:free`), both
  262k — Poolside variants churn weekly; Ling-3.0-flash (`inclusionai/ling-3.0-flash:free`,
  262k); OpenAI gpt-oss-20b (`openai/gpt-oss-20b:free`, 131k — first free OpenAI-lineage
  variant); and an expanded NVIDIA Nemotron 3 free family (Super 120B A12B, Nano 30B A3B,
  Nano Omni 30B, Nano 12B V2 VL, Nano 9B V2, and the 3.5 Content Safety classifier).
  Google's Lyria 3 music-generation previews also surfaced as free — out of scope for the
  text-LLM roster.
- Free models use `pricing.prompt == "0"` in API — detectable programmatically

### Cerebras Free Tier
- **Endpoint:** `api.cerebras.ai`
- **Setup:** Create account at cloud.cerebras.ai — no payment required
- **Best model:** Qwen3-235B-A22B (instruct only — thinking mode deprecated Nov 2025)
- **Rate limits:** 10 RPM, 14,400 RPD, 1M tokens/min
- Also available: Llama 3.3 70B, Llama 3.1 8B
- **Key caveat:** Non-thinking instruct only. GPQA ~70, not 81.1 (thinking score).
  Volume play (14,400 RPD), not quality play. Useful for classification, extraction,
  and bulk tasks that don't require deep reasoning.
- Data privacy: check current terms — policy may differ from API-first providers

### GitHub Models Free Tier
- **Endpoint:** `models.inference.ai.azure.com`
- **Setup:** GitHub account required, access via github.com/marketplace/models
- **Available models:** GPT-OSS-120B, o3-mini, Llama 4 Scout, Phi-4, others
- **Rate limits:** Vary by model — o3-mini: 50 RPD; GPT-OSS-120B: check marketplace
- Best for spot reasoning tasks (o3-mini at 50 RPD) or diversity overflow
- Uses Azure-backed infrastructure — generally reliable

### SambaNova Free Tier
- **Endpoint:** `api.sambanova.ai`
- **Setup:** Create account at cloud.sambanova.ai
- **Available models:** DeepSeek-R1, Llama 3.3 70B, QwQ-32B
- **Rate limits:** Verify current limits — historically generous for inference demos
- SambaNova Cloud focuses on speed (custom hardware); worth benchmarking latency

---

## Free Tier Benchmark Comparison (April 2026)

Verified scores from primary sources. Caveats noted inline. This table guides
routing decisions — eval harness (Phase 3) provides Genesis-specific validation.

| Model | Provider | MMLU-Pro | GPQA | LiveCodeBench | AIME | Free Limit |
|---|---|---|---|---|---|---|
| Qwen3.6+ Preview | OpenRouter | 88.5 | **90.4** | **87.1** | 95.3 | Verify — preview, may flip paid |
| Kimi K2.5 | NVIDIA NIM | 87.1 | 87.6 | SWE 76.8% | 96.1 | ~5,000 credits (not unlimited) |
| Gemma 4 27B Dense | OpenRouter | 85.2 | 84.3 | 80.0 | 89.2 | free `:free` |
| Gemini 2.5 Flash | Google | — | 82.8 | 63.9 | 72.0 | 250 RPD |
| o3-mini | GitHub Models | — | 74.9 | 96.3 (HE) | 97.3 | 50 RPD |
| DeepSeek-R1 | OpenRouter | 84.0 | 71.5 | 65.9 | 87.5 | 1,000 RPD ($10 bal.) |
| Qwen3-235B *(no thinking)* | Cerebras | ~75 | ~70 | ~62 | ~60 | 14,400 RPD |
| Qwen3-Coder 480B | OpenRouter | — | — | SWE 69.6 | — | `:free` removed July 2026 (paid only) |
| Llama 3.3 70B | Groq | 68.9 | 50.5 | 88.4 (HE) | ~30 | 1,000 RPD |
| Mistral Large 3 | Mistral | ~75† | 43.9 | 90.2 (HE) | — | ~1,440 RPD (2 RPM) |
| Mistral Small 3.2 | Mistral | 69.1 | — | 92.9 (HE+) | — | ~43,200 RPD (30 RPM) |
| Trinity Large | OpenRouter | 75.2 | 63.3 | — | 24.0 | free until Apr 22 |

**Reading this table:**
- **GPQA** = graduate-level reasoning (higher = better analytical tasks)
- **LiveCodeBench** = code generation on novel problems (HE = HumanEval, not directly comparable)
- **AIME** = competition math (proxy for multi-step reasoning)
- **†** = estimated from related benchmarks, not official
- **SWE** = SWE-bench Verified (end-to-end bug fixing, different scale)

**Key takeaways for routing:**
- Qwen3.6+ is the quality leader IF free tier holds (preview period, no end date published)
- Cerebras qwen3-235b is the volume leader (14,400 RPD) for classification/extraction
- o3-mini is the reasoning reserve (50 RPD) for hardest analytical tasks
- Gemma 4 27B is the reliable middle ground (free, decent quality, no preview expiry)
- Mistral Small 3.2 is the high-throughput option (30 RPM) for classification

---

## Pending Evaluation

Models requiring benchmark or free-tier verification before routing decisions:

- **Qwen3.6+ Preview** — Free during preview, but no published end date. May collect
  prompt data. Verify free status weekly. Routing must have fallback path.
- **Trinity Large (OpenRouter)** — Free until April 22, 2026. Benchmark before expiry
  to evaluate paid tier viability.
- **Kimi K2.5 on NIM** — Confirmed K2.5 (not K2), but ~5,000 credit cap means
  limited total usage. Not a long-term free source.
- **SambaNova models** — Rate limits and data terms unverified. Worth a latency
  benchmark given custom hardware claims.
- **Cohere rerank-3.5** — 10 RPM free. Not a generative model — for retrieval
  reranking only. Evaluate for memory recall chain improvement.
- **Cohere North Mini Code (free)** — `cohere/north-mini-code:free`, 256k context,
  free on OpenRouter (detected June 2026). Coding-focused small model from a major
  provider. Benchmark scores unverified — evaluate as a free coding fallback before
  routing (its prior comparison target, Qwen3-Coder 480B `:free`, was delisted July 2026).
- **OpenAI gpt-oss-20b (free)** — `openai/gpt-oss-20b:free`, 131k context, free on
  OpenRouter (detected Aug 2026). OpenAI's open-weight 20B model — the first free
  OpenAI-lineage option in the pool. Benchmark scores unverified. Evaluate as a free
  reasoning/extraction fallback; its distinct-provider lineage also makes it a candidate
  for disagreement-gate diversity where every other free option is Qwen/Llama/Nemotron.
- **NVIDIA Nemotron Nano 12B V2 VL (free)** — `nvidia/nemotron-nano-12b-v2-vl:free`,
  128k context, vision-language. A free small multimodal model — potential cheap
  fallback for image/screenshot reasoning when Gemini free limits are exhausted.
  Benchmark scores unverified.
- **Voyage AI voyage-3** — 200M token one-time free embeddings. Evaluate for
  Qdrant embedding quality vs. current embeddings.
- **NVIDIA Nemotron 3 Ultra 550B (free)** — 550B A55B MoE, 1M context, free on
  OpenRouter (`nvidia/nemotron-3-ultra-550b-a55b:free`). Largest free model
  available. A mid-size free sibling now also exists — Nemotron 3 Super 120B A12B
  (`nvidia/nemotron-3-super-120b-a12b:free`, 262k) — benchmark both together against
  existing heavy lifters for quality routing. Scores unverified.

---

## Effort Level Assignments

### Current State (as of 2026-04-12)

Effort levels are set **per-invocation** in code, not per-call-site in routing config.

| Dispatch Context | Model | Effort | Set In |
|-----------------|-------|--------|--------|
| Light reflection | Haiku | LOW | `reflection_bridge._effort_for_context()` |
| Deep reflection | Sonnet | HIGH | `reflection_bridge._effort_for_context()` |
| Strategic reflection | Opus | MAX | `reflection_bridge._effort_for_context()` |
| Task execution | Sonnet | MEDIUM | `session_config.build_task_config()` |
| Surplus compute | Sonnet | MEDIUM | `session_config.build_surplus_config()` |
| Foreground (user) | User's choice | User's choice | `/model` command or MCP |

### Research-Based Assessment

Per SWE-bench data and community analysis (April 2026):
- **Medium** is optimal for 80-90% of agentic coding (15-20% improvement over no-thinking)
- **High/Max** shows diminishing returns except for cross-file refactoring and logical debugging
- On simple tasks, High effort over-analyzes and over-engineers

### Observations

- **Deep reflection at HIGH seems correct** — reflections are multi-file analysis
- **Task execution at MEDIUM seems correct** — most tasks are standard coding
- **Surplus at MEDIUM seems correct** — brainstorms don't benefit from deep reasoning
- **Light reflection at LOW seems correct** — just signal classification
- **Strategic at MAX may be overkill** — only Opus already has high baseline logic; MAX adds nuance but at significant cost/latency. Worth testing HIGH instead.

### Quick Wins (Code Changes Only)

1. Test strategic reflections at HIGH instead of MAX — change one line in `_effort_for_context()`
2. Consider MEDIUM for some deep reflections that are routine (e.g., daily memory flush)

### V4 Path: Per-Call-Site Effort in Routing Config

To enable per-call-site effort tuning:
1. Add `effort_override: str | None` field to `CallSiteConfig` in `routing/types.py`
2. Update `model_routing.yaml` schema to accept `effort:` per call site
3. Have the CC invoker read effort from the routing config when dispatching
4. Track effort level in `call_site_last_run` for empirical analysis

This would allow: Low for fact extraction (#9), Medium for standard review (#17),
High for adversarial review (#20) — without changing application code.

---

## Effort Level Assignments

### Current State (as of 2026-04-12)

Effort levels are set **per-invocation** in code, not per-call-site in routing config.

| Dispatch Context | Model | Effort | Set In |
|-----------------|-------|--------|--------|
| Light reflection | Haiku | LOW | `reflection_bridge._effort_for_context()` |
| Deep reflection | Sonnet | HIGH | `reflection_bridge._effort_for_context()` |
| Strategic reflection | Opus | MAX | `reflection_bridge._effort_for_context()` |
| Task execution | Sonnet | MEDIUM | `session_config.build_task_config()` |
| Surplus compute | Sonnet | MEDIUM | `session_config.build_surplus_config()` |
| Foreground (user) | User's choice | User's choice | `/model` command or MCP |

### Research-Based Assessment

Per SWE-bench data and community analysis (April 2026):
- **Medium** is optimal for 80-90% of agentic coding (15-20% improvement over no-thinking)
- **High/Max** shows diminishing returns except for cross-file refactoring and logical debugging
- On simple tasks, High effort over-analyzes and over-engineers

### Observations

- **Deep reflection at HIGH seems correct** — reflections are multi-file analysis
- **Task execution at MEDIUM seems correct** — most tasks are standard coding
- **Surplus at MEDIUM seems correct** — brainstorms don't benefit from deep reasoning
- **Light reflection at LOW seems correct** — just signal classification
- **Strategic at MAX may be overkill** — only Opus already has high baseline logic; MAX adds nuance but at significant cost/latency. Worth testing HIGH instead.

### Quick Wins (Code Changes Only)

1. Test strategic reflections at HIGH instead of MAX — change one line in `_effort_for_context()`
2. Consider MEDIUM for some deep reflections that are routine (e.g., daily memory flush)

### V4 Path: Per-Call-Site Effort in Routing Config

To enable per-call-site effort tuning:
1. Add `effort_override: str | None` field to `CallSiteConfig` in `routing/types.py`
2. Update `model_routing.yaml` schema to accept `effort:` per call site
3. Have the CC invoker read effort from the routing config when dispatching
4. Track effort level in `call_site_last_run` for empirical analysis

This would allow: Low for fact extraction (#9), Medium for standard review (#17),
High for adversarial review (#20) — without changing application code.

---

## Last Reviewed
**2026-10-07** — NIM V4.1 Flash stopped answering on one install's account (probes in the Nvidia NIM entry); `nvidia-nim-deepseek` left every chain, replaced by `deepseek-flash` (DeepSeek's own API: `deepseek-flash` is V4.1 Flash, answered in 0.8-1.2 s, prepaid) then `openrouter-deepseek-flash`. `gemini-free-latest` (`gemini-flash-latest`) declared but left out of chains: it resolved to 3.8 Flash, the same model and quota as `gemini-free`.

**2026-08-19** — NIM routing repoint (live probe): DeepSeek V4-Pro EOL'd on NIM
(HTTP 410) and free Kimi K2.6 404s for-account, so Genesis retired `nvidia-nim-kimi`
and repointed `nvidia-nim-deepseek` from `deepseek-ai/deepseek-v4-pro` to
`deepseek-ai/deepseek-v4-flash-0731` (fast, free, valid JSON). GLM-5.2 / MiniMax-M3
respond on NIM but are too slow (~50-70s) to be primaries. Updated the Kimi 2.6 and
Nvidia NIM entries to reflect the probe. No new tiered models this pass.
**2026-08-02** — Automated free-model inventory now reports 17 OpenRouter free
variants (scanner re-baselined this run, so it flags all 17 as "new" with 0 removed;
effective trend ~18→17). Logged newly-visible free models from major providers:
OpenAI gpt-oss-20b (`openai/gpt-oss-20b:free`, 131k — first free OpenAI-lineage
variant) and NVIDIA Nemotron Nano 12B V2 VL (`nvidia/nemotron-nano-12b-v2-vl:free`,
128k, vision-language) added to Pending Evaluation; noted the expanded NVIDIA Nemotron 3
free family (Super 120B A12B, Nano 30B A3B, Nano Omni, Nano 9B V2, 3.5 Content Safety)
on the existing Ultra entry; added the Free Models Router (`openrouter/free`) and
Poolside Laguna XS 2.1 to OpenRouter Free Tier terms; added Gemma 4 26B A4B to the
OpenRouter "Includes" list. No pricing, benchmark, or context changes to tiered models.
Google Lyria 3 (music generation) and the Nemotron 3.5 Content Safety classifier were
detected as free but left unrouted — out of scope for the text-LLM roster.
**2026-07-26** — OpenRouter free model count dropped sharply ~26→18 (automated
inventory: 18 free, +2 new, −7 removed). Seven free variants delisted July 2026:
Qwen3-Coder (`qwen/qwen3-coder:free`), Tencent Hy3 (`tencent/hy3:free`), Qwen3-Next
80B (`qwen/qwen3-next-80b-a3b-instruct:free`), Hermes 3 Llama 3.1 405B, Llama 3.3 70B
and Llama 3.2 3B (`:free` OpenRouter variants — Groq's Llama 3.3 70B is unaffected),
and Dolphin-Mistral 24B Venice. Retired the Tencent Hy3 Pending Evaluation entry
(added 2026-07-12, delisted a week later before it could be benchmarked). Updated the
Qwen3-Coder 480B benchmark-table row (`:free` removed, paid only) and the OpenRouter
"Includes" list to drop it. Two new free variants detected (Poolside Laguna S 2.1,
Ling-3.0-flash, both 262k) — not promoted to a tier (Poolside variants churn weekly,
roster already well-covered on free tier); noted both in OpenRouter Free Tier terms.
2026-07-12 — OpenRouter free model count held at 26 (automated inventory:
26 free, +1 new, −1 removed); removed Poolside Laguna XS 2
(`poolside/laguna-xs.2:free`, delisted July 2026) — was never promoted to a
tier or Pending Evaluation, so no roster entry to retire; noted the removal in
OpenRouter Free Tier terms; detected new free model Tencent Hy3 (`tencent/hy3:free`,
262k context) — added to Pending Evaluation as a low-priority candidate (major
provider, benchmarks unverified, roster already well-covered on free tier).
2026-06-28 — OpenRouter free model count 27→26 (automated inventory:
26 free, +0 new, −1 removed); removed Nex-N2-Pro (`nex-agi/nex-n2-pro:free`,
delisted June 2026) — was never promoted to a tier or Pending Evaluation, so
no roster entry to retire; updated OpenRouter Free Tier count ~27→~26 and noted
the Nex-N2-Pro removal there. No new models detected this scan.
2026-06-21 — OpenRouter free model count 26→27 (automated inventory:
27 free, +1 new, −0 removed); detected new free model Cohere North Mini Code
(`cohere/north-mini-code:free`, 256k context) — added to Pending Evaluation as a
candidate free coding fallback (major provider, benchmarks unverified); updated
OpenRouter Free Tier count ~26→~27.
2026-06-14 — OpenRouter free model count 27→26 (automated inventory:
26 free, +1 new, −2 removed); removed Kimi K2.6 (`moonshotai/kimi-k2.6:free`)
and GLM-4.5-Air (`z-ai/glm-4.5-air:free`) free variants (delisted June 2026);
updated Kimi 2.6 entry to drop the now-removed OpenRouter `:free` variant (NIM
still available); detected new free model Nex-N2-Pro (`nex-agi/nex-n2-pro:free`,
262k context) — not promoted (unknown provider, no roster gap, no benchmarks).
2026-06-07 — Updated Kimi 2.6 free tier (added OpenRouter `:free` variant,
262k context); updated OpenRouter free model count (~27, was ~29); noted
DeepSeek V4 Flash free variant removal; added Nemotron 3 Ultra 550B to
Pending Evaluation (1M context, largest free model on OpenRouter).
2026-04-26 — updated GLM-5→5.1 (77.8% SWE, agent-focused), MiniMax M2.5→2.7
(GPT-4o class, best economics), Kimi K2.5→2.6 (1M+ context, retrieval king),
DeepSeek V4 specs (128K-512K context, corrected from 10M; updated pricing).
2026-04-14 — added free tier benchmark comparison table; added Cerebras, GitHub
Models, SambaNova free tier terms; updated OpenRouter with $10 balance info;
added Pending Evaluation section; added Qwen3-Coder 480B, Gemma 4, Trinity Large.
2026-04-12 — added effort level section with current assignments, research assessment, and V4 path.
2026-03-14 — added GPT-5.4 (computer use, compaction training, agentic focus);
noted co-orchestrator potential and disagreement gate use case for Genesis.
2026-03-03 — added Grok 4, GPT-5.2, GPT-5 Nano/Mini, Qwen 3.5 Plus,
Qwen3-Max-Thinking; added Mistral/Groq/OpenRouter free tiers; updated
Gemini entries; cross-referenced model routing registry

### Routing changes while requests are active

Model configuration reloads bind each request to one routing generation. An active
request finishes with its original delegate/model and reports that identity;
subsequent requests use the replacement. Same-alias model replacement preserves daily usage,
operator/account/authentication/quota holds and ambiguous legacy health. Only proven
retirement-only failure history can be cleared for a changed request identity.
See [reload and persisted health](../architecture/genesis-v3-model-routing-registry.md#reload-model-replacement-and-persisted-health)
for migration and rollback semantics. This behavior does not qualify any replacement
model for evaluation judging or novelty suppression.

Operator toggles act on current breaker bindings atomically with reload. Existing
pacing admissions survive same-name repoints and registered alias renames; each
captured generation retains its RPM interval. Current health snapshots project live
cloud resilience atomically with reload in full and readonly runtimes, while stale
snapshots remain read-only. Routed
trip events include health identity, and escalation ignores retired identities.
Retirement checking handles the observed LiteLLM APIError wrapper conservatively;
unknown or qualified statements retain the hold.

Captured API-key health retains breaker reasons and essential-site severity. Proven
retirement replacement begins a fresh escalation/notification incident and retires
old rows explicitly; ordinary account holds keep their existing incident history.

Ordinary provider renames retain incident ownership, outage age and notification
acknowledgments through restart; adding an independent sibling does not inherit
that history. Partial recovery persists cleared retirement provenance without
changing the existing two-success recovery threshold.


Daily counters retain exact configured names; cross-alias counter migration is separate
follow-up work. Removed provider bindings retire ownerless incidents. Restoration writes
only completed state, and validated pre-trip failure evidence survives restart.
