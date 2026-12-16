"""Tests for repo_routing_guard.py — wrong-repo git add/commit backstop.

Exit codes: 0 = allowed (silent or advisory), 2 = blocked. Advisory emits
hookSpecificOutput.additionalContext on stdout with exit 0.

The guard must NEVER block legitimate work — fail-open is exercised explicitly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_TOPOLOGY = textwrap.dedent("""\
    version: 1
    repos:
      GENesis-AGI:
        remotes: [WingedGuardian/GENesis-AGI]
        allow_paths:
          - dashboard/routes/voice_api.py
          - src/genesis/channels/voice/
          - src/genesis/attention/
      GENesis-Voice:
        remotes: [WingedGuardian/GENesis-Voice]
        strong_path_segments: [firmware, esphome, s2s_bridge, ambient_bridge, omi]
        strong_path_globs: ["config/voice-pe/**", "**/flash_*.sh"]
        strong_content_markers: ["esphome:", "ESP32", "esp-idf", "platformio"]
        weak_path_segments: [voice-pe, voice_pe, satellite, edge]
    settings:
      max_files: 200
      max_content_files: 20
      max_content_bytes: 4096
      git_timeout_seconds: 5
""")


def _guard_script() -> Path:
    here = Path(__file__).resolve()
    for ancestor in here.parents:
        s = ancestor / "scripts" / "hooks" / "repo_routing_guard.py"
        if s.exists():
            return s
    raise FileNotFoundError("repo_routing_guard.py not found")


@pytest.fixture(scope="module")
def topology(tmp_path_factory) -> str:
    p = tmp_path_factory.mktemp("topo") / "repo_topology.yaml"
    p.write_text(_TOPOLOGY)
    return str(p)


def _make_repo(path: Path, origin: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "test"], check=True)
    return path


def _write(repo: Path, rel: str, content: str = "x\n") -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)


def _run(cmd: str, cwd: Path, topology: str | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_TOOL_INPUT"}
    if topology is not None:
        env["REPO_TOPOLOGY_PATH"] = topology
    else:
        env.pop("REPO_TOPOLOGY_PATH", None)
    # Real contract: full payload on stdin, command nested under tool_input.
    payload = json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}
    )
    return subprocess.run(
        [sys.executable, str(_guard_script())],
        input=payload,
        env=env,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=20,
    )


AGI = "https://github.com/WingedGuardian/GENesis-AGI.git"


@pytest.fixture
def agi_repo(tmp_path) -> Path:
    return _make_repo(tmp_path / "agi", AGI)


# ── STRONG → block ──────────────────────────────────────────────────────


def test_firmware_add_blocks(agi_repo, topology):
    _write(agi_repo, "firmware/boot.py")
    r = _run("git add firmware/boot.py", agi_repo, topology)
    assert r.returncode == 2
    assert "GENesis-Voice" in r.stderr and "firmware/boot.py" in r.stderr


def test_staged_firmware_commit_blocks(agi_repo, topology):
    _write(agi_repo, "esphome/device.yaml", "esphome:\n  name: x\n")
    subprocess.run(["git", "-C", str(agi_repo), "add", "esphome/device.yaml"], check=True)
    r = _run("git commit -m 'add device'", agi_repo, topology)
    assert r.returncode == 2
    assert "GENesis-Voice" in r.stderr


def test_add_dot_porcelain_blocks(agi_repo, topology):
    _write(agi_repo, "s2s_bridge/app.py")
    _write(agi_repo, "README.md")
    r = _run("git add .", agi_repo, topology)
    assert r.returncode == 2
    assert "s2s_bridge/app.py" in r.stderr


def test_glob_flash_script_blocks(agi_repo, topology):
    _write(agi_repo, "scripts/flash_device.sh", "#!/bin/sh\n")
    r = _run("git add scripts/flash_device.sh", agi_repo, topology)
    assert r.returncode == 2


def test_content_marker_new_file_blocks(agi_repo, topology):
    # Path has no marker segment, but content does (ESP32) — new file only.
    _write(agi_repo, "src/genesis/hardware/driver.py", "# ESP32 pin config\n")
    r = _run("git add src/genesis/hardware/driver.py", agi_repo, topology)
    assert r.returncode == 2


def test_content_marker_added_from_a_subdirectory_blocks(agi_repo, topology):
    """git reports staged and untracked paths from the repository root, so the
    content is read from the root: joining them onto a subdirectory named no
    file and the marker check was silently skipped (#5858)."""
    _write(agi_repo, "src/genesis/hardware/driver.py", "# ESP32 pin config\n")
    cmd = f"cd {agi_repo}/src/genesis && git add hardware/driver.py"
    r = _run(cmd, agi_repo, topology)
    assert r.returncode == 2, r.stdout + r.stderr


def test_content_marker_committed_from_a_subdirectory_with_diff_relative_blocks(agi_repo, topology):
    """`diff.relative=true` makes `git diff` print subdirectory-relative paths
    (measured, git 2.43); the hook asks for root-relative ones (`--no-relative`)
    so the content is still read from the root (#5858)."""
    _write(agi_repo, "src/genesis/hardware/driver.py", "# ESP32 pin config\n")
    subprocess.run(["git", "-C", str(agi_repo), "config", "diff.relative", "true"], check=True)
    subprocess.run(
        ["git", "-C", str(agi_repo), "add", "src/genesis/hardware/driver.py"], check=True
    )
    r = _run(f"cd {agi_repo}/src/genesis && git commit -m x", agi_repo, topology)
    assert r.returncode == 2, r.stdout + r.stderr


def test_worktree_dash_C_blocks(agi_repo, topology, tmp_path):
    # Run the guard from an unrelated cwd; target the repo via `git -C`.
    _write(agi_repo, "omi/connector.py")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    r = _run(f"git -C {agi_repo} add omi/connector.py", elsewhere, topology)
    assert r.returncode == 2


def test_a_relative_second_dash_C_joins_the_first(agi_repo, topology, tmp_path):
    """git joins a relative `-C` onto the previous one, so `git -C <parent> -C agi`
    runs in <parent>/agi; reading it against the shell cwd named a directory
    that does not exist and the guard failed open (#5850)."""
    _write(agi_repo, "firmware/boot.py")
    elsewhere = tmp_path / "elsewhere3"
    elsewhere.mkdir()
    cmd = f"git -C {agi_repo.parent} -C {agi_repo.name} add firmware/boot.py"
    r = _run(cmd, elsewhere, topology)
    assert r.returncode == 2, r.stdout + r.stderr


@pytest.mark.parametrize("split", [True, False])
def test_a_dash_C_dotdot_climbs_from_where_a_symlink_points(agi_repo, topology, tmp_path, split):
    """git chdir()s into each -C, so `..` after a symlink climbs from the link's
    target: with link -> agi/sub, `git -C link -C ..` (or `-C link/..`) runs in
    agi. A lexical normpath climbed to the link's own parent, a directory with no
    origin, and the wrong-repo add went unchecked (#5853 round 1)."""
    _write(agi_repo, "firmware/boot.py")
    (agi_repo / "sub").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "link").symlink_to(agi_repo / "sub")
    link = work / "link"
    dash_c = f"-C {link} -C .." if split else f"-C {link}/.."
    r = _run(f"git {dash_c} add firmware/boot.py", tmp_path, topology)
    assert r.returncode == 2, r.stdout + r.stderr


