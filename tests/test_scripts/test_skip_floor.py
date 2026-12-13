"""The skip floor (#5025): skip ids compared with a qualified main run."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "skip_floor.py"
sys.path.insert(0, str(REPO / "scripts" / "ci"))
import skip_floor  # noqa: E402


@pytest.fixture(autouse=True)
def _no_live_ci_files(monkeypatch):
    """CI's test job sets both: a test that passes no override would otherwise
    append a synthetic verdict to that job's real summary and outputs (and the
    end-to-end subprocess inherits them). Tests that check them pass tmp paths."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


def test_no_test_here_writes_the_live_ci_summary_or_outputs():
    """Review round 3: argparse reads both defaults from the environment."""
    assert "GITHUB_STEP_SUMMARY" not in os.environ and "GITHUB_OUTPUT" not in os.environ


def _junit(tmp_path: Path, name: str, cases: list[tuple[str, str, str | None]]) -> Path:
    """cases: (classname, name, None | 'skip' | 'xfail' | 'pass')."""
    rows = []
    for cls, test, kind in cases:
        inner = ""
        if kind == "skip":
            inner = '<skipped type="pytest.skip" message="x"/>'
        elif kind == "xfail":
            inner = '<skipped type="pytest.xfail" message="x"/>'
        rows.append(f'<testcase classname="{cls}" name="{test}" time="0">{inner}</testcase>')
    p = tmp_path / name
    p.write_text(
        f'<?xml version="1.0"?><testsuites><testsuite tests="{len(rows)}">{"".join(rows)}</testsuite></testsuites>'
    )
    return p


def _tree(tmp_path: Path, *files: str) -> Path:
    root = tmp_path / "tree"
    for f in files:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text("")
    return root


def _changed(tmp_path: Path, *paths: str) -> Path:
    p = tmp_path / "changed.txt"
    p.write_bytes(b"\0".join(x.encode() for x in paths))
    return p


def _compare(*argv: str) -> int:
    return skip_floor.main(["compare", *argv])


# ── ids and files ────────────────────────────────────────────────────────────


def test_skips_xfails_and_collection_skips_are_ids_and_the_last_attempt_decides(tmp_path):
    j = _junit(
        tmp_path,
        "j.xml",
        [
            ("tests.test_a.TestX", "test_s", "skip"),
            ("tests.test_a", "test_x[a b]", "xfail"),
            ("", "tests.test_b", "skip"),  # a collection skip: the module is the name
            ("tests.test_a", "test_retried", "pass"),
            ("tests.test_a", "test_retried", "skip"),  # a retry's second element wins
            ("tests.test_a", "test_flip", "skip"),
            ("tests.test_a", "test_flip", "pass"),
        ],
    )
    assert skip_floor.skip_ids(str(j)) == {
        "tests.test_a.TestX::test_s": "tests.test_a.TestX",
        "tests.test_a::test_x[a b]": "tests.test_a",
        "tests.test_b": "tests.test_b",
        "tests.test_a::test_retried": "tests.test_a",
    }


@pytest.mark.parametrize("body", ["", "<testsuites/>", "not xml"])
def test_an_unusable_report_is_refused(tmp_path, body):
    p = tmp_path / "j.xml"
    p.write_text(body)
    assert isinstance(skip_floor.skip_ids(str(p)), str)
    assert isinstance(skip_floor.skip_ids(str(tmp_path / "absent.xml")), str)


def test_the_file_is_the_dotted_path_trimmed_to_an_existing_module(tmp_path):
    root = _tree(tmp_path, "tests/test_a.py", "tests/sub/test_b.py")
    assert skip_floor.resolve_file("tests.test_a.TestX", root) == "tests/test_a.py"
    assert skip_floor.resolve_file("tests.sub.test_b", root) == "tests/sub/test_b.py"
    assert skip_floor.resolve_file("tests.gone.TestX", root) is None


# ── compare ──────────────────────────────────────────────────────────────────


@pytest.fixture
def pair(tmp_path):
    root = _tree(tmp_path, "tests/test_a.py", "tests/sub/test_b.py", "tests/sub/conftest.py")
    base = _junit(
        tmp_path, "base.xml", [("tests.test_a", "t1", "skip"), ("tests.sub.test_b", "t2", "pass")]
    )
    head = _junit(
        tmp_path, "head.xml", [("tests.test_a", "t1", "pass"), ("tests.sub.test_b", "t2", "skip")]
    )
    return root, base, head


def test_a_new_skip_in_a_touched_file_is_explained(tmp_path, pair, capsys):
    root, base, head = pair
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, "tests/sub/test_b.py")),
        "--root",
        str(root),
        "--no-body",
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "1 explained, 0 unexplained" in out and "1 test(s) no longer skip" in out


def test_a_new_skip_in_an_untouched_file_fails(tmp_path, pair, capsys):
    root, base, head = pair
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, "src/x.py")),
        "--root",
        str(root),
        "--no-body",
    )
    assert rc == 1
    assert "unexplained new skip: tests.sub.test_b::t2" in capsys.readouterr().out


def test_a_changed_conftest_is_named_but_explains_nothing(tmp_path, pair, capsys):
    root, base, head = pair
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, "tests/sub/conftest.py")),
        "--root",
        str(root),
        "--no-body",
    )
    assert rc == 1
    assert "under a conftest.py this change edits" in capsys.readouterr().out


def test_a_skip_added_line_accepts_it_loudly(tmp_path, pair, capsys):
    root, base, head = pair
    body = tmp_path / "body.txt"
    body.write_text("Summary\n\nSkip-added: tests/sub/test_b.py: the engine is not on the runner\n")
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--body-file",
        str(body),
    )
    assert rc == 0
    assert (
        "tests.sub.test_b::t2 accepted by the Skip-added line in the PR body: "
        "the engine is not on the runner" in capsys.readouterr().out
    )


def test_a_skip_added_line_inside_a_code_fence_does_not_count(tmp_path, pair):
    root, base, head = pair
    body = tmp_path / "body.txt"
    body.write_text("```\nSkip-added: tests/sub/test_b.py: example only\n```\n")
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--body-file",
        str(body),
    )
    assert rc == 1


def test_an_unexplained_skip_with_an_unreadable_body_is_refused(tmp_path, pair):
    root, base, head = pair
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--body-unreadable",
    )
    assert rc == 2


def test_no_base_warns_and_passes_and_says_so(tmp_path, pair, capsys):
    _root, _base, head = pair
    summary = tmp_path / "summary.md"
    rc = _compare(str(head), "--no-base", "no qualified main run", "--summary", str(summary))
    assert rc == 0
    assert "NOT COMPARED" in summary.read_text()
    assert "::warning::" in capsys.readouterr().out


def test_a_missing_head_report_is_refused_even_with_no_base(tmp_path):
    assert _compare(str(tmp_path / "absent.xml"), "--no-base", "x") == 2


# ── the window: Skip-added in a commit message ──────────────────────────────


def _window(tmp_path: Path, *messages: tuple[str, str]) -> Path:
    """What `git log -z --format=%H%n%B` writes: NUL-separated sha+message."""
    p = tmp_path / "window.txt"
    p.write_bytes(b"\0".join(f"{sha}\n{msg}".encode() for sha, msg in messages))
    return p


def _compare_window(tmp_path, pair, window, *body):
    root, base, head = pair
    return _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--window-messages",
        str(window),
        *body,
    )


def test_a_skip_added_line_in_a_window_commit_accepts_it(tmp_path, pair, capsys):
    """A PR whose base predates another PR's explained skip is not charged with it."""
    window = _window(
        tmp_path,
        ("a" * 40, "fix: something (#1)\n\nNo escape here.\n"),
        ("b" * 40, "feat: the engine (#2)\n\nSkip-added: tests/sub/test_b.py: not on the runner\n"),
    )
    assert _compare_window(tmp_path, pair, window, "--no-body") == 0
    assert f"Skip-added line in commit {'b' * 12}" in capsys.readouterr().out


def test_a_window_escape_spares_an_unreadable_body(tmp_path, pair):
    window = _window(tmp_path, ("c" * 40, "x (#3)\n\nSkip-added: tests/sub/test_b.py: measured\n"))
    assert _compare_window(tmp_path, pair, window, "--body-unreadable") == 0


