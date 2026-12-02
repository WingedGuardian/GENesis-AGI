"""The /resume done-marker classifier: vetoes, two judges, an auditor, and the decision.

A session is marked only when every stage agrees it is finished: no veto, judge A
and judge B both answer DONE with high confidence, and the auditor (a different,
stronger model told to refute by default) answers CONFIRM. A wrong mark hides live
work from the owner and a missing one costs little, so every failure (no route,
a failed call, an unparseable answer, an exception) ends as FAILED, never DONE,
and there are no fallback models: the session is simply judged again next run.

The prompts are the owner-editable CAPS files beside this module, filled by a
plain string replace because they contain literal JSON braces.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from genesis.cc.resume_marker import render, vetoes

logger = logging.getLogger(__name__)

JUDGE_A_SITE = "resume_done_judge_a"
JUDGE_B_SITE = "resume_done_judge_b"
AUDITOR_SITE = "resume_done_auditor"
# Measured: 1 of 40 judge answers was cut off at 600 tokens, 0 of 40 at 4,000.
MAX_TOKENS = 4000

_PROMPT_DIR = Path(__file__).resolve().parent
JUDGE_A_PROMPT = "RESUME_JUDGE_A.md"
JUDGE_B_PROMPT = "RESUME_JUDGE_B.md"
AUDITOR_PROMPT = "RESUME_AUDITOR.md"
PLACEHOLDER = "{session_block}"

VERDICTS = {"DONE", "NOT_DONE", "ABSTAIN"}
CONFS = {"high", "medium", "low"}
AUDIT_VERDICTS = {"CONFIRM", "REFUTE", "UNSURE"}

# Decision verdicts. FAILED means a stage could not answer: never cache it.
MARK, VETO, NOT_DONE, ABSTAIN, REFUTED, FAILED = (
    "MARK",
    "VETO",
    "NOT_DONE",
    "ABSTAIN",
    "REFUTED",
    "FAILED",
)


def load_prompt(name: str) -> str:
    return (_PROMPT_DIR / name).read_text(encoding="utf-8")


def fill(template: str, block: str) -> str:
    """Put the session text into a prompt. Not ``str.format``: the prompts hold literal JSON."""
    return template.replace(PLACEHOLDER, block)


def parse_judge(content: str | None) -> dict | None:
    """``{"verdict", "confidence", "reason"}`` from a judge's answer, or None if it is not one."""
    if not content:
        return None
    s = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    v, c = str(d.get("verdict", "")).upper(), str(d.get("confidence", "")).lower()
    if v not in VERDICTS or c not in CONFS:
        return None
    return {"verdict": v, "confidence": c, "reason": str(d.get("reason", ""))[:300]}


def parse_audit(content: str | None) -> dict | None:
    """``{"verdict", "reason"}`` from the auditor's answer, or None if it is not one."""
    if not content:
        return None
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    v = str(d.get("verdict", "")).upper()
    return {"verdict": v, "reason": str(d.get("reason", ""))[:400]} if v in AUDIT_VERDICTS else None


@dataclass(frozen=True)
class StageResult:
    """One model call's answer. ``failed`` replaces the verdict whenever the call
    produced no parseable answer; ``confidence`` is None for the auditor."""

    verdict: str | None
    confidence: str | None
    reason: str
    model: str | None
    failed: bool = False

    @property
    def done_high(self) -> bool:
        return not self.failed and self.verdict == "DONE" and self.confidence == "high"


@dataclass(frozen=True)
class Decision:
    verdict: str
    reason: str
    veto: str | None = None
    judge_a: StageResult | None = None
    judge_b: StageResult | None = None
    audit: StageResult | None = None

    @property
    def mark(self) -> bool:
        return self.verdict == MARK


async def _call(router: Any, site: str, prompt: str, parser) -> tuple[dict | None, str | None, str]:
    """Route one call. Returns ``(parsed, model, error)``; ``parsed`` is None on any failure."""
    if router is None:
        return None, None, "no router"
    try:
        result = await router.route_call(
            call_site_id=site,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=MAX_TOKENS,
            # The prompt carries transcript text; a replay could act on nothing.
            suppress_dead_letter=True,
        )
    except Exception as exc:
        logger.warning("resume marker: %s call raised %s", site, type(exc).__name__)
        return None, None, f"call raised {type(exc).__name__}"
    if not getattr(result, "success", False):
        return None, None, f"call failed: {(getattr(result, 'error', None) or '')[:200]}"
    model = getattr(result, "served_model", None) or getattr(result, "model_id", None)
    parsed = parser(getattr(result, "content", None))
    if parsed is None:
        return None, model, "unparseable answer"
    return parsed, model, ""


