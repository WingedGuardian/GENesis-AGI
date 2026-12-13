"""Unit tests for genesis.contribution.sanitize.

External scanners (detect-secrets, gitleaks) are mocked via
shutil.which → None so tests run deterministically regardless of
what's installed on the host.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from genesis.contribution import sanitize
from genesis.contribution.findings import FindingKind, Severity

# Captured at import time — BEFORE the autouse stub below patches them — so a
# test can restore the genuine binary lookup + subprocess runner and exercise
# the REAL detect-secrets CLI. The `--string` argv bug lives in argparse and is
# invisible to a mocked subprocess.
_REAL_WHICH = sanitize.shutil.which
_REAL_RUN = sanitize.subprocess.run


@pytest.fixture(autouse=True)
def no_external_scanners(monkeypatch):
    """Default: pretend detect-secrets exists (as a stub) and gitleaks
    is absent. After P1-1 the sanitizer fails closed if detect-secrets
    is missing, so the default "clean" test fixtures need to simulate
    its presence. Tests that want to exercise the missing-binary code
    path override `shutil.which` inside their own body.

    Also stubs out subprocess.run so the stub binary is never actually
    executed — the default behavior is "returncode=0, stdout empty"
    which means detect-secrets reports nothing and the scan is clean.
    """
    original_which = sanitize.shutil.which
    original_run = sanitize.subprocess.run

    def mock_which(name):
        if name == "detect-secrets":
            return "/fake/detect-secrets"
        if name in ("gitleaks", "betterleaks"):
            return None
        return original_which(name)

    def mock_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "detect-secrets":
            import subprocess as _sp
            return _sp.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr="",
            )
        return original_run(cmd, *args, **kwargs)

    monkeypatch.setattr(sanitize.shutil, "which", mock_which)
    monkeypatch.setattr(sanitize.subprocess, "run", mock_run)
    # The floor now resolves the binary PATH-independently (venv-relative), so
    # cmd[0] would be an absolute path and bypass the mock_run guard above. Pin
    # the resolver to the bare name so the stub keeps intercepting.
    monkeypatch.setattr(sanitize, "_resolve_detect_secrets", lambda: "detect-secrets")


@pytest.fixture
def clean_diff():
    """A small, clean bug-fix diff."""
    return (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -10,6 +10,8 @@\n"
        " def tokenize(text):\n"
        "+    if not text:\n"
        "+        return []\n"
        "     return text.split()\n"
    )


def test_clean_diff_ok(clean_diff):
    r = sanitize.scan_diff(clean_diff)
    assert r.ok is True
    assert r.blocking() == []
    assert "portability" in r.scanners_run


def test_parse_diff_added_lines_only(clean_diff):
    p = sanitize.parse_diff(clean_diff)
    assert p.file_paths == ["src/parser.py"]
    texts = [t for _, _, t in p.added_lines]
    assert any("if not text" in t for t in texts)
    assert not p.is_binary


def test_forbidden_path_blocks():
    diff = (
        "diff --git a/src/genesis/identity/USER.md b/src/genesis/identity/USER.md\n"
        "--- a/src/genesis/identity/USER.md\n"
        "+++ b/src/genesis/identity/USER.md\n"
        "@@ -1,1 +1,1 @@\n"
        "+hello\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    kinds = [f.kind for f in r.blocking()]
    assert FindingKind.FORBIDDEN_PATH in kinds


def test_forbidden_secrets_env_blocks():
    diff = (
        "diff --git a/secrets.env b/secrets.env\n"
        "--- a/secrets.env\n+++ b/secrets.env\n@@ -1 +1 @@\n+FOO=bar\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False


def test_forbidden_research_profiles_blocks():
    diff = (
        "diff --git a/config/research-profiles/example.yaml b/config/research-profiles/example.yaml\n"
        "--- a/config/research-profiles/example.yaml\n"
        "+++ b/config/research-profiles/example.yaml\n"
        "@@ -1 +1 @@\n+topic: foo\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False


def test_binary_file_blocks():
    diff = (
        "diff --git a/img.png b/img.png\n"
        "Binary files a/img.png and b/img.png differ\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.BINARY for f in r.blocking())


@pytest.mark.timeout(10, method="signal")
def test_size_cap_blocks():
    huge = "+" + ("x" * (sanitize.MAX_DIFF_BYTES + 100)) + "\n"
    diff = (
        "diff --git a/big.txt b/big.txt\n"
        "--- a/big.txt\n+++ b/big.txt\n@@ -1 +1 @@\n" + huge
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.SIZE for f in r.blocking())


@pytest.mark.parametrize("text", ["x" * (sanitize.MAX_DIFF_BYTES + 1), "é" * sanitize.MAX_DIFF_BYTES], ids=["ascii", "utf8"])
def test_oversized_diff_stops_before_parsing(text, monkeypatch):
    def unexpected_parse(*args, **kwargs):
        pytest.fail("oversized diff reached parsing and downstream scanners")

    monkeypatch.setattr(sanitize, "parse_diff", unexpected_parse)
    result = sanitize.scan_diff(text)
    assert not result.ok
    assert result.scanners_run == ["size_cap"]
    assert [f.kind for f in result.blocking()] == [FindingKind.SIZE]


@pytest.mark.timeout(5, method="signal")
@pytest.mark.parametrize("prose", [False, True])
@pytest.mark.parametrize("token", ["x" * 120_000, "x" * 120_000 + "@invalid", "." * 120_000], ids=["plain", "invalid-domain", "dots"])
def test_long_non_email_tokens_complete(token, prose, tmp_path):
    fingerprints = tmp_path / "fingerprints.txt"
    fingerprints.write_text("not-present-private-fingerprint\n")
    if prose:
        result = sanitize.scan_prose(token, fingerprint_file=fingerprints)
    else:
        diff = "--- a/sample.txt\n+++ b/sample.txt\n@@ -0,0 +1 @@\n+" + token + "\n"
        result = sanitize.scan_diff(diff, fingerprint_file=fingerprints)
    assert result.ok
    assert "email_allowlist" in result.scanners_run
    assert "detect-secrets" in result.scanners_run


@pytest.mark.parametrize("prose", [False, True])
def test_email_boundaries_and_allowlist_preserved(prose, tmp_path):
    text = "éa.b+tag%suffix@personal.org; 'second@personal.org' user@example.com noreply@service.org+private@personal.org"
    fingerprints = tmp_path / "fingerprints.txt"
    fingerprints.write_text("not-present-private-fingerprint\n")
    if prose:
        result = sanitize.scan_prose(text, fingerprint_file=fingerprints)
    else:
        result = sanitize.scan_diff(
            "--- a/sample.txt\n+++ b/sample.txt\n@@ -0,0 +1 @@\n+" + text + "\n",
            fingerprint_file=fingerprints,
        )
    emails = [f for f in result.blocking() if f.kind == FindingKind.EMAIL]
    assert len(emails) == 3
    assert emails[0].message.endswith("a.b+tag%suffix@personal.org")
    assert emails[1].message.endswith("second@personal.org")
    assert emails[2].message.endswith("+private@personal.org")


def test_portability_ip_blocks():
    diff = (
        "diff --git a/config.py b/config.py\n"
        "--- a/config.py\n+++ b/config.py\n@@ -1 +1 @@\n"
        "+OLLAMA_URL = 'http://10.0.0.1:11434'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.PORTABILITY for f in r.blocking())


def test_portability_home_path_blocks():
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n"
        "+path = '/home/alice/genesis/data/genesis.db'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False


def test_bare_timezone_not_a_portability_class():
    """A timezone is NOT a generic portability class — it is an install-specific
    EXACT value handled by the fingerprint layer, not hardcoded here (a public
    scanner must not name this install's timezone). A bare IANA zone must pass
    portability so contributions using ordinary timezones are not over-blocked."""
    diff = (
        "diff --git a/t.py b/t.py\n"
        "--- a/t.py\n+++ b/t.py\n@@ -1 +1 @@\n+TZ = 'Europe/Berlin'\n"
    )
    r = sanitize.scan_diff(diff, fingerprint_file=None)
    # No fingerprint file present in the test env → no BLOCK from a bare zone.
    assert not any(f.kind == FindingKind.PORTABILITY for f in r.findings)


def test_portability_only_scans_added_lines():
    """A portability hit on a REMOVED line should not block."""
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n"
        "-HOST = '10.0.0.1'\n"
        "+HOST = 'localhost'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is True


def test_email_blocks_personal():
    diff = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n"
        "+Contact: someone@somedomain.org\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.EMAIL for f in r.blocking())


def test_email_allows_noreply():
    diff = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n"
        "+Contact: noreply@anthropic.com\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is True


def test_email_allows_example_tld():
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+u@example.com\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is True


def test_fingerprint_blocks(tmp_path, clean_diff):
    fp = tmp_path / "fingerprints.txt"
    # "text" appears in the added line `    if not text:` — match added lines only
    fp.write_text("not text\n# comment\n\n")
    r = sanitize.scan_diff(clean_diff, fingerprint_file=fp)
    assert r.ok is False
    assert any(f.kind == FindingKind.FINGERPRINT for f in r.blocking())


def test_fingerprint_missing_file_skips(clean_diff, tmp_path):
    r = sanitize.scan_diff(
        clean_diff,
        fingerprint_file=tmp_path / "does-not-exist.txt",
    )
    assert r.ok is True


_FP_DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+see tok_private here\n"


def _unreadable(fp):
    """Patch reads of ``fp`` alone to fail, as a file without read permission does."""
    real = type(fp).read_text

    def read_text(self, *args, **kwargs):
        if self == fp:
            raise PermissionError("denied")
        return real(self, *args, **kwargs)

    return patch.object(type(fp), "read_text", read_text)


@pytest.mark.parametrize("scan", ["diff", "prose"])
def test_an_unreadable_fingerprint_file_blocks_and_is_not_recorded_as_run(tmp_path, scan):
    """A present file the scan cannot read used to return no findings, so the
    exact-value scan read as clean and the fingerprint scanner as run. scan_prose
    is the last guard before a public issue is created."""
    fp = tmp_path / "fingerprints.txt"
    fp.write_text("tok_private\n")
    with _unreadable(fp):
        if scan == "diff":
            r = sanitize.scan_diff(_FP_DIFF, fingerprint_file=fp)
        else:
            r = sanitize.scan_prose("see tok_private here", fingerprint_file=fp)
    assert r.ok is False
    assert [f.detail for f in r.blocking()] == ["unreadable_fingerprint_file"]
    assert "fingerprint" not in r.scanners_run
    assert str(tmp_path) not in " ".join(f.message + (f.detail or "") for f in r.findings)


def test_a_fingerprint_file_removed_after_the_check_blocks(tmp_path):
    fp = tmp_path / "fingerprints.txt"
    parsed = sanitize.parse_diff(_FP_DIFF)
    hits = sanitize._check_fingerprints(parsed, fp)  # never created: removed in between
    assert [(h.severity, h.detail) for h in hits] == [(Severity.BLOCK, "unreadable_fingerprint_file")]


@pytest.mark.parametrize(
    "bad_line",
    [
        b"x{4294967296}",  # re.compile raises OverflowError, not re.error
        b"(" * 1500 + b"a" + b")" * 1500,  # RecursionError
        b"\xff\xfe not utf-8",  # a strict decode raises before any pattern compiles
        b"# caf\xe9 notes",  # the same, on a comment line
    ],
    ids=["repeat-count-overflow", "nesting-recursion", "non-utf8-pattern", "non-utf8-comment"],
)
def test_one_bad_fingerprint_line_does_not_switch_the_rest_off(bad_line, tmp_path):
    """Each of these lines used to raise out of _check_fingerprints, and the
    pre-push review swallows the exception and drops the whole fingerprint scan.
    The ordinary fingerprint beside it must still block."""
    fp = tmp_path / "fingerprints.txt"
    fp.write_bytes(bad_line + b"\ntok_private\n")
    r = sanitize.scan_diff(_FP_DIFF, fingerprint_file=fp)
    assert any(f.kind == FindingKind.FINGERPRINT for f in r.blocking()), r.findings


def test_a_pattern_that_cannot_compile_matches_as_literal_text(tmp_path):
    """Control for the fallback: the bad line is matched as its own literal text."""
    fp = tmp_path / "fingerprints.txt"
    fp.write_bytes(b"x{4294967296}\n")
    diff = _FP_DIFF.replace("tok_private", "x{4294967296}")
    assert any(
        f.kind == FindingKind.FINGERPRINT
        for f in sanitize.scan_diff(diff, fingerprint_file=fp).blocking()
    )


def test_empty_diff_ok():
    r = sanitize.scan_diff("")
    assert r.ok is True


def test_deletion_only_diff_ok():
    diff = (
        "diff --git a/old.py b/old.py\n"
        "--- a/old.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-print('gone')\n-pass\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is True


def test_multi_file_diff_all_scanned():
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n+ok_line\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n"
        "+IP = '10.0.0.1'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    blocking = r.blocking()
    assert any(f.file == "b.py" for f in blocking)


def test_repo_name_caught_via_fingerprint_not_portability(tmp_path):
    """Private repo names are EXACT install values handled by the fingerprint
    layer, NOT a generic portability class. (A bounded pattern for a private
    repo whose name is a prefix of the public repo would mass-false-positive on
    the public one — so it must never be hardcoded here.) Without a fingerprint
    the repo-name string passes portability; with one it blocks via fingerprint."""
    diff = (
        "diff --git a/x.md b/x.md\n"
        "--- a/x.md\n+++ b/x.md\n@@ -1 +1 @@\n+see ExampleOrg/PrivateThing for more\n"
    )
    # No fingerprint → a repo-name string is not a portability class → allowed.
    r = sanitize.scan_diff(diff, fingerprint_file=tmp_path / "none.txt")
    assert not any(f.kind == FindingKind.PORTABILITY for f in r.findings)

    # With a fingerprint listing the private repo → blocked via the fingerprint.
    fp = tmp_path / "fingerprints.txt"
    fp.write_text(r"\bExampleOrg/PrivateThing\b" + "\n")
    r2 = sanitize.scan_diff(diff, fingerprint_file=fp)
    assert r2.ok is False
    assert any(f.kind == FindingKind.FINGERPRINT for f in r2.blocking())


def test_protected_paths_yaml_loaded(tmp_path, clean_diff):
    """Loading globs from a yaml file should extend the default list."""
    yaml_path = tmp_path / "protected.yaml"
    yaml_path.write_text(
        "contribution_forbidden:\n"
        "  - pattern: 'src/parser.py'\n"
        "    reason: 'test block'\n"
    )
    r = sanitize.scan_diff(clean_diff, protected_paths_yaml=yaml_path)
    assert r.ok is False
    assert any(f.kind == FindingKind.FORBIDDEN_PATH for f in r.blocking())


def test_protected_paths_missing_yaml_uses_defaults(clean_diff):
    r = sanitize.scan_diff(clean_diff, protected_paths_yaml=None)
    # clean_diff touches src/parser.py which is NOT in the default list
    assert r.ok is True


def test_parse_diff_dev_null_target():
    """+++ /dev/null means the file is being deleted; shouldn't fail."""
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ /dev/null\n"
        "@@ -1 +0,0 @@\n-old\n"
    )
    p = sanitize.parse_diff(diff)
    assert p.added_lines == []


