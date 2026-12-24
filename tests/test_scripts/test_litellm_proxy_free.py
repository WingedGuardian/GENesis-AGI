"""The litellm proxy-free invariant, and the CI exemptions that rest on it.

``scripts/ci/check_litellm_proxy_free.py`` holds the allowlist of litellm
surface Genesis may use and the registry of every ``--ignore-vuln`` ID in the
dependency audit. These tests drive its real CLI against synthetic trees, so
the exit contract (0 clean / 1 violation / 2 refusal) is exercised the way CI
runs it, plus the registry branches that no current exemption reaches.

The allowlist is deliberately not re-derived here: a test that duplicated it
would be a second source of truth. What is locked is the polarity (an
unlisted spelling fails), the scan scope (src/ and scripts/), the documented
bounds (dynamic imports are invisible by design), and the exemption binding.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import private_module

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "check_litellm_proxy_free.py"
CI = REPO / ".github" / "workflows" / "ci.yml"

OK, VIOLATION, REFUSED = 0, 1, 2


def run(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        capture_output=True,
        text=True,
    )


def make_root(
    tmp_path: Path,
    *,
    source: str = "",
    script: str = "",
    ci_text: str | None = None,
) -> Path:
    """A minimal checkout: src/, scripts/ and the real ci.yml unless overridden."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / ".github" / "workflows").mkdir(parents=True)
    if source:
        (root / "src" / "module.py").write_text(source, encoding="utf-8")
    if script:
        (root / "scripts" / "tool.py").write_text(script, encoding="utf-8")
    (root / ".github" / "workflows" / "ci.yml").write_text(
        CI.read_text(encoding="utf-8") if ci_text is None else ci_text,
        encoding="utf-8",
    )
    return root


def assert_violation(result: subprocess.CompletedProcess[str], *needles: str) -> None:
    output = result.stdout + result.stderr
    assert result.returncode == VIOLATION, output
    for needle in needles:
        assert needle in output, f"{needle!r} not in output: {output}"


# -- the real tree -----------------------------------------------------------


def test_the_real_tree_is_proxy_free_and_registered() -> None:
    """The invariant and the exemption registry hold for this checkout."""
    result = run(REPO)
    assert result.returncode == OK, result.stdout + result.stderr


# -- allowlist polarity ------------------------------------------------------


def test_a_proxy_import_is_a_violation(tmp_path: Path) -> None:
    root = make_root(tmp_path, source="from litellm.proxy.proxy_server import app\n")
    assert_violation(run(root), "src/module.py:1", "litellm.proxy")


def test_an_unlisted_litellm_submodule_is_a_violation(tmp_path: Path) -> None:
    root = make_root(tmp_path, source="import litellm.router\n")
    assert_violation(run(root), "litellm.router")


def test_attribute_access_through_litellm_is_a_violation(tmp_path: Path) -> None:
    root = make_root(tmp_path, source="import litellm\n\nlitellm.proxy.proxy_server\n")
    assert_violation(run(root), "litellm.proxy")


def test_scripts_are_scanned_too(tmp_path: Path) -> None:
    root = make_root(tmp_path, script="from litellm.proxy import Proxy\n")
    assert_violation(run(root), "scripts/tool.py:1", "litellm.proxy")


def test_the_allowed_surface_passes(tmp_path: Path) -> None:
    root = make_root(
        tmp_path,
        source=(
            "import litellm\n"
            "from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler\n"
            "\n"
            "litellm.acompletion(model='x')\n"
            "litellm.completion_cost(completion_response=None)\n"
        ),
    )
    result = run(root)
    assert result.returncode == OK, result.stdout + result.stderr


# -- the stated bounds -------------------------------------------------------


def test_dynamic_imports_are_outside_the_static_scan_by_design(tmp_path: Path) -> None:
    """The check is static AST, so a dynamic import is invisible.

    This is asserted rather than left implicit: the bound is part of the
    claim, and a future reader must not mistake the check for a total one.
    """
    root = make_root(
        tmp_path,
        source="import importlib\n\nimportlib.import_module('litellm.proxy')\n",
    )
    assert run(root).returncode == OK
    assert "importlib.import_module" in SCRIPT.read_text(encoding="utf-8")