def test_a_relative_dash_C_with_no_known_base_stays_unscoped():
    """`cd $W && git -C rel add x`: the relative -C has no base to join, so the
    invocation is unscoped (None), not a crash that fails the whole command open."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_rrg", _guard_script())
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._parse_git_invocations("cd $W && git -C rel add x") == [("add", ["x"], None)]


def test_cd_prefix_blocks(agi_repo, topology, tmp_path):
    _write(agi_repo, "ambient_bridge/x.py")
    elsewhere = tmp_path / "elsewhere2"
    elsewhere.mkdir()
    r = _run(f"cd {agi_repo} && git add ambient_bridge/x.py", elsewhere, topology)
    assert r.returncode == 2


# ── WEAK → advisory (exit 0, additionalContext) ─────────────────────────


def test_weak_marker_advises(agi_repo, topology):
    _write(agi_repo, "docs/satellite/notes.md")
    r = _run("git add docs/satellite/notes.md", agi_repo, topology)
    assert r.returncode == 0
    ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "GENesis-Voice" in ctx and "satellite" in ctx


# ── allow_paths silence WEAK, clean files silent ────────────────────────


def test_allow_path_voice_api_silent(agi_repo, topology):
    _write(agi_repo, "dashboard/routes/voice_api.py")
    r = _run("git add dashboard/routes/voice_api.py", agi_repo, topology)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_allow_path_channels_voice_silences_weak(agi_repo, topology):
    # 'edge' is a weak marker, but channels/voice/ is allow-listed.
    _write(agi_repo, "src/genesis/channels/voice/edge_client.py")
    r = _run("git add src/genesis/channels/voice/edge_client.py", agi_repo, topology)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_clean_agi_file_silent(agi_repo, topology):
    _write(agi_repo, "src/genesis/memory/retrieval.py")
    r = _run("git add src/genesis/memory/retrieval.py", agi_repo, topology)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_strong_still_fires_under_allow_path(agi_repo, topology):
    # channels/voice/ is allow-listed but s2s_bridge is a STRONG marker: the
    # wrong-repo component name still blocks (this IS the incident shape).
    _write(agi_repo, "src/genesis/channels/voice/s2s_bridge/app.py")
    r = _run("git add src/genesis/channels/voice/s2s_bridge/app.py", agi_repo, topology)
    assert r.returncode == 2


# ── compound-command parsing (review findings 1-3) ──────────────────────


def test_semicolon_in_commit_message_still_detects(agi_repo, topology):
    # A ';' inside the -m message must NOT be treated as a command separator.
    _write(agi_repo, "esphome/device.yaml", "esphome:\n")
    subprocess.run(["git", "-C", str(agi_repo), "add", "esphome/device.yaml"], check=True)
    r = _run('git commit -m "add esphome device; then wire it in"', agi_repo, topology)
    assert r.returncode == 2


def test_chained_adds_second_is_checked(agi_repo, topology):
    _write(agi_repo, "README.md")
    _write(agi_repo, "firmware/boot.py")
    r = _run("git add README.md && git add firmware/boot.py", agi_repo, topology)
    assert r.returncode == 2
    assert "firmware/boot.py" in r.stderr


def test_add_then_commit_all_chained(agi_repo, topology):
    # `git add safe && git commit -am` — the commit stage must still be checked.
    _write(agi_repo, "firmware/boot.py")
    subprocess.run(["git", "-C", str(agi_repo), "add", "firmware/boot.py"], check=True)
    _write(agi_repo, "notes.txt")
    r = _run("git add notes.txt && git commit -m done", agi_repo, topology)
    assert r.returncode == 2


def test_newline_separated_cd_then_git(agi_repo, topology, tmp_path):
    _write(agi_repo, "firmware/boot.py")
    elsewhere = tmp_path / "nl"
    elsewhere.mkdir()
    r = _run(f"cd {agi_repo}\ngit add firmware/boot.py", elsewhere, topology)
    assert r.returncode == 2


# ── content-marker false positives (review finding 4) ───────────────────


def test_ruleset_config_not_content_blocked(agi_repo, topology):
    # A file literally named repo_topology.yaml (contains markers as data) must
    # not self-block on content scan.
    _write(
        agi_repo,
        "config/repo_topology.yaml",
        'strong_content_markers: ["ESP32", "esphome:", "platformio"]\n',
    )
    r = _run("git add config/repo_topology.yaml", agi_repo, topology)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_test_file_with_markers_not_content_blocked(agi_repo, topology):
    _write(agi_repo, "tests/test_x.py", "# fixture mentions ESP32 and platformio\n")
    r = _run("git add tests/test_x.py", agi_repo, topology)
    assert r.returncode == 0


def test_doc_with_markers_not_content_blocked(agi_repo, topology):
    _write(agi_repo, "docs/hardware.md", "The ESP32 runs esphome: firmware.\n")
    r = _run("git add docs/hardware.md", agi_repo, topology)
    assert r.returncode == 0


def test_code_file_with_markers_still_blocks(agi_repo, topology):
    # Control: real code (not prose/tests/config) with a content marker still blocks.
    _write(agi_repo, "src/genesis/hw/driver.py", "# ESP32 pinout\n")
    r = _run("git add src/genesis/hw/driver.py", agi_repo, topology)
    assert r.returncode == 2


# ── deletions are never blocked (review finding 5) ──────────────────────


def test_deleting_foreign_file_not_blocked(agi_repo, topology):
    # Removing wrong-repo content (the incident cleanup) must never be blocked.
    _write(agi_repo, "firmware/boot.py")
    subprocess.run(["git", "-C", str(agi_repo), "add", "firmware/boot.py"], check=True)
    subprocess.run(["git", "-C", str(agi_repo), "commit", "-q", "-m", "seed"], check=True)
    subprocess.run(["git", "-C", str(agi_repo), "rm", "-q", "firmware/boot.py"], check=True)
    r = _run("git commit -m 'remove firmware'", agi_repo, topology)
    assert r.returncode == 0


# ── override ────────────────────────────────────────────────────────────


def test_override_bypasses(agi_repo, topology):
    _write(agi_repo, "firmware/boot.py")
    r = _run("git add firmware/boot.py  # repo-routing-override", agi_repo, topology)
    assert r.returncode == 0
    assert "override acknowledged" in r.stderr


# ── fail-open cases (all exit 0) ────────────────────────────────────────


def test_non_git_command_passes(agi_repo, topology):
    assert _run("ls -la", agi_repo, topology).returncode == 0


def test_non_add_commit_git_passes(agi_repo, topology):
    _write(agi_repo, "firmware/boot.py")
    assert _run("git status", agi_repo, topology).returncode == 0


def test_empty_topology_fails_open(agi_repo, tmp_path):
    # A topology with no repos declared must not guard (fail-open).
    empty = tmp_path / "empty.yaml"
    empty.write_text("version: 1\nrepos: {}\n")
    _write(agi_repo, "firmware/boot.py")
    r = _run("git add firmware/boot.py", agi_repo, str(empty))
    assert r.returncode == 0


def test_missing_topology_falls_back_to_in_repo(agi_repo, tmp_path):
    # A bad REPO_TOPOLOGY_PATH falls back to the in-repo config, which still
    # guards — the guard is never silently disabled by a stale env var.
    _write(agi_repo, "firmware/boot.py")
    r = _run("git add firmware/boot.py", agi_repo, str(tmp_path / "nope.yaml"))
    assert r.returncode == 2


def test_malformed_tool_input_fails_open(agi_repo, topology):
    env = {**os.environ, "CLAUDE_TOOL_INPUT": "{not json", "REPO_TOPOLOGY_PATH": topology}
    r = subprocess.run(
        [sys.executable, str(_guard_script())],
        env=env,
        cwd=str(agi_repo),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert r.returncode == 0


def test_unknown_repo_fails_open(tmp_path, topology):
    other = _make_repo(tmp_path / "other", "https://github.com/someone/unrelated.git")
    _write(other, "firmware/boot.py")
    r = _run("git add firmware/boot.py", other, topology)
    assert r.returncode == 0


def test_no_remote_fails_open(tmp_path, topology):
    repo = tmp_path / "noremote"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _write(repo, "firmware/boot.py")
    r = _run("git add firmware/boot.py", repo, topology)
    assert r.returncode == 0


def test_empty_tool_input_passes(agi_repo, topology):
    env = {**os.environ, "REPO_TOPOLOGY_PATH": topology}
    env.pop("CLAUDE_TOOL_INPUT", None)
    r = subprocess.run(
        [sys.executable, str(_guard_script())],
        env=env,
        cwd=str(agi_repo),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert r.returncode == 0


# ── the check that did not run: audible, never blocking ─────────────────
#
# The guard joined an unexpanded `cd` token onto the current directory, so
# `cd $W && git add .` produced a path like `<cwd>/$W`. That cannot exist, so
# every git lookup failed, `origin` came back empty, and the invocation was
# dropped at the `if not origin` guard — the SAME branch that means "this repo
# is not in the topology". A command the guard could not scope was therefore
# indistinguishable from one it deliberately ignored.
#
# MEASURED before fixing, on the SAME population the notice fires for: of the
# 119 real commands (out of 2,264 carrying a `git add`/`commit`) whose directory
# the guard cannot derive, the pre-change guard blocked 0 — the check was
# skipped silently every time. It fails OPEN. That is why this is an ADVISORY
# and not a new refusal: making it fail closed would newly stop 119 ordinary
# commands, and nobody has ever been wrongly blocked by the bug.
#
# An earlier draft quoted "0 of 70" beside "119 of 2,264" as though they were
# one measurement. They were two populations from two corpora. One population,
# both numbers, or neither.


def _advisory(result) -> str:
    """The additionalContext string, or '' when the guard said nothing."""
    if not result.stdout.strip():
        return ""
    return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "cmd",
    [
        "cd $WORKTREE && git add .",
        "cd ${W}/sub && git add .",
        "cd $(pwd)/x && git add .",
        "cd /nope/*/x && git add .",
        "git -C $W add .",
    ],
)
def test_an_unscopeable_directory_is_reported_not_swallowed(agi_repo, topology, cmd):
    """REGRESSION PIN. Exit stays 0 — this must never become a block."""
    r = _run(cmd, agi_repo, topology)

    assert r.returncode == 0, r.stderr
    assert "did NOT run" in _advisory(r)


def test_a_directory_that_does_not_exist_is_reported(agi_repo, topology):
    """Positive validation, not just metacharacter enumeration.

    Listing the constructs bash expands only ever catches the ones somebody
    thought of. Asking whether the answer is a real directory closes the class.
    """
    r = _run("cd /definitely/not/here && git add .", agi_repo, topology)

    assert r.returncode == 0
    assert "did NOT run" in _advisory(r)


def test_a_scopeable_command_stays_silent(agi_repo, topology):
    """TRUE-NEGATIVE CONTROL — the notice must not fire on ordinary work.

    Without this, a guard that emitted the notice unconditionally would pass
    every test above.
    """
    _write(agi_repo, "src/genesis/core.py")
    r = _run("git add src/genesis/core.py", agi_repo, topology)

    assert r.returncode == 0
    assert _advisory(r) == ""


def test_a_repo_with_no_origin_stays_silent(tmp_path, topology):
    """The OTHER skip that shares the same `continue`, and it must stay quiet.

    A real directory whose repo is not in the topology is documented as
    unguarded. Only the could-not-scope case is new and reportable; conflating
    them would make the notice fire on every unrelated repository on the box.
    """
    plain = tmp_path / "plain"
    plain.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(plain)], check=True)
    _write(plain, "a.txt")

    r = _run("git add a.txt", plain, topology)

    assert r.returncode == 0
    assert _advisory(r) == ""


def test_a_strong_hit_before_an_unscopeable_leg_still_blocks(agi_repo, topology):
    """A hit in the FIRST leg still blocks, and the unscoped leg is mentioned
    rather than replacing it.

    Pins one ORDERING only. The docstring used to claim the general property
    ("the verdict is unchanged by the new bookkeeping") while asserting just
    this safe direction — and the reversed order was exactly where an
    allow-regression hid. The sibling test below pins that one.
    """
    _write(agi_repo, "firmware/boot.py")
    r = _run("git add firmware/boot.py && cd $W && git add .", agi_repo, topology)

    assert r.returncode == 2
    assert "GENesis-Voice" in r.stderr
    assert "could not be scoped" in r.stderr


def test_an_absolute_leg_still_scopes_after_an_unresolvable_cd(agi_repo, topology):
    """REGRESSION PIN for an allow-regression an adversarial audit found.

    `_resolve_dir` consulted the base BEFORE testing whether the token was
    absolute, so one unresolvable `cd` blinded every later leg — including legs
    naming their directory absolutely. MEASURED old=BLOCK / broken=ALLOW /
    fixed=BLOCK on three real wrong-repo shapes. An absolute path is knowable
    whatever the earlier `cd` did.
    """
    _write(agi_repo, "firmware/boot.py")
    r = _run(f"cd $W && git -C {agi_repo} add firmware/boot.py", agi_repo.parent, topology)

    assert r.returncode == 2, r.stdout + r.stderr
    assert "GENesis-Voice" in r.stderr


def test_an_absolute_cd_also_recovers_from_an_unresolvable_one(agi_repo, topology):
    """The `cd` form of the same recovery, not just the `-C` form."""
    _write(agi_repo, "firmware/boot.py")
    r = _run(f"cd $W && cd {agi_repo} && git add firmware/boot.py", agi_repo.parent, topology)

    assert r.returncode == 2, r.stdout + r.stderr


def test_a_quoted_literal_path_is_not_treated_as_an_expansion(tmp_path, topology):
    """The metacharacter class must not reject a real directory.

    shlex erases the quoting before the token arrives, so a wider class cannot
    tell `cd '/srv/a (wt)'` — a directory that exists and holds a wrong-repo hit
    — from a subshell. MEASURED: adding `[{()<>` to the class stopped the guard
    checking this directory entirely. The narrow class plus the positive
    is-it-a-real-directory validation covers both sides.
    """
    spaced = _make_repo(tmp_path / "agi (wt)", AGI)
    _write(spaced, "firmware/boot.py")

    r = _run(f"cd '{spaced}' && git add firmware/boot.py", tmp_path, topology)

    assert r.returncode == 2, r.stdout + r.stderr


def test_the_notice_composes_with_a_weak_hit(agi_repo, topology):
    """Both advisories reach the caller. Only ONE JSON object may be printed,
    so a second `print` would have produced two concatenated objects and the
    harness would have parsed neither."""
    _write(agi_repo, "satellite/config.py")
    r = _run("git add satellite/config.py && cd $W && git add .", agi_repo, topology)

    assert r.returncode == 0
    note = _advisory(r)
    assert "satellite/config.py" in note
    assert "did NOT run" in note


def test_a_directory_literally_containing_expansion_syntax_is_checked(tmp_path, topology):
    """REGRESSION PIN for a BLOCK -> ALLOW the character class caused.

    A directory can literally be named `$repo`. shlex removes the quoting
    before the token arrives, so `cd '$repo'` and `cd $repo` are
    indistinguishable — and refusing on the `$` skipped the check entirely on
    a real wrong-repo add inside a directory that exists.

    Same class as the `[{()<>` over-coverage a round earlier, for the four
    characters that survived that narrowing. Fixed the same way: ask whether
    the answer EXISTS before consulting any character class.
    """
    odd = _make_repo(tmp_path / "$repo", AGI)
    _write(odd, "firmware/boot.py")

    r = _run(f"cd '{odd}' && git add firmware/boot.py", tmp_path, topology)

    assert r.returncode == 2, r.stdout + r.stderr
    assert "GENesis-Voice" in r.stderr


def test_an_unexpanded_variable_naming_nothing_is_still_unresolvable(agi_repo, topology):
    """TRUE-NEGATIVE CONTROL — the character class must still do its job.

    Without this, "accept anything that exists" would degrade into "accept
    everything": an unexpanded `$W` names no directory, so it must still be
    reported as unscopeable rather than silently joined onto the cwd.
    """
    r = _run("cd $NOSUCHVAR_XYZ && git add .", agi_repo, topology)

    assert r.returncode == 0
    assert "did NOT run" in _advisory(r)