def test_findings_include_severity():
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+ip=10.0.0.1\n"
    )
    r = sanitize.scan_diff(diff)
    assert all(f.severity == Severity.BLOCK for f in r.blocking())


def test_detect_secrets_runs_when_available(clean_diff, monkeypatch):
    """If detect-secrets is on PATH, the scan runs (mocked to return nothing)."""
    monkeypatch.setattr(sanitize.shutil, "which", lambda name: "/fake/detect-secrets"
                        if name == "detect-secrets" else None)

    class FakeProc:
        returncode = 0
        stdout = "HexHighEntropyString: False\n"
        stderr = ""

    def fake_run(*args, **kwargs):
        return FakeProc()

    with patch("genesis.contribution.sanitize.subprocess.run", side_effect=fake_run):
        r = sanitize.scan_diff(clean_diff)
    assert r.ok is True
    assert "detect-secrets" in r.scanners_run


def test_detect_secrets_pins_pythonhashseed_for_determinism(clean_diff, monkeypatch):
    """#4327: detect-secrets' adhoc --string verdict is decided by the child's
    set iteration order, which follows PYTHONHASHSEED. The scan must pin the
    child's seed (one input, one verdict) WITHOUT mutating this process's env."""
    seen: dict = {}

    def capture_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "detect-secrets":
            import subprocess as _sp

            seen["env"] = kwargs.get("env")
            return _sp.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(sanitize.subprocess, "run", capture_run)
    monkeypatch.delenv("PYTHONHASHSEED", raising=False)
    r = sanitize.scan_diff(clean_diff)
    assert r.ok is True
    assert seen["env"] is not None, "detect-secrets must be run with an explicit env"
    assert seen["env"]["PYTHONHASHSEED"] == "0"
    assert "PYTHONHASHSEED" not in sanitize.os.environ, "the parent env must not be mutated"


