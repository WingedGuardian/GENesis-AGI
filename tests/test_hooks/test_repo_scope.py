"""repo_scope: which repositories are Genesis's own (spec acceptance A-1).

The classifier returns ``public``, ``own``, ``other`` or ``unknown``. Process gates
skip only on ``other``, so every doubt must land on ``unknown``, never ``other``.
Remote-reading cases run real git against throwaway repositories; config cases go
through a real ``genesis.yaml`` under a temporary HOME, or the two test seams.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "hooks"))

import repo_scope  # noqa: E402
from review_deadline import Deadline  # noqa: E402

PUBLIC = "Owner/Project"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No seams, no real config, no repo-selecting environment by default."""
    for var in (
        "_TEST_CANONICAL_PUBLIC_REPO",
        "_TEST_COMPANION_REPOS",
        "GH_REPO",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Keep the developer's global git config (url rewrites, remote keys) out.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig-global"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _config(tmp_path, text: str) -> None:
    cfg = tmp_path / "home" / ".genesis" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "genesis.yaml").write_text(text)


def _seams(monkeypatch, public: str = PUBLIC, companions: str = "") -> None:
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", public)
    monkeypatch.setenv("_TEST_COMPANION_REPOS", companions)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "-c", "init.defaultBranch=main", "init", "-q")
    return r


def _remote(repo: Path, name: str, url: str, *, push: str | None = None) -> None:
    # Set through config rather than `git remote add`: same state, and the test
    # needs URLs no remote-add validation should second-guess.
    _git(repo, "config", f"remote.{name}.url", url)
    if push is not None:
        _git(repo, "config", f"remote.{name}.pushurl", push)


def _remotes(repo: Path) -> str:
    return repo_scope.classify_remotes(str(repo), Deadline.after(8.0))


# ── classify_slug ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "slug",
    [
        "Owner/Project",
        "owner/project",
        "Someone/Project",
        "Owner/Project.git",
        "github.com/Owner/Project",
    ],
)
def test_public_is_the_repository_name_under_any_owner(monkeypatch, slug):
    _seams(monkeypatch)
    assert repo_scope.classify_slug(slug) == "public"


@pytest.mark.parametrize(
    ("companions", "slug"),
    [
        ("Owner/Voice", "Owner/Voice"),
        ("Owner/Voice", "owner/voice.git"),
        ("Voice", "Owner/Voice"),
        ("Voice", "Elsewhere/Voice"),  # a bare entry widens own to any owner
        ("Owner/GENesis", "Owner/Genesis"),  # case-insensitive both ways
    ],
)
def test_own_companions(monkeypatch, companions, slug):
    _seams(monkeypatch, companions=companions)
    assert repo_scope.classify_slug(slug) == "own"


def test_an_exact_companion_does_not_match_another_owner(monkeypatch):
    _seams(monkeypatch, companions="Owner/Voice")
    assert repo_scope.classify_slug("Elsewhere/Voice") == "other"


def test_private_fork_from_config_is_own(tmp_path):
    _config(tmp_path, "github:\n  user: Owner\n  public_repo: Project\n  private_repo: Fork\n")
    assert repo_scope.classify_slug("owner/fork") == "own"
    assert repo_scope.classify_slug("Owner/Project") == "public"
    assert repo_scope.classify_slug("Owner/Unrelated") == "other"


@pytest.mark.parametrize("user", ["''", "YOUR_GITHUB_USER", "'Display Name'", "SomeoneElse", "123"])
@pytest.mark.parametrize("private", ["Fork", "' Fork '", "Fork.git"])
def test_the_private_fork_is_own_whatever_the_user_says(tmp_path, user, private):
    """The fork matches by name: a blank, placeholder, display-name or wrong `user`
    must never let the declared fork read as `other`."""
    _config(
        tmp_path, f"github:\n  user: {user}\n  public_repo: Project\n  private_repo: {private}\n"
    )
    assert repo_scope.classify_slug("RealOwner/Fork") == "own"
    assert repo_scope.classify_slug("RealOwner/Unrelated") == "other"


def test_companions_from_config(tmp_path):
    _config(
        tmp_path,
        "github:\n  user: Owner\n  public_repo: Project\n"
        "  companion_repos:\n    - Owner/Voice\n    - backups.git\n    - Owner/Voice\n",
    )
    assert repo_scope.classify_slug("Owner/Voice") == "own"
    assert repo_scope.classify_slug("Someone/backups") == "own"
    assert repo_scope.classify_slug("Owner/Profile") == "other"


