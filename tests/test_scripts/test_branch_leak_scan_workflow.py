"""Contract for the branch leak scan and its shared implementation.

Owner rule: a branch is never public without being checked. `ci.yml` runs only
on pull requests to main and pushes to main, so
`.github/workflows/branch-leak-scan.yml` runs the leak scan on every push to
every non-main branch. Both workflows call ONE script,
`scripts/ci/leak_scan.sh`, so the scan cannot drift between them.

These tests load the YAML with PyYAML (no network) and pin:
  * the new workflow triggers on push to every branch except main, and on
    nothing else, and runs no test suite;
  * both workflows call the same script with the same set of steps;
  * ci.yml's job id stays `leak-detector` and checks.json still requires it,
    while the branch job does NOT publish a check under that name;
  * the scanner pins, checksum and --redact survived the move into the script.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_CI = _WORKFLOWS / "ci.yml"
_BRANCH = _WORKFLOWS / "branch-leak-scan.yml"
_SCRIPT = _ROOT / "scripts" / "ci" / "leak_scan.sh"
#: The email step's row filter, which the script runs from its own checkout.
_EMAIL_ROWS = _ROOT / "scripts" / "ci" / "leak_scan_email_rows.py"
_CHECKS = _ROOT / ".github" / "rulesets" / "checks.json"

_STEP_CALL = re.compile(r"^bash scripts/ci/leak_scan\.sh ([a-z-]+)$")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _on(doc: dict) -> dict:
    # YAML 1.1 resolves a bare `on:` key to boolean True.
    return doc.get("on") or doc.get(True)


def _script_steps(job: dict) -> list[str]:
    """The leak_scan.sh subcommands a job calls, in order."""
    out = []
    for step in job.get("steps", []):
        run = str(step.get("run", "")).strip()
        m = _STEP_CALL.match(run)
        if m:
            out.append(m.group(1))
    return out


def _script_subcommands() -> set[str]:
    text = _SCRIPT.read_text(encoding="utf-8")
    case_body = text[text.index('case "${1-}" in') :]
    return set(re.findall(r"^\s+([a-z-]+)\)\s+step_", case_body, re.M))


def test_branch_workflow_exists_and_triggers_on_non_main_pushes_only():
    assert _BRANCH.is_file()
    on = _on(_load(_BRANCH))
    assert set(on) == {"push"}, f"unexpected triggers: {sorted(on)}"
    assert on["push"] == {"branches-ignore": ["main"]}


def test_branch_workflow_runs_only_the_leak_scan():
    jobs = _load(_BRANCH)["jobs"]
    assert list(jobs) == ["branch-leak-scan"]
    text = _BRANCH.read_text(encoding="utf-8")
    assert "pytest" not in text


def test_branch_job_is_not_named_leak_detector():
    """`leak-detector` is a required check matched by name alone; a push to a
    PR's branch puts this job's check on the same head commit."""
    job = _load(_BRANCH)["jobs"]["branch-leak-scan"]
    assert job.get("name", "branch-leak-scan") != "leak-detector"
    assert _load(_BRANCH)["name"] != "CI"


def test_branch_workflow_never_cancels_or_replaces_a_scan():
    """No concurrency group at all: a cancelled (or replaced pending) run is a
    push whose commits may never be scanned, because a force-push can rewrite
    them out of the next run's merge-base..HEAD range after they were public."""
    doc = _load(_BRANCH)
    assert "concurrency" not in doc
    assert "concurrency" not in doc["jobs"]["branch-leak-scan"]
    assert doc["permissions"] == {"contents": "read"}


def test_both_workflows_call_the_same_script_steps():
    """The branch job runs every leak-detector step, plus the history scan right
    after the tree scan. The required check is unchanged; the history step is
    branch-only for now."""
    ci_steps = _script_steps(_load(_CI)["jobs"]["leak-detector"])
    branch_steps = _script_steps(_load(_BRANCH)["jobs"]["branch-leak-scan"])
    assert ci_steps, "leak-detector no longer calls scripts/ci/leak_scan.sh"
    i = ci_steps.index("gitleaks") + 1
    assert branch_steps == [*ci_steps[:i], "gitleaks-history", *ci_steps[i:]]
    assert set(branch_steps) == _script_subcommands()


def test_branch_history_scan_uses_the_branch_range():
    steps = _load(_BRANCH)["jobs"]["branch-leak-scan"]["steps"]
    (hist,) = [s for s in steps if str(s.get("run", "")).endswith("leak_scan.sh gitleaks-history")]
    assert hist["env"]["LEAK_SCAN_RANGE"] == "branch"
    assert hist["env"]["EVENT_NAME"] == "${{ github.event_name }}"


def test_no_leak_scan_logic_left_inline_in_either_workflow():
    """Every run step of both jobs is a plain script call — nothing inline to drift."""
    for path, job_id in ((_CI, "leak-detector"), (_BRANCH, "branch-leak-scan")):
        job = _load(path)["jobs"][job_id]
        runs = [str(s["run"]).strip() for s in job["steps"] if "run" in s]
        assert runs and all(_STEP_CALL.match(r) for r in runs), (path.name, runs)