async def judge(router: Any, site: str, prompt_name: str, block: str) -> StageResult:
    parsed, model, error = await _call(
        router, site, fill(load_prompt(prompt_name), block), parse_judge
    )
    if parsed is None:
        return StageResult("ABSTAIN", "low", error, model, failed=True)
    return StageResult(parsed["verdict"], parsed["confidence"], parsed["reason"], model)


async def audit(router: Any, block: str) -> StageResult:
    parsed, model, error = await _call(
        router, AUDITOR_SITE, fill(load_prompt(AUDITOR_PROMPT), block), parse_audit
    )
    if parsed is None:
        return StageResult("UNSURE", None, error, model, failed=True)
    return StageResult(parsed["verdict"], None, parsed["reason"], model)


def decide(
    veto: str | None,
    veto_reason: str | None,
    judge_a: StageResult | None,
    judge_b: StageResult | None,
    audit_result: StageResult | None,
) -> Decision:
    """MARK only when no veto, both judges DONE/high, and the auditor CONFIRMs."""
    if veto:
        return Decision(VETO, veto_reason or f"veto {veto}", veto=veto)
    stages = {"judge_a": judge_a, "judge_b": judge_b, "audit": audit_result}
    # One answered NOT_DONE already rules out a mark, so it settles the verdict
    # even when the other judge failed (and spares a paid rejudge next run).
    if any(j and not j.failed and j.verdict == "NOT_DONE" for j in (judge_a, judge_b)):
        return Decision(NOT_DONE, "a judge said NOT_DONE", **stages)
    if judge_a is None or judge_b is None:
        return Decision(FAILED, "a judge did not run", **stages)
    for name, stage in (("judge A", judge_a), ("judge B", judge_b)):
        if stage.failed:
            return Decision(FAILED, f"{name}: {stage.reason}", **stages)
    if not (judge_a.done_high and judge_b.done_high):
        return Decision(
            ABSTAIN,
            f"judges {judge_a.verdict}/{judge_a.confidence}, {judge_b.verdict}/{judge_b.confidence}",
            **stages,
        )
    if audit_result is None:
        return Decision(FAILED, "the auditor did not run", **stages)
    if audit_result.failed:
        return Decision(FAILED, f"auditor: {audit_result.reason}", **stages)
    if audit_result.verdict == "CONFIRM":
        return Decision(MARK, "both judges DONE/high and the auditor confirmed", **stages)
    if audit_result.verdict == "REFUTE":
        return Decision(REFUTED, f"auditor refuted: {audit_result.reason}", **stages)
    return Decision(ABSTAIN, f"auditor unsure: {audit_result.reason}", **stages)


async def classify(
    router: Any,
    transcript_path: str | Path,
    *,
    mission: str | None,
    origin_prompt: str | None,
    ledger: list[dict],
    cutoff: datetime | None = None,
) -> Decision:
    """Run the whole pipeline on one session. Never raises for a model failure."""
    transcript = render.read_transcript(transcript_path, cutoff=cutoff)
    v, why = vetoes.veto(ledger, transcript["last_asst"])
    if v:
        return decide(v, why, None, None, None)
    block = render.session_block(
        mission=mission, origin_prompt=origin_prompt, ledger=ledger, transcript=transcript
    )
    ja, jb = await asyncio.gather(
        judge(router, JUDGE_A_SITE, JUDGE_A_PROMPT, block),
        judge(router, JUDGE_B_SITE, JUDGE_B_PROMPT, block),
    )
    audit_result = None
    if ja.done_high and jb.done_high:
        audit_result = await audit(
            router,
            render.audit_block(
                transcript_path,
                mission=mission,
                origin_prompt=origin_prompt,
                ledger=ledger,
                cutoff=cutoff,
            ),
        )
    return decide(None, None, ja, jb, audit_result)
