"""update.sh shows the Guardian gateway's stderr when a redeploy fails.

The redeploy runs over ssh; the gateway reports its rejections (sha mismatch,
extraction failure) and a Guardian timer it could not restart on stderr. These
run the real ``guardian-redeploy-ssh`` block of scripts/update.sh with ssh and
timeout stubbed on PATH.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_scripts._update_source import update_text

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash")


def _block(name: str) -> str:
    text = update_text()
    begin = text.index(f"# BEGIN {name}")
    return text[begin : text.index(f"# END {name}", begin)]


def _run(tmp_path: Path, err_file: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "timeout": 'shift; exec "$@"\n',
        "ssh": 'echo "noise one" >&2\necho "noise two" >&2\n'
        'echo \'{"ok": false, "error": "tar extraction failed"}\' >&2\n'
        'echo "redeploy: could not restart genesis-guardian.timer" >&2\nexit 1\n',
    }.items():
        stub = bin_dir / name
        stub.write_text("#!/bin/bash\n" + body)
        stub.chmod(0o755)
    archive = tmp_path / "archive.tar"
    archive.write_bytes(b"x")
    script = (
        "set -euo pipefail\n"
        f'GUARDIAN_ARCHIVE="{archive}" SSH_KEY=k HOST_USER=u HOST_IP=h\n'
        f'_REDEPLOY_ERR="{err_file}"\n'
        + _block("guardian-redeploy-ssh")
        + '\nif _redeploy_ssh "redeploy abc"; then echo ok; else echo "failed (non-fatal)"; _redeploy_err_tail; fi\n'
    )
    return subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )


def test_a_failed_redeploy_shows_the_gateways_last_lines(tmp_path):
    res = _run(tmp_path, str(tmp_path / "err"))
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert lines[0] == "failed (non-fatal)"
    assert "    host: redeploy: could not restart genesis-guardian.timer" in lines
    assert any("tar extraction failed" in line for line in lines)
    assert not any("noise one" in line for line in lines)  # only the last 3 lines


def test_with_no_error_file_nothing_is_shown_and_nothing_fails(tmp_path):
    res = _run(tmp_path, "")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == ["failed (non-fatal)"]


def test_every_non_fatal_redeploy_failure_shows_the_gateways_lines():
    text = update_text()
    for line in (
        "Guardian verified redeploy failed (non-fatal)",
        "Guardian redeploy retry failed (non-fatal)",
    ):
        after = text[text.index(line) :].splitlines()[1].strip()
        assert after == "_redeploy_err_tail", line