def test_a_window_line_inside_a_code_fence_does_not_count(tmp_path, pair):
    window = _window(
        tmp_path, ("d" * 40, "x (#4)\n\n```\nSkip-added: tests/sub/test_b.py: example\n```\n")
    )
    assert _compare_window(tmp_path, pair, window, "--no-body") == 1


def test_an_empty_window_explains_nothing(tmp_path, pair):
    window = tmp_path / "window.txt"
    window.write_bytes(b"")
    assert _compare_window(tmp_path, pair, window, "--no-body") == 1


def test_an_unreadable_window_is_refused(tmp_path, pair):
    assert _compare_window(tmp_path, pair, tmp_path / "absent.txt", "--no-body") == 2


def test_the_window_is_read_from_real_git_log_output(tmp_path, pair):
    """The parser reads what the workflow's own git log command writes."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    for msg in (
        "one (#1)\n\nbody",
        "two (#2)\n\nSkip-added: tests/sub/test_b.py: on purpose\n\nTrailer: x",
    ):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", msg], check=True)
    out = subprocess.run(
        [*git, "log", "-z", "--format=%H%n%B"], capture_output=True, check=True
    ).stdout
    window = tmp_path / "window.txt"
    window.write_bytes(out)
    pairs = skip_floor.window_messages(str(window))
    assert [len(sha) for sha, _ in pairs] == [40, 40]
    assert _compare_window(tmp_path, pair, window, "--no-body") == 0


# ── finding reports ─────────────────────────────────────────────────────────


def _zip(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, data)
    return buf.getvalue()


def _report(marker: str) -> bytes:
    return f"<testsuites><testsuite><testcase classname='c' name='{marker}'/></testsuite></testsuites>".encode()


class _FakeGh:
    """Answers the gh api reads. Run i (0-based, in ``runs`` order) has id i + 1,
    its junit artifact 1000 + i, its ledger 2000 + i, and was created on day i + 1.
    Each run spec: {"sha", "test": job conclusion, "step": step conclusion,
    "ledger", "expired", "member": file name in the zip, "report": zip bytes,
    "floor"/"floor_step": the floor's conclusion, "seed": the seed step's
    (default: success when the floor succeeded, else skipped)}. A path containing
    any ``fail`` string reads as an API failure."""

    def __init__(self, runs: list[dict], *, job="test", fail=()):
        self.runs, self.job, self.fail = runs, job, fail

    def __call__(self, args):
        path = args[1]
        if any(f in path for f in self.fail):
            return None
        if "/actions/workflows/" in path:
            return json.dumps(
                {
                    "workflow_runs": [
                        {
                            "id": i + 1,
                            "head_sha": r["sha"],
                            "status": "completed",
                            "created_at": _day(i),
                        }
                        for i, r in enumerate(self.runs)
                    ]
                }
            ).encode()
        if "/actions/runs/" in path:
            i = int(path.split("/actions/runs/")[1].split("/")[0]) - 1
            run = self.runs[i]
            if path.endswith(f"/actions/runs/{i + 1}"):
                return json.dumps({"id": i + 1, "created_at": _day(i)}).encode()
            if "/jobs?" in path:
                steps = [{"name": "Run tests", "conclusion": run.get("step", "success")}]
                if "floor_step" in run:
                    steps.append({"name": "Skip floor", "conclusion": run["floor_step"]})
                    steps.append(
                        {"name": skip_floor.SEED_STEP, "conclusion": _seed(run, "floor_step")}
                    )
                jobs = [{"name": self.job, "conclusion": run.get("test"), "steps": steps}]
                if "floor" in run:
                    floor_steps = [
                        {"name": "Skip floor", "conclusion": run["floor"]},
                        {"name": skip_floor.SEED_STEP, "conclusion": _seed(run, "floor")},
                    ]
                    jobs.append(
                        {"name": "skip-floor", "conclusion": run["floor"], "steps": floor_steps}
                    )
                return json.dumps({"jobs": jobs}).encode()
            arts = [
                {"id": 1000 + i, "name": "junit-test-report", "expired": run.get("expired", False)}
            ]
            if _ledger(run) is not None:
                arts.append(
                    {
                        "id": 2000 + i,
                        "name": "rerun-ledger-1",
                        "expired": run.get("ledger_expired", False),
                    }
                )
            return json.dumps({"artifacts": arts}).encode()
        art = int(path.split("/artifacts/")[1].split("/")[0])
        run = self.runs[art % 1000]
        if art >= 2000 and run.get("ledger_expired"):
            return None  # GitHub answers 410 Gone for an expired artifact's zip

        if not path.endswith("/zip"):
            return json.dumps(
                {
                    "id": art,
                    "name": run.get("name", "junit-test-report"),
                    "expired": run.get("expired", False),
                    "workflow_run": {"id": run.get("run_id", art % 1000 + 1)},
                }
            ).encode()
        if art >= 2000:
            return _zip("rerun-ledger.json", json.dumps({"missing": _ledger(run)}).encode())
        if "report" in run:
            return run["report"]
        return _zip(run.get("member", "junit.xml"), _report(run["sha"]))


def _day(i: int) -> str:
    return f"2026-01-{i + 1:02d}T00:00:00Z"


def _ledger(run: dict):
    """A run with a floor postdates both workflows arming the ledger, so it has
    one (missing 0) unless the spec says otherwise; "ledger": None means absent."""
    if "ledger" in run:
        return run["ledger"]
    return 0 if ("floor" in run or "floor_step" in run) else None


def _seed(run: dict, key: str) -> str:
    return run.get("seed", "success" if run[key] == "success" else "skipped")


@pytest.fixture
def chain(tmp_path, monkeypatch):
    """A repo of four commits, newest last, as cwd; returns their shas oldest first."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    shas = []
    for i in range(4):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"c{i}"], check=True)
        shas.append(
            subprocess.run(
                [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
            ).stdout.strip()
        )
    monkeypatch.chdir(repo)
    return shas


def _find(chain, tmp_path, runs, **kw):
    return skip_floor.find_base("o/r", chain[-1], tmp_path / "base.xml", gh=_FakeGh(runs, **kw))


def test_the_newest_green_run_with_a_clean_ledger_is_the_base(chain, tmp_path, capsys):
    s = chain
    got = _find(
        chain,
        tmp_path,
        [
            {"sha": s[3], "test": "failure"},
            {"sha": s[2], "test": "success", "ledger": 2},
            {"sha": s[1], "test": "success", "ledger": 0},
            {"sha": s[0], "test": "success"},
        ],
    )
    assert got[0] == s[1] and s[1] in Path(got[1]).read_text()
    out = capsys.readouterr().out
    assert "test job not green" in out and "retry ledger missing=2" in out


def test_a_run_without_a_ledger_qualifies_it_predates_retries(chain, tmp_path):
    s = chain
    got = _find(
        chain,
        tmp_path,
        [{"sha": s[3], "test": "success", "expired": True}, {"sha": s[2], "test": "success"}],
    )
    assert got[0] == s[2]


def test_the_report_is_the_zip_s_one_xml_whatever_its_name(chain, tmp_path):
    s = chain
    got = _find(chain, tmp_path, [{"sha": s[3], "test": "success", "member": "census-junit.xml"}])
    assert got[0] == s[3] and s[3] in Path(got[1]).read_text()


def test_no_qualified_run_is_a_reason_not_a_base(chain, tmp_path):
    got = _find(chain, tmp_path, [{"sha": chain[3], "test": "failure"}])
    assert isinstance(got, str) and "no qualified main run" in got


@pytest.mark.parametrize(
    "fail, said",
    [
        (("workflows/ci.yml",), "could not read page 1 of main's CI push runs"),
        (("/jobs?",), "could not read the jobs of run 1"),
        (("/runs/1/artifacts",), "could not read the artifacts of run 1"),
        (("artifacts/1000/zip",), "could not download junit-test-report 1000"),
        (("artifacts/2000/zip",), "could not download retry ledger 2000"),
    ],
)
def test_an_api_failure_is_said_as_one_never_as_not_qualified(chain, tmp_path, fail, said):
    """Owner ruling 2026-12-06: an unreadable API warns and passes, but the warning
    names the read that failed rather than calling the run unqualified."""
    got = _find(chain, tmp_path, [{"sha": chain[3], "test": "success", "ledger": 0}], fail=fail)
    assert isinstance(got, str) and said in got and "GitHub API" in got
    assert "not green" not in got


def test_run_report_reads_the_artifact_this_attempt_uploaded(tmp_path):
    gh = _FakeGh([{"sha": "e" * 40}])
    out = tmp_path / "head.xml"
    assert skip_floor.run_report("o/r", 1, "1000", out, gh=gh) is None
    assert "e" * 40 in out.read_text()
    why = skip_floor.run_report(
        "o/r", 1, "1000", out, gh=_FakeGh([{"sha": "e" * 40}], fail=("/artifacts",))
    )
    assert why == ("could not read artifact 1000", True)
    why = skip_floor.run_report(
        "o/r", 1, "1000", out, gh=_FakeGh([{"sha": "e" * 40, "expired": True}])
    )
    assert why == ("no junit-test-report", False)


def test_run_report_takes_no_other_run_s_artifact_and_needs_an_id(tmp_path):
    """Review round 1: a rerun adds a second artifact of the same name, so the
    report is the one the test job's own upload step named, never a name match."""
    out = tmp_path / "head.xml"
    gh = _FakeGh([{"sha": "e" * 40, "run_id": 7}])
    assert skip_floor.run_report("o/r", 1, "1000", out, gh=gh) == (
        "artifact 1000 is not this run's junit-test-report",
        False,
    )
    gh = _FakeGh([{"sha": "e" * 40, "name": "rerun-ledger-1"}])
    assert "is not this run's" in skip_floor.run_report("o/r", 1, "1000", out, gh=gh)[0]
    got = skip_floor.run_report("o/r", 1, "", out, gh=_FakeGh([{"sha": "e" * 40}]))
    assert got == ("no junit-test-report uploaded by the test job on this attempt", False)


@pytest.mark.parametrize(
    "outcome, expired, fail, rc, said",
    [
        ("success", True, (), 2, "the test step finished (success) but"),
        ("failure", True, (), 2, "the test step finished (failure) but"),
        ("skipped", True, (), 0, "none=this run's junit-test-report: no junit-test-report"),
        ("success", False, ("/artifacts",), 0, "none=this run's junit-test-report: could not read"),
        ("success", None, (), 2, "the test step finished (success) but"),
    ],
)
def test_a_missing_report_after_the_tests_ran_is_a_wiring_break(
    tmp_path, monkeypatch, capsys, outcome, expired, fail, rc, said
):
    """The API answered and the report is not there although the tests ran: refuse,
    or a renamed artifact leaves the required check green comparing nothing. An
    API failure still warns and passes (owner ruling)."""
    out = tmp_path / "gh-output"
    monkeypatch.setattr(
        skip_floor, "_gh", _FakeGh([{"sha": "e" * 40, "expired": bool(expired)}], fail=fail)
    )
    # expired None: the test job named no artifact at all.
    art = [] if expired is None else ["--artifact-id", "1000"]
    argv = ["run-report", "--repo", "o/r", "--run-id", "1", *art, "--out", str(tmp_path / "h.xml")]
    got = skip_floor.main([*argv, "--tests-outcome", outcome, "--github-output", str(out)])
    assert got == rc
    text = out.read_text() if out.exists() else ""
    assert said in (text if rc == 0 else capsys.readouterr().out)


def _previous(chain, tmp_path, runs, exclude=0, **kw):
    return skip_floor.find_previous(
        "o/r",
        "test-python-314.yml",
        exclude,
        "HEAD",
        tmp_path / "base.xml",
        gh=_FakeGh(runs, job="test-python-314", **kw),
        job="test-python-314",
        step="Run tests",
    )


def test_the_previous_run_s_test_step_need_only_finish(chain, tmp_path):
    """3.14's tests fail for reasons unrelated to skips, so a red step still seeds."""
    s = chain
    got = _previous(
        chain,
        tmp_path,
        [
            {"sha": s[1], "step": "failure"},
            {"sha": s[2], "step": "cancelled"},
            {"sha": s[3], "step": "success"},
        ],
        exclude=3,
    )
    assert got[0] == s[1]


def test_a_previous_run_off_this_history_is_not_a_base(chain, tmp_path, capsys):
    got = _previous(chain, tmp_path, [{"sha": "f" * 40, "step": "success"}])
    assert isinstance(got, str) and "no qualified earlier run" in got
    assert "is not an ancestor" in capsys.readouterr().out


def test_find_base_writes_its_outputs_for_the_next_step(chain, tmp_path, monkeypatch):
    out = tmp_path / "gh-output"
    monkeypatch.setattr(skip_floor, "_gh", _FakeGh([{"sha": chain[3], "test": "success"}]))
    assert (
        skip_floor.main(
            [
                "find-base",
                "--repo",
                "o/r",
                "--start",
                chain[3],
                "--out",
                str(tmp_path / "b.xml"),
                "--github-output",
                str(out),
            ]
        )
        == 0
    )
    assert out.read_text() == f"base={chain[3]}\njunit={tmp_path / 'b.xml'}\n"
    monkeypatch.setattr(skip_floor, "_gh", lambda args: None)
    out.write_text("")
    skip_floor.main(
        [
            "find-base",
            "--repo",
            "o/r",
            "--start",
            chain[3],
            "--out",
            str(tmp_path / "b.xml"),
            "--github-output",
            str(out),
        ]
    )
    assert out.read_text().startswith("none=could not read page 1 of main's CI push runs")


# ── end to end: real pytest reports ──────────────────────────────────────────


def test_a_skipif_true_in_an_untouched_file_fails_end_to_end(tmp_path):
    """Acceptance: two real pytest runs, the second with a skipif(True) added to a
    file the change does not touch, compared by the script as CI runs it."""
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "tests" / "__init__.py").write_text("")
    (proj / "tests" / "test_other.py").write_text("def test_x():\n    pass\n")
    target = proj / "tests" / "test_quiet.py"
    target.write_text("def test_y():\n    pass\n")

    def run(out):
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-p",
                "no:randomly",
                f"--junit-xml={out}",
                "tests",
            ],
            cwd=proj,
            capture_output=True,
            check=False,
        )
        return out

    base = run(tmp_path / "base.xml")
    target.write_text(
        "import pytest\n\n@pytest.mark.skipif(True, reason='x')\ndef test_y():\n    pass\n"
    )
    head = run(tmp_path / "head.xml")
    changed = _changed(tmp_path, "src/elsewhere.py")
    done = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "compare",
            str(head),
            "--base",
            str(base),
            "--changed",
            str(changed),
            "--root",
            str(proj),
            "--no-body",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    assert "tests.test_quiet::test_y" in done.stdout


