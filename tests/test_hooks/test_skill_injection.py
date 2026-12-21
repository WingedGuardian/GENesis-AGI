"""Tests for skill injection hook logic."""
from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

# Add scripts dirs to path for import
_scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_scripts_dir / "hooks"))
sys.path.insert(0, str(_scripts_dir))


def test_score_skill_name_match():
    from skill_injection_hook import _score_skill

    skill = {"name": "genesis-development", "description": "For building Genesis"}
    assert _score_skill(skill, ["genesis", "development"]) > 0.5


def test_score_skill_no_match():
    from skill_injection_hook import _score_skill

    skill = {"name": "youtube-fetch", "description": "Fetch YouTube videos"}
    assert _score_skill(skill, ["database", "migration"]) == 0.0


def test_score_skill_description_match():
    from skill_injection_hook import _score_skill

    skill = {
        "name": "evaluate",
        "description": "Evaluate technologies against Genesis architecture",
    }
    assert _score_skill(skill, ["evaluate", "technology"]) > 0.3


def test_score_skill_empty_keywords():
    from skill_injection_hook import _score_skill

    skill = {"name": "anything", "description": "whatever"}
    assert _score_skill(skill, []) == 0.0


def test_extract_keywords():
    from skill_injection_hook import _extract_keywords

    keywords = _extract_keywords("Can you help me debug the memory system?")
    assert "memory" in keywords
    assert "debug" in keywords
    assert "the" not in keywords
    assert "can" not in keywords


def test_extract_keywords_limit():
    from skill_injection_hook import _extract_keywords

    long_prompt = " ".join(f"word{i}" for i in range(50))
    keywords = _extract_keywords(long_prompt)
    assert len(keywords) <= 12


def test_catalog_parse_frontmatter():
    """Generate and load a catalog."""
    from generate_skill_catalog import _parse_frontmatter

    info = _parse_frontmatter(
        '---\nname: test-skill\ndescription: "A test"\n---\n# Content'
    )
    assert info["name"] == "test-skill"
    assert info["description"] == "A test"


def test_catalog_parse_frontmatter_no_yaml():
    from generate_skill_catalog import _parse_frontmatter

    info = _parse_frontmatter("# Just a heading\nSome content", fallback_name="fallback")
    assert info["name"] == "fallback"
    assert info["description"] == ""


def test_catalog_parse_folded_scalar():
    """YAML folded scalar (>) descriptions are joined into one line."""
    from generate_skill_catalog import _parse_frontmatter

    content = (
        "---\n"
        "name: my-skill\n"
        "description: >\n"
        "  This skill is used when developing,\n"
        "  debugging, or refactoring Genesis.\n"
        "---\n"
        "# Content\n"
    )
    info = _parse_frontmatter(content)
    assert info["name"] == "my-skill"
    assert "developing" in info["description"]
    assert "refactoring" in info["description"]
    # Should be joined into a single string, not contain ">"
    assert info["description"] != ">"


# --- Raw-point scoring (threshold repair) ---


def test_score_skill_raw_points_keyword_hit():
    """A single explicit-keyword hit scores 2 raw points."""
    from skill_injection_hook import _MIN_SCORE, _score_skill

    skill = {"name": "stealth-browser", "description": "", "keywords": ["selenium"]}
    assert _score_skill(skill, ["selenium"]) == 2.0
    assert _score_skill(skill, ["selenium"]) >= _MIN_SCORE


def test_score_skill_description_not_scored():
    """Description prose is not scored at all — only name/keyword hits count.

    A term appearing ONLY in the description scores 0 (the old scorer gave it
    1 point; two such incidental hits could reach the threshold and fire a
    spurious nudge — e.g. 'plan'→'usage plan' + 'out'→'timeout')."""
    from skill_injection_hook import _score_skill

    skill = {"name": "forecasting", "description": "predict future trends", "keywords": []}
    assert _score_skill(skill, ["trends"]) == 0.0
    # Two description-only hits still score 0 (the api-gateway FP class).
    ag = {
        "name": "api-gateway",
        "description": "REST API, usage plan, throttling, CORS, timeout errors",
        "keywords": [],
    }
    assert _score_skill(ag, ["plan", "out"]) == 0.0


def test_score_skill_name_match_is_whole_word():
    """Name matching is whole-word (token), not substring.

    'aws' matches the name token in 'aws-lambda'; 'awe' / 'awesome' do not
    (the old substring match let 'aws' hit 'awesome')."""
    from skill_injection_hook import _MIN_SCORE, _score_skill

    skill = {"name": "aws-lambda", "description": "serverless functions", "keywords": []}
    # One token of a multi-word name is supporting evidence, below the threshold.
    assert _score_skill(skill, ["aws"]) == 1.0
    assert _score_skill(skill, ["aws"]) < _MIN_SCORE
    assert _score_skill(skill, ["lambda"]) == 1.0
    assert _score_skill(skill, ["awesome"]) == 0.0
    assert _score_skill(skill, ["awe"]) == 0.0
    # The whole name, as a phrase in any separator, fires.
    assert _score_skill(skill, ["aws", "lambda"], "deploy it with aws lambda") >= _MIN_SCORE
    assert _score_skill(skill, ["aws", "lambda"], "use the aws-lambda skill") >= _MIN_SCORE