def test_both_workflows_fetch_full_history():
    for path, job_id in ((_CI, "leak-detector"), (_BRANCH, "branch-leak-scan")):
        checkout = _load(path)["jobs"][job_id]["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"]["fetch-depth"] == 0


def test_branch_private_scan_uses_branch_range_and_secret():
    steps = _load(_BRANCH)["jobs"]["branch-leak-scan"]["steps"]
    (priv,) = [s for s in steps if str(s.get("run", "")).endswith("leak_scan.sh private")]
    env = priv["env"]
    assert env["LEAK_SCAN_RANGE"] == "branch"
    assert env["EVENT_NAME"] == "${{ github.event_name }}"
    assert env["PRIV"] == "${{ secrets.GENESIS_PRIVATE_PATTERNS }}"
    assert "dependabot[bot]" in priv["if"]


def test_ci_private_scan_does_not_use_branch_range():
    steps = _load(_CI)["jobs"]["leak-detector"]["steps"]
    (priv,) = [s for s in steps if str(s.get("run", "")).endswith("leak_scan.sh private")]
    assert "LEAK_SCAN_RANGE" not in priv["env"]


def test_required_check_name_preserved():
    jobs = _load(_CI)["jobs"]
    assert "leak-detector" in jobs
    assert "name" not in jobs["leak-detector"], "a job `name:` would rename the check"
    assert _load(_CI)["name"] == "CI"
    contexts = [
        c["context"]
        for rule in json.loads(_CHECKS.read_text(encoding="utf-8"))["rules"]
        if rule["type"] == "required_status_checks"
        for c in rule["parameters"]["required_status_checks"]
    ]
    assert "leak-detector" in contexts


def test_script_keeps_pins_checksum_and_redact():
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "pip install 'detect-secrets==1.5.0'" in text
    assert "GITLEAKS_VERSION=8.22.1" in text
    assert (
        "GITLEAKS_SHA256=2f92ab3b8e08319ac30836c32b90818e01519c3a4982771e4f45a7f5607872f7" in text
    )
    assert "sha256sum -c -" in text
    assert re.search(r'"\$gl" detect --no-git --redact -c \.gitleaks\.toml', text)
    # --remerge-diff: a merge's conflict resolution is read, not skipped.
    # --text: a -diff path's content is read, not "Binary files ... differ".
    assert re.search(
        r'"\$gl" git --redact -c \.gitleaks\.toml --log-opts="--text --remerge-diff \$range"',
        text,
    )
    # Commit messages get the same rules through a materialized directory.
    assert re.search(
        r'"\$gl" detect --no-git --redact -c \.gitleaks\.toml --source "\$msg_dir"', text
    )
    # An octopus merge, which --remerge-diff skips, is read against its first parent.
    assert "--diff-merges=first-parent --min-parents=3 $range" in text
    # Every gitleaks invocation redacts: these logs are public.
    calls = re.findall(r'"\$gl" (?:detect|git) [^\n]*', text)
    assert len(calls) == 4 and all("--redact" in c for c in calls)
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text


def _scratch_tree(tmp_path: Path) -> Path:
    """A minimal tree the real script can run in: the script itself (it cds to
    its own repo root), the portability helper the class step calls, and files
    holding synthetic findings."""
    root = tmp_path / "t"
    (root / "scripts" / "ci").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "ci" / "leak_scan.sh")
    shutil.copy(_ROOT / "scripts" / "check_portability.sh", root / "scripts")
    shutil.copy(_EMAIL_ROWS, root / "scripts" / "ci")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text('OWNER = "someone@personal-domain.org"\n', encoding="utf-8")
    (root / "src" / "b.py").write_text('P = "/home/somebody/genesis/data"\n', encoding="utf-8")
    return root


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_email_scan_names_the_place_never_the_address(tmp_path: Path):
    root = _scratch_tree(tmp_path)
    cp = subprocess.run(
        ["bash", str(root / "scripts" / "ci" / "leak_scan.sh"), "email"],
        capture_output=True,
        text=True,
    )
    assert cp.returncode == 1
    assert "src/a.py:1" in cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_class_scan_names_the_place_never_the_value(tmp_path: Path):
    root = _scratch_tree(tmp_path)
    cp = subprocess.run(
        ["bash", str(root / "scripts" / "ci" / "leak_scan.sh"), "class"],
        capture_output=True,
        text=True,
    )
    assert cp.returncode == 0, "the class scan is advisory"
    assert "::warning::class match at ./src/b.py:1" in cp.stdout
    assert "somebody" not in cp.stdout + cp.stderr


def test_branch_email_and_binary_steps_read_the_branch_history():
    """Codex P1/P2 (round 2): both steps read only the tip. On a branch push
    they now also read the branch range, so they must carry it."""
    steps = _load(_BRANCH)["jobs"]["branch-leak-scan"]["steps"]
    for sub in ("email", "binary", "detect-secrets"):
        (step,) = [s for s in steps if str(s.get("run", "")).endswith(f"leak_scan.sh {sub}")]
        assert step["env"]["LEAK_SCAN_RANGE"] == "branch", sub
        assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}", sub


