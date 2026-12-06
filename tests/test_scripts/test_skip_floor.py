"""The skip floor (#5025): skip ids compared with a qualified main run."""

from __future__ import annotations

import io
import json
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
    its junit artifact 1000 + i and its ledger 2000 + i. Each run spec:
    {"sha", "test": job conclusion, "step": step conclusion, "ledger", "expired",
    "member": file name in the zip}. A path containing any ``fail`` string reads
    as an API failure."""

    def __init__(self, runs: list[dict], *, job="test", fail=()):
        self.runs, self.job, self.fail = runs, job, fail

    def __call__(self, args):
        path = args[1]
        if any(f in path for f in self.fail):
            return None
        if "actions/runs?head_sha=" in path:
            sha = path.split("head_sha=")[1].split("&")[0]
            hits = [
                {"id": i + 1, "name": "CI", "status": "completed", "head_sha": sha}
                for i, r in enumerate(self.runs)
                if r["sha"] == sha
            ]
            return json.dumps({"workflow_runs": hits}).encode()
        if "/actions/workflows/" in path:
            return json.dumps(
                {
                    "workflow_runs": [
                        {"id": i + 1, "head_sha": r["sha"], "status": "completed"}
                        for i, r in enumerate(self.runs)
                    ]
                }
            ).encode()
        if "/actions/runs/" in path:
            i = int(path.split("/actions/runs/")[1].split("/")[0]) - 1
            run = self.runs[i]
            if "/jobs?" in path:
                steps = [{"name": "Run tests", "conclusion": run.get("step", "success")}]
                if "floor_step" in run:
                    steps.append({"name": "Skip floor", "conclusion": run["floor_step"]})
                jobs = [{"name": self.job, "conclusion": run.get("test"), "steps": steps}]
                if "floor" in run:
                    jobs.append({"name": "skip-floor", "conclusion": run["floor"], "steps": []})
                return json.dumps({"jobs": jobs}).encode()
            arts = [
                {"id": 1000 + i, "name": "junit-test-report", "expired": run.get("expired", False)}
            ]
            if run.get("ledger") is not None:
                arts.append({"id": 2000 + i, "name": "rerun-ledger-1"})
            return json.dumps({"artifacts": arts}).encode()
        art = int(path.split("/artifacts/")[1].split("/")[0])
        run = self.runs[art % 1000]
        if art >= 2000:
            return _zip("rerun-ledger.json", json.dumps({"missing": run["ledger"]}).encode())
        return _zip(run.get("member", "junit.xml"), _report(run["sha"]))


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
        (("head_sha=",), "could not read the run list"),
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


def test_run_report_takes_this_run_s_newest_report(tmp_path):
    gh = _FakeGh([{"sha": "e" * 40}])
    out = tmp_path / "head.xml"
    assert skip_floor.run_report("o/r", 1, out, gh=gh) is None
    assert "e" * 40 in out.read_text()
    why = skip_floor.run_report(
        "o/r", 1, out, gh=_FakeGh([{"sha": "e" * 40}], fail=("/artifacts",))
    )
    assert why == ("could not read the artifacts of run 1", True)
    why = skip_floor.run_report("o/r", 1, out, gh=_FakeGh([{"sha": "e" * 40, "expired": True}]))
    assert why == ("no junit-test-report", False)


@pytest.mark.parametrize(
    "outcome, expired, fail, rc, said",
    [
        ("success", True, (), 2, "the test step finished (success) but"),
        ("failure", True, (), 2, "the test step finished (failure) but"),
        ("skipped", True, (), 0, "none=this run's junit-test-report: no junit-test-report"),
        ("success", False, ("/artifacts",), 0, "none=this run's junit-test-report: could not read"),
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
        skip_floor, "_gh", _FakeGh([{"sha": "e" * 40, "expired": expired}], fail=fail)
    )
    argv = ["run-report", "--repo", "o/r", "--run-id", "1", "--out", str(tmp_path / "h.xml")]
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
    assert out.read_text().startswith("none=could not read the run list")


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
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    names = [s.get("name") for s in job["steps"]]
    assert names[1:] == [
        "Resolve the window",
        "Fetch this run's test report",
        "Find the base report",
        "Read the PR body for a Skip-added line",
        "Skip floor",
    ]
    window = job["steps"][1]["run"]
    assert "wc -w" in window and "exit 2" in window  # the two-parent check
    assert "is not a readable commit" in window  # an unreadable push tip refuses
    floor = job["steps"][-1]["run"]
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
    assert job["outputs"] == {"tests_outcome": "${{ steps.tests.outcome }}"}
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
    assert "its own skip floor did not pass" in capsys.readouterr().out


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