def test_score_skill_not_diluted_by_long_prompt():
    """Raw scoring: many unrelated prompt keywords must not dilute one hit.

    The old score/(2*n_keywords) normalization made a single keyword hit in
    a 12-keyword prompt score 2/24 < 0.1 — so keyword-rich prompts near-never
    fired a nudge.
    """
    from skill_injection_hook import _MIN_SCORE, _score_skill

    skill = {"name": "stealth-browser", "description": "", "keywords": ["selenium"]}
    keywords = ["selenium"] + [f"filler{i}" for i in range(11)]
    score = _score_skill(skill, keywords)
    assert score == 2.0
    assert score >= _MIN_SCORE


# --- Precision: name-token stoplist + vendor namespace gate ---


def test_stoplisted_name_tokens_no_longer_score():
    """'user' / 'genesis' are everyday words; a skill NAMED after one must not
    fire on every prompt that uses the word (see the measurement cited at
    _NAME_TOKEN_STOPLIST)."""
    from skill_injection_hook import _score_skill

    user_eval = {"name": "user_evaluate", "description": "", "keywords": []}
    gvoice = {"name": "genesis-voice", "description": "", "keywords": []}
    assert _score_skill(user_eval, ["user", "wants", "numbers"]) == 0.0
    assert _score_skill(gvoice, ["genesis", "memory", "recall"]) == 0.0
    # The distinctive half of each name still scores.
    assert _score_skill(user_eval, ["evaluate"]) == 2.0
    assert _score_skill(gvoice, ["voice"]) == 2.0


def test_stoplisted_word_still_scores_as_explicit_keyword():
    """The stoplist trims NAME tokens only; a declared keyword always scores."""
    from skill_injection_hook import _NAME_TOKEN_STOPLIST, _score_skill

    assert "browser" in _NAME_TOKEN_STOPLIST, "fixture needs a stoplisted word"
    skill = {"name": "browser-automation", "description": "", "keywords": ["browser"]}
    assert _score_skill(skill, ["browser"]) == 2.0
    bare = {"name": "browser-automation", "description": "", "keywords": []}
    assert _score_skill(bare, ["browser"]) == 0.0


def test_stoplist_is_one_frozen_constant():
    """One constant, not a scatter of per-skill exceptions."""
    import skill_injection_hook as hook

    assert isinstance(hook._NAME_TOKEN_STOPLIST, frozenset)
    assert {"genesis", "user", "plan", "planning", "model"} <= hook._NAME_TOKEN_STOPLIST
    stoplists = [
        n for n in vars(hook) if "STOPLIST" in n.upper()
    ]
    assert stoplists == ["_NAME_TOKEN_STOPLIST"], stoplists


def _lib_skill(library: Path, *parts: str) -> dict:
    return {
        "name": parts[-1],
        "description": "",
        "keywords": [],
        "tier": 2,
        "path": str(library.joinpath(*parts)),
    }


def test_vendor_gate_blocks_library_skill_without_vendor_token(tmp_path, monkeypatch):
    """'planning the report' must not reach the AWS bundle's 'planning' skill,
    and an un-stoplisted name word alone ('version checker', no vendor word)
    must not reach a vendor skill either — the gate needs the vendor named."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    planning = _lib_skill(tmp_path, "aws", "sagemaker-ai", "skills", "planning")
    checker = _lib_skill(tmp_path, "aws", "sagemaker-ai", "skills", "hyperpod-version-checker")
    assert hook._score_skill(planning, hook._extract_keywords("planning the report")) == 0.0
    assert hook._score_skill(checker, ["version", "checker"]) == 0.0


def test_vendor_gate_allows_skill_when_vendor_alias_present(tmp_path, monkeypatch):
    """'sagemaker model evaluation' names the vendor (alias), so the bundle's
    model-evaluation skill scores on 'evaluation' ('model' is stoplisted)."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    skill = _lib_skill(tmp_path, "aws", "sagemaker-ai", "skills", "model-evaluation")
    kws = hook._extract_keywords("sagemaker model evaluation")
    assert hook._score_skill(skill, kws) >= hook._MIN_SCORE