def test_ci_email_and_binary_steps_stay_tip_only():
    steps = _load(_CI)["jobs"]["leak-detector"]["steps"]
    for sub in ("email", "binary", "detect-secrets"):
        (step,) = [s for s in steps if str(s.get("run", "")).endswith(f"leak_scan.sh {sub}")]
        assert "LEAK_SCAN_RANGE" not in (step.get("env") or {}), sub


_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "ci@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "ci@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}


#: Synthetic; exists only in tmp_path scratch repos built by these tests.
_HEX_VALUE = "8f14e45fceea167a5a36dedd4bea2543c1f6d2b2a7f0c5d9e3b1a6f4c8d2e0b9"


def _history_repo(tmp_path: Path) -> Path:
    """A git repo holding the two scripts at a main commit, plus a branch whose
    first commit adds content its second commit deletes, so the tip is clean."""
    import os

    root = tmp_path / "h"
    (root / "scripts" / "ci").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "ci" / "leak_scan.sh")
    shutil.copy(_ROOT / "scripts" / "ci" / "leak_scan_added_lines.py", root / "scripts" / "ci")
    shutil.copy(_ROOT / "scripts" / "ci" / "leak_history_allow.py", root / "scripts" / "ci")
    shutil.copy(_EMAIL_ROWS, root / "scripts" / "ci")
    env = {**os.environ, **_GIT_ENV, "HOME": str(root)}

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "main")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "-b", "feature")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text('OWNER = "someone@personal-domain.org"\n', encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "t.py").write_text('X = "fixture@personal-domain.org"\n', encoding="utf-8")
    (root / "data.db").write_bytes(b"SQLite format 3\x00")
    (root / "rec.WAV").write_bytes(b"RIFF")
    # A context-free high-entropy value: detect-secrets flags it, gitleaks'
    # keyword-anchored generic rule does not.
    (root / "src" / "n.py").write_text(f'nonce = "{_HEX_VALUE}"\n', encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "add")
    git("rm", "-q", "src/a.py", "data.db", "rec.WAV", "src/n.py")
    git("commit", "-q", "-m", "remove")
    return root


def _run_step(root: Path, step: str, *, branch: bool) -> subprocess.CompletedProcess:
    import os
    import sys

    env = {**os.environ, **_GIT_ENV, "HOME": str(root), "EVENT_NAME": "push"}
    # detect-secrets is a core dependency: the interpreter's bin dir has it.
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    env["LEAK_SCAN_WORKDIR"] = str(root.parent / "work")
    (root.parent / "work").mkdir(exist_ok=True)
    env.pop("LEAK_SCAN_RANGE", None)
    if branch:
        env["LEAK_SCAN_RANGE"] = "branch"
    return subprocess.run(
        ["bash", str(root / "scripts" / "ci" / "leak_scan.sh"), step],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )


def test_email_scan_reads_the_branch_history(tmp_path: Path):
    """An address added and removed inside the branch is public in its history.
    The tip half misses it (control); the branch range catches it, names the
    file and commit, never the address, and still skips tests/."""
    root = _history_repo(tmp_path)
    tip_only = _run_step(root, "email", branch=False)
    assert tip_only.returncode == 0, tip_only.stdout + tip_only.stderr
    cp = _run_step(root, "email", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"^src/a\.py:[0-9a-f]{12}$", cp.stdout, re.M)
    assert "tests/t.py" not in cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


def test_binary_scan_reads_the_branch_history(tmp_path: Path):
    """A database added and deleted inside the branch stays downloadable from
    its history. The tip half misses it (control); the branch range catches it."""
    root = _history_repo(tmp_path)
    tip_only = _run_step(root, "binary", branch=False)
    assert tip_only.returncode == 0, tip_only.stdout + tip_only.stderr
    cp = _run_step(root, "binary", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"^\s*1 \.db$", cp.stdout, re.M)
    # The suffix match ignores case (Codex P2, round 3).
    assert re.search(r"^\s*1 \.WAV$", cp.stdout, re.M)
    # A filename can identify someone and these logs are public: count only.
    assert "data.db" not in cp.stdout + cp.stderr
    assert "rec.WAV" not in cp.stdout + cp.stderr


def test_binary_scan_matches_suffixes_in_any_case_at_the_tip(tmp_path: Path):
    """recording.WAV or model.ONNX at the tip is the same artifact as its
    lower-case spelling. A lower-case-only pathspec missed it (Codex P2)."""
    root = _history_repo(tmp_path)
    (root / "nested").mkdir()
    (root / "nested" / "model.ONNX").write_bytes(b"onnx")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    cp = _run_step(root, "binary", branch=False)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"^\s*1 \.ONNX$", cp.stdout, re.M)
    assert "model.ONNX" not in cp.stdout + cp.stderr
    assert "nested/" not in cp.stdout + cp.stderr