# ── workflow wiring ──────────────────────────────────────────────────────────


def _jobs(name: str) -> dict:
    return yaml.safe_load((REPO / ".github/workflows" / name).read_text())["jobs"]


def test_the_floor_is_its_own_job_after_test_with_actions_read():
    jobs = _jobs("ci.yml")
    job = jobs["skip-floor"]
    assert job["needs"] == "test"
    assert job["if"].startswith("${{ !cancelled() &&")
    assert "always()" not in job["if"]
    # pull-requests: read, or the live PR-body read fails and a valid Skip-added
    # line is refused as an unreadable body (review round 3).
    assert job["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read"}
    names = [s.get("name") for s in job["steps"]]
    assert names[1:] == [
        "Resolve the window",
        "Fetch this run's test report",
        "Find the base report",
        "Read the PR body for a Skip-added line",
        "Skip floor",
        skip_floor.SEED_STEP,
    ]
    window = job["steps"][1]["run"]
    assert "wc -w" in window and "exit 2" in window  # the two-parent check
    assert "is not a readable commit" in window  # an unreadable push tip refuses
    floor = job["steps"][-2]["run"]
    assert "--window-messages" in floor and '"$BASE_SHA..$LAST"' in floor
    base = job["steps"][3]["run"]
    assert '"$EVENT_NAME" == "push"' in base and "--require-green-floor" in base
    # An unread body on a PR run cannot say it has none (it is refused, not failed).
    assert '"$EVENT_NAME" == "pull_request"' in floor and "--body-unreadable" in floor