def test_vendor_gate_still_lets_aws_lambda_through(tmp_path, monkeypatch):
    """The deliberate whole-word behaviour survives the gate: 'aws lambda'
    names the vendor and both name tokens."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    skill = _lib_skill(tmp_path, "aws", "aws-serverless", "skills", "aws-lambda")
    assert (
        hook._score_skill(skill, hook._extract_keywords("aws lambda"), "aws lambda")
        == 2.0
    )


def test_vendor_gate_derives_vendor_from_path_not_a_hardcoded_list(tmp_path, monkeypatch):
    """An unknown bundle is gated by its own folder name, with no alias entry;
    a skill sitting directly in the library and a repo skill are not gated."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    acme = _lib_skill(tmp_path, "acme-corp", "bundle", "skills", "widget-tuner")
    assert hook._score_skill(acme, ["widget"]) == 0.0
    assert (
        hook._score_skill(acme, ["acme", "corp", "widget"], "acme corp widget-tuner")
        == 2.0
    )
    top_level = _lib_skill(tmp_path, "widget-tuner")
    assert hook._score_skill(top_level, ["widget"], "widget-tuner") == 2.0
    grouped = _lib_skill(tmp_path, "writing", "widget-tuner")
    assert hook._score_skill(grouped, ["widget"], "widget-tuner") == 2.0, "a grouping folder is not a vendor"
    repo = {"name": "widget-tuner", "keywords": [], "path": "src/genesis/skills/widget-tuner"}
    assert hook._score_skill(repo, ["widget"], "widget-tuner") == 2.0


def test_open_vendor_gate_skips_the_stoplist(tmp_path, monkeypatch):
    """A kept vendor skill whose whole name is stoplist words must still be
    reachable once its vendor is named — otherwise gate + stoplist delete it."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    planning = _lib_skill(tmp_path, "aws", "sagemaker-ai", "skills", "planning")
    deploy = _lib_skill(tmp_path, "aws", "deploy-on-aws", "skills", "deploy")
    assert hook._score_skill(planning, hook._extract_keywords("sagemaker planning")) >= hook._MIN_SCORE
    assert hook._score_skill(deploy, hook._extract_keywords("aws deploy my app")) >= hook._MIN_SCORE
    assert hook._score_skill(planning, hook._extract_keywords("planning the report")) == 0.0


def test_generic_words_do_not_open_the_vendor_gate(tmp_path, monkeypatch):
    """An open gate skips the stoplist, so the gate must not open on an
    everyday word: a Python 'lambda' is not a request for SageMaker skills."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    report = _lib_skill(tmp_path, "aws", "sagemaker-ai", "skills", "hyperpod-issue-report")
    model_eval = _lib_skill(tmp_path, "aws", "sagemaker-ai", "skills", "model-evaluation")
    kws = hook._extract_keywords("write a lambda that sorts the user report")
    assert hook._score_skill(report, kws) == 0.0
    kws = hook._extract_keywords("the amazon order model for this user issue")
    assert hook._score_skill(model_eval, kws) == 0.0
    assert hook._score_skill(report, kws) == 0.0