def test_detect_secrets_reads_the_branch_history(tmp_path: Path):
    """A context-free high-entropy value added and removed inside the branch is
    public in its history; gitleaks' generic rule needs a keyword nearby, so
    only detect-secrets sees it (Codex P1, round 3). The tip half misses it
    (control); the branch half names the commit and path, never the value."""
    root = _history_repo(tmp_path)
    tip_only = _run_step(root, "detect-secrets", branch=False)
    assert tip_only.returncode == 0, tip_only.stdout + tip_only.stderr
    cp = _run_step(root, "detect-secrets", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "1 in the branch history" in cp.stdout
    assert re.search(r"[0-9a-f]{12}/src/n\.py", cp.stdout)
    assert _HEX_VALUE not in cp.stdout + cp.stderr


def _commit_on_feature(root: Path, files: dict[str, str], message: str) -> None:
    import os

    env = {**os.environ, **_GIT_ENV, "HOME": str(root)}
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(content, encoding="utf-8")
    run = {"cwd": root, "env": env, "check": True, "capture_output": True}
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", message], **run)


def _clean_history_repo(tmp_path: Path) -> Path:
    """The history repo with its removed artifacts and values gone from the branch,
    so a later finding comes only from what a test adds."""
    import os

    root = tmp_path / "h"
    (root / "scripts" / "ci").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "ci" / "leak_scan.sh")
    shutil.copy(_ROOT / "scripts" / "ci" / "leak_scan_added_lines.py", root / "scripts" / "ci")
    shutil.copy(_ROOT / "scripts" / "ci" / "leak_history_allow.py", root / "scripts" / "ci")
    shutil.copy(_EMAIL_ROWS, root / "scripts" / "ci")
    env = {**os.environ, **_GIT_ENV, "HOME": str(root)}
    run = {"cwd": root, "env": env, "check": True, "capture_output": True}
    subprocess.run(["git", "init", "-q", "-b", "main"], **run)
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "main"], **run)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], **run)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], **run)
    return root


def test_detect_secrets_history_reads_a_diff_suppressed_file(tmp_path: Path):
    """A path .gitattributes marks -diff shows only "Binary files ... differ" in
    a plain patch; the history scan reads it as text (Codex P1, round 5)."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(
        root,
        {".gitattributes": "src/s.txt -diff\n", "src/s.txt": f'nonce = "{_HEX_VALUE}"\n'},
        "add",
    )
    subprocess.run(["git", "rm", "-q", "src/s.txt"], cwd=root, check=True)
    _commit_on_feature(root, {}, "remove")
    cp = _run_step(root, "detect-secrets", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"[0-9a-f]{12}/src/s\.txt", cp.stdout)
    assert _HEX_VALUE not in cp.stdout + cp.stderr


def test_detect_secrets_history_reads_commit_messages(tmp_path: Path):
    """A value only in a commit message is published with the branch; the
    history scan reads each message as a file (Codex P1, round 5)."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {"src/ok.py": "X = 1\n"}, f'fix\n\nnonce = "{_HEX_VALUE}"')
    clean = _run_step(root, "detect-secrets", branch=False)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    cp = _run_step(root, "detect-secrets", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"[0-9a-f]{12}/COMMIT_MESSAGE", cp.stdout)
    assert _HEX_VALUE not in cp.stdout + cp.stderr