def test_empty_user_still_matches_by_name(tmp_path):
    """L2: public_repo alone is enough; a bare companion needs no user either."""
    _config(tmp_path, "github:\n  user: ''\n  public_repo: Project\n  companion_repos: [Voice]\n")
    assert repo_scope.classify_slug("Anyone/Project") == "public"
    assert repo_scope.classify_slug("Anyone/Voice") == "own"
    assert repo_scope.classify_slug("Anyone/Other") == "other"


@pytest.mark.parametrize("companions", [None, "null", "[]"])
def test_absent_companions_mean_none(tmp_path, companions):
    tail = "" if companions is None else f"  companion_repos: {companions}\n"
    _config(tmp_path, "github:\n  user: Owner\n  public_repo: Project\n" + tail)
    assert repo_scope.classify_slug("Owner/Voice") == "other"


@pytest.mark.parametrize(
    "companions",
    [
        "Owner/Voice",  # a string, not a list
        "[1]",
        "[Owner/Voice/extra]",
        "['https://github.com/Owner/Voice']",
        "['$VOICE']",
        "['`x`']",
        "['']",
    ],
)
def test_malformed_companions_make_everything_unknown(tmp_path, capsys, companions):
    _config(
        tmp_path,
        f"github:\n  user: Owner\n  public_repo: Project\n  companion_repos: {companions}\n",
    )
    assert repo_scope.classify_slug("Owner/Project") == "unknown"
    assert repo_scope.classify_slug("Someone/Else") == "unknown"
    assert "companion_repos" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        None,  # no file
        "github: [unbalanced\n",
        "other: 1\n",
        "github:\n  user: Owner\n  public_repo: ''\n",
        "github:\n  user: Owner\n  public_repo: a/b\n",  # W1: a slug where a name belongs
        "github:\n  user: Owner\n  public_repo: $X\n",
        "github:\n  user: Owner\n  public_repo: github.com/Owner/Project\n",
        "github:\n  user: Owner\n  public_repo: Project\n  private_repo: a/b\n",
        # A number YAML reads as an int must not be dropped as if absent.
        "github:\n  user: Owner\n  public_repo: Project\n  private_repo: 12345\n",
        "github:\n  user: Owner\n  public_repo: Project\n  private_repo: [Fork]\n",
    ],
)
def test_unreadable_or_malformed_config_is_unknown(tmp_path, text):
    if text is not None:
        _config(tmp_path, text)
    assert repo_scope.classify_slug("Owner/Project") == "unknown"
    assert repo_scope.classify_slug("Someone/Else") == "unknown"


@pytest.mark.parametrize("seam", ["", "  "])
def test_blank_public_seam_is_undeterminable(monkeypatch, seam):
    _seams(monkeypatch, public=seam)
    assert repo_scope.classify_slug("Someone/Else") == "unknown"


def test_malformed_companion_seam_is_unknown(monkeypatch):
    _seams(monkeypatch, companions="a/b/c")
    assert repo_scope.classify_slug("Someone/Else") == "unknown"


@pytest.mark.parametrize(
    "slug", ["", "justaname", "a/b/c", "https://gitlab.example/a/b", "$X/y", "a b/c"]
)
def test_an_unparseable_slug_is_unknown(monkeypatch, slug):
    _seams(monkeypatch)
    assert repo_scope.classify_slug(slug) == "unknown"


def test_own_repos_lists_the_declaration(tmp_path):
    _config(
        tmp_path,
        "github:\n  user: Owner\n  public_repo: Project\n  private_repo: Fork\n"
        "  companion_repos: [Owner/Voice.git, backups]\n",
    )
    assert repo_scope.own_repos() == (
        frozenset({"owner/voice"}),
        frozenset({"fork", "backups"}),
    )
    _config(tmp_path, "github:\n  user: Owner\n  public_repo: Project\n  companion_repos: x\n")
    assert repo_scope.own_repos() is None


def test_public_name_reports_determinability(monkeypatch, tmp_path):
    _seams(monkeypatch)
    assert repo_scope.public_name() == "project"
    monkeypatch.delenv("_TEST_CANONICAL_PUBLIC_REPO")
    monkeypatch.delenv("_TEST_COMPANION_REPOS")
    assert repo_scope.public_name() is None


# ── classify_remotes ─────────────────────────────────────────────────────────


def test_no_remotes_is_other(monkeypatch, repo):
    """#2500's scratch repository."""
    _seams(monkeypatch)
    assert _remotes(repo) == "other"