def test_vendor_folder_words_are_tokenized_like_the_prompt(tmp_path, monkeypatch):
    """The folder name goes through the prompt's own extractor: 'acme.io' opens
    on 'acme', and a folder with no extractable word and no alias is ungated
    rather than muted forever."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    dotted = _lib_skill(tmp_path, "acme.io", "bundle", "skills", "widget-tuner")
    assert hook._score_skill(dotted, ["widget"]) == 0.0
    assert (
        hook._score_skill(dotted, hook._extract_keywords("acme.io widget"), "acme.io widget-tuner")
        == 2.0
    )
    tiny = _lib_skill(tmp_path, "xy", "bundle", "skills", "widget-tuner")
    assert hook._score_skill(tiny, ["widget"], "widget-tuner") == 2.0


def test_malformed_catalog_path_does_not_raise(tmp_path, monkeypatch):
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path)
    for bad in (7, ["a"], None, ""):
        skill = {"name": "widget-tuner", "keywords": [], "path": bad}
        assert hook._score_skill(skill, ["widget"], "widget-tuner") == 2.0


def test_every_repo_skill_stays_reachable():
    """No skill shipped in this repo may be left with zero scorable signals —
    every name word stoplisted or too short, and no `keywords:`. (cc-update and
    genesis-development were, until they declared keywords.)"""
    import generate_skill_catalog as gen
    import skill_injection_hook as hook

    repo = Path(__file__).resolve().parents[2]
    scanned = 0
    unreachable = []
    for tier, d in ((1, repo / ".claude" / "skills"), (2, repo / "src" / "genesis" / "skills")):
        for skill in gen._scan_tier(d, tier, repo):
            scanned += 1
            words = skill["name"].lower().replace("-", " ").replace("_", " ").split()
            # A word counts only if the prompt extractor can actually emit it.
            usable = {w for w in words if hook._extract_keywords(w) == [w]}
            usable -= hook._NAME_TOKEN_STOPLIST
            kws = {
                k.lower() for k in skill.get("keywords", [])
                if hook._extract_keywords(k) == [k.lower()]
            }
            if not usable and not kws:
                unreachable.append(skill["name"])
    assert scanned >= 10, f"scanned only {scanned} skills; the enumeration is broken"
    assert unreachable == []


#: Everyday words that must never be a skill's frontmatter `keywords:` entry.
#: One keyword hit scores 2 = `_MIN_SCORE`, so each entry fires its skill ALONE
#: on any prompt that uses the word. This is NOT `_NAME_TOKEN_STOPLIST`: that
#: list answers a different question (which NAME words never score) and the
#: hook deliberately lets a skill declare one of its words as a keyword
#: ("genesis" for genesis-development, "browser" for browser-automation).
#: Every word here was in a repo skill's `keywords:`, or was tried in
#: closing-session's (`work, queue, drive, green, blocking`, recorded as
#: misfiring in its frontmatter). MEASURED 2026-11-07 by replaying 2,222
#: prompts from one install's last 30 days through `_score_skill`: `content`
#: alone fired content-publish on 96 (it matches the `<pasted_content>` tag),
#: `snapshot` fired browser-automation on 8 prompts about Qdrant snapshots,
#: `proposal` fired deliverable-builder on 12 ego proposals, and `write`,
#: `post`, `report` and `pin` also fired on unrelated prompts. The rest were
#: removed on JUDGMENT as common English: they appeared zero or one time in
#: that replay, so their misfire rate was not measured. Keep it short: add a
#: word when a skill's keyword misfires, not from a dictionary.
#: Generic words some skills KEEP on purpose (genesis, implement, rework,
#: verification) are absent: their frontmatter records the measured tradeoff.
_GENERIC_KEYWORDS = frozenset({
    # writing / publishing
    "content", "write", "post", "draft", "report", "export", "client",
    "professional", "polish", "proposal", "submission", "distribution",
    # web / UI nouns and verbs that every ops prompt uses
    "page", "site", "tab", "web", "url", "fill", "submit", "login",
    "upload", "button", "navigate", "snapshot", "overlay",
    "automate", "automation", "fingerprint",
    # NOT listed, by owner choice 2026-11-07: `medium` (content-publish),
    # `screenshot` and `form` (browser-automation), `bot` and `detection`
    # (stealth-browser) stay as keywords, trading some misfires for those
    # skills' real triggers ("write a Medium post", "fill out the form",
    # "the site has bot detection").
    # analysis
    "audit", "missing", "map", "compare", "architecture", "capability",
    "capabilities", "lacks",
    # release
    "pin",
    # tried in closing-session and measured misfiring
    "work", "queue", "drive", "green", "blocking",
})


def test_no_repo_skill_keyword_is_a_generic_word():
    """A frontmatter keyword fires its skill on its own, so a generic English
    word in `keywords:` nudges that skill onto unrelated prompts. Every skill
    the catalog indexes from this repo must keep its keywords distinctive."""
    import generate_skill_catalog as gen

    repo = Path(__file__).resolve().parents[2]
    dirs = [(1, gen.TIER1_DIR)] + [
        (2, d) for d in gen.TIER2_DIRS if d.is_relative_to(gen.REPO_ROOT)
    ]
    assert len(dirs) >= 2, "repo tier-2 skill dir missing from the generator"
    scanned = 0
    per_dir = {d: 0 for _tier, d in dirs}
    offenders = {}
    for tier, d in dirs:
        for skill in gen._scan_tier(d, tier, repo):
            scanned += 1
            per_dir[d] += 1
            bad = sorted(
                k for k in skill.get("keywords", []) if k.lower() in _GENERIC_KEYWORDS
            )
            if bad:
                offenders[skill["name"]] = bad
    assert scanned >= 10, f"scanned only {scanned} skills; the enumeration is broken"
    # Each indexed directory must contribute skills: a moved or emptied tier
    # would otherwise drop out of this check silently.
    assert all(per_dir.values()), per_dir
    assert offenders == {}


def test_generic_keyword_stoplist_catches_a_generic_entry():
    """Control for the test above: the check reads the parsed keywords, so a
    skill declaring a generic word IS flagged (case-insensitive)."""
    import generate_skill_catalog as gen

    info = gen._parse_frontmatter("---\nname: x\nkeywords: [ffmpeg, Page]\n---\n")
    assert [k for k in info["keywords"] if k.lower() in _GENERIC_KEYWORDS] == ["Page"]


def test_main_vendor_skill_silent_without_vendor_word(tmp_path, monkeypatch, capsys):
    """End to end, pinned on the GATE alone: 'version checker' is not a
    stoplisted name word, so only the gate can keep this nudge silent."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "_SKILL_LIBRARY_DIR", tmp_path / "lib")
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(
        catalog_file,
        tier2=[
            _lib_skill(tmp_path / "lib", "aws", "sagemaker-ai", "skills", "hyperpod-version-checker"),
        ],
    )
    out = _run_main(monkeypatch, capsys, catalog_file, "run the version checker")
    assert "[Skill]" not in out
    out = _run_main(monkeypatch, capsys, catalog_file, "run the hyperpod version checker")
    assert "hyperpod-version-checker" in out