def test_the_test_job_no_longer_runs_a_skip_check():
    job = _jobs("ci.yml")["test"]
    text = yaml.safe_dump(job)
    assert "skip_floor" not in text and "check_skip_ceiling" not in text
    assert "permissions" not in job
    assert job["outputs"] == {
        "tests_outcome": "${{ steps.tests.outcome }}",
        "report_artifact": "${{ steps.report.outputs.artifact-id }}",
    }
    floor = _jobs("ci.yml")["skip-floor"]
    fetch = next(s for s in floor["steps"] if s.get("name") == "Fetch this run's test report")
    assert '--tests-outcome "$TESTS_OUTCOME"' in fetch["run"]
    assert fetch["env"]["TESTS_OUTCOME"] == "${{ needs.test.outputs.tests_outcome }}"


def test_the_314_workflow_compares_with_its_own_previous_run():
    job = _jobs("test-python-314.yml")["test-python-314"]
    text = (REPO / ".github/workflows/test-python-314.yml").read_text()
    assert "check_skip_ceiling" not in text and "Suite dormancy guard" not in text
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    steps = {s.get("name"): s for s in job["steps"]}
    find = steps["Find the previous 3.14 run's report"]["run"]
    assert "--workflow-file test-python-314.yml" in find and '--step "Run tests"' in find
    assert '--exclude-run "$RUN_ID"' in find
    assert "--job test-python-314" in find
    assert "--window-messages" in steps["Skip floor"]["run"]
    names = [s.get("name") for s in job["steps"]]
    assert names.index("Run tests") < names.index("Skip floor")


# ── bound escapes (owner ruling 2026-12-06) ─────────────────────────────────


def _body_compare(tmp_path, pair, text):
    root, base, head = pair
    body = tmp_path / "body.txt"
    body.write_text(text)
    return _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--body-file",
        str(body),
    )


@pytest.mark.parametrize(
    "line",
    [
        "Skip-added: tests.sub.test_b::t2: by id",
        "- Skip-added: tests/sub/test_b.py: as a bullet",
        "Skip-added: `tests/sub/test_b.py`: in backticks",
    ],
)
def test_a_line_naming_the_file_or_id_accepts_it(tmp_path, pair, line):
    assert _body_compare(tmp_path, pair, f"Summary\n\n{line}\n") == 0


@pytest.mark.parametrize(
    "line",
    [
        "Skip-added: the engine is not on the runner",
        "Skip-added: tests/sub/gone.py: names a file that does not exist",
        "Skip-added: tests.sub.test_b::nope: names an id nothing skipped",
    ],
)
def test_a_body_line_naming_nothing_is_refused_never_accept_all(tmp_path, pair, line, capsys):
    assert _body_compare(tmp_path, pair, f"{line}\n") == 2
    assert "names no test file or skipped id" in capsys.readouterr().out


def test_a_line_naming_another_file_does_not_excuse(tmp_path, pair):
    assert _body_compare(tmp_path, pair, "Skip-added: tests/test_a.py: other file\n") == 1


def test_one_line_excuses_only_its_own_file(tmp_path):
    root = _tree(tmp_path, "tests/test_a.py", "tests/test_c.py")
    base = _junit(
        tmp_path, "base.xml", [("tests.test_a", "t1", "pass"), ("tests.test_c", "t3", "pass")]
    )
    head = _junit(
        tmp_path, "head.xml", [("tests.test_a", "t1", "skip"), ("tests.test_c", "t3", "skip")]
    )
    body = tmp_path / "body.txt"
    body.write_text("Skip-added: tests/test_a.py: deliberate\n")
    summary = tmp_path / "summary.md"
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--body-file",
        str(body),
        "--summary",
        str(summary),
    )
    assert rc == 1
    text = summary.read_text()
    assert "tests.test_a::t1 (the PR body: deliberate)" in text
    assert "tests.test_c::t3" in text.split("Unexplained")[1]


def test_an_unbound_window_line_is_ignored_with_a_notice(tmp_path, pair, capsys):
    """A line in another commit was written for that change: it never accepts all,
    and refusing it would hold every later run red for a line nobody can edit."""
    window = _window(tmp_path, ("e" * 40, "x (#5)\n\nSkip-added: an old bare reason\n"))
    assert _compare_window(tmp_path, pair, window, "--no-body") == 1
    assert "::notice::" in capsys.readouterr().out


# ── a red floor never seeds the next base ───────────────────────────────────


def test_on_main_a_run_whose_own_floor_went_red_is_not_a_base(chain, tmp_path, capsys):
    s = chain
    runs = [
        {"sha": s[3], "test": "success", "floor": "failure"},
        {"sha": s[2], "test": "success", "floor": "success"},
    ]
    got = skip_floor.find_base("o/r", s[3], tmp_path / "b.xml", gh=_FakeGh(runs), green_floor=True)
    assert got[0] == s[2]
    assert "its own skip floor did not compare and pass" in capsys.readouterr().out


def test_a_pr_run_may_use_a_base_whose_floor_went_red(chain, tmp_path):
    """Owner ruling 2026-12-06: main stays red; a PR is judged on its own change."""
    s = chain
    runs = [{"sha": s[3], "test": "success", "floor": "failure"}]
    got = skip_floor.find_base("o/r", s[3], tmp_path / "b.xml", gh=_FakeGh(runs))
    assert got[0] == s[3]


def test_a_run_from_before_the_floor_job_still_qualifies(chain, tmp_path):
    got = _find(chain, tmp_path, [{"sha": chain[3], "test": "success"}])
    assert got[0] == chain[3]


def test_a_previous_314_run_whose_floor_step_failed_is_not_a_base(chain, tmp_path):
    s = chain
    got = _previous(
        chain,
        tmp_path,
        [
            {"sha": s[1], "step": "failure", "floor_step": "success"},
            {"sha": s[2], "step": "failure", "floor_step": "failure"},
        ],
    )
    assert got[0] == s[1]


def test_an_id_holding_a_colon_space_is_named_whole(tmp_path):
    root = _tree(tmp_path, "tests/test_a.py")
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t[a: b]", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t[a: b]", "skip")])
    body = tmp_path / "body.txt"
    body.write_text("Skip-added: tests.test_a::t[a: b]: deliberate\n")
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path)),
        "--root",
        str(root),
        "--body-file",
        str(body),
    )
    assert rc == 0


def test_a_pytest_node_id_names_the_junit_id():
    assert (
        skip_floor.junit_id("tests/sub/test_b.py::TestX::test_y")
        == "tests.sub.test_b.TestX::test_y"
    )
    assert skip_floor.junit_id("tests/sub/test_b.py::t2") == "tests.sub.test_b::t2"
    assert skip_floor.junit_id("tests/sub/test_b.py") == "tests/sub/test_b.py"


def test_a_pytest_node_id_line_accepts_it(tmp_path, pair):
    assert _body_compare(tmp_path, pair, "Skip-added: tests/sub/test_b.py::t2: by node id\n") == 0


def test_a_git_failure_finding_the_base_refuses(chain, tmp_path, monkeypatch, capsys):
    """Neither carve-out covers git itself failing: the floor refuses."""
    monkeypatch.setattr(skip_floor, "_gh", _FakeGh([]))
    rc = skip_floor.main(
        ["find-base", "--repo", "o/r", "--start", "0" * 40, "--out", str(tmp_path / "b.xml")]
    )
    assert rc == 2 and "cannot list ancestors" in capsys.readouterr().out


def test_a_long_reason_is_refused_not_a_crash(tmp_path, pair, capsys):
    """Every ": " split is tried against the filesystem; a candidate past 255
    bytes must read as no file, never raise."""
    line = "Skip-added: tests.test_typo::t1: " + "x" * 300 + ": more"
    assert _body_compare(tmp_path, pair, line + "\n") == 2
    assert "names no test file or skipped id" in capsys.readouterr().out


def test_a_pytest_id_whose_parameter_holds_double_colons():
    assert skip_floor.junit_id("tests/test_x.py::C::t[p::q]") == "tests.test_x.C::t[p::q]"


# ── review round 1: what may seed a base ────────────────────────────────────


def test_on_main_a_floor_that_did_not_compare_seeds_no_base(chain, tmp_path, capsys):
    """A floor that warned and passed because the API failed, or was cancelled
    before it judged, ran no comparison: its skips must not become the base."""
    s = chain
    runs = [
        {"sha": s[3], "test": "success", "floor": "success", "seed": "skipped"},
        {"sha": s[2], "test": "success", "floor": "cancelled"},
        {"sha": s[1], "test": "success", "floor": "success"},
    ]
    got = skip_floor.find_base("o/r", s[3], tmp_path / "b.xml", gh=_FakeGh(runs), green_floor=True)
    assert got[0] == s[1]
    assert capsys.readouterr().out.count("did not compare and pass") == 2