def test_only_local_path_remotes_is_other(monkeypatch, repo, tmp_path):
    _seams(monkeypatch)
    _remote(repo, "origin", str(tmp_path / "elsewhere.git"))
    _remote(repo, "mirror", "file:///srv/mirror.git")
    _remote(repo, "rel", "../sibling")
    assert _remotes(repo) == "other"


def test_a_url_less_listed_origin_is_skipped(monkeypatch, repo):
    """One global ``remote.origin.*`` key lists a URL-less origin in every repo."""
    _seams(monkeypatch)
    _git(repo, "config", "remote.origin.prune", "true")
    assert _remotes(repo) == "other"


def test_an_unrelated_github_remote_is_other(monkeypatch, repo):
    _seams(monkeypatch)
    _remote(repo, "origin", "https://github.com/Someone/Profile.git")
    assert _remotes(repo) == "other"


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:Owner/Project.git",
        "git@github.com:owner/project",
        "ssh://git@github.com:443/Owner/Project.git",
        "ssh://git@ssh.github.com/Owner/Project/",
        "my-github-alias:Owner/Project.git",  # an ssh host alias
        "https://github.com/Owner/Project",
        "https://github.com/Owner/Project.git/",
        "http://github.com/Owner/Project",
        "git://github.com/Owner/Project.git",
        "https://user@github.com/Someone/Project",  # a same-named fork is public
    ],
)
def test_public_remote_spellings(monkeypatch, repo, url):
    _seams(monkeypatch)
    _remote(repo, "origin", url)
    assert _remotes(repo) == "public"


def test_private_remote_spelled_differently_is_own(tmp_path, repo):
    _config(
        tmp_path,
        "github:\n  user: Owner\n  public_repo: Project\n  companion_repos: [Owner/Genesis]\n",
    )
    _remote(repo, "private", "https://github.com/Owner/GENesis.git")
    assert _remotes(repo) == "own"


def test_mixed_own_and_other_is_own(monkeypatch, repo):
    _seams(monkeypatch, companions="Owner/Voice")
    _remote(repo, "origin", "https://github.com/Someone/Profile.git")
    _remote(repo, "voice", "git@github.com:Owner/Voice.git")
    assert _remotes(repo) == "own"


def test_an_unparseable_remote_beside_an_own_one_is_unknown(monkeypatch, repo):
    """The unreadable remote could be the public repository, and ``own`` drops the
    review budget, so doubt outranks ``own`` (Codex, #5834 round 2)."""
    _seams(monkeypatch, companions="Owner/Voice")
    _remote(repo, "voice", "git@github.com:Owner/Voice.git")
    _remote(repo, "mirror", "https://gitlab.example.org/group/sub/project.git")
    assert _remotes(repo) == "unknown"


def test_public_wins_over_own_and_other(monkeypatch, repo):
    _seams(monkeypatch, companions="Owner/Voice")
    _remote(repo, "a", "https://github.com/Someone/Profile.git")
    _remote(repo, "b", "git@github.com:Owner/Voice.git")
    _remote(repo, "c", "https://github.com/Owner/Project")
    assert _remotes(repo) == "public"


def test_a_push_url_naming_the_public_repo_is_public(monkeypatch, repo):
    _seams(monkeypatch)
    _remote(
        repo,
        "origin",
        "https://github.com/Someone/Profile.git",
        push="git@github.com:Owner/Project.git",
    )
    assert _remotes(repo) == "public"


def test_a_branch_pushremote_url_naming_the_public_repo_is_public(monkeypatch, repo):
    """`git push -u <url>` leaves a URL in branch config with no remote defined."""
    _seams(monkeypatch)
    _git(repo, "config", "branch.main.pushremote", "https://github.com/Owner/Project.git")
    assert _remotes(repo) == "public"


def test_pushdefault_naming_a_listed_remote_adds_nothing(monkeypatch, repo):
    _seams(monkeypatch)
    _remote(repo, "origin", "https://github.com/Someone/Profile.git")
    _git(repo, "config", "remote.pushdefault", "origin")
    _git(repo, "config", "branch.main.remote", ".")
    assert _remotes(repo) == "other"


def test_a_branch_target_naming_an_unlisted_remote_is_unknown(monkeypatch, repo):
    _seams(monkeypatch)
    _git(repo, "config", "branch.main.remote", "ghost")
    assert _remotes(repo) == "unknown"