def test_detect_secrets_missing_is_blocking_p1_1(clean_diff, monkeypatch):
    """P1-1 regression: missing detect-secrets binary must fail CLOSED,
    not silently skip. This is the sanitizer's required floor."""
    # Resolution is now PATH-independent, so drive the resolver, not shutil.which.
    monkeypatch.setattr(sanitize, "_resolve_detect_secrets", lambda: None)
    r = sanitize.scan_diff(clean_diff)
    assert r.ok is False
    blocking = r.blocking()
    assert any(
        f.scanner == "detect-secrets" and f.detail == "missing_binary"
        for f in blocking
    ), f"expected missing_binary block, got: {blocking}"


def test_detect_secrets_oversized_line_fails_closed(clean_diff, monkeypatch):
    """E2BIG regression: a single added line over Linux MAX_ARG_STRLEN (~128 KB)
    makes `detect-secrets scan --string <text>` raise OSError from execve. The
    required floor must fail CLOSED (scan_error BLOCK), not propagate an uncaught
    OSError that would let the line pass unscanned. (Verify-RED: reverting the
    OSError addition to the except tuple makes this raise instead of BLOCK.)"""

    def raise_e2big(cmd, *a, **k):
        if cmd and cmd[0] == "detect-secrets":
            raise OSError(7, "Argument list too long")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    # autouse fixture pins _resolve_detect_secrets -> "detect-secrets", so
    # cmd[0] == "detect-secrets" here.
    monkeypatch.setattr(sanitize.subprocess, "run", raise_e2big)
    r = sanitize.scan_diff(clean_diff)
    assert r.ok is False
    assert any(
        f.scanner == "detect-secrets" and f.detail == "scan_error" for f in r.blocking()
    ), f"expected scan_error BLOCK on OSError, got: {r.blocking()}"