def test_email_history_reads_commit_messages(tmp_path: Path):
    """An address only in a commit message is published with the branch; the
    email history names COMMIT_MESSAGE and the commit, never the address."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {"src/ok.py": "X = 1\n"}, "fix\n\ncontact someone@personal-domain.org")
    tip_only = _run_step(root, "email", branch=False)
    assert tip_only.returncode == 0, tip_only.stdout + tip_only.stderr
    cp = _run_step(root, "email", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"^COMMIT_MESSAGE:[0-9a-f]{12}$", cp.stdout, re.M)
    assert "personal-domain" not in cp.stdout + cp.stderr


def test_history_steps_fail_closed_without_a_range(tmp_path: Path):
    """No origin/main to anchor the range: both history halves refuse (exit 3)
    rather than reporting a clean scan of nothing."""
    root = _history_repo(tmp_path)
    subprocess.run(["git", "update-ref", "-d", "refs/remotes/origin/main"], cwd=root, check=True)
    for step in ("email", "binary", "detect-secrets"):
        cp = _run_step(root, step, branch=True)
        assert cp.returncode == 3, (step, cp.stdout + cp.stderr)


_ADDRESS_LINE = 'OWNER = "someone@personal-domain.org"\n'


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@pytest.mark.parametrize(
    ("ignore_file", "pattern"),
    [
        (None, ""),  # control: the address is found with no ignore file at all
        (".gitignore", "a.py"),
        ("src/.gitignore", "a.py"),
        (".ignore", "a.py"),
        ("src/.ignore", "*"),
        (".rgignore", "a.py"),
        ("src/.rgignore", "a.py"),
    ],
)
def test_email_scan_reads_a_file_an_ignore_file_names(
    tmp_path: Path, ignore_file: str | None, pattern: str
):
    """The tip scan reads every file under its roots, whatever ignore files the
    checkout carries. MEASURED with ripgrep 14.1.0 and 15.1.0: without
    --no-ignore each of these files hides src/a.py and the step reports a clean
    scan."""
    root = _clean_history_repo(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text(_ADDRESS_LINE, encoding="utf-8")
    if ignore_file:
        (root / ignore_file).write_text(pattern + "\n", encoding="utf-8")
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "src/a.py:1" in cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@pytest.mark.parametrize(
    "content",
    [
        _ADDRESS_LINE.encode() + b"\x00\n",  # a NUL elsewhere in the file
        b"\x00\n" + _ADDRESS_LINE.encode(),  # a NUL before the address
        _ADDRESS_LINE.encode().rstrip(b"\n") + b"\x00\n",  # a NUL on the same line
    ],
)
def test_email_scan_reads_a_file_holding_a_nul_byte(tmp_path: Path, content: bytes):
    """ripgrep stops reading a file at its first NUL byte unless told to read it
    as text (MEASURED, 14.1.0), so one byte hid every address in the file. The
    history half already reads with --text; the tip half now matches it."""
    root = _clean_history_repo(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_bytes(content)
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"^src/a\.py:[12]$", cp.stdout, re.M), cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_email_scan_skips_exactly_its_listed_paths_and_addresses(tmp_path: Path):
    """CONTROL for the tests below: the one listed directory stays excluded, and
    an allowlisted address stays allowed, alone or beside another allowed one."""
    root = _clean_history_repo(tmp_path)
    rel = "src/genesis/dashboard/webui/vendor/lib.js"
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(_ADDRESS_LINE, encoding="utf-8")
    (root / "src" / "ok.py").write_text(
        'BOT = "noreply@personal-domain.org"\n'
        'DOC = "someone@example.com"  # or git@github.com\n'
        'UNIT = "user@1000.service"\n',
        encoding="utf-8",
    )
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "Email scan: CLEAN" in cp.stdout


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@pytest.mark.parametrize(
    ("rel", "line"),
    [
        # An allowed address on the same line used to clear the whole row.
        ("src/a.py", 'A = "someone@personal-domain.org"  # see noreply@github.com\n'),
        # So did a path that happened to read like an allowed address.
        ("src/noreply@x/a.py", _ADDRESS_LINE),
        ("src/x@test/a.py", _ADDRESS_LINE),
        ("src/team@github.com/a.py", _ADDRESS_LINE),
        # A directory merely NAMED tests or vendor is not one of the listed paths.
        ("src/tests/t.py", _ADDRESS_LINE),
        ("scripts/vendor/v.py", _ADDRESS_LINE),
        ("src/genesis/dashboard/webui/myvendor/v.py", _ADDRESS_LINE),
        # An address that only starts like an allowed one.
        ("src/b.py", 'B = "someone@github.com.personal-domain.org"\n'),
        ("src/c.py", 'C = "someone@test-personal-domain.org"\n'),
        ("src/d.py", 'D = "xnoreply@personal-domain.org"\n'),
    ],
)
def test_email_scan_judges_each_address_and_each_path_exactly(tmp_path: Path, rel: str, line: str):
    """The allowlist is asked about one address at a time, and the excluded paths
    are exact, so neither a neighbour on the row nor a name in the path hides a
    personal address."""
    root = _clean_history_repo(tmp_path)
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(line, encoding="utf-8")
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert f"{rel}:1" in cp.stdout, cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_email_scan_is_not_steered_by_a_directory_name(tmp_path: Path):
    """A directory whose name holds a newline and the row separator used to print
    as two rows, the second one reading as a file under the excluded directory,
    and the address in it was skipped. With a NUL ending each path the first
    piece is not a row, and the step stops instead of reporting a clean scan."""
    root = _clean_history_repo(tmp_path)
    forged = root / "src" / "x\x1fy\x1fz\nsrc" / "genesis" / "dashboard" / "webui" / "vendor"
    forged.mkdir(parents=True)
    (forged / "q.py").write_text(_ADDRESS_LINE, encoding="utf-8")
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 3, cp.stdout + cp.stderr
    assert "CLEAN" not in cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


def test_email_history_reports_a_file_named_after_an_address(tmp_path: Path):
    """A path is published with its file. The history half reported one that
    holds a personal address before the row filter existed, and still does."""
    root = _clean_history_repo(tmp_path)
    rel = "src/someone@personal-domain.org.md"
    _commit_on_feature(root, {rel: "hello\n"}, "add")
    subprocess.run(["git", "rm", "-q", rel], cwd=root, check=True)
    _commit_on_feature(root, {}, "remove")
    cp = _run_step(root, "email", branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "Email scan found" in cp.stdout


@pytest.mark.parametrize(
    ("rel", "line", "reported"),
    [
        ("src/a.py", 'A = "someone@personal-domain.org"  # see noreply@github.com\n', True),
        ("src/tests/t.py", _ADDRESS_LINE, True),
        ("src/genesis/dashboard/webui/vendor/lib.js", _ADDRESS_LINE, False),
    ],
)
def test_email_history_judges_each_address_and_each_path_exactly(
    tmp_path: Path, rel: str, line: str, reported: bool
):
    """The history half asks the same questions of each line a branch added."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {rel: line}, "add")
    subprocess.run(["git", "rm", "-q", rel], cwd=root, check=True)
    _commit_on_feature(root, {}, "remove")
    cp = _run_step(root, "email", branch=True)
    assert cp.returncode == (1 if reported else 0), cp.stdout + cp.stderr
    assert bool(re.search(rf"^{re.escape(rel)}:[0-9a-f]{{12}}$", cp.stdout, re.M)) is reported
    assert "personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.parametrize(
    ("rel", "counted"),
    [
        ("src/vendor/n.py", True),
        ("src/myvendor/n.py", True),
        ("scripts/x.git/n.py", True),
        ("src/genesis/dashboard/webui/vendor/n.py", False),
    ],
)
@pytest.mark.parametrize("branch", [False, True])
def test_detect_secrets_excludes_exactly_the_vendored_web_assets(
    tmp_path: Path, rel: str, counted: bool, branch: bool
):
    """The secret step used to skip any path containing `vendor/` or `.git/`. It
    skips one directory now, at the tip and in a branch's history."""
    root = _clean_history_repo(tmp_path)
    value = f'nonce = "{_HEX_VALUE}"\n'
    if branch:
        _commit_on_feature(root, {rel: value}, "add")
        subprocess.run(["git", "rm", "-q", rel], cwd=root, check=True)
        _commit_on_feature(root, {}, "remove")
    else:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(value, encoding="utf-8")
    cp = _run_step(root, "detect-secrets", branch=branch)
    assert cp.returncode == (1 if counted else 0), cp.stdout + cp.stderr
    assert _HEX_VALUE not in cp.stdout + cp.stderr


