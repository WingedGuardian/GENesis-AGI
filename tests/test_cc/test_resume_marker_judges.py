"""The done-marker judges: prompt loading, answer parsing, and the decision.

The rule under test is that a session is marked only when no veto fired, both
judges said DONE with high confidence, and the auditor said CONFIRM, and that
every failure (no route, a failed call, an unparseable answer, an exception)
ends without a mark.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from genesis.cc.resume_marker import judges
from genesis.cc.resume_marker.judges import StageResult, decide

_GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "resume_marker_golden.json"


@pytest.fixture
def transcript(tmp_path):
    """The synthetic transcript; its last turn is a DONE-looking ending with no veto."""
    path = tmp_path / "session.jsonl"
    path.write_text(json.loads(_GOLDEN.read_text())["transcript"])
    return path


# ── prompts ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name", [judges.JUDGE_A_PROMPT, judges.JUDGE_B_PROMPT, judges.AUDITOR_PROMPT]
)
def test_prompt_has_one_placeholder_and_keeps_its_json_braces(name):
    template = judges.load_prompt(name)
    assert template.count(judges.PLACEHOLDER) == 1
    filled = judges.fill(template, "BLOCK {with} braces")
    assert judges.PLACEHOLDER not in filled
    assert "BLOCK {with} braces" in filled
    assert '{"verdict":"' in filled  # the literal JSON answer shape survives the fill


def test_judge_prompts_ask_for_the_judge_shape_and_the_auditor_for_its_own():
    assert '"confidence":"high|medium|low"' in judges.load_prompt(judges.JUDGE_A_PROMPT)
    assert '"confidence":"high|medium|low"' in judges.load_prompt(judges.JUDGE_B_PROMPT)
    assert '"verdict":"CONFIRM|REFUTE|UNSURE"' in judges.load_prompt(judges.AUDITOR_PROMPT)


# ── parsing ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            '{"verdict":"DONE","confidence":"high","reason":"merged"}',
            {"verdict": "DONE", "confidence": "high", "reason": "merged"},
        ),
        (
            '```json\n{"verdict":"not_done","confidence":"HIGH","reason":"r"}\n```',
            {"verdict": "NOT_DONE", "confidence": "high", "reason": "r"},
        ),
        (
            'Here you go: {"verdict":"ABSTAIN","confidence":"low"} thanks',
            {"verdict": "ABSTAIN", "confidence": "low", "reason": ""},
        ),
        ('{"verdict":"MAYBE","confidence":"high"}', None),
        ('{"verdict":"DONE","confidence":"certain"}', None),
        ('{"verdict":"DONE",', None),
        ("no json at all", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_judge(content, expected):
    assert judges.parse_judge(content) == expected


def test_parse_judge_caps_the_reason():
    got = judges.parse_judge('{"verdict":"DONE","confidence":"high","reason":"%s"}' % ("x" * 900))
    assert len(got["reason"]) == 300


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"verdict":"CONFIRM","reason":"ok"}', {"verdict": "CONFIRM", "reason": "ok"}),
        ('{"verdict":"refute","reason":"quote"}', {"verdict": "REFUTE", "reason": "quote"}),
        ('{"verdict":"DONE","reason":"x"}', None),
        ("garbage", None),
        (None, None),
    ],
)
def test_parse_audit(content, expected):
    assert judges.parse_audit(content) == expected


# ── decide() truth table ─────────────────────────────────────────────────────


def _j(verdict="DONE", confidence="high", failed=False):
    return StageResult(verdict, confidence, "r", "m", failed=failed)


def _a(verdict="CONFIRM", failed=False):
    return StageResult(verdict, None, "r", "m", failed=failed)


@pytest.mark.parametrize(
    ("veto", "ja", "jb", "aud", "verdict"),
    [
        (None, _j(), _j(), _a(), judges.MARK),
        ("A", _j(), _j(), _a(), judges.VETO),
        ("B", None, None, None, judges.VETO),
        (None, _j(), _j("NOT_DONE"), None, judges.NOT_DONE),
        (None, _j("NOT_DONE", "low"), _j(), None, judges.NOT_DONE),
        (None, _j(), _j("DONE", "medium"), None, judges.ABSTAIN),
        (None, _j("ABSTAIN", "high"), _j(), None, judges.ABSTAIN),
        (None, _j(), _j(), _a("REFUTE"), judges.REFUTED),
        (None, _j(), _j(), _a("UNSURE"), judges.ABSTAIN),
        # an answered NOT_DONE settles it even beside a failed or missing judge
        (None, _j(failed=True), _j("NOT_DONE"), None, judges.NOT_DONE),
        (None, _j("NOT_DONE", "medium"), _j(failed=True), None, judges.NOT_DONE),
        (None, None, _j("NOT_DONE"), None, judges.NOT_DONE),
        # a failed judge's placeholder never counts as a NOT_DONE answer
        (None, _j("NOT_DONE", failed=True), _j(), _a(), judges.FAILED),
        # every failure: never a mark, and FAILED so it is never cached
        (None, _j(failed=True), _j(), _a(), judges.FAILED),
        (None, _j(), _j(failed=True), _a(), judges.FAILED),
        (None, _j(), _j(), _a(failed=True), judges.FAILED),
        (None, _j(), _j(), None, judges.FAILED),
        (None, None, _j(), _a(), judges.FAILED),
        # a failed judge whose placeholder verdict reads DONE/high still fails
        (None, _j("DONE", "high", failed=True), _j(), _a(), judges.FAILED),
        (None, _j(), _j(), _a("CONFIRM", failed=True), judges.FAILED),
    ],
)
def test_decide(veto, ja, jb, aud, verdict):
    decision = decide(veto, "why" if veto else None, ja, jb, aud)
    assert decision.verdict == verdict
    assert decision.mark is (verdict == judges.MARK)


# ── the calls, against a fake headless runner ───────────────────────────────


def _site_of(prompt):
    if prompt.startswith("You are reviewing"):
        return judges.JUDGE_A_SITE
    if prompt.startswith("SESSION MATERIAL"):
        return judges.JUDGE_B_SITE
    if prompt.startswith("You are an adversarial auditor"):
        return judges.AUDITOR_SITE
    raise AssertionError("unknown prompt")


def _envelope(text):
    return json.dumps({"type": "result", "is_error": False, "result": text})


class FakeHeadless:
    """Stands in for run_headless_json. Answers per site: model text, a status
    dict (timeout / failed / raw stdout), or an exception."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    async def __call__(self, prompt, *, model, timeout_s, **kwargs):
        site = _site_of(prompt)
        self.calls.append((site, prompt, model, timeout_s, kwargs))
        answer = self.answers[site]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            return answer
        return {"status": "ok", "stdout": _envelope(answer), "served_model": f"claude-{model}-x"}