def test_a_314_run_cancelled_before_its_floor_seeds_no_base(chain, tmp_path):
    s = chain
    got = _previous(
        chain,
        tmp_path,
        [
            {"sha": s[1], "step": "failure", "floor_step": "success"},
            {"sha": s[2], "step": "success", "floor_step": "skipped"},
        ],
    )
    assert got[0] == s[1]


def test_a_bad_historical_report_is_passed_over_for_an_older_good_one(chain, tmp_path, capsys):
    s = chain
    collection_error = (
        b"<testsuites><testsuite><testcase classname='' name='tests.test_x'>"
        b"<error message='collection failure'/></testcase></testsuite></testsuites>"
    )
    runs = [
        {"sha": s[3], "test": "success", "report": _zip("junit.xml", b"<not xml")},
        {"sha": s[2], "test": "success", "report": _zip("junit.xml", collection_error)},
        {"sha": s[1], "test": "success"},
    ]
    got = _find(chain, tmp_path, runs)
    assert got[0] == s[1]
    out = capsys.readouterr().out
    assert "unreadable" in out and "1 collection error(s)" in out


def test_only_a_run_created_before_this_one_can_be_its_314_base(chain, tmp_path, capsys):
    """A dispatch overlapping the schedule at the same commit must not hand this
    run its own skips: run 2 was created after run 1, the run asking."""
    s = chain
    runs = [
        {"sha": s[3], "step": "success"},
        {"sha": s[3], "step": "success"},
    ]
    got = _previous(chain, tmp_path, runs, exclude=1)
    assert isinstance(got, str) and "no qualified earlier run" in got
    assert "not created before this run" in capsys.readouterr().out


def test_only_a_completed_search_says_bootstrap(chain, tmp_path, monkeypatch):
    """Review round 3: seeding needs a positive signal, so an API miss writes no
    bootstrap output, and only a search that ran to its end writes one."""
    out = tmp_path / "gh-output"
    monkeypatch.setattr(skip_floor, "_gh", lambda args: None)
    argv = ["find-base", "--repo", "o/r", "--start", chain[3], "--out", str(tmp_path / "b.xml")]
    assert skip_floor.main([*argv, "--github-output", str(out)]) == 0
    assert "none=" in out.read_text() and "bootstrap=" not in out.read_text()
    monkeypatch.setattr(skip_floor, "_gh", _FakeGh([]))
    out.write_text("")
    assert skip_floor.main([*argv, "--github-output", str(out)]) == 0
    assert "none=" in out.read_text() and "bootstrap=true\n" in out.read_text()
    monkeypatch.setattr(skip_floor, "_gh", _FakeGh([{"sha": chain[3], "test": "success"}]))
    out.write_text("")
    assert skip_floor.main([*argv, "--github-output", str(out)]) == 0
    assert "bootstrap=" not in out.read_text()


@pytest.mark.parametrize(
    "extra, seeds",
    [((), False), (("--bootstrap",), True)],
)
def test_no_base_seeds_only_on_the_bootstrap_signal(tmp_path, extra, seeds):
    """No base anywhere is the bootstrap, said by find-base; a missing, empty or
    garbled search result (a failed step, an API miss) seeds nothing."""
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "skip")])
    out = tmp_path / "gh-output"
    rc = _compare(str(head), "--no-base", "none found", *extra, "--github-output", str(out))
    assert rc == 0
    assert ("seeds=true" in (out.read_text() if out.exists() else "")) is seeds


@pytest.mark.parametrize("touched, rc, seeds", [("tests/test_a.py", 0, True), ("x.py", 1, False)])
def test_a_compared_floor_seeds_only_when_it_passes(tmp_path, touched, rc, seeds):
    root = _tree(tmp_path, "tests/test_a.py")
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "skip")])
    out = tmp_path / "gh-output"
    got = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, touched)),
        "--root",
        str(root),
        "--no-body",
        "--github-output",
        str(out),
    )
    assert got == rc
    assert ("seeds=true" in (out.read_text() if out.exists() else "")) is seeds


def test_a_dotted_path_two_files_fit_explains_nothing(tmp_path):
    """tests/test_a.py holds TestX; tests/test_a/TestX.py is a helper. Editing the
    helper must not explain a skip in the test file."""
    root = _tree(tmp_path, "tests/test_a.py", "tests/test_a/TestX.py")
    assert skip_floor.resolve_file("tests.test_a.TestX", root) is None
    base = _junit(tmp_path, "base.xml", [("tests.test_a.TestX", "test_y", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a.TestX", "test_y", "skip")])
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, "tests/test_a/TestX.py")),
        "--root",
        str(root),
        "--no-body",
    )
    assert rc == 1


def test_a_junit_id_whose_parameter_holds_dot_py_colons_is_kept_whole():
    assert (
        skip_floor.junit_id("tests.test_a::test_x[demo.py::f]")
        == "tests.test_a::test_x[demo.py::f]"
    )
    assert (
        skip_floor.junit_id("tests/test_a.py::test_x[demo.py::f]")
        == "tests.test_a::test_x[demo.py::f]"
    )


def test_the_seed_step_follows_each_floor_and_the_report_id_is_wired():
    floor = _jobs("ci.yml")["skip-floor"]
    names = [s.get("name") for s in floor["steps"]]
    assert names[-1] == skip_floor.SEED_STEP and names[-2] == "Skip floor"
    seed = floor["steps"][-1]
    assert "steps.floor.outputs.seeds == 'true'" in seed["if"]
    assert "steps.floor.outcome == 'success'" in seed["if"]
    assert "steps.base.outcome == 'success'" in seed["if"]
    floor_run = floor["steps"][-2]
    assert floor_run["id"] == "floor" and "--bootstrap" in floor_run["run"]
    assert "--base-unreadable" not in floor_run["run"]
    assert floor_run["env"]["BOOTSTRAP"] == "${{ steps.base.outputs.bootstrap }}"
    assert "if" not in floor_run, "the default success(): a failed base search skips it"
    test = _jobs("ci.yml")["test"]
    assert test["outputs"]["report_artifact"] == "${{ steps.report.outputs.artifact-id }}"
    assert any(
        s.get("id") == "report" and s.get("name") == "Preserve the test report"
        for s in test["steps"]
    )
    fetch = next(s for s in floor["steps"] if s.get("name") == "Fetch this run's test report")
    assert '--artifact-id "$REPORT_ID"' in fetch["run"]
    assert fetch["env"]["REPORT_ID"] == "${{ needs.test.outputs.report_artifact }}"
    job = _jobs("test-python-314.yml")["test-python-314"]
    names = [s.get("name") for s in job["steps"]]
    assert names.index("Skip floor") + 1 == names.index(skip_floor.SEED_STEP)
    seed = job["steps"][names.index(skip_floor.SEED_STEP)]
    assert seed["if"].startswith("${{ !cancelled() &&") and "outputs.seeds" in seed["if"]
    # Review round 3: a failed search wrote no outputs, and an empty base read as
    # "no base anywhere", which seeded. The floor and the seed need its success.
    weekly_floor = job["steps"][names.index("Skip floor")]
    assert "steps.skip_base.outcome == 'success'" in weekly_floor["if"]
    assert "steps.skip_base.outcome == 'success'" in seed["if"]
    assert weekly_floor["env"]["BOOTSTRAP"] == "${{ steps.skip_base.outputs.bootstrap }}"
    assert "--bootstrap" in weekly_floor["run"] and "--base-unreadable" not in weekly_floor["run"]


# ── review round 1 (again): the base search is bounded by report retention ───


