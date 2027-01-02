"""wait_main_ci --newest-green: the newest main commit whose own CI run passed (#4937).

update.sh installs what this picks. A commit counts only when a run that tested
exactly that commit concluded ``success`` (owner ruling, #4937 Q2), and only when
it is on the line of the head being deployed. Exit codes are the contract
update.sh reads: 0 found, 4 no passing run found, 5 CI cannot be read on this
install (gh missing, not logged in, or a remote not on GitHub), 3 CI could not be
read (a logged-in read failed, or git failed), 2 usage.
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import wait_main_ci as w  # noqa: E402

_REAL_LOGIN = w._gh_login_problem  # the fixture replaces it; one test needs the real one
_REAL_RUN = subprocess.run


def _run(rid, head, status="completed", conclusion="success", event="push"):
    return {
        "databaseId": rid,
        "headSha": head,
        "status": status,
        "conclusion": conclusion,
        "event": event,
    }


def _g(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def line(tmp_path, monkeypatch):
    """A checkout whose main is c1 -> c2 -> c3 -> c4, plus `off` (a side commit
    branched from c2, never on main). The remote URL is a GitHub one; nothing is
    ever fetched from it."""
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _g(work, "config", "user.email", "t@example.org")
    _g(work, "config", "user.name", "t")
    shas = []
    for i in range(4):
        _g(work, "commit", "-q", "--allow-empty", "-m", f"c{i + 1}")
        shas.append(_g(work, "rev-parse", "HEAD"))
    _g(work, "checkout", "-q", "-b", "side", shas[1])
    _g(work, "commit", "-q", "--allow-empty", "-m", "off")
    off = _g(work, "rev-parse", "HEAD")
    _g(work, "checkout", "-q", "main")
    _g(work, "remote", "add", "origin", "https://github.com/acme/widget.git")
    monkeypatch.chdir(tmp_path)  # the CLI must work from -C, not from the cwd
    monkeypatch.setattr(w, "_gh_login_problem", lambda: None)
    return work, shas, off


def _cli(line, monkeypatch, rows, *extra, head=None):
    work, shas, _ = line
    asked = []

    def runs(repo, limit=w.RUN_LIMIT):
        asked.append((repo, limit))
        return rows[:limit] if isinstance(rows, list) else rows(repo, limit)

    monkeypatch.setattr(w, "_runs", runs)
    code = w.main(["--newest-green", head or shas[3], "-C", str(work), *extra])
    return code, asked


# --- newest_green ------------------------------------------------------------------


def test_the_head_s_own_passing_run_picks_the_head(line, capsys, monkeypatch):
    _, (_, _, _, c4), _ = line
    code, _ = _cli(line, monkeypatch, [_run(9, c4), _run(8, "0" * 40)], "--remote", "origin")
    assert code == 0
    assert capsys.readouterr().out.split() == [c4, "0"]


def test_a_head_still_testing_picks_the_newest_passing_commit_behind_it(line, capsys, monkeypatch):
    _, (_, c2, c3, c4), _ = line
    rows = [
        _run(9, c4, status="in_progress", conclusion=""),
        _run(8, c3, conclusion="cancelled"),
        _run(7, c2),
    ]
    code, _ = _cli(line, monkeypatch, rows, "--remote", "origin")
    assert code == 0
    out = capsys.readouterr()
    # Exactly one stdout line, even when the pick is behind the head and a
    # diagnostic is printed: both deploy scripts refuse any other shape.
    assert out.out == f"{c2} 2\n"
    # A pick behind the head names what the listing began with.
    assert f"the newest run listed is push in_progress/- on {c4[:12]}" in out.err


@pytest.mark.parametrize(
    "conclusion", ["failure", "timed_out", "startup_failure", "cancelled", "skipped"]
)
def test_a_run_that_did_not_pass_never_counts(line, capsys, monkeypatch, conclusion):
    _, (c1, _, c3, _), _ = line
    code, _ = _cli(
        line, monkeypatch, [_run(9, c3, conclusion=conclusion), _run(8, c1)], "--remote", "origin"
    )
    assert code == 0
    assert capsys.readouterr().out.split()[0] == c1


def test_a_re_run_still_running_is_skipped_even_if_an_earlier_attempt_passed(
    line, capsys, monkeypatch
):
    """gh lists a run with its LATEST attempt, so a re-run in progress reads as in progress."""
    _, (c1, _, c3, _), _ = line
    rows = [_run(9, c3, status="in_progress", conclusion=""), _run(8, c1)]
    code, _ = _cli(line, monkeypatch, rows, "--remote", "origin")
    assert (code, capsys.readouterr().out.split()[0]) == (0, c1)


def test_a_re_run_that_passed_after_a_failure_counts(line, capsys, monkeypatch):
    _, (_, _, c3, _), _ = line
    code, _ = _cli(line, monkeypatch, [_run(9, c3, conclusion="success")], "--remote", "origin")
    assert (code, capsys.readouterr().out.split()) == (0, [c3, "1"])


def test_a_passing_run_off_the_deployed_line_never_counts(line, capsys, monkeypatch):
    _, (c1, _, _, _), off = line
    code, _ = _cli(line, monkeypatch, [_run(9, off), _run(8, c1)], "--remote", "origin")
    assert (code, capsys.readouterr().out.split()[0]) == (0, c1)


def test_a_passing_run_on_a_commit_this_clone_lacks_is_not_on_the_line(line, capsys, monkeypatch):
    """A run for a commit pushed after this fetch: not an ancestor, never exit 3."""
    _, (_, c2, _, _), _ = line
    code, _ = _cli(line, monkeypatch, [_run(9, "e" * 40), _run(8, c2)], "--remote", "origin")
    assert (code, capsys.readouterr().out.split()[0]) == (0, c2)


def test_another_events_passing_run_never_counts(line, capsys, monkeypatch):
    _, (c1, _, c3, _), _ = line
    code, _ = _cli(
        line, monkeypatch, [_run(9, c3, event="pull_request"), _run(8, c1)], "--remote", "origin"
    )
    assert (code, capsys.readouterr().out.split()[0]) == (0, c1)


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_a_scheduled_or_dispatched_passing_run_counts(line, capsys, monkeypatch, event):
    _, (_, _, c3, _), _ = line
    code, _ = _cli(line, monkeypatch, [_run(9, c3, event=event)], "--remote", "origin")
    assert (code, capsys.readouterr().out.split()[0]) == (0, c3)


def test_a_green_commit_behind_the_installed_head_is_still_reported(line, capsys, monkeypatch):
    """The picker names it; update.sh then has nothing new to merge (and says so)."""
    _, (c1, c2, _, _), _ = line
    code, _ = _cli(line, monkeypatch, [_run(8, c1)], "--remote", "origin", head=c2)
    assert (code, capsys.readouterr().out.split()) == (0, [c1, "1"])


# --- windows -----------------------------------------------------------------------


def test_the_search_widens_past_a_full_window_with_no_passing_run(line, capsys, monkeypatch):
    _, (c1, _, c3, _), _ = line

    def rows(repo, limit):
        page = [_run(i, c3, conclusion="cancelled") for i in range(min(limit, w.RUN_LIMIT))]
        return page if limit == w.RUN_LIMIT else [*page, _run(1, c1)]

    code, asked = _cli(line, monkeypatch, rows, "--remote", "origin")
    assert (code, capsys.readouterr().out.split()[0]) == (0, c1)
    assert [limit for _, limit in asked] == [w.RUN_LIMIT, w.RUN_WINDOWS[1]]


def test_no_passing_run_in_a_short_history_exits_4(line, capsys, monkeypatch):
    _, (_, _, c3, _), _ = line
    code, asked = _cli(line, monkeypatch, [_run(9, c3, conclusion="failure")], "--remote", "origin")
    assert code == 4
    assert capsys.readouterr().out == ""
    assert len(asked) == 1  # fewer rows than asked for: the end of history


def test_no_passing_run_in_every_window_exits_4(line, monkeypatch):
    _, (_, _, c3, _), _ = line

    def rows(repo, limit):
        return [_run(i, c3, conclusion="cancelled") for i in range(limit)]

    code, asked = _cli(line, monkeypatch, rows, "--remote", "origin")
    assert code == 4
    assert [limit for _, limit in asked] == list(w.RUN_WINDOWS)


# --- where CI is read ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/widget.git",
        "https://github.com/acme/widget",
        "git@github.com:acme/widget.git",
        "ssh://git@github.com/acme/widget.git",
        "ssh://git@github.com:22/acme/widget.git",
        "ssh://git@ssh.github.com:443/acme/widget.git",
        "https://x-access-token:s3cr3t@github.com/acme/widget.git",  # pragma: allowlist secret
        "http://github.com/acme/widget",
        "https://www.github.com/acme/widget.git",
        "https://GitHub.com/acme/widget.git",
    ],
)
def test_the_repo_comes_from_the_deploy_remote(line, monkeypatch, url):
    work, (_, _, _, c4), _ = line
    _g(work, "remote", "set-url", "origin", url)
    _, asked = _cli(line, monkeypatch, [_run(9, c4)], "--remote", "origin")
    assert asked[0][0] == "github.com/acme/widget"  # never GH_HOST's host


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.example.org/acme/widget.git",
        "/srv/git/widget.git",
        "https://github.com.evil.example/a/b",
        "https://github.com/acme/..",
        "git@gh-alias:acme/widget.git",
    ],
)
def test_a_remote_not_on_github_exits_5_without_reading_runs(line, capsys, monkeypatch, url):
    work, _, _ = line
    _g(work, "remote", "set-url", "origin", url)
    code, asked = _cli(line, monkeypatch, [], "--remote", "origin")
    assert (code, asked) == (5, [])
    assert "not on GitHub" in capsys.readouterr().err


def test_a_credential_in_the_remote_url_is_never_printed(line, capsys, monkeypatch):
    work, (_, _, _, c4), _ = line
    _g(
        work,
        "remote",
        "set-url",
        "origin",
        "https://x-access-token:s3cr3t@github.com/acme/widget.git",  # pragma: allowlist secret
    )
    _cli(line, monkeypatch, [_run(9, c4)], "--remote", "origin")
    out = capsys.readouterr()
    assert "s3cr3t" not in out.out + out.err


def test_an_unknown_remote_exits_3(line, monkeypatch):
    code, asked = _cli(line, monkeypatch, [], "--remote", "nosuch")
    assert (code, asked) == (3, [])


@pytest.mark.parametrize("problem", ["gh is not installed", "gh is not logged in"])
def test_gh_unusable_exits_5_without_reading_runs(line, capsys, monkeypatch, problem):
    monkeypatch.setattr(w, "_gh_login_problem", lambda: problem)
    code, asked = _cli(line, monkeypatch, [], "--remote", "origin")
    assert (code, asked) == (5, [])
    assert problem in capsys.readouterr().err


def _gh_answers(monkeypatch, token_rc, user_rc=1, user_out="", user_err='could not find key "user"'):
    calls = []

    def fake(argv, **kw):
        if argv[:1] != ["gh"]:
            return _REAL_RUN(argv, **kw)  # git still runs for real
        calls.append(argv)
        if argv[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(argv, token_rc, "", "no oauth token found for github.com")
        return subprocess.CompletedProcess(argv, user_rc, user_out, user_err)

    monkeypatch.setattr(w.subprocess, "run", fake)
    return calls


def test_gh_login_problem_reads_gh_auth_token(monkeypatch):
    """Logged in = `gh auth token` succeeds: MEASURED to exit 0 offline, so an API
    outage on a logged-in install reads as a failed read (3), never as 5. gh is
    asked about github.com by name: GH_HOST would otherwise send it to another host
    (MEASURED, gh 2.100)."""
    calls = _gh_answers(monkeypatch, token_rc=0)
    assert w._gh_login_problem() is None
    assert calls == [["gh", "auth", "token", "--hostname", "github.com"]]

    calls = _gh_answers(monkeypatch, token_rc=1)
    assert w._gh_login_problem() == "gh is not logged in"
    assert calls == [
        ["gh", "auth", "token", "--hostname", "github.com"],
        ["gh", "config", "get", "-h", "github.com", "user"],
    ]

    def missing(argv, **kw):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(w.subprocess, "run", missing)
    assert w._gh_login_problem() == "gh is not installed"


@pytest.mark.parametrize(
    "failure", [subprocess.TimeoutExpired(["gh"], 60), PermissionError("gh"), OSError("gh")]
)
def test_gh_that_cannot_answer_is_a_failed_read_never_logged_out(line, monkeypatch, failure):
    """A keyring wait or a broken gh does not prove the install is logged out:
    it refuses (3) rather than installing an unchecked head (5)."""

    def fake(argv, **kw):
        if argv[:3] == ["gh", "auth", "token"]:
            raise failure
        return _REAL_RUN(argv, **kw)

    monkeypatch.setattr(w, "_gh_login_problem", _REAL_LOGIN)
    monkeypatch.setattr(w.subprocess, "run", fake)
    code, asked = _cli(line, monkeypatch, [], "--remote", "origin")
    assert (code, asked) == (3, [])


def test_a_recorded_login_whose_token_cannot_be_read_refuses(line, capsys, monkeypatch):
    """A keyring that cannot be read gives the same `gh auth token` error as no login
    at all; gh's config still names the user (MEASURED, gh 2.100). That install is
    logged in, so it refuses (3) rather than installing an unchecked head (5)."""
    monkeypatch.setattr(w, "_gh_login_problem", _REAL_LOGIN)
    _gh_answers(monkeypatch, token_rc=1, user_rc=0, user_out="someone\n", user_err="")
    code, asked = _cli(line, monkeypatch, [], "--remote", "origin")
    assert (code, asked) == (3, [])
    assert "token cannot be read" in capsys.readouterr().err


def test_a_login_state_gh_cannot_report_refuses(line, monkeypatch):
    """Only gh's own "no such key" answer proves there is no login; any other
    failure to read the config (a broken config, a newer gh's wording) refuses."""
    monkeypatch.setattr(w, "_gh_login_problem", _REAL_LOGIN)
    _gh_answers(monkeypatch, token_rc=1, user_rc=1, user_err="failed to migrate config")
    code, asked = _cli(line, monkeypatch, [], "--remote", "origin")
    assert (code, asked) == (3, [])


def test_an_explicit_repo_is_read_on_github_com(line, monkeypatch):
    work, (_, _, _, c4), _ = line
    _, asked = _cli(line, monkeypatch, [_run(9, c4)], "--repo", "acme/widget")
    assert asked[0][0] == "github.com/acme/widget"


# --- the closest passing commit wins ----------------------------------------------------


def test_a_dispatched_run_on_an_older_commit_never_hides_a_newer_passing_commit(
    line, capsys, monkeypatch
):
    """A manual or scheduled run on an older commit is listed above the newer
    commit's push run; the newest passing commit still wins."""
    _, (_, c2, c3, c4), _ = line
    rows = [_run(9, c2, event="workflow_dispatch"), _run(8, c4, conclusion="failure"), _run(7, c3)]
    code, _ = _cli(line, monkeypatch, rows, "--remote", "origin")
    assert (code, capsys.readouterr().out.split()) == (0, [c3, "1"])


def test_the_search_widens_until_it_has_read_past_the_chosen_commits_push(
    line, capsys, monkeypatch
):
    """Every run of a newer commit was created after that commit's push run, so the
    pick is final only once the listing reaches a push run at or below it."""
    _, (_, c2, c3, c4), _ = line

    def rows(repo, limit):
        page = [_run(99, c2, event="schedule")] + [
            _run(i, "e" * 40, conclusion="cancelled") for i in range(1, min(limit, w.RUN_LIMIT))
        ]
        return page if limit == w.RUN_LIMIT else [*page, _run(2, c3), _run(1, c2)]

    code, asked = _cli(line, monkeypatch, rows, "--remote", "origin", head=c4)
    assert (code, capsys.readouterr().out.split()) == (0, [c3, "1"])
    assert [limit for _, limit in asked] == [w.RUN_LIMIT, w.RUN_WINDOWS[1]]


# --- unreadable -----------------------------------------------------------------------


def test_a_failed_run_read_on_a_logged_in_install_exits_3(line, capsys, monkeypatch):
    def broken(repo, limit):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")

    code, _ = _cli(line, monkeypatch, broken, "--remote", "origin")
    assert code == 3
    assert capsys.readouterr().out == ""


def test_an_unparseable_run_list_exits_3(line, monkeypatch):
    def garbled(repo, limit):
        raise ValueError("Expecting value")

    code, _ = _cli(line, monkeypatch, garbled, "--remote", "origin")
    assert code == 3


def test_an_unknown_head_exits_3(line, monkeypatch):
    code, asked = _cli(line, monkeypatch, [], "--remote", "origin", head="f" * 40)
    assert (code, asked) == (3, [])


def test_a_malformed_run_head_exits_3_never_a_quiet_skip(line, monkeypatch):
    _, (c1, _, _, _), _ = line
    code, _ = _cli(line, monkeypatch, [_run(9, "not-a-sha"), _run(8, c1)], "--remote", "origin")
    assert code == 3


def test_a_git_failure_on_a_present_commit_exits_3(line, monkeypatch):
    _, (c1, _, _, _), _ = line
    real = w._git

    def failing(*args, **kw):
        if args[:2] == ("merge-base", "--is-ancestor"):
            return subprocess.CompletedProcess(args, 128, "", "fatal: broken")
        return real(*args, **kw)

    monkeypatch.setattr(w, "_git", failing)
    code, _ = _cli(line, monkeypatch, [_run(8, c1)], "--remote", "origin")
    assert code == 3


def test_a_git_failure_reading_a_run_commit_exits_3(line, monkeypatch):
    _, (c1, _, _, _), _ = line
    real = w._git

    def failing(*args, **kw):
        if args[:2] == ("cat-file", "-e"):
            return subprocess.CompletedProcess(args, 128, "", "fatal: bad object store")
        return real(*args, **kw)

    monkeypatch.setattr(w, "_git", failing)
    code, _ = _cli(line, monkeypatch, [_run(8, c1)], "--remote", "origin")
    assert code == 3


def test_each_run_commit_is_checked_once_across_widening_windows(line, monkeypatch):
    _, (c1, _, c3, _), _ = line
    real = w._git
    checked = []

    def counting(*args, **kw):
        if args[:2] == ("merge-base", "--is-ancestor"):
            checked.append(args[2])
        return real(*args, **kw)

    def rows(repo, limit):
        page = [
            _run(i, c3) if i == 0 else _run(i, "e" * 40) for i in range(min(limit, w.RUN_LIMIT))
        ]
        return page if limit == w.RUN_LIMIT else [*page, _run(1, c1)]

    monkeypatch.setattr(w, "_git", counting)
    code, _ = _cli(line, monkeypatch, rows, "--remote", "origin", head=c1)
    assert code == 0
    # c3 is not under c1 (checked once, though both windows list it); c1 is.
    assert checked == [c3, c1]


def test_a_missing_directory_exits_3(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "_gh_login_problem", lambda: None)
    assert w.main(["--newest-green", "a" * 40, "-C", str(tmp_path / "nope"), "--repo", "a/b"]) == 3


def test_usage_errors_exit_2(line):
    work, _, _ = line
    with pytest.raises(SystemExit) as exc:
        w.main(["--newest-green", "-C", str(work)])
    assert exc.value.code == 2


def test_the_wait_mode_is_unchanged(monkeypatch):
    """`wait_main_ci.py <sha>` still means: wait for a verdict on that merge."""
    monkeypatch.setattr(w, "_resolve", lambda sha: (_ for _ in ()).throw(w.Unknown("x")))
    assert w.main(["a" * 40, "--wait", "0"]) == 3


def test_the_cli_runs_isolated_with_the_standard_library_only(line):
    """update.sh runs it as `python3 -I -S`: no site-packages, no repo on the path."""
    work, _, _ = line
    script = str(ROOT / "scripts" / "wait_main_ci.py")
    argv = [sys.executable, "-I", "-S", script, "--newest-green", "a" * 40]
    result = subprocess.run(
        [*argv, "-C", str(work / "nope"), "--repo", "a/b"], capture_output=True, text=True
    )
    assert result.returncode == 3, result.stderr
    assert "Error" not in result.stderr  # no traceback, no ModuleNotFoundError