# --- main() end-to-end behavior (stdin -> nudge output) ---

# 12 significant keywords, exactly one ("selenium") matching the skill below.
_LONG_SELENIUM_PROMPT = (
    "selenium grid nodes keep dropping sessions during long "
    "overnight batch runs tonight"
)

_TIER2_SKILL = {
    "name": "stealth-browser",
    "description": "Browser automation with anti-detection",
    "keywords": ["selenium"],
    "tier": 2,
    "path": "src/genesis/skills/stealth-browser",
}


def _write_catalog(path: Path, tier1: list | None = None, tier2: list | None = None) -> None:
    path.write_text(json.dumps({"tier1": tier1 or [], "tier2": tier2 or []}))


def _run_main(monkeypatch, capsys, catalog_file: Path, prompt: str) -> str:
    """Drive hook main() with a synthetic catalog and prompt; return stdout."""
    import skill_injection_hook as hook

    monkeypatch.setattr(hook, "CATALOG_PATH", catalog_file)
    # Empty session_id -> session-nudge persistence is a no-op (no ~ writes).
    payload = {"prompt": prompt, "session_id": ""}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    hook.main()
    return capsys.readouterr().out


def test_main_single_keyword_hit_fires_on_long_prompt(tmp_path, monkeypatch, capsys):
    """One keyword hit in a 12-keyword prompt emits a [Skill] nudge."""
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[_TIER2_SKILL])

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    assert "[Skill]" in out
    assert "stealth-browser" in out


def test_main_desc_only_hit_does_not_fire(tmp_path, monkeypatch, capsys):
    """A lone description match (1 point) emits no [Skill] nudge."""
    catalog_file = tmp_path / "skill_catalog.json"
    skill = {
        "name": "forecasting",
        "description": "predict future trends",
        "keywords": [],
        "tier": 2,
        "path": "src/genesis/skills/forecasting",
    }
    _write_catalog(catalog_file, tier2=[skill])

    out = _run_main(
        monkeypatch, capsys, catalog_file, "market trends overnight tonight"
    )
    assert "[Skill]" not in out


def test_main_generic_words_do_not_fire_description_match(tmp_path, monkeypatch, capsys):
    """Regression: generic words matching only a skill's DESCRIPTION prose must
    not fire a nudge. 'ok lets plan them out' previously surfaced 'api-gateway'
    via 'plan'→'usage plan' (+1) and 'out'→'timeout' (+1) = threshold 2."""
    catalog_file = tmp_path / "skill_catalog.json"
    api_gateway = {
        "name": "api-gateway",
        "description": (
            "Build and operate APIs with Amazon API Gateway. Triggers on: "
            "REST API, usage plan, throttling, CORS, timeout errors (4xx, 5xx)."
        ),
        "keywords": [],
        "tier": 2,
        "path": "skill-library/aws/aws-serverless/skills/api-gateway",
    }
    _write_catalog(catalog_file, tier2=[api_gateway])

    out = _run_main(monkeypatch, capsys, catalog_file, "ok lets plan them out")
    assert "[Skill]" not in out
    assert "api-gateway" not in out


def test_main_catalog_nudges_not_crowded_out_by_process_nudges(
    tmp_path, monkeypatch, capsys
):
    """Process nudges keep their own budget; catalog nudges still fire.

    Old behavior: 2 process nudges consumed the whole shared budget, so the
    catalog nudge was silently dropped.
    """
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[_TIER2_SKILL])

    # "implement"/"build"/"feature"/"endpoint" trigger BOTH process nudges;
    # "selenium" matches the catalog skill.
    prompt = "implement and build the new feature endpoint with selenium"
    out = _run_main(monkeypatch, capsys, catalog_file, prompt)

    assert out.count("[Process]") == 2
    assert "[Skill]" in out
    assert "stealth-browser" in out


def test_main_tier2_nudge_says_read_skill_md(tmp_path, monkeypatch, capsys):
    """Tier-2 nudges give a real invocation instruction: Read <path>/SKILL.md."""
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[_TIER2_SKILL])

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    assert "Read src/genesis/skills/stealth-browser/SKILL.md" in out
    assert "/skill stealth-browser" not in out