def test_gitleaks_allowlist_paths_are_anchored():
    """Each allowlisted path in .gitleaks.toml names one place: anchored at the
    start, so `tests/` no longer allows every directory with that name."""
    import tomllib

    config = tomllib.loads((_ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))
    paths = config["allowlist"]["paths"]
    assert paths, "the allowlist is expected to list paths"
    assert all(p.startswith("^") for p in paths), paths
    assert "^tests/" in paths
    files = [p for p in paths if not p.endswith("/")]
    assert files and all(p.endswith("$") for p in files), paths


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@pytest.mark.parametrize("branch", [False, True])
def test_email_scan_reports_a_line_that_is_not_valid_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: bool
):
    """Under a UTF-8 locale grep treats such a row as binary and prints no line
    for it (MEASURED, GNU grep 3.11), so the address beside one Latin-1 letter
    was dropped: by the allowlist filter, and again where a branch run joins the
    tip rows to the history rows. The file is uncommitted, so only the tip half
    can report it."""
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {"src/ok.py": "X = 1\n"}, "add")
    (root / "src" / "a.py").write_bytes(b'OWNER = "Jos\xe9 <someone@personal-domain.org>"\n')
    cp = _run_step(root, "email", branch=branch)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert re.search(r"^src/a\.py:1$", cp.stdout, re.M), cp.stdout
    assert "personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_email_scan_ignores_a_ripgrep_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """RIPGREP_CONFIG_PATH names a file of extra options; one glob there would
    take every Python file out of the scan."""
    root = _clean_history_repo(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text(_ADDRESS_LINE, encoding="utf-8")
    config = tmp_path / "ripgreprc"
    config.write_text("--glob=!*.py\n", encoding="utf-8")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "src/a.py:1" in cp.stdout


@pytest.mark.parametrize("status", [2, 127])
def test_email_scan_fails_closed_when_ripgrep_does_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
):
    """A ripgrep that errors (2) or is not there (127) used to leave no rows, and
    the step printed a clean scan over a tree it never read."""
    import os

    root = _clean_history_repo(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text(_ADDRESS_LINE, encoding="utf-8")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "rg").write_text(f"#!/usr/bin/env bash\nexit {status}\n", encoding="utf-8")
    (stubs / "rg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    assert Path(shutil.which("rg") or "").parent == stubs, "the stand-in must be the one found"
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 3, cp.stdout + cp.stderr
    assert "did not complete" in cp.stdout
    assert "CLEAN" not in cp.stdout


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@pytest.mark.parametrize("broken", ["missing", "raises"])
def test_email_scan_fails_closed_when_the_row_filter_does_not_run(tmp_path: Path, broken: str):
    """The rows ripgrep lists are judged by the row filter. One that is not there,
    or that dies, must stop the step: with no rows judged, an empty result is not
    a clean scan."""
    root = _clean_history_repo(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text(_ADDRESS_LINE, encoding="utf-8")
    helper = root / "scripts" / "ci" / "leak_scan_email_rows.py"
    if broken == "missing":
        helper.unlink()
    else:
        helper.write_text("raise SystemExit(1)\n", encoding="utf-8")
    cp = _run_step(root, "email", branch=False)
    assert cp.returncode == 3, cp.stdout + cp.stderr
    assert "did not complete" in cp.stdout
    assert "CLEAN" not in cp.stdout


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_email_history_fails_closed_when_the_row_filter_fails_there(tmp_path: Path):
    """The history half has its own guard, and this reaches it: the stand-in
    works for the tip rows and fails only when asked to judge history rows, as a
    filter would on a row shape the tip never shows it. The address is only in
    the history, so swallowing that failure would print a clean scan."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {"src/a.py": _ADDRESS_LINE}, "add")
    subprocess.run(["git", "rm", "-q", "src/a.py"], cwd=root, check=True)
    _commit_on_feature(root, {}, "remove")
    helper = root / "scripts" / "ci" / "leak_scan_email_rows.py"
    helper.write_text(
        "import sys\nsys.exit(1 if sys.argv[1:] == ['--history'] else 0)\n", encoding="utf-8"
    )
    cp = _run_step(root, "email", branch=True)
    assert cp.returncode == 3, cp.stdout + cp.stderr
    assert "added lines could not be judged" in cp.stdout
    assert "CLEAN" not in cp.stdout


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@pytest.mark.parametrize("ignore_file", [None, ".ignore", "src/.rgignore"])
def test_class_scan_reads_a_file_an_ignore_file_names(tmp_path: Path, ignore_file: str | None):
    """Both halves of the advisory step (its own path patterns and the network
    classes it takes from the portability helper) read past ignore files too."""
    root = _scratch_tree(tmp_path)
    (root / "src" / "c.py").write_text('HOST = "10.11.12.13"\n', encoding="utf-8")
    if ignore_file:
        (root / ignore_file).write_text("b.py\nc.py\n", encoding="utf-8")
    cp = subprocess.run(
        ["bash", str(root / "scripts" / "ci" / "leak_scan.sh"), "class"],
        capture_output=True,
        text=True,
    )
    assert cp.returncode == 0, "the class scan is advisory"
    assert "src/b.py:1" in cp.stdout, cp.stdout
    assert "src/c.py:1" in cp.stdout, cp.stdout
    assert "10.11.12.13" not in cp.stdout + cp.stderr