@pytest.fixture
def long_chain(tmp_path, monkeypatch):
    """A repo of 60 commits, newest last, as cwd; returns their shas oldest first."""
    repo = tmp_path / "long"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    for i in range(60):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"c{i}"], check=True)
    out = subprocess.run(
        [*git, "rev-list", "--reverse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.split()
    monkeypatch.chdir(repo)
    return out


def test_a_red_floor_more_than_50_commits_back_is_not_laundered(long_chain, tmp_path):
    """The old walk stopped at 50 commits (about 3.5 days of merges), found no
    base, and seeded: a red floor's skip then entered the base uncharged. The
    oldest seeded run is still found while its report is in retention."""
    s = long_chain
    runs = [{"sha": sha, "test": "success", "floor": "failure"} for sha in reversed(s[1:])]
    runs.append({"sha": s[0], "test": "success", "floor": "success"})
    got = skip_floor.find_base("o/r", s[-1], tmp_path / "b.xml", gh=_FakeGh(runs), green_floor=True)
    assert got[0] == s[0]


def test_a_listing_cut_short_by_its_page_cap_seeds_nothing(chain, tmp_path):
    """Every page full and newer than the horizon: the search is incomplete, so
    it warns like an API failure (ApiMiss), never like "no base exists"."""
    fresh = [
        {
            "id": 10_000 - i,
            "head_sha": "0" * 40,
            "status": "completed",
            "created_at": "2099-01-01T00:00:00Z",
        }
        for i in range(100)
    ]

    def gh(args):
        return json.dumps({"workflow_runs": fresh}).encode()

    got = skip_floor.find_base("o/r", chain[3], tmp_path / "b.xml", gh=gh)
    assert isinstance(got, skip_floor.ApiMiss) and "stopped after" in got


def test_no_base_within_retention_is_a_plain_no_base(chain, tmp_path):
    got = _find(chain, tmp_path, [])
    assert isinstance(got, str) and not isinstance(got, skip_floor.ApiMiss)
    assert "report retention" in got


def test_a_full_page_reaching_past_the_horizon_ends_the_listing(chain, tmp_path):
    """A full page whose oldest run predates the horizon is the end of the search,
    not a cut-off one: "no base" then seeds. Without this stop the search would hit
    its page cap on main's history and never restart the floor."""
    now = skip_floor.datetime(2026, 12, 1, tzinfo=skip_floor.UTC)
    page = [
        {
            "id": 10_000 - i,
            "head_sha": "0" * 40,
            "status": "completed",
            "created_at": "2026-11-30T00:00:00Z" if i < 99 else "2026-11-01T00:00:00Z",
        }
        for i in range(100)
    ]
    asked = []

    def gh(args):
        asked.append(args[1])
        return json.dumps({"workflow_runs": page}).encode()

    got = skip_floor.find_base("o/r", chain[3], tmp_path / "b.xml", gh=gh, now=now)
    assert isinstance(got, str) and not isinstance(got, skip_floor.ApiMiss)
    assert "report retention" in got
    assert len(asked) == 1 and "page=1" in asked[0]


# ── review round 2: one search, a positive record of a whole run ────────────


def test_a_run_with_a_floor_but_no_ledger_is_not_a_base(chain, tmp_path, capsys):
    """Both workflows arm the retry ledger before any run has a floor, so a floor
    run without one never finished writing it: nothing shows the run was whole."""
    s = chain
    runs = [
        {"sha": s[3], "test": "success", "floor": "success", "ledger": None},
        {"sha": s[2], "test": "success", "floor": "success"},
    ]
    got = skip_floor.find_base("o/r", s[3], tmp_path / "b.xml", gh=_FakeGh(runs), green_floor=True)
    assert got[0] == s[2]
    assert "no retry ledger" in capsys.readouterr().out


def test_a_weekly_run_whose_ledger_lost_tests_is_not_a_base(chain, tmp_path):
    """A pytest internal error stops the run with tests never reaching a result."""
    s = chain
    got = _previous(
        chain,
        tmp_path,
        [
            {"sha": s[2], "step": "failure", "floor_step": "success", "ledger": 41},
            {"sha": s[1], "step": "failure", "floor_step": "success"},
        ],
    )
    assert got[0] == s[1]


def test_a_report_with_a_pytest_internal_error_is_partial(tmp_path):
    p = tmp_path / "j.xml"
    p.write_text(
        "<testsuites><testsuite>"
        "<testcase classname='tests.test_a' name='t'><skipped/></testcase>"
        "<testcase classname='pytest' name='internal'><error message='internal error'/></testcase>"
        "</testsuite></testsuites>"
    )
    assert "pytest internal error" in skip_floor.report_problem(p)
    p.write_text(
        "<testsuites><testsuite>"
        "<testcase classname='tests.test_a' name='t'><error message='boom'/></testcase>"
        "</testsuite></testsuites>"
    )
    assert skip_floor.report_problem(p) is None, "an ordinary test error is a whole report"


def _page_of(path: str) -> int:
    return int(re.search(r"[?&]page=(\d+)", path).group(1))


def _paged(pages):
    """A gh fake whose workflow listing returns pages[n-1] for page=n."""
    seen = []

    def gh(args):
        path = args[1]
        seen.append(path)
        if "/actions/workflows/" in path:
            n = _page_of(path)
            return json.dumps({"workflow_runs": pages[n - 1] if n <= len(pages) else []}).encode()
        return None

    return gh, seen


def test_a_weekly_listing_cut_short_by_its_page_cap_seeds_nothing(chain, tmp_path):
    full = [
        {
            "id": 50_000 - i,
            "head_sha": "f" * 40,
            "status": "completed",
            "created_at": "2026-01-01T00:00:00Z",
        }
        for i in range(100)
    ]
    gh, seen = _paged([full] * skip_floor.MAX_RUN_PAGES)
    got = skip_floor.find_previous(
        "o/r",
        "test-python-314.yml",
        0,
        "HEAD",
        tmp_path / "b.xml",
        gh=gh,
        job="test-python-314",
        step="Run tests",
    )
    assert isinstance(got, skip_floor.ApiMiss) and "stopped after" in got
    assert sum("/actions/workflows/" in x for x in seen) == skip_floor.MAX_RUN_PAGES


def test_the_weekly_search_reads_past_its_first_page(chain, tmp_path):
    """Review round 2: 30 newer unqualified runs used to hide a good one."""
    s = chain
    runs = [{"sha": "f" * 40, "step": "success"} for _ in range(100)]  # off this history
    runs.append({"sha": s[1], "step": "success"})
    fake = _FakeGh(runs, job="test-python-314")
    listing = json.loads(fake(["api", "repos/o/r/actions/workflows/x/runs"]))["workflow_runs"]

    def gh(args):
        path = args[1]
        if "/actions/workflows/" in path:
            n = _page_of(path)
            return json.dumps({"workflow_runs": listing[(n - 1) * 100 : n * 100]}).encode()
        return fake(args)

    got = skip_floor.find_previous(
        "o/r",
        "test-python-314.yml",
        0,
        "HEAD",
        tmp_path / "b.xml",
        gh=gh,
        job="test-python-314",
        step="Run tests",
    )
    assert got[0] == s[1]


@pytest.mark.parametrize("key", ["jobs", "artifacts"])
def test_a_run_whose_jobs_or_artifacts_fill_a_page_is_unreadable(key):
    """A page that may hide the rest would read a missing ledger, floor job or
    step as "from before the feature"."""
    full = {"total_count": 120, key: [{"name": "x"}] * 100}
    reader = skip_floor._jobs if key == "jobs" else skip_floor._artifacts
    with pytest.raises(skip_floor._Unreadable):
        reader("o/r", 1, lambda args: json.dumps(full).encode())


def test_an_unbound_body_line_is_refused_even_when_nothing_needs_it(tmp_path):
    """Review round 2: the documented rule held only when a skip was unexplained."""
    root = _tree(tmp_path, "tests/test_a.py")
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "skip")])
    body = tmp_path / "body.txt"
    body.write_text("Skip-added: tests/typo.py: deliberate\n")
    args = [
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, "tests/test_a.py")),
        "--root",
        str(root),
    ]
    assert _compare(str(head), *args, "--body-file", str(body)) == 2
    body.write_text("No skip lines here.\n")
    assert _compare(str(head), *args, "--body-file", str(body)) == 0