def test_a_missing_tree_refuses_rather_than_passes(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    result = run(root)
    assert result.returncode == REFUSED, result.stdout + result.stderr
    assert "REFUSING" in result.stderr


def test_an_unparseable_file_refuses(tmp_path: Path) -> None:
    root = make_root(tmp_path, source="def broken(:\n")
    result = run(root)
    assert result.returncode == REFUSED, result.stdout + result.stderr
    assert "REFUSING" in result.stderr


# -- the exemption binding ---------------------------------------------------


def test_an_unregistered_ignore_is_a_violation(tmp_path: Path) -> None:
    ci_text = CI.read_text(encoding="utf-8").replace(
        "            --ignore-vuln PYSEC-2026-2476",
        "            --ignore-vuln PYSEC-2026-2476 \\\n"
        "            --ignore-vuln CVE-2099-0001",
    )
    root = make_root(tmp_path, ci_text=ci_text)
    assert_violation(run(root), "CVE-2099-0001", "CI_EXEMPTIONS")


def test_an_unregistered_inline_ignore_on_pip_audit_line_is_a_violation() -> None:
    """An extra --ignore-vuln (space or '=' form) on the pip-audit line itself
    must be collected and reported as unregistered in CI_EXEMPTIONS."""
    module = _script_module()
    base_ci = CI.read_text(encoding="utf-8")
    assert "pip-audit \\" in base_ci

    space_ci = base_ci.replace(
        "pip-audit \\",
        "pip-audit --ignore-vuln CVE-2099-0010 \\",
        1,
    )
    problems_space = module.check_exemptions(space_ci)
    assert any(
        "CVE-2099-0010" in problem and "CI_EXEMPTIONS" in problem
        for problem in problems_space
    ), problems_space

    eq_ci = base_ci.replace(
        "pip-audit \\",
        "pip-audit --ignore-vuln=CVE-2099-0011 \\",
        1,
    )
    problems_eq = module.check_exemptions(eq_ci)
    assert any(
        "CVE-2099-0011" in problem and "CI_EXEMPTIONS" in problem
        for problem in problems_eq
    ), problems_eq


def _pip_audit_with(argument: str) -> str:
    base_ci = CI.read_text(encoding="utf-8")
    assert "pip-audit \\" in base_ci
    return base_ci.replace("pip-audit \\", f"pip-audit {argument} \\", 1)


@pytest.mark.parametrize(
    "argument",
    [
        "--ignore-vuln 'CVE-2099-0001'",
        '--ignore-vuln "CVE-2099-0001"',
        "--ignore-vuln='CVE-2099-0001'",
        '--ignore-vuln="CVE-2099-0001"',
        "'--ignore-vuln=CVE-2099-0001'",
        "--ignore-vuln \\\n            CVE-2099-0001",
        '--ignore-""vuln CVE-2099-0001',
        "--ignore\\-vuln CVE-2099-0001",
        "--desc=a#b --ignore-vuln CVE-2099-0001",
    ],
)
def test_quoting_does_not_hide_an_unregistered_ignore(argument: str) -> None:
    """The shell passes the same ID however it is written, so each form fails."""
    problems = _script_module().check_exemptions(_pip_audit_with(argument))
    assert len(problems) == 1, problems
    assert "CVE-2099-0001" in problems[0] and "CI_EXEMPTIONS" in problems[0]


def test_a_quoted_registered_ignore_still_passes() -> None:
    ci_text = CI.read_text(encoding="utf-8").replace(
        "--ignore-vuln CVE-2025-69872 ", "--ignore-vuln 'CVE-2025-69872' "
    )
    assert "'CVE-2025-69872'" in ci_text
    assert _script_module().check_exemptions(ci_text) == []


@pytest.mark.parametrize(
    "argument",
    [
        '--ignore-vuln "$ADVISORY"',
        "--ignore-vuln=",
        "--ignore-vuln 'CVE-2099",
        "--ignore-vuln=PYSEC-2026-2476$",
        "--ignore-$'vuln' CVE-2099-0001",
        '--ignore-$"vuln" CVE-2099-0001',
        "--ignore-$'vuln'=CVE-2099-0001",
    ],
)
def test_an_ignore_that_cannot_be_read_is_a_violation(argument: str) -> None:
    problems = _script_module().check_exemptions(_pip_audit_with(argument))
    assert problems and all("cannot read" in problem for problem in problems), problems


@pytest.mark.parametrize("flag", ['--ignore-""vuln', "--ignore-$'vuln'"])
def test_a_quoted_flag_on_a_line_that_cannot_be_split_is_a_violation(flag: str) -> None:
    """The backticks hold an open quote for shlex, and no other flag is on the line."""
    ci_text = CI.read_text(encoding="utf-8")
    assert AUDIT_NAME in ci_text
    step = f'- run: pip-audit {flag} CVE-2099-0001 `"`\n'
    problems = _script_module().check_exemptions(
        ci_text.replace(AUDIT_NAME, f"{step}      {AUDIT_NAME}")
    )
    assert len(problems) == 1 and "cannot read" in problems[0], problems


@pytest.mark.parametrize(
    "ending", ["; true", " # don't change these IDs", " # note \\", " && echo done", " > audit.txt"]
)
def test_what_follows_the_last_id_is_not_part_of_it(ending: str) -> None:
    """Shell operators and comments end the ID, as they do for pip-audit."""
    ci_text = CI.read_text(encoding="utf-8")
    last = "--ignore-vuln PYSEC-2026-2476"
    assert f"{last}\n" in ci_text
    changed = ci_text.replace(f"{last}\n", f"{last}{ending}\n")
    assert _script_module().check_exemptions(changed) == []


@pytest.mark.parametrize("flag", ["--ignore-vuln", '--ignore-""vuln'])
def test_a_quoted_hash_in_a_substitution_does_not_hide_an_ignore(flag: str) -> None:
    """The ``#`` is not a comment to the shell, so the ID after it is live."""
    base_ci = CI.read_text(encoding="utf-8")
    assert "pip-audit \\" in base_ci
    prefix = 'echo "$(printf " # audit started")"; '
    changed = base_ci.replace(
        "pip-audit \\", f"{prefix}pip-audit {flag} CVE-2099-0001 \\", 1
    )
    problems = _script_module().check_exemptions(changed)
    assert len(problems) == 1 and "cannot read" in problems[0], problems


AUDIT_NAME = "- name: Audit dependencies for known CVEs\n"


@pytest.mark.parametrize(
    "name",
    [
        "Explain --ignore-vuln 'CVE-2099-0001'",
        "Audit # explains --ignore-vuln",
        "&unused Explain --ignore-vuln CVE-2099-0001",
        "!!str Explain --ignore-vuln CVE-2099-0001",
        ">-\n          Audit dependencies\n\n          (--ignore-vuln)",
        "|\n          Audit dependencies\n          (--ignore-vuln)",
        "Audit dependencies\n          (--ignore-vuln)",
        '"Audit dependencies\n          (--ignore-vuln)"',
    ],
)
def test_a_step_name_that_mentions_the_flag_is_not_an_exemption(name: str) -> None:
    ci_text = CI.read_text(encoding="utf-8")
    assert AUDIT_NAME in ci_text
    changed = ci_text.replace(AUDIT_NAME, f"- name: {name}\n")
    assert _script_module().check_exemptions(changed) == []


@pytest.mark.parametrize(
    "step",
    [
        "- name: >-\n          Audit\n        run: pip-audit --ignore-vuln CVE-2099-0001\n",
        "- run: |\n          name: x ||\n            pip-audit --ignore-vuln CVE-2099-0001\n",
        "- name: &audit pip-audit --ignore-vuln CVE-2099-0001\n        run: *audit\n",
        "- name: !!str &audit pip-audit --ignore-vuln CVE-2099-0001\n        run: *audit\n",
        "- run: &audit pip-audit --ignore-vuln CVE-2099-0001\n        name: *audit\n",
    ],
)
def test_a_name_does_not_hide_a_command(step: str) -> None:
    """Only the name itself is skipped, and not when a ``run:`` can reuse it."""
    ci_text = CI.read_text(encoding="utf-8")
    assert AUDIT_NAME in ci_text
    changed = ci_text.replace(AUDIT_NAME, f"{step}      {AUDIT_NAME}")
    problems = _script_module().check_exemptions(changed)
    assert len(problems) == 1 and "CVE-2099-0001" in problems[0], problems


def test_a_workflow_that_is_not_yaml_is_refused(tmp_path: Path) -> None:
    result = run(make_root(tmp_path, ci_text="jobs: ["))
    assert result.returncode == 2, result.stdout + result.stderr


def test_a_registered_ignore_missing_from_ci_is_a_violation(tmp_path: Path) -> None:
    ci_text = CI.read_text(encoding="utf-8").replace(
        "            --ignore-vuln CVE-2025-69872 \\\n", ""
    )
    root = make_root(tmp_path, ci_text=ci_text)
    assert_violation(run(root), "CVE-2025-69872", "no longer exempts")


def _script_module():
    return private_module("check_litellm_proxy_free_under_test", SCRIPT)


def test_a_proxy_exemption_must_still_be_exempted(monkeypatch) -> None:
    """An ID tied to the invariant cannot be dropped from ci.yml silently."""
    module = _script_module()
    monkeypatch.setattr(
        module, "LITELLM_PROXY_EXEMPTIONS", frozenset({"CVE-2099-0002"})
    )
    problems = module.check_exemptions(CI.read_text(encoding="utf-8"))
    assert any(
        "CVE-2099-0002" in problem and "not exempted in ci.yml" in problem
        for problem in problems
    ), problems


def test_a_proxy_exemption_needs_its_registered_rationale(monkeypatch) -> None:
    """Tying an ID to the invariant without a CI_EXEMPTIONS reason fails too."""
    module = _script_module()
    monkeypatch.setattr(
        module, "LITELLM_PROXY_EXEMPTIONS", frozenset({"CVE-2099-0003"})
    )
    problems = module.check_exemptions(CI.read_text(encoding="utf-8"))
    assert any(
        "CVE-2099-0003" in problem and "CI_EXEMPTIONS rationale" in problem
        for problem in problems
    ), problems
