"""install.sh: genesis-server and qdrant must be liveness-checked, not trusted.

Issue #2087. The standalone ``genesis-server`` block and the ``qdrant`` enable
block both carried the pattern the ``genesis-tmp-watchgod`` block was rewritten
to drop (see ``test_install_systemd_units.py``):

  1. ``enable`` was swallowed by ``|| true`` with nothing asking ``is-enabled``
     afterwards, so a unit that failed to enable but was already running from an
     earlier install reported success and would be gone after a reboot.
  2. (genesis-server) ``start`` exiting 0 says nothing about liveness. MEASURED
     on systemd 255, a ``Type=simple`` unit whose ``ExecStart`` cannot run parks
     in ``activating (auto-restart)`` and the start job still returns 0 — so
     "started" printed over a dead server.

The block is EXTRACTED from the shipped script and executed with a stubbed
``systemctl`` (and, for qdrant, ``curl``/``sleep``), so these tests exercise the
real control flow rather than a restatement of it. ``enable``/``enable --now``
and ``start`` are stubbed to return 0 in every case — that is the premise: the
exit code lies, and the block must consult ``is-enabled``/``is-active`` instead.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL = REPO_ROOT / "scripts" / "install.sh"


def _extract_service_block(unit: str) -> str:
    """Pull one ``if [ -f .../<unit>.service ]; then ... fi`` block verbatim.

    Non-greedy to the first column-0 ``fi`` — the block's own closing ``fi``;
    the nested ones are indented and cannot match. Fails loudly if the shape
    moves, so the test can never silently exercise nothing.
    """
    text = INSTALL.read_text()
    m = re.search(
        r'^(if \[ -f "\$SYSTEMD_USER_DIR/' + re.escape(unit) + r'\.service" \]; then\n.*?\nfi)\n',
        text,
        re.DOTALL | re.MULTILINE,
    )
    assert m, f"{unit} enable/start block not found in install.sh — extraction is stale"
    block = m.group(1)
    assert "setup_warn" in block, f"extracted {unit} block has no setup_warn — stale"
    return block


_SYSTEMCTL_STUB = r"""#!/bin/bash
# A systemctl that answers exactly what the scenario configures. reset-failed
# always succeeds; enable returns FAKE_ENABLE_RC (default 0). With START_MARKER
# set, `start` marks the unit up and is-active reads active only afterwards —
# modelling a unit that comes up when started separately from enablement.
verb=""
for a in "$@"; do
  case "$a" in
    --user|--quiet|--no-pager|-n|[0-9]*) continue;;
    reset-failed|enable|disable|daemon-reload|is-enabled|is-active|start|stop|status)
      verb="$a"; break;;
  esac
done
case "$verb" in
  is-enabled)
    printf '%s\n' "${FAKE_ENABLED_STATE:-disabled}"
    [ "${FAKE_ENABLED_STATE:-disabled}" = disabled ] && exit 1 || exit 0;;
  is-active)
    if [ -n "${START_MARKER:-}" ]; then
      [ -f "$START_MARKER" ] && exit 0 || exit "${FAKE_ACTIVE_RC:-0}"
    fi
    exit "${FAKE_ACTIVE_RC:-0}";;
  start)
    [ -n "${START_MARKER:-}" ] && : > "$START_MARKER"
    exit "${FAKE_START_RC:-0}";;
  enable) exit "${FAKE_ENABLE_RC:-0}";;
  status) echo "stub: inactive (dead)"; exit 0;;
  *) exit 0;;
esac
"""
_CURL_STUB = r"""#!/bin/bash
# /collections probe. With FAKE_CURL_READY_AFTER set, fail that many leading
# calls (the guard) then succeed — modelling a service that becomes reachable
# during the readiness loop. Otherwise return FAKE_CURL_RC on every call.
if [ -n "${FAKE_CURL_READY_AFTER:-}" ]; then
  n=0; [ -f "${CURL_COUNT_FILE:-/dev/null}" ] && n=$(cat "${CURL_COUNT_FILE}")
  n=$((n+1)); echo "$n" > "${CURL_COUNT_FILE:-/dev/null}"
  [ "$n" -gt "${FAKE_CURL_READY_AFTER}" ] && exit 0 || exit 22