def test_a_truncated_summary_points_to_this_job_s_log(tmp_path, capsys, monkeypatch):
    import collected_floor

    monkeypatch.setattr(collected_floor, "_SUMMARY_BUDGET", 4000)
    root = _tree(tmp_path, *[f"tests/test_{i}.py" for i in range(3)])
    base = _junit(
        tmp_path,
        "base.xml",
        [(f"tests.test_{i}", "t" * 200 + str(j), "pass") for i in range(3) for j in range(400)],
    )
    head = _junit(
        tmp_path,
        "head.xml",
        [(f"tests.test_{i}", "t" * 200 + str(j), "skip") for i in range(3) for j in range(400)],
    )
    summary = tmp_path / "summary.md"
    changed = _changed(tmp_path, *[f"tests/test_{i}.py" for i in range(3)])
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(changed),
        "--root",
        str(root),
        "--no-body",
        "--summary",
        str(summary),
    )
    assert rc == 0
    text = summary.read_text()
    assert "not listed (summary budget spent)" in text
    assert "this job's log" in text and "collected-floor" not in text
    assert capsys.readouterr().out.count("explained new skip:") == 1200


def test_the_weekly_run_arms_and_keeps_its_retry_ledger():
    job = _jobs("test-python-314.yml")["test-python-314"]
    steps = {s.get("name"): s for s in job["steps"]}
    assert (
        steps["Run tests"]["env"]["GENESIS_RERUN_LEDGER"] == "${{ runner.temp }}/rerun-ledger.json"
    )
    keep = steps["Preserve the retry ledger"]
    assert keep["with"]["name"].startswith("rerun-ledger-")
    assert keep["with"]["path"] == "${{ runner.temp }}/rerun-ledger.json"
    names = [s.get("name") for s in job["steps"]]
    assert names.index("Preserve the retry ledger") < names.index(
        "Find the previous 3.14 run's report"
    )


def test_a_skip_only_314_sees_is_named_by_its_file(tmp_path):
    """Owner ruling 2026-12-10: an id this run does not skip is refused, even in
    an existing file; a skip only the weekly 3.14 run sees is named by its file."""
    root = _tree(tmp_path, "tests/test_a.py")
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "pass")])
    body = tmp_path / "body.txt"
    args = ["--base", str(base), "--changed", str(_changed(tmp_path)), "--root", str(root)]
    body.write_text("Skip-added: tests/test_a.py: no 3.14 wheel yet\n")
    assert _compare(str(head), *args, "--body-file", str(body)) == 0
    body.write_text("Skip-added: tests/test_a.py::t: no 3.14 wheel yet\n")
    assert _compare(str(head), *args, "--body-file", str(body)) == 2


def test_an_unscannable_body_refuses_nothing_when_nothing_needs_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(skip_floor, "skip_added_lines", lambda body: False)
    root = _tree(tmp_path, "tests/test_a.py")
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "pass")])
    body = tmp_path / "body.txt"
    body.write_text("anything\n")
    args = ["--base", str(base), "--changed", str(_changed(tmp_path)), "--root", str(root)]
    assert _compare(str(head), *args, "--body-file", str(body)) == 0
    assert "nothing here needs a Skip-added line" in capsys.readouterr().out


def test_a_page_short_of_its_stated_total_is_unreadable():
    data = {"total_count": 5, "jobs": [{"name": "x"}] * 3}
    with pytest.raises(skip_floor._Unreadable):
        skip_floor._jobs("o/r", 1, lambda args: json.dumps(data).encode())


# ── review round 3: malformed answers, expired ledgers, own report, body ─────


def _malformed(fake, part: str, bad):
    """``fake`` with one answer's list replaced: ``bad`` None drops the key."""

    def gh(args):
        raw = fake(args)
        path = args[1]
        hit = {
            "workflow_runs": "/actions/workflows/" in path,
            "jobs": "/jobs?" in path,
            "artifacts": "/artifacts?" in path,
            "steps": "/jobs?" in path,
        }[part]
        if not hit:
            return raw
        data = json.loads(raw)
        if part == "steps":
            target, key = data["jobs"][0], "steps"
        else:
            target, key = data, part
        if bad is None:
            del target[key]
        else:
            target[key] = bad
        return json.dumps(data).encode()

    return gh


@pytest.mark.parametrize("part", ["workflow_runs", "jobs", "artifacts", "steps"])
@pytest.mark.parametrize("bad", [None, {"x": 1}, ["not an object"]])
def test_a_malformed_api_answer_is_an_api_miss_never_no_base(chain, tmp_path, part, bad):
    """A 200 without the list, or with another shape, read as an empty list:
    "no base", which seeds. It is an API miss, which seeds nothing."""
    fake = _FakeGh([{"sha": chain[3], "test": "success"}])
    got = skip_floor.find_base("o/r", chain[3], tmp_path / "b.xml", gh=_malformed(fake, part, bad))
    assert isinstance(got, skip_floor.ApiMiss), got
    weekly = _FakeGh([{"sha": chain[1], "step": "success"}], job="test-python-314")
    got = skip_floor.find_previous(
        "o/r",
        "test-python-314.yml",
        0,
        "HEAD",
        tmp_path / "b.xml",
        gh=_malformed(weekly, part, bad),
        job="test-python-314",
        step="Run tests",
    )
    assert isinstance(got, skip_floor.ApiMiss), got


def test_an_explicit_empty_listing_is_still_no_base(chain, tmp_path):
    got = _find(chain, tmp_path, [])
    assert isinstance(got, str) and not isinstance(got, skip_floor.ApiMiss)


def test_an_expired_ledger_passes_the_run_over_and_the_search_goes_on(chain, tmp_path, capsys):
    """Its zip cannot be downloaded: reading it aborted the whole search as an
    API miss, so after the last good report expired nothing ever seeded."""
    s = chain
    runs = [
        {"sha": s[3], "test": "success", "floor": "success", "ledger_expired": True},
        {"sha": s[2], "test": "success", "floor": "success"},
    ]
    got = skip_floor.find_base("o/r", s[3], tmp_path / "b.xml", gh=_FakeGh(runs), green_floor=True)
    assert got[0] == s[2]
    assert "no retry ledger" in capsys.readouterr().out
    got = _previous(
        chain,
        tmp_path,
        [
            {"sha": s[2], "step": "failure", "floor_step": "success", "ledger_expired": True},
            {"sha": s[1], "step": "failure", "floor_step": "success"},
        ],
    )
    assert got[0] == s[1]


_COLLECTION_ERROR = (
    "<testsuites><testsuite>"
    "<testcase classname='tests.test_a' name='t'><skipped/></testcase>"
    "<testcase classname='' name='tests.test_b'><error message='collection failure'/></testcase>"
    "</testsuite></testsuites>"
)


@pytest.mark.parametrize("with_base", [True, False])
def test_this_run_s_partial_report_is_refused_and_seeds_nothing(tmp_path, with_base, capsys):
    """Only the run's own report is refused outright: a collection error leaves a
    partial skip set, whose missing skips read as removals and which would seed."""
    root = _tree(tmp_path, "tests/test_a.py", "tests/test_b.py")
    head = tmp_path / "head.xml"
    head.write_text(_COLLECTION_ERROR)
    out = tmp_path / "gh-output"
    if with_base:
        base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "skip")])
        more = ["--base", str(base), "--changed", str(_changed(tmp_path)), "--root", str(root)]
    else:
        more = ["--no-base", "none found", "--bootstrap"]
    rc = _compare(str(head), *more, "--no-body", "--github-output", str(out))
    assert rc == 2
    assert "this run's report records 1 collection error(s)" in capsys.readouterr().out
    assert not out.exists() or "seeds=" not in out.read_text()


def test_a_report_with_an_ordinary_test_error_is_still_compared(tmp_path):
    root = _tree(tmp_path, "tests/test_a.py")
    head = tmp_path / "head.xml"
    head.write_text(
        "<testsuites><testsuite>"
        "<testcase classname='tests.test_a' name='t'><error message='boom'/></testcase>"
        "</testsuite></testsuites>"
    )
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "pass")])
    args = ["--base", str(base), "--changed", str(_changed(tmp_path)), "--root", str(root)]
    assert _compare(str(head), *args, "--no-body") == 0


@pytest.mark.parametrize("line", ["Skip-added:", "Skip-added:   ", "- Skip-added:"])
def test_a_blank_skip_added_line_is_refused_like_a_typo(tmp_path, pair, line, capsys):
    assert skip_floor.skip_added_lines(f"{line}\n") == [""]
    assert skip_floor.parse_escape("") is None
    assert _body_compare(tmp_path, pair, f"Summary\n\n{line}\n") == 2
    assert "names no test file or skipped id" in capsys.readouterr().out