def test_a_rewrite_from_the_public_url_to_a_local_path_stays_public(monkeypatch, repo):
    """W3: the listing shows the rewritten path; the raw config still names the
    public repo, and any public value wins."""
    _seams(monkeypatch)
    _remote(repo, "origin", "git@github.com:Owner/Project.git")
    _git(repo, "config", "url./srv/mirror/.insteadOf", "git@github.com:")
    assert _remotes(repo) == "public"


@pytest.mark.parametrize("sub", ["remotes", "branches"])
def test_a_legacy_remote_file_is_unknown(monkeypatch, repo, sub):
    """git resolves a remote from `.git/remotes/<name>` or `.git/branches/<name>`,
    and neither `git remote -v` nor `git config` lists it."""
    _seams(monkeypatch)
    legacy = repo / ".git" / sub
    legacy.mkdir(exist_ok=True)
    (legacy / "origin").write_text("URL: https://github.com/Owner/Project.git\n")
    assert _remotes(repo) == "unknown"


@pytest.mark.parametrize("rule", ["insteadOf", "pushInsteadOf"])
def test_a_raw_branch_target_beside_a_rewrite_rule_is_unknown(monkeypatch, repo, rule):
    """A raw URL in a branch target is rewritten only when git uses it, and
    `ls-remote --get-url` applies insteadOf without pushInsteadOf, so the two
    together are not modelled: unknown."""
    _seams(monkeypatch)
    _git(repo, "config", "branch.main.remote", "/srv/plain/Project.git")
    _git(repo, "config", f"url.git@github.com:Owner/.{rule}", "/srv/plain/")
    assert _remotes(repo) == "unknown"


def test_a_raw_local_branch_target_without_rewrites_stays_other(monkeypatch, repo):
    """CONTROL: no rewrite rule, so the local path is what git uses."""
    _seams(monkeypatch)
    _git(repo, "config", "branch.main.remote", "/srv/plain/Project.git")
    assert _remotes(repo) == "other"


def test_a_rewrite_to_the_public_url_is_public(monkeypatch, repo):
    _seams(monkeypatch)
    _remote(repo, "origin", "/srv/plain/Project.git")
    _git(repo, "config", "url.git@github.com:Owner/.insteadOf", "/srv/plain/")
    assert _remotes(repo) == "public"


def test_a_push_rewrite_to_the_public_url_is_public(monkeypatch, repo):
    _seams(monkeypatch)
    _remote(repo, "origin", "/srv/other/Project.git")
    _git(repo, "config", "url.git@github.com:Owner/.pushInsteadOf", "/srv/other/")
    assert _remotes(repo) == "public"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/Owner/Project/extra",
        "https://gitlab.example.org/group/sub/project.git",
        "svn+ssh://example.org/repo",
        "svn+ssh://example.org/Someone/Else",  # a scheme no GitHub remote uses
        "file://host/Someone/Else",  # gh reads this as a host, not a path
        "ext::ssh example.org git-upload-pack",
    ],
)
def test_an_unparseable_remote_is_unknown(monkeypatch, repo, url):
    _seams(monkeypatch)
    _remote(repo, "origin", url)
    assert _remotes(repo) == "unknown"


def test_a_newline_inside_a_config_value_cannot_forge_a_record(monkeypatch, repo):
    """`git config -z`: a value carrying a newline stays one value, and this one
    does not parse as a URL, so the repository is unknown rather than other."""
    _seams(monkeypatch)
    _remote(repo, "origin", "https://github.com/Someone/Profile.git\nbranch.main.remote .")
    assert _remotes(repo) == "unknown"


@pytest.mark.parametrize("var", ["GH_REPO", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"])
def test_a_repository_selecting_environment_is_unknown(monkeypatch, repo, var):
    _seams(monkeypatch)
    monkeypatch.setenv(var, "Someone/Else" if var == "GH_REPO" else str(repo / ".git"))
    assert _remotes(repo) == "unknown"


def test_a_directory_that_is_no_repository_is_unknown(monkeypatch, tmp_path):
    _seams(monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert repo_scope.classify_remotes(str(plain), Deadline.after(8.0)) == "unknown"


def test_an_expired_deadline_is_unknown(monkeypatch, repo):
    _seams(monkeypatch)
    assert repo_scope.classify_remotes(str(repo), Deadline.after(-1.0)) == "unknown"


def test_no_directory_is_unknown(monkeypatch):
    _seams(monkeypatch)
    assert repo_scope.classify_remotes(None, Deadline.after(8.0)) == "unknown"


def test_unreadable_config_makes_remotes_unknown(repo):
    assert _remotes(repo) == "unknown"