fi
exit ${FAKE_CURL_RC:-0}
"""
_SLEEP_STUB = "#!/bin/bash\nexit 0\n"  # keep the 15x readiness loop instant


def _run(block: str, tmp_path: Path, **fake) -> subprocess.CompletedProcess:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    units = tmp_path / "units"
    units.mkdir()
    (units / "genesis-server.service").write_text("[Service]\n")
    (units / "qdrant.service").write_text("[Service]\n")
    (bindir / "systemctl").write_text(_SYSTEMCTL_STUB)
    (bindir / "curl").write_text(_CURL_STUB)
    (bindir / "sleep").write_text(_SLEEP_STUB)
    for f in bindir.iterdir():
        f.chmod(0o755)

    script = (
        "set -euo pipefail\n"
        "SETUP_WARNINGS=0\n"
        'SETUP_WARNING_LOG=""\n'
        'setup_warn() { SETUP_WARNINGS=1; SETUP_WARNING_LOG="$SETUP_WARNING_LOG $1"; }\n'
        f'SYSTEMD_USER_DIR="{units}"\n'
        f"{block}\n"
        'echo "RESULT_WARNINGS=$SETUP_WARNINGS"\n'
        'echo "RESULT_REASONS=$SETUP_WARNING_LOG"\n'
    )
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "QDRANT_URL": "http://localhost:6333",
    }
    env.update({k: str(v) for k, v in fake.items()})
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60
    )


def _reasons(result: subprocess.CompletedProcess) -> str:
    return result.stdout.split("RESULT_REASONS=", 1)[1]


# ── genesis-server (both defects) ─────────────────────────────────────────────


def test_genesis_server_clean_start_records_no_warning(tmp_path):
    """The other direction: a healthy unit must not warn, or the fix is noise."""
    r = _run(_extract_service_block("genesis-server"), tmp_path,
             FAKE_ENABLED_STATE="enabled", FAKE_ACTIVE_RC=0)
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=0" in r.stdout, r.stdout
    assert "enabled + started" in r.stdout, "the success path did not run"


def test_genesis_server_warns_when_start_exits_zero_but_unit_is_dead(tmp_path):
    """THE bug. enable --now returns 0 while is-active reports the unit down;
    the installer must warn and set the strict-mode flag with a named reason."""
    r = _run(_extract_service_block("genesis-server"), tmp_path,
             FAKE_ENABLED_STATE="enabled", FAKE_ACTIVE_RC=3)
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=1" in r.stdout, r.stdout
    assert "NOT running" in r.stdout
    assert "genesis-server" in _reasons(r), "the recorded reason must name the unit"


def test_genesis_server_warns_on_enabled_runtime(tmp_path):
    """The case a ``--quiet`` check passes silently. ``enabled-runtime`` lives
    under /run and is gone at reboot, yet is-enabled exits 0 for it — so only a
    literal-string compare catches it. Running-but-not-durable must warn."""
    r = _run(_extract_service_block("genesis-server"), tmp_path,
             FAKE_ENABLED_STATE="enabled-runtime", FAKE_ACTIVE_RC=0)
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=1" in r.stdout, r.stdout
    assert "not durably" in r.stdout
    assert "enabled-runtime" in _reasons(r), "the reason must surface the actual state"


def test_genesis_server_is_started_even_when_enablement_fails(tmp_path):
    """Enable and start must stay independent. `enable --now` starts a unit only
    when enablement succeeds (systemd v255), so on a rerun where the enable
    symlink can't be written the server would be left stopped. The installer must
    still start it (and warn that it isn't durably enabled), not just warn."""
    marker = tmp_path / "started"
    r = _run(_extract_service_block("genesis-server"), tmp_path,
             FAKE_ENABLED_STATE="disabled", FAKE_ENABLE_RC=1, FAKE_ACTIVE_RC=3,
             START_MARKER=str(marker))
    assert r.returncode == 0, r.stderr
    assert marker.exists(), "the server was not started after enablement failed"
    assert "RESULT_WARNINGS=1" in r.stdout, r.stdout
    assert "not durably" in r.stdout, "a started-but-not-durable server must warn on durability"


# ── qdrant (the enable gap + the unwarned failure paths) ──────────────────────


def test_qdrant_clean_enable_and_ready_records_no_warning(tmp_path):
    r = _run(_extract_service_block("qdrant"), tmp_path,
             FAKE_ENABLED_STATE="enabled", FAKE_CURL_RC=0)
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=0" in r.stdout, r.stdout
    assert "qdrant.service enabled" in r.stdout


def test_qdrant_warns_when_not_durably_enabled(tmp_path):
    """curl reports ready (so the start/readiness loop is skipped); only the
    is-enabled gate runs, and a non-durable enable must warn on its own."""
    r = _run(_extract_service_block("qdrant"), tmp_path,
             FAKE_ENABLED_STATE="disabled", FAKE_CURL_RC=0)
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=1" in r.stdout, r.stdout
    assert "not durably enabled" in r.stdout
    assert "qdrant" in _reasons(r)


def test_qdrant_warns_when_it_never_becomes_ready(tmp_path):
    """Both previously-unwarned failure paths: start fails AND the service never
    answers /collections. An unreachable hard dependency must not exit 0 under
    strict mode."""
    r = _run(_extract_service_block("qdrant"), tmp_path,
             FAKE_ENABLED_STATE="enabled", FAKE_CURL_RC=22, FAKE_START_RC=1)
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=1" in r.stdout, r.stdout
    assert "qdrant" in _reasons(r).lower()


def test_qdrant_does_not_warn_when_ready_after_a_failed_start(tmp_path):
    """A nonzero `start` is not a failure if /collections answers in the window.
    The readiness probe is the strict-mode gate; the start-failure line is
    informational only, so strict mode must stay clean here."""
    r = _run(_extract_service_block("qdrant"), tmp_path,
             FAKE_ENABLED_STATE="enabled", FAKE_START_RC=1,
             FAKE_CURL_READY_AFTER=1, CURL_COUNT_FILE=str(tmp_path / "curlcount"))
    assert r.returncode == 0, r.stderr
    assert "RESULT_WARNINGS=0" in r.stdout, r.stdout
    assert "could not start qdrant" in r.stdout, "the informational start-failure line should remain"


# ── text-level pins (mirror test_install_systemd_units.py's watchgod pin) ──────


def test_genesis_server_requires_the_literal_enabled_state_not_an_exit_code():
    """is-enabled's exit code is 0 for enabled-runtime too, so it is not proof
    of a durable enable. Pin the decision so a future edit cannot revert it."""
    body = INSTALL.read_text()
    assert "is-enabled --quiet genesis-server" not in body, (
        "the installer is back to reading is-enabled's EXIT CODE for genesis-server"
    )
    assert "_gs_state=$(systemctl --user is-enabled genesis-server.service" in body
    assert '[ "$_gs_state" = "enabled" ]' in body, (
        "the state must be compared to the literal 'enabled'"
    )


def test_qdrant_requires_the_literal_enabled_state_not_an_exit_code():
    body = INSTALL.read_text()
    assert "is-enabled --quiet qdrant" not in body, (
        "the installer is back to reading is-enabled's EXIT CODE for qdrant"
    )
    assert "_qdrant_state=$(systemctl --user is-enabled qdrant.service" in body
    assert '[ "$_qdrant_state" = "enabled" ]' in body


def test_qdrant_readiness_probes_are_time_bounded():
    """A /collections probe with no timeout hangs the installer if Qdrant accepts
    the socket but never answers. Every readiness probe must cap request time."""
    block = _extract_service_block("qdrant")
    probes = [ln.strip() for ln in block.splitlines()
              if "curl " in ln and "/collections" in ln and not ln.lstrip().startswith("#")]
    assert probes, "no /collections probes found in the qdrant block — extraction stale"
    for ln in probes:
        assert "--max-time" in ln, f"unbounded /collections probe: {ln}"