def test_a_blank_window_line_is_ignored_with_a_notice(tmp_path, pair, capsys):
    window = _window(tmp_path, ("e" * 40, "x (#6)\n\nSkip-added:\n"))
    assert _compare_window(tmp_path, pair, window, "--no-body") == 1
    assert f"::notice::SKIP-FLOOR: ignored a Skip-added line in commit {'e' * 12}" in (
        capsys.readouterr().out
    )


def _no_base_body(tmp_path, text, *extra):
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "skip")])
    root = _tree(tmp_path, "tests/test_a.py")
    out = tmp_path / "gh-output"
    argv = [str(head), "--no-base", "none found", "--bootstrap", "--root", str(root)]
    if text is None:
        argv.append("--body-unreadable")
    else:
        body = tmp_path / "body.txt"
        body.write_text(text)
        argv += ["--body-file", str(body)]
    rc = _compare(*argv, *extra, "--github-output", str(out))
    return rc, out.read_text() if out.exists() else ""


@pytest.mark.parametrize(
    "text, rc, seeds",
    [
        ("Skip-added: tests/typo.py: deliberate\n", 2, False),
        ("Skip-added:\n", 2, False),
        ("Skip-added: tests/test_a.py: deliberate\n", 0, True),
        ("No skip lines here.\n", 0, True),
        (None, 0, True),  # unreadable: nothing needs a line with no base
    ],
)
def test_a_body_line_is_held_to_the_rule_with_no_base_too(tmp_path, text, rc, seeds):
    got, out = _no_base_body(tmp_path, text)
    assert got == rc
    assert ("seeds=true" in out) is seeds


def test_a_pr_run_reads_its_body_and_passes_it_with_no_base_too():
    """The body step no longer waits for a base, and the no-base call gets it."""
    floor = _jobs("ci.yml")["skip-floor"]
    steps = {s.get("name"): s for s in floor["steps"]}
    body_if = steps["Read the PR body for a Skip-added line"]["if"]
    assert "steps.base.outputs.base" not in body_if
    assert "steps.head.outputs.junit != ''" in body_if
    run = steps["Skip floor"]["run"]
    no_base_call = next(line for line in run.splitlines() if "--no-base" in line)
    assert '"${body[@]}"' in no_base_call
    assert run.index('case "$MODE" in') < run.index("--no-base")


# ── review round: weekly ledger, squash budget, malformed runs, ancestry ────


def test_a_squash_waiver_past_the_pr_body_cap_survives_in_the_window(tmp_path, pair):
    """A squash subject in front of a GitHub-capped PR body spent the body's
    65,536-char scanner budget, dropping a waiver near its end: main then
    charged the same skip as unexplained. Commit messages scan whole."""
    pad = "p" * 66_000
    assert skip_floor.skip_added_lines("x" * 66_000 + "\nSkip-added: tests/test_a.py: r\n") == []
    assert skip_floor.skip_added_lines(
        "x" * 66_000 + "\nSkip-added: tests/test_a.py: r\n", max_body=None
    ) == ["tests/test_a.py: r"]
    window = _window(
        tmp_path,
        ("b" * 40, "feat: the engine (#2)\n\n" + pad + "\nSkip-added: tests/sub/test_b.py: not on the runner\n"),
    )
    assert _compare_window(tmp_path, pair, window, "--no-body") == 0


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"head_sha": "f" * 40, "created_at": "2026-01-01T00:00:00Z"},
        {"id": 1, "created_at": "2026-01-01T00:00:00Z"},
        {"id": 1, "head_sha": "f" * 40},
        {"id": "1", "head_sha": "f" * 40, "created_at": "2026-01-01T00:00:00Z"},
        {"id": 1, "head_sha": "", "created_at": "2026-01-01T00:00:00Z"},
        {"id": 1, "head_sha": "f" * 40, "created_at": None},
    ],
)
def test_a_malformed_run_record_is_an_api_miss_never_no_base(chain, tmp_path, bad):
    """``{}`` passed the list check, was indexed under an empty SHA and never
    inspected: "no base", which seeds. A malformed row is an API miss; a valid
    empty listing stays a plain no-base (test_an_explicit_empty_listing...)."""
    gh = lambda args: json.dumps({"workflow_runs": [bad]}).encode()  # noqa: E731
    got = skip_floor.find_base("o/r", chain[3], tmp_path / "b.xml", gh=gh)
    assert isinstance(got, skip_floor.ApiMiss), got
    got = skip_floor.find_previous(
        "o/r",
        "test-python-314.yml",
        0,
        "HEAD",
        tmp_path / "b.xml",
        gh=gh,
        job="test-python-314",
        step="Run tests",
    )
    assert isinstance(got, skip_floor.ApiMiss), got


def test_a_failed_ancestry_check_is_an_api_miss_never_no_base(chain, tmp_path):
    """Only exit 1 means non-ancestor: a missing ref exits 128, and mapping that
    to "not an ancestor" finished the weekly search as bootstrap=true."""
    s = chain
    assert skip_floor._is_ancestor(s[0], s[3]) is True
    assert skip_floor._is_ancestor(s[3], s[0]) is False
    assert skip_floor._is_ancestor("f" * 40, s[3]) is False  # off this history, not an error
    with pytest.raises(skip_floor._Unreadable):
        skip_floor._is_ancestor(s[0], "missing-ref")
    got = skip_floor.find_previous(
        "o/r",
        "test-python-314.yml",
        0,
        "missing-ref",
        tmp_path / "b.xml",
        gh=_FakeGh([{"sha": s[1], "step": "success"}], job="test-python-314"),
        job="test-python-314",
        step="Run tests",
    )
    assert isinstance(got, skip_floor.ApiMiss), got


@pytest.mark.parametrize("target", ["README.md", "src/genesis/mod.py", "tests/conftest.py"])
def test_a_skip_added_line_naming_a_non_test_file_is_refused(tmp_path, pair, target):
    """Existence was the whole file test, so ``README.md`` bound a line that
    names no test file. A real test file (still, for a 3.14-only skip) binds."""
    root, _base, _head = pair
    (root / "README.md").write_text("")
    (root / "src" / "genesis").mkdir(parents=True)
    (root / "src" / "genesis" / "mod.py").write_text("")
    (root / "tests" / "conftest.py").write_text("")
    assert _body_compare(tmp_path, pair, f"Skip-added: {target}: deliberate\n") == 2
    assert _body_compare(tmp_path, pair, "Skip-added: tests/sub/test_b.py: deliberate\n") == 0


@pytest.mark.parametrize(
    "ledger, seeds",
    [
        ('{"missing": 0}', True),
        ('{"missing": 3}', False),
        ('{"other": 0}', False),
        ("not json", False),
        (None, False),
    ],
)
def test_the_weekly_ledger_gates_the_seed_marker(tmp_path, ledger, seeds, capsys):
    """An interrupted suite can write a readable junit with no <error>, so the
    floor passed and emitted seeds=true from a partial report. With --ledger,
    only a readable ledger at missing == 0 seeds; a complete run's ordinary
    failures keep missing == 0 and still seed."""
    root = _tree(tmp_path, "tests/test_a.py")
    base = _junit(tmp_path, "base.xml", [("tests.test_a", "t", "pass")])
    head = _junit(tmp_path, "head.xml", [("tests.test_a", "t", "skip")])
    led = tmp_path / "rerun-ledger.json"
    if ledger is not None:
        led.write_text(ledger)
    out = tmp_path / "gh-output"
    rc = _compare(
        str(head),
        "--base",
        str(base),
        "--changed",
        str(_changed(tmp_path, "tests/test_a.py")),
        "--root",
        str(root),
        "--no-body",
        "--ledger",
        str(led),
        "--github-output",
        str(out),
    )
    assert rc == 0
    assert ("seeds=true" in (out.read_text() if out.exists() else "")) is seeds
    if not seeds:
        assert "seeds nothing" in capsys.readouterr().out


def test_the_weekly_floor_passes_its_local_ledger_to_both_compare_calls():
    job = _jobs("test-python-314.yml")["test-python-314"]
    floor = next(s for s in job["steps"] if s.get("name") == "Skip floor")
    assert floor["run"].count('--ledger "$RUNNER_TEMP/rerun-ledger.json"') == 2