def test_main_long_path_never_emits_a_cut_read_instruction(tmp_path, monkeypatch, capsys):
    """A path over the old 120-char slice must not produce an unreadable Read line.

    The first bound on this hook sliced `path` to 120 chars and then appended
    "/SKILL.md", so any deeper skill got an instruction pointing at a file that
    does not exist -- a cost paid on every prompt, silently, because a failed
    Read looks like the model's mistake. The bound now sits on the LINE: either
    the whole path is emitted, or the line degrades to the UNNAMED notice.

    NOT to the /skill form -- this fixture is tier 2, and /skill does not resolve
    for a tier-2 skill, so the ladder must never offer it here. See
    test_main_a_tier2_overflow_never_offers_the_skill_command. This branch was
    written when the ladder tried /skill first for every tier; it is dormant
    today (MEASURED: the fixture's 169-char path renders a 258-char Read form, so
    the base form always fits and the else never runs) but it asserted the exact
    behaviour its neighbour now forbids -- a trap for whoever next lengthens the
    fixture and reads the failure as a regression in the fix.
    """
    deep = "src/genesis/skills/" + "/".join(["nested-package"] * 9) + "/stealth-browser"
    assert len(deep) > 120, "fixture must exceed the slice this test exists to forbid"
    skill = {
        "name": "stealth-browser",
        "description": "Browser automation",
        "keywords": ["selenium"],
        "tier": 2,
        "path": deep,
    }
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[skill])

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    if "SKILL.md" in out:
        assert f"Read {deep}/SKILL.md" in out, "the Read path was cut mid-way"
    else:
        assert "cannot be named in one line" in out, (
            "degraded without a usable fallback"
        )


def test_main_a_tier2_overflow_never_offers_the_skill_command(
    tmp_path, monkeypatch, capsys
):
    """TIER 2 IS NOT INVOCABLE BY /skill, so the overflow ladder must not offer
    it. Only tier-1 skills are indexed; tier-2 lives under src/genesis/skills/
    and ~/.genesis/skill-library/ and must be READ by path (CLAUDE.md "Skill
    Library"). The ladder tried /skill FIRST for every tier, so a tier-2 entry
    whose Read form overflowed had a working instruction replaced by a command
    that does not resolve -- and `named` stayed True, so `_save_session_nudge`
    recorded it as delivered and suppressed the retry for the whole session. A
    non-actionable nudge that also burns the one chance to send an actionable
    one is strictly worse than saying less.

    This is the same fixture as the tier-1 test above with `tier` flipped, which
    is the point: identical geometry, opposite correct answer. That test used to
    carry `tier: 2` while pinning a rationale ("/skill carries both the name and
    an invocation") that is only true of tier 1 -- so the suite locked the
    defect in.

    The path does not fit either, so the correct outcome is the UNNAMED notice,
    which is deliberately not recorded and leaves the skill nudgeable again."""
    import skill_injection_hook as _hook

    desc = "Browser automation"
    long_path = "src/genesis/skills/" + "/".join(["deeply-nested-package"] * 17)
    read_form = f"[Skill] The 'sel' skill matches this task. Read {long_path}/SKILL.md. {desc}"
    skill_form = f"[Skill] The 'sel' skill matches this task. Load with /skill sel. {desc}"
    assert len(read_form) > _hook._MAX_NUDGE_LINE, "fixture does not overflow Read"
    assert len(skill_form) <= _hook._MAX_NUDGE_LINE, (
        "fixture must let /skill fit, or this pins nothing -- the whole point is "
        "that the hook declines a form that WOULD have fitted"
    )
    skill = {
        "name": "sel",
        "description": desc,
        "keywords": ["selenium"],
        "tier": 2,
        "path": long_path,
    }
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[skill])

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    assert "/skill sel" not in out, (
        "offered /skill for a tier-2 skill, which is not indexed and will not "
        "resolve"
    )
    assert "cannot be named in one line" in out


def test_main_a_long_tier1_name_degrades_to_its_path(tmp_path, monkeypatch, capsys):
    """Tier 1 is INSIDE the ladder, and the boundary needs its own test.

    test_main_tier1_nudge_text_unchanged asserts "SKILL.md" is absent, which is
    true only below a name length of ~282; above it the tier-1 line overflows and
    degrades like any other. That degrade is correct -- the path is real and
    loadable -- but the older test's phrasing reads as an unconditional
    invariant, so this pins what actually happens at the boundary rather than
    leaving the two in apparent contradiction."""
    import skill_injection_hook as _hook

    long_name = "browser-" + "z" * 420
    path = ".claude/skills/example"
    tier1_form = f"[Skill] The '{long_name}' skill is relevant here. Browser automation"
    assert len(tier1_form) > _hook._MAX_NUDGE_LINE, (
        "fixture must actually overflow the tier-1 form, or this pins nothing"
    )
    skill = {
        "name": long_name,
        "description": "Browser automation",
        "keywords": ["selenium"],
        "tier": 1,
        "path": path,
    }
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier1=[skill])

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    assert "cannot be named in one line" not in out, "degraded past a form that still worked"
    assert (f"Read {path}/SKILL.md" in out) or (f"/skill {long_name}" in out), (
        "a tier-1 skill with a long name lost every usable identifier"
    )