def test_detect_secrets_nul_byte_line_fails_closed(clean_diff, monkeypatch):
    """A NUL byte in an added line makes `subprocess.run(..., text=True)` raise
    ValueError('embedded null byte') from execve — NOT an OSError. The required
    floor must still fail CLOSED (scan_error BLOCK). (Verify-RED: an enumerated
    OSError-only except tuple lets this ValueError propagate uncaught.)"""

    def raise_nul(cmd, *a, **k):
        if cmd and cmd[0] == "detect-secrets":
            raise ValueError("embedded null byte")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(sanitize.subprocess, "run", raise_nul)
    r = sanitize.scan_diff(clean_diff)
    assert r.ok is False
    assert any(
        f.scanner == "detect-secrets" and f.detail == "scan_error" for f in r.blocking()
    ), f"expected scan_error BLOCK on ValueError, got: {r.blocking()}"


def test_rename_only_forbidden_path_blocks_codex_p1():
    """Codex review P1 regression: git mv of a forbidden file emits a
    rename-only diff (no +++ header), which previously bypassed the
    forbidden-path check entirely."""
    diff = (
        "diff --git a/src/genesis/identity/USER.md b/docs/user_copy.md\n"
        "similarity index 100%\n"
        "rename from src/genesis/identity/USER.md\n"
        "rename to docs/user_copy.md\n"
    )
    parsed = sanitize.parse_diff(diff)
    assert "src/genesis/identity/USER.md" in parsed.file_paths
    assert "docs/user_copy.md" in parsed.file_paths
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.FORBIDDEN_PATH for f in r.blocking())


def test_mode_only_diff_tracks_paths_codex_p1():
    """Codex review P1 regression: chmod-only commits produce only
    `old mode`/`new mode` headers. The `diff --git` line is now parsed
    to capture the path."""
    diff = (
        "diff --git a/secrets.env b/secrets.env\n"
        "old mode 100644\n"
        "new mode 100755\n"
    )
    parsed = sanitize.parse_diff(diff)
    assert "secrets.env" in parsed.file_paths
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.FORBIDDEN_PATH for f in r.blocking())