def _run_class(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(root / "scripts" / "ci" / "leak_scan.sh"), "class"],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("status", [2, 127])
def test_class_scan_is_not_clean_when_ripgrep_does_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
):
    """The advisory step never gates, but a sweep that did not run used to print
    a clean scan over a tree it never read. It names each half that failed."""
    import os

    root = _scratch_tree(tmp_path)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "rg").write_text(f"#!/usr/bin/env bash\nexit {status}\n", encoding="utf-8")
    (stubs / "rg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    assert Path(shutil.which("rg") or "").parent == stubs, "the stand-in must be the one found"
    cp = _run_class(root)
    assert cp.returncode == 0, "the class scan is advisory"
    assert "CLEAN" not in cp.stdout, cp.stdout
    assert "Class scan: INCOMPLETE" in cp.stdout, cp.stdout
    assert f"network classes (exit {status})" in cp.stdout, cp.stdout
    assert f"path classes (exit {status})" in cp.stdout, cp.stdout
    assert "::warning::class scan incomplete" in cp.stdout, cp.stdout


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_class_scan_keeps_one_half_when_the_other_fails(tmp_path: Path):
    """A failed network sweep does not drop the path findings, and the step still
    says the scan is incomplete, naming only the half that failed."""
    root = _scratch_tree(tmp_path)
    (root / "scripts" / "check_portability.sh").write_text(
        "#!/usr/bin/env bash\nexit 2\n", encoding="utf-8"
    )
    cp = _run_class(root)
    assert cp.returncode == 0, "the class scan is advisory"
    assert "::warning::class match at ./src/b.py:1" in cp.stdout, cp.stdout
    assert "Class scan: INCOMPLETE" in cp.stdout, cp.stdout
    assert "network classes (exit 2)" in cp.stdout, cp.stdout
    assert "path classes" not in cp.stdout, cp.stdout
    assert "CLEAN" not in cp.stdout, cp.stdout


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_class_scan_keeps_the_network_half_when_its_own_sweep_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The other direction: ripgrep fails only for the step's own path patterns."""
    import os

    root = _scratch_tree(tmp_path)
    (root / "src" / "c.py").write_text('HOST = "10.11.12.13"\n', encoding="utf-8")
    real = shutil.which("rg")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "rg").write_text(
        "#!/usr/bin/env bash\n"
        f'case "$*" in *-home-*) echo hit > "{stubs}/hit"; exit 2 ;; esac\n'
        f'exec "{real}" "$@"\n',
        encoding="utf-8",
    )
    (stubs / "rg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    cp = _run_class(root)
    assert (stubs / "hit").exists(), "the stand-in no longer recognises the step's own sweep"
    assert cp.returncode == 0, "the class scan is advisory"
    assert "src/c.py:1" in cp.stdout, cp.stdout
    assert "Class scan: INCOMPLETE" in cp.stdout, cp.stdout
    assert "path classes (exit 2)" in cp.stdout, cp.stdout
    assert "network classes" not in cp.stdout, cp.stdout


def test_class_scan_keeps_what_a_failed_sweep_did_find_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A ripgrep that prints a row and then fails: the row is still reported,
    the scan is still incomplete, and the reason reaches the log (the helper's
    and ripgrep's own messages are on stderr, which the step no longer drops)."""
    import os

    root = _scratch_tree(tmp_path)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "rg").write_text(
        "#!/usr/bin/env bash\necho './src/z.py:7:row'\necho 'rg: boom' >&2\nexit 2\n",
        encoding="utf-8",
    )
    (stubs / "rg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    cp = _run_class(root)
    assert cp.returncode == 0, "the class scan is advisory"
    assert "::warning::class match at ./src/z.py:7" in cp.stdout, cp.stdout
    assert "advisory finding(s)" in cp.stdout, cp.stdout
    assert "Class scan: INCOMPLETE" in cp.stdout, cp.stdout
    assert "CLEAN" not in cp.stdout, cp.stdout
    assert "rg: boom" in cp.stderr, cp.stderr
    assert "check_portability: rg error (exit 2)" in cp.stderr, cp.stderr


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_class_scan_with_nothing_to_report_still_says_clean(tmp_path: Path):
    """The control for the three tests above: both halves ran and found nothing.
    The network half is a stand-in that succeeds with no output, because the
    real one reports the private-range example in this script's own comments."""
    root = _scratch_tree(tmp_path)
    (root / "src" / "b.py").write_text("P = 1\n", encoding="utf-8")
    (root / "scripts" / "check_portability.sh").write_text(
        "#!/usr/bin/env bash\nexit 0\n", encoding="utf-8"
    )
    cp = _run_class(root)
    assert cp.returncode == 0
    assert cp.stdout.strip().splitlines()[-1] == "Class scan: CLEAN", cp.stdout
    assert "INCOMPLETE" not in cp.stdout


def _stub_gitleaks(tmp_path: Path) -> Path:
    """A stand-in scanner at the script's download path, so no test reaches the
    network. It finds nothing and records that it ran; returns that record."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    stub = work / "gitleaks"
    stub.write_text('#!/usr/bin/env bash\necho ran >> "$0.ran"\nexit 0\n', encoding="utf-8")
    stub.chmod(0o755)
    return work / "gitleaks.ran"


@pytest.mark.parametrize("step", ["gitleaks", "gitleaks-history"])
def test_gitleaks_steps_refuse_an_ignore_file_at_the_scanned_root(tmp_path: Path, step: str):
    """gitleaks drops every finding whose fingerprint a `.gitleaksignore` at the
    scanned root lists, and no flag turns that off (MEASURED, 8.22.1: pointing
    --gitleaks-ignore-path elsewhere still loads it). This repository keeps no
    such file, so the steps refuse to scan beside one. Control: without the
    file the scanner runs and the step is clean."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {"src/ok.py": "X = 1\n"}, "add")
    ran = _stub_gitleaks(tmp_path)
    control = _run_step(root, step, branch=True)
    assert control.returncode == 0, control.stdout + control.stderr
    assert ran.exists(), "the control must have run the stand-in scanner"
    ran.unlink()
    (root / ".gitleaksignore").write_text("src/ok.py:generic-api-key:1\n", encoding="utf-8")
    cp = _run_step(root, step, branch=True)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert ".gitleaksignore" in cp.stdout
    assert not ran.exists(), "the step must refuse before the scanner runs"


def test_gitleaks_step_allows_an_ignore_file_below_the_root(tmp_path: Path):
    """Only the scanned root's file is read (MEASURED, 8.22.1: a nested one
    drops nothing), so only that one is refused."""
    root = _clean_history_repo(tmp_path)
    _commit_on_feature(root, {"src/.gitleaksignore": "src/ok.py:generic-api-key:1\n"}, "add")
    ran = _stub_gitleaks(tmp_path)
    cp = _run_step(root, "gitleaks", branch=False)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert ran.exists()


@pytest.mark.parametrize("rel", ["src/CACHEDIR_notes/n.py", "scripts/CACHEDIR.TAG"])
def test_detect_secrets_counts_a_finding_whatever_its_path_is_named(tmp_path: Path, rel: str):
    """The count used to drop every finding whose path contained `CACHEDIR`,
    so a directory or file name switched the step off for what it held."""
    root = _clean_history_repo(tmp_path)
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(f'nonce = "{_HEX_VALUE}"\n', encoding="utf-8")
    cp = _run_step(root, "detect-secrets", branch=False)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "found 1 potential secret(s) at the tip" in cp.stdout
    assert _HEX_VALUE not in cp.stdout + cp.stderr