def test_main_a_long_name_does_not_cost_a_usable_path(tmp_path, monkeypatch, capsys):
    """A long NAME must not throw away a short, valid PATH.

    The first degradation ladder fell straight from the full form to the /skill
    form, which repeats the name TWICE -- so a 350-char name with a 28-char path
    overflowed again and landed on the unnamed notice, discarding a Read line
    that would have worked. Worse, the unnamed notice records no nudge, so the
    same unactionable line recurs on every matching prompt and occupies a catalog
    slot each time.
    """
    long_name = "selenium-" + "x" * 350
    short_path = "src/genesis/skills/example"
    skill = {
        "name": long_name,
        "description": "Browser automation",
        "keywords": ["selenium"],
        "tier": 2,
        "path": short_path,
    }
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[skill])

    import skill_injection_hook as hook

    saved: list[str] = []
    monkeypatch.setattr(
        hook, "_save_session_nudge", lambda _sid, name: saved.append(name)
    )
    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)

    assert f"Read {short_path}/SKILL.md" in out, "a usable path was discarded"
    assert "cannot be named in one line" not in out, "degraded past a form that still worked"
    assert saved, "an actionable nudge was not recorded, so it will recur forever"


def test_main_long_name_is_recorded_whole_so_it_cannot_re_nudge(
    tmp_path, monkeypatch, capsys
):
    """Nudge state keys on the WHOLE name, so a long name is nudged once.

    Slicing the name to 80 for display also sliced the key written to nudge
    state, while the candidate filter tested the full name -- so a skill whose
    name exceeded 80 chars never matched its own record and was re-nudged on
    every prompt, forever.
    """
    long_name = "selenium-" + "x" * 100
    assert len(long_name) > 80, "fixture must exceed the slice this test forbids"
    skill = {
        "name": long_name,
        "description": "Browser automation",
        "keywords": ["selenium"],
        "tier": 2,
        "path": "src/genesis/skills/stealth-browser",
    }
    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[skill])

    import skill_injection_hook as hook

    saved: list[str] = []
    monkeypatch.setattr(
        hook, "_save_session_nudge", lambda _sid, name: saved.append(name)
    )
    _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)

    assert saved, "nothing was recorded, so the dedup path is untested"
    assert long_name in saved, "state recorded a CUT name; it can never match again"


def test_main_tier1_nudge_text_unchanged(tmp_path, monkeypatch, capsys):
    """Tier-1 skills keep the 'is relevant here' phrasing (no Read line)."""
    catalog_file = tmp_path / "skill_catalog.json"
    skill = {
        "name": "stealth-browser",
        "description": "Browser automation",
        "keywords": ["selenium"],
        "tier": 1,
        "path": ".claude/skills/stealth-browser",
    }
    _write_catalog(catalog_file, tier1=[skill])

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    assert "is relevant here" in out
    assert "SKILL.md" not in out


def test_stale_catalog_regen_detached_and_stale_catalog_still_used(
    tmp_path, monkeypatch, capsys
):
    """Stale catalog: regen is spawned detached; the stale copy still serves.

    The 500ms hook timeout must never kill nudge output while a regeneration
    runs, so the spawn is fire-and-forget (Popen + start_new_session) and the
    current prompt reads the stale file.
    """
    import subprocess

    import skill_injection_hook as hook

    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[_TIER2_SKILL])
    stale = time.time() - (hook._CATALOG_MAX_AGE_S + 600)
    os.utime(catalog_file, (stale, stale))

    popen_calls: list[dict] = []

    def fake_popen(*args, **kwargs):
        popen_calls.append(kwargs)
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)

    # Nudge came from the stale catalog — no blocking on regeneration.
    assert "[Skill]" in out
    assert popen_calls, "stale catalog should spawn a detached regeneration"
    kwargs = popen_calls[0]
    assert kwargs.get("start_new_session") is True
    assert kwargs.get("stdout") == subprocess.DEVNULL
    assert kwargs.get("stderr") == subprocess.DEVNULL


def test_fresh_catalog_spawns_no_regen(tmp_path, monkeypatch, capsys):
    """A fresh catalog must not spawn the generator at all."""
    import subprocess

    popen_calls: list[dict] = []

    def fake_popen(*args, **kwargs):
        popen_calls.append(kwargs)
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    catalog_file = tmp_path / "skill_catalog.json"
    _write_catalog(catalog_file, tier2=[_TIER2_SKILL])  # mtime = now

    out = _run_main(monkeypatch, capsys, catalog_file, _LONG_SELENIUM_PROMPT)
    assert "[Skill]" in out
    assert not popen_calls