def test_diff_git_line_captures_both_a_and_b_paths():
    diff = (
        "diff --git a/renamed-from.py b/renamed-to.py\n"
        "similarity index 95%\n"
        "rename from renamed-from.py\n"
        "rename to renamed-to.py\n"
    )
    parsed = sanitize.parse_diff(diff)
    assert "renamed-from.py" in parsed.file_paths
    assert "renamed-to.py" in parsed.file_paths


def test_quoted_path_forbidden_still_blocks_p1_2(clean_diff):
    """P1-2 regression: git's C-style quoted paths must not bypass the
    forbidden-path check. A diff touching USER.md via a quoted header
    (which git emits for filenames with non-ASCII chars) would previously
    slip past the glob matcher because of the leading `"`."""
    diff = (
        'diff --git "a/src/genesis/identity/USER.md" "b/src/genesis/identity/USER.md"\n'
        '--- "a/src/genesis/identity/USER.md"\n'
        '+++ "b/src/genesis/identity/USER.md"\n'
        "@@ -1 +1 @@\n"
        "+hello\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.FORBIDDEN_PATH for f in r.blocking())


def test_quoted_path_with_special_chars_normalized():
    """Paths with escape sequences should round-trip through
    _normalize_diff_path without smuggling a leading quote into the
    file name."""
    normalized = sanitize._normalize_diff_path('"b/src/foo bar.py"')
    assert normalized == "src/foo bar.py"


def test_gitignored_path_blocks():
    """Diff touching a gitignored path should be blocked when repo_root is set."""
    diff = (
        "diff --git a/src/genesis/modules/automaton_supervisor/module.py "
        "b/src/genesis/modules/automaton_supervisor/module.py\n"
        "--- a/src/genesis/modules/automaton_supervisor/module.py\n"
        "+++ b/src/genesis/modules/automaton_supervisor/module.py\n"
        "@@ -1 +1 @@\n+fix\n"
    )
    from pathlib import Path

    r = sanitize.scan_diff(diff, repo_root=Path.cwd())
    assert r.ok is False
    assert any(f.kind == FindingKind.GITIGNORED_PATH for f in r.blocking())
    assert "gitignored_paths" in r.scanners_run


def test_gitignored_scanner_skips_without_repo_root():
    """Without repo_root, the gitignored-paths scanner should not run."""
    diff = (
        "diff --git a/src/genesis/modules/automaton_supervisor/module.py "
        "b/src/genesis/modules/automaton_supervisor/module.py\n"
        "--- a/src/genesis/modules/automaton_supervisor/module.py\n"
        "+++ b/src/genesis/modules/automaton_supervisor/module.py\n"
        "@@ -1 +1 @@\n+fix\n"
    )
    r = sanitize.scan_diff(diff)
    assert "gitignored_paths" not in r.scanners_run


def test_non_gitignored_path_not_blocked():
    """A normal tracked file should not trigger the gitignored-paths scanner."""
    diff = (
        "diff --git a/src/genesis/routing/cost_tracker.py "
        "b/src/genesis/routing/cost_tracker.py\n"
        "--- a/src/genesis/routing/cost_tracker.py\n"
        "+++ b/src/genesis/routing/cost_tracker.py\n"
        "@@ -1 +1 @@\n+fix\n"
    )
    from pathlib import Path

    r = sanitize.scan_diff(diff, repo_root=Path.cwd())
    assert "gitignored_paths" in r.scanners_run
    gitignored_findings = [f for f in r.findings if f.kind == FindingKind.GITIGNORED_PATH]
    assert gitignored_findings == []


def test_gitignored_scanner_degrades_on_failure(monkeypatch):
    """If git check-ignore fails, the scanner should return empty, not crash."""
    import subprocess as _sp

    diff = (
        "diff --git a/foo.py b/foo.py\n"
        "--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n+fix\n"
    )

    original_run = sanitize.subprocess.run

    def mock_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git" and "check-ignore" in cmd:
            raise _sp.TimeoutExpired(cmd, 10)
        return original_run(cmd, *args, **kwargs)

    monkeypatch.setattr(sanitize.subprocess, "run", mock_run)
    from pathlib import Path

    r = sanitize.scan_diff(diff, repo_root=Path.cwd())
    # Scanner ran but produced no findings due to timeout
    gitignored_findings = [f for f in r.findings if f.kind == FindingKind.GITIGNORED_PATH]
    assert gitignored_findings == []


def test_detect_secrets_positive_blocks(clean_diff, monkeypatch):
    monkeypatch.setattr(sanitize.shutil, "which", lambda name: "/fake/detect-secrets"
                        if name == "detect-secrets" else None)

    call_count = [0]

    class FakeProc:
        returncode = 0
        stdout = "HexHighEntropyString: True\n"
        stderr = ""

    def fake_run(*args, **kwargs):
        call_count[0] += 1
        return FakeProc()

    with patch("genesis.contribution.sanitize.subprocess.run", side_effect=fake_run):
        r = sanitize.scan_diff(clean_diff)
    assert r.ok is False
    assert any(f.scanner == "detect-secrets" for f in r.blocking())


def test_portability_cgnat_blocks():
    """Tailscale CGNAT addresses (100.64-127.x.x) must be blocked pre-push."""
    diff = (
        "diff --git a/config.py b/config.py\n"
        "--- a/config.py\n+++ b/config.py\n@@ -1 +1 @@\n"
        "+NODE_URL = 'http://100.64.0.5:8080'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.PORTABILITY for f in r.blocking())


def test_portability_non_cgnat_100_allowed():
    """A 100.x address OUTSIDE the CGNAT range (64-127) is a normal public IP
    and must NOT be flagged (guards against an over-broad regex)."""
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+PUBLIC = '100.200.5.5'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is True


def test_portability_ipv6_ula_blocks():
    """Any IPv6 ULA (fc00::/7) prefix must be blocked pre-push — generic class,
    not this install's specific fdXX: prefixes."""
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+HOST6 = 'fd00::1'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.PORTABILITY for f in r.blocking())


def test_portability_10_8_range_blocks():
    """Any 10.0.0.0/8 address must block — the generic class, a strict superset
    of the former install-specific 10.x literals."""
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+HOST = '10.0.0.1'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is False
    assert any(f.kind == FindingKind.PORTABILITY for f in r.blocking())


def test_portability_ula_requires_colon_no_false_positive():
    r"""The ULA class `[fF][cdCD][0-9a-fA-F]{2}:` should match an IPv6 ULA
    (fd00:...) but NOT an unrelated hex token that merely starts with fdXX
    without the trailing colon (e.g. a commit hash), so the floor doesn't
    over-block legitimate content."""
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+HASH = 'fdcafe0123beef45'\n"
    )
    r = sanitize.scan_diff(diff)
    assert r.ok is True


