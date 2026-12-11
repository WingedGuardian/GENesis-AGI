"""Tests for the guardian-gateway.sh provisioning verbs.

Runs the REAL gateway script in a sandboxed $HOME with a stub venv "python"
that echoes its argv as JSON — so we verify BOTH the arg-validation gate
(injection / range / prefix rejection, before anything runs) AND that a valid
call extracts and forwards exactly the right <disk>/<GiB>/<MiB> to the guardian
CLI. Security-critical surface: SSH_ORIGINAL_COMMAND is untrusted.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY = REPO_ROOT / "scripts" / "guardian-gateway.sh"

_needs_bash = pytest.mark.skipif(
    shutil.which("bash") is None, reason="requires bash",
)

_STUB_PYTHON = """#!/bin/sh
# Fake venv python: echo all argv as a JSON array, ignore -m semantics.
printf '{"ok": true, "argv": ['
first=1
for a in "$@"; do
  [ "$first" -eq 1 ] || printf ', '
  printf '"%s"' "$a"
  first=0
done
printf ']}\\n'
"""


@pytest.fixture
def sandbox(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    install = home / ".local" / "share" / "genesis-guardian"
    venv_bin = install / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (install / "config").mkdir(parents=True)
    py = venv_bin / "python"
    py.write_text(_STUB_PYTHON)
    py.chmod(0o755)
    (install / "config" / "guardian.yaml").write_text("provisioning:\n  enabled: false\n")
    (install / "secrets.env").write_text("")
    return {"home": home}


def _run(sandbox: dict, verb: str) -> subprocess.CompletedProcess:
    env = {
        "HOME": str(sandbox["home"]),
        "PATH": "/usr/bin:/bin",
        "SSH_ORIGINAL_COMMAND": verb,
    }
    return subprocess.run(
        ["bash", str(GATEWAY)], env=env, capture_output=True, text=True, timeout=60,
    )


@_needs_bash
class TestProvisionStatus:
    def test_status_runs_the_cli(self, sandbox):
        r = _run(sandbox, "provision-status")
        assert r.returncode == 0
        argv = json.loads(r.stdout)["argv"]
        assert "--provision-status" in argv


@_needs_bash
class TestGrowDiskValidation:
    def test_valid_forwards_disk_and_gib(self, sandbox):
        r = _run(sandbox, "provision-grow-disk scsi1 32")
        assert r.returncode == 0, r.stderr
        argv = json.loads(r.stdout)["argv"]
        assert "--provision-grow-disk" in argv and "scsi1" in argv and "32" in argv

    def test_bad_prefix_rejected(self, sandbox):
        r = _run(sandbox, "provision-grow-disk sda1 32")
        assert r.returncode == 1
        assert "invalid args" in r.stderr

    def test_out_of_range_gib_rejected(self, sandbox):
        r = _run(sandbox, "provision-grow-disk scsi1 1000")
        assert r.returncode == 1
        assert "invalid args" in r.stderr

    def test_semicolon_injection_rejected(self, sandbox):
        r = _run(sandbox, "provision-grow-disk scsi1 32; echo pwned")
        assert r.returncode == 1
        assert "pwned" not in r.stdout and "pwned" not in r.stderr

    def test_newline_injection_rejected(self, sandbox):
        r = _run(sandbox, "provision-grow-disk scsi1 32\necho INJECT")
        assert r.returncode == 1
        assert "INJECT" not in r.stdout


@_needs_bash
class TestGrowMemoryValidation:
    def test_valid_forwards_mib(self, sandbox):
        r = _run(sandbox, "provision-grow-memory 24576")
        assert r.returncode == 0, r.stderr
        argv = json.loads(r.stdout)["argv"]
        assert "--provision-grow-memory" in argv and "24576" in argv

    def test_too_small_rejected(self, sandbox):
        r = _run(sandbox, "provision-grow-memory 99")
        assert r.returncode == 1
        assert "invalid MiB" in r.stderr


@_needs_bash
class TestStorageExpand:
    def test_emits_valid_json(self, sandbox):
        """Either the stub runs (argv has --storage-expand) or the sudo guard
        fires (passwordless sudo unavailable) — both are well-formed JSON for
        the storage-expand action, never a bare set -e abort."""
        r = _run(sandbox, "storage-expand")
        payload = json.loads(r.stdout or r.stderr)
        if "argv" in payload:
            assert "--storage-expand" in payload["argv"]
        else:
            assert payload["action"] == "storage-expand" and payload["ok"] is False


@_needs_bash
def test_unknown_verb_denied(sandbox):
    r = _run(sandbox, "provision-nuke-everything")
    assert r.returncode == 1
    assert "denied" in r.stderr


# ── vzdump verbs (two-phase) + UPID transit parity ────────────────────────

# Synthetic UPID in the real PVE shape (node:pid:pstart:starttime:type:id:user):
_UPID = "UPID:pve:000A1B2C:001122DD:68765432:vzdump:100:user@pve!backup:"


@_needs_bash
class TestProvisionVzdump:
    def test_start_runs_the_cli(self, sandbox):
        r = _run(sandbox, "provision-vzdump")
        assert r.returncode == 0
        argv = json.loads(r.stdout)["argv"]
        assert argv[-1] == "--provision-vzdump"

    def test_start_takes_no_args(self, sandbox):
        r = _run(sandbox, "provision-vzdump --help; id")
        assert r.returncode != 0, "argful start must fall through to denied"

    def test_status_no_arg_resumes(self, sandbox):
        r = _run(sandbox, "provision-vzdump-status")
        assert r.returncode == 0
        argv = json.loads(r.stdout)["argv"]
        assert argv[-1] == "--provision-vzdump-status"

    def test_status_forwards_valid_upid_quoted(self, sandbox):
        r = _run(sandbox, f"provision-vzdump-status {_UPID}")
        assert r.returncode == 0
        argv = json.loads(r.stdout)["argv"]
        assert argv[-2:] == ["--provision-vzdump-status", _UPID]

    @pytest.mark.parametrize("bad", [
        "provision-vzdump-status $(reboot)",
        "provision-vzdump-status UPID:pve:1:1:1:vzdump:100:u@p!t: ; id",
        "provision-vzdump-status UPID:pve:1:1:1:vzdump:100:u'@p!t:",
        'provision-vzdump-status UPID:pve:1:1:1:vzdump:100:u"@p!t:',
        "provision-vzdump-status notaupid",
        "provision-vzdump-status UPID:x",  # below min length
    ])
    def test_status_rejects_shell_active_or_malformed(self, sandbox, bad):
        r = _run(sandbox, bad)
        assert r.returncode != 0, f"must reject: {bad!r}"
        assert "invalid UPID" in (r.stderr + r.stdout) or "denied" in (r.stderr + r.stdout)


class TestUpidThreeHopParity:
    """S5: the same UPID must pass the remote-client regex, the gateway bash
    regex, and the URL-encoding hop — drift between them = dead feature."""

    def test_remote_client_regex_accepts_real_shape(self):
        from genesis.guardian.remote import _UPID_RE
        assert _UPID_RE.fullmatch(_UPID)

    @_needs_bash
    def test_gateway_and_client_agree(self, sandbox):
        from genesis.guardian.remote import _UPID_RE
        cases = [
            (_UPID, True),
            ("UPID:pve-node2:0000F00D:00000001:698A0001:vzdump:1002:root@pam!tok:", True),
            ("UPID:pve:1:1:1:vzdump:100:u p!t:", False),   # space
            ("UPID:pve:1:1:1:vzdump:100:u;p!t:", False),   # semicolon
            ("upid:pve:000A1B2C:001122DD:68765432:vzdump:100:u@p!t:", False),  # case
        ]
        for upid, expect in cases:
            client_ok = _UPID_RE.fullmatch(upid) is not None
            r = _run(sandbox, f"provision-vzdump-status {upid}")
            gateway_ok = r.returncode == 0
            assert client_ok == expect, f"client regex drift on {upid!r}"
            assert gateway_ok == expect, f"gateway regex drift on {upid!r}"

    def test_url_encoding_round_trip(self):
        import urllib.parse
        encoded = urllib.parse.quote(_UPID, safe="")
        assert "!" not in encoded and "@" not in encoded and ":" not in encoded
        assert urllib.parse.unquote(encoded) == _UPID


@_needs_bash
class TestDiskLimitsValidation:
    """provision-disk-limits (#5161): the same value pattern as the container (AM-12)."""

    @pytest.fixture(autouse=True)
    def _src_tree(self, sandbox):
        main = sandbox["home"] / ".local/share/genesis-guardian/src/genesis/guardian/__main__.py"
        main.parent.mkdir(parents=True)
        main.write_text('if "--provision-disk-limits" in sys.argv: ...\n')
        sandbox["main"] = main

    def test_an_older_src_tree_is_refused_before_the_cli_runs(self, sandbox):
        # Without the guard the flag falls through to run_check() (CodeRabbit, PR #5296).
        sandbox["main"].write_text('if "--provision-grow-disk" in sys.argv: ...\n')
        r = _run(sandbox, "provision-disk-limits scsi1 iops_rd=500")
        assert r.returncode == 1 and r.stdout == ""
        result = json.loads(r.stderr)
        assert result["outcome"] == "refused" and "predates" in result["error"]

    def test_valid_forwards_disk_and_limits(self, sandbox):
        r = _run(sandbox, "provision-disk-limits scsi1 iops_rd=500,mbps_wr=40.5")
        assert r.returncode == 0, r.stderr
        argv = json.loads(r.stdout)["argv"]
        assert argv[-3:] == ["--provision-disk-limits", "scsi1", "iops_rd=500,mbps_wr=40.5"]

    @pytest.mark.parametrize(
        "verb",
        [
            "provision-disk-limits scsi1 bps_rd=1048576",  # deprecated (AM-8)
            "provision-disk-limits scsi1 size=10G",
            "provision-disk-limits sda1 iops=5",
            "provision-disk-limits scsi1 iops=1e3",
            "provision-disk-limits scsi1 mbps=1.2345",
            "provision-disk-limits scsi1 iops=1234567890",
            "provision-disk-limits scsi1 iops=5, mbps=4",
            "provision-disk-limits scsi1 iops=5;id",
            "provision-disk-limits scsi1 iops=5\nid",
            "provision-disk-limits scsi1",
        ],
    )
    def test_rejected(self, sandbox, verb):
        r = _run(sandbox, verb)
        assert r.returncode == 1
        assert "invalid args" in r.stderr and r.stdout == ""

    def test_value_pattern_and_keys_equal_the_container_side(self):
        import re

        from genesis.guardian.provisioning import disk_limits

        text = GATEWAY.read_text()
        value = re.search(r"^\s*LIMIT_VALUE='([^']*)'$", text, re.M).group(1)
        keys = re.search(r"^\s*LIMIT_KEY='\(([^']*)\)'$", text, re.M).group(1)
        assert value == disk_limits.VALUE_RE
        assert set(keys.split("|")) == disk_limits.SETTABLE_KEYS

    @pytest.mark.parametrize(
        "limits",
        [
            "iops=1", "mbps=0.001", "iops_rd=999999999", "mbps_wr=123456789.125",
            "bps_max_length=60", "iops_rd=1,iops_wr=2,mbps_rd=3,mbps_wr=4",
        ],
    )
    def test_whatever_the_container_accepts_the_gateway_accepts(self, sandbox, limits):
        from genesis.guardian.provisioning import disk_limits

        disk_limits.parse_request(limits)  # accepted container-side
        r = _run(sandbox, f"provision-disk-limits virtio0 {limits}")
        assert r.returncode == 0, r.stderr