def test_a_lone_token_of_a_multi_word_name_does_not_fire(tmp_path, monkeypatch, capsys):
    """"session" alone must not surface closing-session.

    MEASURED 2026-09-30 on 6,803 replayed prompts: scoring each name token 2
    put a catalog nudge on 28.5% of prompts, "session" -> closing-session alone
    on 344 of them.
    """
    catalog_file = tmp_path / "skill_catalog.json"
    skill = {"name": "closing-session", "description": "drive PRs", "keywords": ["prs"],
             "tier": 1, "path": ".claude/skills/closing-session"}
    _write_catalog(catalog_file, tier1=[skill])

    quiet = _run_main(monkeypatch, capsys, catalog_file, "did you see the failed direct session alert")
    assert "closing-session" not in quiet
    named = _run_main(monkeypatch, capsys, catalog_file, "run a closing session over the queue")
    assert "closing-session" in named
    keyword = _run_main(monkeypatch, capsys, catalog_file, "which prs are blocked right now")
    assert "closing-session" in keyword


def test_a_slash_command_name_is_not_read_as_task_intent(tmp_path, monkeypatch, capsys):
    """`/claude-api prompt audit` split into "api" and fired a TDD nudge plus an
    unrelated api-gateway skill. The command NAME is dropped; its ARGS are kept."""
    catalog_file = tmp_path / "skill_catalog.json"
    gateway = {"name": "api", "description": "API gateway", "keywords": [],
               "tier": 2, "path": "lib/api"}
    _write_catalog(catalog_file, tier2=[gateway])

    for prompt in (
        "/claude-api prompt audit",
        "<command-message>claude-api</command-message>\n<command-name>/claude-api</command-name>\n"
        "<command-args>prompt audit</command-args>",
    ):
        out = _run_main(monkeypatch, capsys, catalog_file, prompt)
        assert "TDD" not in out, prompt
        assert "[Skill]" not in out, prompt

    # The ARGUMENTS still count: intent typed after the command is real intent.
    args_out = _run_main(monkeypatch, capsys, catalog_file, "/claude-api build an api client")
    assert "TDD" in args_out


def test_scattered_name_tokens_do_not_add_up_to_a_fire():
    """Loose tokens of one name score at most 1 in total, whatever their count."""
    from skill_injection_hook import _MIN_SCORE, _extract_keywords, _score_skill

    for name, prompt in (
        ("closing-session", "closing the loop on this session"),
        ("aws-lambda", "lambda functions on aws"),
        ("use-case-specification", "the specification for this case"),
    ):
        skill = {"name": name, "keywords": []}
        score = _score_skill(skill, _extract_keywords(prompt), prompt)
        assert score < _MIN_SCORE, (name, prompt, score)


def test_a_leading_path_is_not_mistaken_for_a_slash_command():
    """Only a bare `/command` token is stripped; a path keeps its words."""
    from skill_injection_hook import _prompt_for_matching

    assert "api" in _prompt_for_matching("/api/v1/users returns 500")
    assert "usr" in _prompt_for_matching("/usr/local/bin is full")
    assert "claude" not in _prompt_for_matching("/claude-api prompt audit")
    assert "prompt audit" in _prompt_for_matching("/claude-api prompt audit")


def test_tagged_command_keeps_slash_prefixed_arguments():
    """In the tagged form only the tags carry the command name; `/api build` in
    the arguments is task text, not a second command."""
    from skill_injection_hook import _prompt_for_matching

    tagged = (
        "<command-name>/claude-api</command-name>"
        "<command-args>/api build</command-args>"
    )
    kept = _prompt_for_matching(tagged)
    assert "/api build" in kept
    assert "claude" not in kept


def test_spec_session_is_not_nudged_by_a_prompt_that_only_mentions_a_spec():
    """Which type a session is, is the router's call (it asks the owner when the
    type is unnamed), so a prompt that merely mentions a spec must not fire the nudge;
    a PRD prompt still does. Real scorer, this repo's own skill catalog."""
    import generate_skill_catalog as gen
    import skill_injection_hook as hook

    repo = Path(__file__).resolve().parents[2]
    found = [
        s for s in gen._scan_tier(repo / ".claude" / "skills", 1, repo) if s["name"] == "spec-session"
    ]
    assert len(found) == 1, "spec-session is missing from the scanned catalog"
    skill = found[0]

    def score(prompt: str) -> float:
        return hook._score_skill(skill, hook._extract_keywords(prompt), hook._prompt_for_matching(prompt))

    assert score("see this spec and let's discuss") < hook._MIN_SCORE
    assert score("draft a PRD for the backup change") >= hook._MIN_SCORE