# --- PR 2: generic-class parity + false-positive guards ---------------------

def _portability_blocks(value: str, tmp_path) -> bool:
    """True iff `value` triggers a PORTABILITY finding, with the fingerprint
    layer disabled (nonexistent file) so ONLY the generic classes are exercised."""
    diff = (
        "diff --git a/x.py b/x.py\n"
        f"--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+V = '{value}'\n"
    )
    r = sanitize.scan_diff(diff, fingerprint_file=tmp_path / "no-fp.txt")
    return any(f.kind == FindingKind.PORTABILITY for f in r.findings)


def test_class_sweep_rfc1918_and_ula_fully_covered(tmp_path):
    """Every former install-specific literal is a member of its class — proven
    by sweeping representative octets across the FULL range of each class
    (endpoints + interior), so any specific subnet is trivially inside. Values
    are generic sweep points, not this install's literals."""
    for b in (0, 1, 128, 255):            # full 10.0.0.0/8 second-octet spread
        assert _portability_blocks(f"10.{b}.3.4", tmp_path)
    for b in (0, 128, 255):               # full 192.168.0.0/16 third-octet spread
        assert _portability_blocks(f"192.168.{b}.9", tmp_path)
    for b in (16, 24, 31):                # 172.16.0.0/12 valid second octet
        assert _portability_blocks(f"172.{b}.0.1", tmp_path)
    for pfx in ("fc00", "fcff", "fd00", "fdff"):   # fc00::/7 ULA endpoints
        assert _portability_blocks(f"{pfx}::1", tmp_path)


def test_class_false_positive_guards(tmp_path):
    """Generic classes must NOT flag RFC 5737 doc ranges, public 172 outside
    16..31, non-CGNAT 100.x, or a bare fdXX hex token without a colon."""
    for v in ("192.0.2.1", "198.51.100.7", "203.0.113.9"):   # RFC 5737
        assert not _portability_blocks(v, tmp_path)
    for v in ("172.15.0.1", "172.32.0.1", "172.1.2.3"):      # public 172
        assert not _portability_blocks(v, tmp_path)
    assert not _portability_blocks("100.200.5.5", tmp_path)   # non-CGNAT 100.x
    assert not _portability_blocks("fdcafe0123beef45", tmp_path)  # no colon


def test_fingerprint_missing_file_warns(tmp_path, clean_diff):
    """A missing fingerprint file surfaces a non-blocking WARN (provisioning
    gap) rather than silently skipping — but never BLOCKs on that alone."""
    r = sanitize.scan_diff(clean_diff, fingerprint_file=tmp_path / "absent.txt")
    assert r.ok is True
    assert any(
        f.kind == FindingKind.FINGERPRINT and f.severity == Severity.WARN
        for f in r.findings
    )
    # The scan did NOT run, so it must not be reported as executed.
    assert "fingerprint" not in r.scanners_run


# ── scan_prose: fail-closed sanitizer for free-text (issue bodies, etc.) ──────
#
# The Contributor Work-Log pipeline sanitizes PROSE (a drafted GitHub issue
# title+body), not a unified diff. scan_diff() CANNOT be reused for that — it
# routes everything through parse_diff(), which only keeps lines prefixed with
# `+` under a `+++ b/<path>` header. Plain prose has neither, so parse_diff
# yields ZERO added_lines → zero findings → ok=True: a FAIL-OPEN path through a
# fail-CLOSED component. scan_prose() runs the raw-string detectors
# (portability, emails, fingerprints, detect-secrets) directly on every line,
# preserving the fail-closed `ok` contract.


