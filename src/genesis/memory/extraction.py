"""Conversation entity/decision/relationship extraction.

Reads formatted conversation text and produces structured extractions:
entities, decisions, evaluations, action items — each with confidence
scores, typed relationships, and temporal context.

Uses the skill refiner prompt pattern (JSON in backticks, regex extraction,
validation, retry on parse failure).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from genesis.memory import judgment

logger = logging.getLogger(__name__)

# Proven extraction pattern from SkillRefiner (src/genesis/learning/skills/refiner.py)
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


EXTRACTION_PROMPT = """\
You are analyzing a conversation between a user and an AI assistant (Genesis).
Extract the key entities, decisions, evaluations, and action items discussed.
Turns are labelled USER (the user's own words), GENESIS (the assistant), or
CONTEXT (text the system inserted: notifications, summaries of earlier
conversation, messages from other sessions). CONTEXT is never the user speaking:
never give its content provenance "user".

For each extraction, provide:
- content: A concise but complete description (1-3 sentences)
- type: One of: entity, decision, evaluation, action_item, preference, concept
- confidence: 0.0 to 1.0 (how certain are you this is correctly extracted?)
- entities: Named entities mentioned (tools, projects, people, organizations)
- relationships: Typed connections between entities
  - type: Preferred vocabulary: is_a, part_of, constrained_by, depends_on,
    supersedes, alternative_to, discussed_in, evaluated_for, decided,
    action_item_for, categorized_as, related_to, succeeded_by, preceded_by.
    Prefer is_a for category membership ("X is a voice device") and
    constrained_by for rules/decisions that govern an entity.
  - optionally add "confidence" (0.0-1.0) and "ambiguous": true when you
    are unsure the two names refer to distinct known things
- temporal: Date or time reference if mentioned (ISO format preferred)
- speech_act: What KIND of statement this is (its force):
  - "rule" — a standing directive/policy ("always X", "never Y", "must Z")
  - "decision" — a settled choice ("we'll use X", "going with Y")
  - "correction" — fixing a prior mistaken belief ("actually it's X, not Y")
  - "observation" — a neutral noted fact (DEFAULT when unsure)
  - "claim" — an asserted belief that could be contested
  - "preference" — a like/dislike/leaning ("I prefer X")
  - "question" — an open question
  (type=decision usually implies speech_act="decision"; a governing rule ⇒ "rule")
- speech_act_confidence: 0.0-1.0 — how sure you are of the speech_act label
- provenance: WHO asserted this — "user" (the user stated it), "external"
  (quoted from a source/doc/third party), or "self_inference" (Genesis inferred
  it rather than being directly told). Omit if unclear.
- durability: "permanent" (a lasting truth/rule/decision — DEFAULT) or
  "temporary" (transient context that will go stale, e.g. "waiting on CI",
  "currently debugging X"). Only mark "temporary" when it will clearly stop
  being relevant — a wrong "temporary" causes the memory to be forgotten.
- expires_at: for "temporary" only — ISO date/time it stops being relevant, if
  known (otherwise omit)
- preference_domain: for speech_act="preference" only — the DOMAIN the
  preference is scoped to, 1-3 lowercase words ("work", "vehicles", "food",
  "code style"). A preference is rarely universal: capturing its domain lets a
  later conflicting preference coexist as a different-context truth instead of
  overwriting this one. Omit if the preference is genuinely general.

For each extraction that has a temporal reference AND describes a concrete
action (something that happened, was decided, or will happen), additionally
provide an "event" object with:
- subject: who/what performed the action (e.g., "maintainer", "Genesis", "user")
- verb: what happened, past tense (e.g., "closed", "deferred", "evaluated")
- object: what was affected (e.g., "PR #773", "fact-checker rework")

Only include the event object when there is both a clear temporal reference
AND a concrete action with a subject and verb. Not all extractions are events.

Focus on DURABLE KNOWLEDGE — facts, decisions, and insights that will be
valuable weeks or months from now. Target 3-8 high-quality extractions per
segment. Quality over quantity.

DO extract: architectural decisions, design rationale, bug root causes,
tool/project evaluations, user preferences, external concepts introduced,
lessons learned, non-obvious technical insights,
user-world events (conferences, meetings, deadlines, job applications,
career changes), user goals and aspirations (explicit or strongly implied),
people the user mentions by name with their role/relationship context.

DO NOT extract:
- Session narration ("merged to main", "committed changes", "pushed to remote")
- Test/build status ("67 tests passed", "all checks green", "batch 3 committed")
- Point-in-time metrics (memory %, budget numbers, CPU usage, queue depths)
- Investigation play-by-play ("[investigation] checked X", "searched for Y")
- Model/session configuration ("Opus set for session", "effort set to high")
- File path inventories without context ("Files to modify: src/a.py, src/b.py")
- Git operations (commit hashes, merge descriptions, branch operations)
- Routine procedural decisions ("decided to create new commit instead of amending")

DO extract as type "procedure_candidate":
- Non-obvious approaches that worked (the fix was X instead of Y because Z)
- Workarounds for tools or systems (e.g., "HA Supervisor requires full
  uninstall/reinstall to pick up code changes")
- Multi-step processes figured out through investigation
- Recovery patterns: tried A, it failed, the fix was B
- Context-dependent knowledge: this only works when condition C

A procedure_candidate extraction should include:
- content: what to do (the procedure itself)
- scenario: when this applies (natural language trigger condition)
- entities: tools, systems, services involved

Do NOT extract as procedure_candidate:
- Obvious operations (git commit, pip install, standard CLI usage)
- One-time fixes specific to this exact situation with no reuse value
- Debugging steps that only apply to this particular bug

Respond with a JSON object inside backticks containing:
1. "extractions" — array of extracted facts
2. "session_keywords" — array of keywords from this conversation (proper nouns,
   technical terms, action verbs, project names, tool names)
3. "session_topic" — one-line summary of what this conversation was about

```json
{
  "extractions": [
    {
      "content": "Agentmail — email infrastructure service for AI agents, evaluated positively from YouTube video review",
      "type": "evaluation",
      "confidence": 0.9,
      "entities": ["Agentmail"],
      "relationships": [
        {"from": "Agentmail", "to": "Genesis outreach", "type": "evaluated_for"},
        {"from": "Agentmail", "to": "P-3", "type": "categorized_as"}
      ],
      "temporal": "2026-03-17",
      "speech_act": "claim",
      "speech_act_confidence": 0.8,
      "provenance": "external",
      "durability": "permanent",
      "event": {"subject": "Genesis", "verb": "evaluated", "object": "Agentmail"}
    },
    {
      "content": "User registered for AI Conference, June 15-17 — plans to network with AGI researchers",
      "type": "action_item",
      "confidence": 0.95,
      "entities": ["AI Conference"],
      "relationships": [],
      "temporal": "2026-06-15",
      "event": {"subject": "user", "verb": "registered", "object": "AI Conference June 15-17"}
    },
    {
      "content": "User applied for Solutions Engineer role at Salesforce via Workday",
      "type": "action_item",
      "confidence": 0.9,
      "entities": ["Salesforce", "Workday"],
      "relationships": [],
      "temporal": "2026-05-12",
      "event": {"subject": "user", "verb": "applied", "object": "Solutions Engineer at Salesforce"}
    },
    {
      "content": "User prefers muted colors for work materials, not for personal projects",
      "type": "preference",
      "confidence": 0.85,
      "entities": [],
      "relationships": [],
      "speech_act": "preference",
      "speech_act_confidence": 0.9,
      "provenance": "user",
      "durability": "permanent",
      "preference_domain": "work"
    }
  ],
  "session_keywords": ["agentmail", "email", "outreach", "evaluation"],
  "session_topic": "Evaluation of Agentmail email infrastructure for Genesis outreach"
}
```

If the conversation contains no extractable substance, return:
`{"extractions": [], "session_keywords": [], "session_topic": ""}`

Here is the conversation to analyze:

{conversation_text}
"""

RETRY_PROMPT = """\
Your previous response could not be parsed as valid JSON. Please try again.
Respond with ONLY a JSON object inside triple backticks. Example format:

```json
{"extractions": [{"content": "...", "type": "entity", "confidence": 0.8, "entities": ["..."], "relationships": [], "temporal": null}], "session_keywords": ["keyword1"], "session_topic": "One-line topic"}
```
"""


@dataclass
class Extraction:
    """A single extracted entity/decision/evaluation from a conversation."""

    content: str
    extraction_type: str  # entity, decision, evaluation, action_item, preference, concept, procedure_candidate
    confidence: float
    entities: list[str] = field(default_factory=list)
    relationships: list[dict] = field(default_factory=list)
    temporal: str | None = None
    scenario: str | None = None  # "when to use this" — procedure_candidate extractions only
    # SVO event fields (populated when extraction describes a concrete action)
    event_subject: str | None = None
    event_verb: str | None = None
    event_object: str | None = None
    # MW-1 Tier-0 judgment axes — WRITE-ONLY (consumers = MW-4 ranking/TTL,
    # MW-5 protection). See memory/judgment.py. speech_act/durability default
    # to the neutral, unprotected/non-expiring values; assertion_provenance and
    # expires_at default NULL = unclassified.
    speech_act: str = "observation"
    speech_act_confidence: float = 0.5
    assertion_provenance: str | None = None
    durability: str = "permanent"
    expires_at: str | None = None
    # Domain a preference is scoped to (speech_act="preference" only; open
    # vocab, normalized lowercase). # GROUNDWORK(mw-4-preference-domain)
    preference_domain: str | None = None


@dataclass
class ExtractionResult:
    """Result of extracting from a conversation chunk."""

    extractions: list[Extraction]
    chunk_line_start: int
    chunk_line_end: int
    raw_response: str | None = None
    parse_error: str | None = None
    session_keywords: list[str] = field(default_factory=list)
    session_topic: str = ""


def build_extraction_prompt(conversation_text: str) -> str:
    """Build the extraction prompt for an LLM call.

    Uses string replace instead of .format() because the prompt template
    contains JSON examples with literal braces that would conflict.
    """
    return EXTRACTION_PROMPT.replace("{conversation_text}", conversation_text)


@dataclass
class ParsedResponse:
    """Parsed extraction response with optional session metadata."""

    extractions: list[Extraction]
    session_keywords: list[str] = field(default_factory=list)
    session_topic: str = ""


def parse_extraction_response(text: str) -> list[Extraction]:
    """Parse LLM response into Extraction objects (legacy interface).

    Uses the proven refiner pattern: extract JSON from backtick block,
    fall back to raw text, validate structure.

    Raises ValueError on parse failure (caller should retry or skip).
    """
    parsed = parse_extraction_response_full(text)
    return parsed.extractions


def parse_extraction_response_full(text: str) -> ParsedResponse:
    """Parse LLM response into extractions + session keywords/topic.

    Handles both formats:
    - New: {"extractions": [...], "session_keywords": [...], "session_topic": "..."}
    - Legacy: [...] (bare array of extractions)

    Raises ValueError on parse failure.
    """
    match = _JSON_BLOCK_RE.search(text)
    raw = match.group(1).strip() if match else text.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # LLMs often produce invalid \escapes in JSON (e.g., file paths).
        # Attempt to fix by escaping lone backslashes before re-parsing.
        try:
            import re as _re
            sanitized = _re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', raw)
            data = json.loads(sanitized)
        except json.JSONDecodeError as exc2:
            raise ValueError(f"Failed to parse extraction JSON: {exc2}") from exc2

    # Handle new object format with extractions + metadata
    session_keywords: list[str] = []
    session_topic: str = ""

    if isinstance(data, dict):
        session_keywords = [
            str(k).lower().strip() for k in data.get("session_keywords", [])
            if isinstance(k, str) and k.strip()
        ]
        session_topic = str(data.get("session_topic", "")).strip()
        data = data.get("extractions", [])

    if not isinstance(data, list):
        raise ValueError(f"Expected JSON array, got {type(data).__name__}")

    extractions: list[Extraction] = []
    for item in data:
        if not isinstance(item, dict):
            continue

        content = item.get("content", "").strip()
        if not content:
            continue

        ext_type = item.get("type", "entity")
        if ext_type not in (
            "entity", "decision", "evaluation",
            "action_item", "preference", "concept",
            "procedure_candidate",
        ):
            ext_type = "entity"

        confidence = item.get("confidence", 0.5)
        if not isinstance(confidence, (int, float)):
            confidence = 0.5
        confidence = max(0.0, min(1.0, float(confidence)))

        entities = item.get("entities", [])
        if not isinstance(entities, list):
            entities = []
        entities = [str(e) for e in entities if e]

        relationships = item.get("relationships", [])
        if not isinstance(relationships, list):
            relationships = []
        # Validate relationship structure. The optional per-relationship
        # confidence/ambiguous fields the prompt solicits must survive
        # parsing — record_extraction consumes them for entity_links
        # provenance (dropping them silently forces every link to
        # EXTRACTED at extraction-level confidence).
        valid_rels: list[dict] = []
        for rel in relationships:
            if isinstance(rel, dict) and "from" in rel and "to" in rel and "type" in rel:
                entry = {
                    "from": str(rel["from"]),
                    "to": str(rel["to"]),
                    "type": str(rel["type"]),
                }
                if "confidence" in rel:
                    entry["confidence"] = rel["confidence"]
                if "ambiguous" in rel:
                    entry["ambiguous"] = bool(rel["ambiguous"])
                valid_rels.append(entry)

        temporal = item.get("temporal")
        if temporal is not None:
            temporal = str(temporal)

        # Parse optional SVO event fields
        event_subject = None
        event_verb = None
        event_object = None
        event = item.get("event")
        if isinstance(event, dict):
            event_subject = str(event["subject"]) if event.get("subject") else None
            event_verb = str(event["verb"]) if event.get("verb") else None
            event_object = str(event["object"]) if event.get("object") else None

        # Parse optional scenario field (procedure_candidate extractions)
        scenario = item.get("scenario")
        if scenario is not None:
            scenario = str(scenario).strip() or None

        # MW-1 Tier-0 judgment axes — normalized to known values, defaulting
        # SAFE (unknown speech_act → observation/unprotected; unknown durability
        # → permanent/non-expiring; unknown provenance → None). See judgment.py.
        speech_act = judgment.normalize_speech_act(item.get("speech_act"))
        speech_act_confidence = judgment.clamp_unit(item.get("speech_act_confidence"))
        assertion_provenance = judgment.normalize_provenance(item.get("provenance"))
        durability = judgment.normalize_durability(item.get("durability"))
        expires_at = item.get("expires_at")
        if expires_at is not None:
            expires_at = str(expires_at).strip() or None
        preference_domain = judgment.normalize_preference_domain(
            item.get("preference_domain"), speech_act=speech_act
        )

        extractions.append(Extraction(
            content=content,
            extraction_type=ext_type,
            confidence=confidence,
            entities=entities,
            relationships=valid_rels,
            temporal=temporal,
            scenario=scenario,
            event_subject=event_subject,
            event_verb=event_verb,
            event_object=event_object,
            speech_act=speech_act,
            speech_act_confidence=speech_act_confidence,
            assertion_provenance=assertion_provenance,
            durability=durability,
            expires_at=expires_at,
            preference_domain=preference_domain,
        ))

    return ParsedResponse(
        extractions=extractions,
        session_keywords=session_keywords,
        session_topic=session_topic,
    )


def extractions_to_store_kwargs(
    extraction: Extraction,
    *,
    source_session_id: str | None = None,
    transcript_path: str | None = None,
    source_line_range: tuple[int, int] | None = None,
) -> dict:
    """Convert an Extraction to kwargs for MemoryStore.store().

    Returns a dict ready to be unpacked as **kwargs to store().
    """
    now_iso = datetime.now(UTC).isoformat()

    tags = list(extraction.entities)
    tags.append(extraction.extraction_type)
    if extraction.temporal:
        tags.append(extraction.temporal)

    return {
        "content": extraction.content,
        "source": "session_extraction",
        "memory_type": "episodic",
        "tags": tags,
        "confidence": extraction.confidence,
        "auto_link": True,
        "source_session_id": source_session_id,
        "transcript_path": transcript_path,
        "source_line_range": source_line_range,
        "extraction_timestamp": now_iso,
        "source_pipeline": "harvest",
        "valid_at": extraction.temporal,
        # MW-1 Tier-0 judgment axes — write-only (consumers MW-4/MW-5).
        "speech_act": extraction.speech_act,
        "speech_act_confidence": extraction.speech_act_confidence,
        "assertion_provenance": extraction.assertion_provenance,
        "durability": extraction.durability,
        "expires_at": extraction.expires_at,
        "preference_domain": extraction.preference_domain,
    }