@pytest.fixture
def headless(monkeypatch):
    def install(answers):
        fake = FakeHeadless(answers)
        monkeypatch.setattr(judges, "run_headless_json", fake)
        return fake

    return install


_DONE = '{"verdict":"DONE","confidence":"high","reason":"handed off"}'
_CONTEXT = {"mission": "Add a retry", "origin_prompt": "Please add a retry", "ledger": []}


def _sites(answer_a=_DONE, answer_b=_DONE, audit='{"verdict":"CONFIRM","reason":"none"}'):
    return {
        judges.JUDGE_A_SITE: answer_a,
        judges.JUDGE_B_SITE: answer_b,
        judges.AUDITOR_SITE: audit,
    }


async def test_classify_marks_when_every_stage_agrees(transcript, headless):
    fake = headless(_sites())
    decision = await judges.classify(transcript, **_CONTEXT)
    assert decision.mark
    assert decision.judge_a.model == "claude-sonnet-x"  # the served id, not the alias
    assert decision.audit.model == "claude-opus-x"
    by_site = {c[0]: c for c in fake.calls}
    assert [c[0] for c in fake.calls][2] == judges.AUDITOR_SITE
    assert by_site[judges.JUDGE_A_SITE][2] == by_site[judges.JUDGE_B_SITE][2] == "sonnet"
    assert by_site[judges.AUDITOR_SITE][2] == "opus"
    for _, prompt, _, timeout_s, kwargs in fake.calls:
        assert timeout_s == judges.TIMEOUT_S
        assert kwargs == {}  # default claude_path / no_mcp_config, as the other judges
        assert "{session_block}" not in prompt
    # the auditor reads the wider excerpt, not the judges' one
    assert len(by_site[judges.AUDITOR_SITE][1]) > len(by_site[judges.JUDGE_A_SITE][1])


async def test_classify_skips_the_auditor_unless_both_judges_say_done_high(transcript, headless):
    fake = headless(_sites(answer_b='{"verdict":"DONE","confidence":"medium","reason":"r"}'))
    decision = await judges.classify(transcript, **_CONTEXT)
    assert decision.verdict == judges.ABSTAIN
    assert judges.AUDITOR_SITE not in [c[0] for c in fake.calls]


async def test_an_open_ledger_row_goes_to_the_judges_not_a_veto(transcript, headless):
    fake = headless(_sites())
    ledger = [{"text": "the closing session drives PR 1 to merge", "status": "open"}]
    decision = await judges.classify(transcript, **{**_CONTEXT, "ledger": ledger})
    assert decision.veto is None and fake.calls
    assert "[open] the closing session drives PR 1 to merge" in fake.calls[0][1]


_TIMEOUT = {"status": "timeout"}
_FAILED = {"status": "failed", "reason": "exit_1"}


@pytest.mark.parametrize(
    "sites",
    [
        _sites(answer_a=_TIMEOUT),
        _sites(answer_b=_FAILED),
        _sites(answer_b=RuntimeError("boom")),  # the runner raised
        _sites(answer_a="I think it is done."),  # unparseable answer
        _sites(answer_a={"status": "ok", "stdout": "not json", "served_model": None}),
        _sites(
            answer_a={"status": "ok", "stdout": json.dumps({"is_error": True, "result": _DONE})}
        ),
        _sites(answer_a={"status": "ok", "stdout": json.dumps({"result": None})}),
        _sites(audit=_TIMEOUT),
        _sites(audit=_FAILED),
        _sites(audit="CONFIRM, probably"),
    ],
)
async def test_classify_never_marks_on_a_failure(sites, transcript, headless):
    headless(sites)
    decision = await judges.classify(transcript, **_CONTEXT)
    assert decision.verdict == judges.FAILED
    assert not decision.mark