def test_scan_diff_fails_open_on_prose(tmp_path):
    """Characterization: scan_diff() on plain prose sees no diff `+` lines, so
    a private IP + home path sail through as ok=True. This is exactly the
    fail-open hole scan_prose() exists to close — the paired proof below shows
    scan_prose() BLOCKs the same text."""
    prose = "Reach the box at 10.1.2.3 or look under /home/alice/genesis/data."
    r = sanitize.scan_diff(prose, fingerprint_file=tmp_path / "no-fp.txt")
    assert r.ok is True  # <-- the bug, pinned: prose is invisible to scan_diff


def test_scan_prose_blocks_private_ip(tmp_path):
    r = sanitize.scan_prose(
        "Reach the box at 10.1.2.3 to reproduce.",
        fingerprint_file=tmp_path / "no-fp.txt",
    )
    assert r.ok is False
    assert any(f.kind == FindingKind.PORTABILITY for f in r.blocking())


def test_scan_prose_blocks_home_path(tmp_path):
    r = sanitize.scan_prose(
        "The config lives at /home/alice/genesis/config.yaml on the box.",
        fingerprint_file=tmp_path / "no-fp.txt",
    )
    assert r.ok is False
    assert any(f.kind == FindingKind.PORTABILITY for f in r.blocking())


def test_scan_prose_clean_ok(tmp_path):
    """Genuinely portable technical prose — the kind a good-first-issue body
    would contain — passes clean."""
    fp = tmp_path / "fp.txt"
    fp.write_text("zz-no-such-private-token-zz\n")  # one harmless pattern: an EMPTY file now reads as not scanned  # present-but-empty: scan_prose fails closed on a MISSING file
    r = sanitize.scan_prose(
        "In `src/genesis/parser.py` the `chunk()` helper drops the last token "
        "when the input has no trailing newline. Add a test and fix the "
        "off-by-one. Good first issue.",
        fingerprint_file=fp,
    )
    assert r.ok is True
    assert r.blocking() == []


def _use_real_detect_secrets(monkeypatch):
    """Override the autouse stub so the REAL detect-secrets binary runs.

    The `--string` argv bug lives in argparse's handling of the invocation, so
    a mocked subprocess cannot exercise it — these tests must hit the real CLI.
    detect-secrets is a core dependency (pyproject), so it is present in CI;
    skip defensively if it is genuinely absent."""
    real = _REAL_WHICH("detect-secrets")
    if not real:
        pytest.skip("detect-secrets binary not installed")
    monkeypatch.setattr(
        sanitize.shutil,
        "which",
        lambda name: real
        if name == "detect-secrets"
        else (None if name in ("gitleaks", "betterleaks") else _REAL_WHICH(name)),
    )
    monkeypatch.setattr(sanitize.subprocess, "run", _REAL_RUN)


def test_scan_prose_markdown_dash_lines_not_falsely_blocked(tmp_path, monkeypatch):
    """Regression: a Markdown horizontal rule (`---`) or a `--flag` line in a
    contributor issue body must NOT trip a spurious detect-secrets fail-closed
    BLOCK. Before the fix, `detect-secrets scan --string ---` made argparse read
    `---` as an unknown option (exit 2), which the nonzero-exit path turned into
    a BLOCK. Uses the real binary — the mocked subprocess hides this bug."""
    _use_real_detect_secrets(monkeypatch)
    fp = tmp_path / "fp.txt"
    fp.write_text("zz-no-such-private-token-zz\n")  # one harmless pattern: an EMPTY file now reads as not scanned  # present-but-empty (a MISSING file fails closed)
    body = (
        "Add a SQLite fallback to the loader.\n\n"
        "---\n\n"
        "Run the tool with `--verbose` to see the trace.\n"
    )
    r = sanitize.scan_prose(body, fingerprint_file=fp)
    assert r.ok is True, [f"{f.scanner}:{f.message}" for f in r.blocking()]
    assert r.blocking() == []


def test_scan_prose_secret_on_dash_leading_token_still_detected(tmp_path, monkeypatch):
    """Fail-open guard for the `--string=VALUE` fix. The secret sits on a SINGLE,
    dash-LEADING token (`-AKIA…`) — exactly the shape argparse misread as an
    option under the old `--string VALUE` form (exit 2 → crash). We assert the
    genuine-detection finding ('Potential secret …'), NOT merely `ok is False`:
    the crash path ALSO yields `ok is False` (fail-closed BLOCK, message
    'exited N …'), so only the message distinguishes a real scan from the old
    misparse. Under the old form this assertion fails (message is the crash
    text); under the fix it passes (AWSKeyDetector genuinely fires)."""
    _use_real_detect_secrets(monkeypatch)
    fp = tmp_path / "fp.txt"
    fp.write_text("zz-no-such-private-token-zz\n")  # one harmless pattern: an EMPTY file now reads as not scanned
    # Leading '-' → one argv token the pre-fix form rejected as an unknown option.
    body = "Example (never paste real keys):\n\n-AKIAIOSFODNN7EXAMPLE\n"
    r = sanitize.scan_prose(body, fingerprint_file=fp)
    assert r.ok is False
    assert any(
        f.scanner == "detect-secrets" and "Potential secret" in f.message
        for f in r.blocking()
    ), [f"{f.scanner}:{f.message}" for f in r.blocking()]


def test_scan_prose_blocks_personal_email(tmp_path):
    r = sanitize.scan_prose(
        "Ping alice.jones@gmail.com for context.",
        fingerprint_file=tmp_path / "no-fp.txt",
    )
    assert r.ok is False
    assert any(f.kind == FindingKind.EMAIL for f in r.blocking())


def test_scan_prose_blocks_fingerprint(tmp_path):
    """Install-specific literals (host names, private repo) are caught only by
    the fingerprint layer — scan_prose must run it when the file is present."""
    fp = tmp_path / "fp.txt"
    fp.write_text("SecretHostName\n")
    r = sanitize.scan_prose(
        "The failure only reproduces on SecretHostName after a reboot.",
        fingerprint_file=fp,
    )
    assert r.ok is False
    assert any(f.kind == FindingKind.FINGERPRINT for f in r.blocking())


def test_scan_prose_scans_all_lines_not_just_first(tmp_path):
    """A multi-paragraph body must be scanned in full — a leak on line 3 (not
    the first line) is still caught. This is the precise property scan_diff
    loses on prose."""
    body = (
        "## Summary\n"
        "The digest table renders wrong when a cell has a pipe.\n"
        "Seen live on 192.168.1.50 during testing.\n"
        "## Steps\n"
        "1. Add an inbox item with a `|`.\n"
    )
    r = sanitize.scan_prose(body, fingerprint_file=tmp_path / "no-fp.txt")
    assert r.ok is False
    assert any(
        f.kind == FindingKind.PORTABILITY and f.line == 3 for f in r.blocking()
    )


def test_scan_prose_detect_secrets_missing_fails_closed(tmp_path):
    """detect-secrets is the required floor — if the binary is absent, the
    prose scan fails CLOSED (ok=False), never open."""
    # Resolution is PATH-independent now; force the resolver (not shutil.which) to
    # None to simulate the absent binary, overriding the autouse fixture's pin.
    with patch.object(sanitize, "_resolve_detect_secrets", return_value=None):
        r = sanitize.scan_prose(
            "totally benign text", fingerprint_file=tmp_path / "no-fp.txt"
        )
    assert r.ok is False
    assert any(f.kind == FindingKind.SECRET for f in r.blocking())


def test_scan_prose_missing_fingerprint_fails_closed(tmp_path):
    """scan_prose is the TERMINAL egress guard (no CI backstop like scan_diff,
    whose PR output CI re-scans), so a MISSING fingerprint file fails CLOSED —
    install-specific literals cannot be scanned, so the draft must not egress."""
    r = sanitize.scan_prose(
        "totally benign text",
        fingerprint_file=tmp_path / "does-not-exist.txt",
    )
    assert r.ok is False
    assert any(f.kind == FindingKind.FINGERPRINT for f in r.blocking())


def test_scan_prose_detect_secrets_scan_error_fails_closed(tmp_path, monkeypatch):
    """If the required detect-secrets floor ERRORS on a line (timeout / nonzero
    exit), scan_prose fails CLOSED — the old `continue` was a fail-OPEN hole in
    a fail-CLOSED component."""
    import subprocess as _sp

    fp = tmp_path / "fp.txt"
    fp.write_text("zz-no-such-private-token-zz\n")  # one harmless pattern: an EMPTY file now reads as not scanned

    def boom(cmd, *a, **k):
        if cmd and cmd[0] == "detect-secrets":
            raise _sp.TimeoutExpired(cmd, 5)
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(sanitize.subprocess, "run", boom)
    r = sanitize.scan_prose("a line that cannot be scanned", fingerprint_file=fp)
    assert r.ok is False
    assert any(
        f.scanner == "detect-secrets" and f.detail == "scan_error" for f in r.blocking()
    )


def test_scan_prose_skips_diff_structural_scanners(tmp_path):
    """scan_prose runs ONLY the raw-string detectors — the diff-structural
    scanners (forbidden-path, gitignore, binary, size) are meaningless on prose
    and must not run."""
    fp = tmp_path / "fp.txt"
    fp.write_text("zz-no-such-private-token-zz\n")  # one harmless pattern: an EMPTY file now reads as not scanned  # present-but-empty (missing file fails closed)
    r = sanitize.scan_prose(
        "A clean sentence about `parser.py`.", fingerprint_file=fp
    )
    assert r.ok is True
    for structural in ("forbidden_paths", "gitignored_paths", "binary_check", "size_cap"):
        assert structural not in r.scanners_run
    # ...but the raw-string detectors DID run.
    assert "portability" in r.scanners_run
    assert "email_allowlist" in r.scanners_run
    assert "detect-secrets" in r.scanners_run


@pytest.mark.parametrize("content", ["", "# only a comment\n\n"], ids=["empty", "all-comments"])
def test_a_fingerprint_file_with_no_patterns_reads_as_not_scanned(tmp_path, content):
    """Owner ruling 2026-10-31: like a missing file, a WARN for a PR diff and a BLOCK
    for an issue body, and never recorded as having run."""
    fp = tmp_path / "fingerprints.txt"
    fp.write_text(content)
    diff = sanitize.scan_diff(_FP_DIFF, fingerprint_file=fp)
    assert diff.ok is True
    assert [f.detail for f in diff.findings if f.severity == Severity.WARN] == ["empty_fingerprint_file"]
    assert "fingerprint" not in diff.scanners_run
    prose = sanitize.scan_prose("see tok_private here", fingerprint_file=fp)
    assert prose.ok is False
    assert [f.detail for f in prose.blocking()] == ["empty_fingerprint_file"]
    assert "fingerprint" not in prose.scanners_run
