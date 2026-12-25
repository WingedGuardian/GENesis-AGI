"""2a: backup.sh uploads to per-run DATED snapshot dirs on the NAS.

Instead of fixed filenames (overwritten every run), each backup uploads to
``Genesis/<host>/<UTC-stamp>/{data,qdrant,transcripts}/…`` — a consistent
point-in-time snapshot that restore.sh can later pick the latest of.
Transcripts are uploaded too (previously local-only).

Sandboxed (HOME + GENESIS_DIR → tmp). Real sqlite3/gpg/git; the smbclient stub
LOGS every ``-c`` command so we can assert the upload paths.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_BACKUP = Path(__file__).resolve().parents[2] / "scripts" / "backup.sh"
_STAMP_RE = re.compile(r"\d{8}T\d{6}Z")


def _make_stub(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


def _isolated_src(gd: Path) -> None:
    """GENESIS_DIR/src mirrors the repo's src by symlink, except an EMPTY identity
    directory of the sandbox's own: the identity section must never read the
    developer's per-install files (USER.md and the local layers) into test output."""
    real_src = _BACKUP.parents[1] / "src"
    (gd / "src" / "genesis").mkdir(parents=True)
    for child in real_src.iterdir():
        if child.name != "genesis":
            (gd / "src" / child.name).symlink_to(child)
    for child in (real_src / "genesis").iterdir():
        if child.name != "identity":
            (gd / "src" / "genesis" / child.name).symlink_to(child)
    (gd / "src" / "genesis" / "identity").mkdir()


@pytest.fixture
def backup_env(tmp_path):
    home = tmp_path / "home"
    gd = home / "genesis"
    (gd / "data").mkdir(parents=True)
    (gd / ".venv" / "bin").mkdir(parents=True)
    (gd / ".venv" / "bin" / "python").symlink_to(Path(sys.executable))
    _isolated_src(gd)
    (home / ".genesis").mkdir(parents=True)
    (home / ".gnupg").mkdir(mode=0o700)
    subprocess.run(
        ["sqlite3", str(gd / "data" / "genesis.db"), "CREATE TABLE t(x); INSERT INTO t VALUES(1);"],
        check=True,
        capture_output=True,
    )
    # A2a inputs: auto-memory (flat), a config overlay, and a secrets file — so the
    # off-site snapshot can include them alongside data/qdrant/transcripts.
    cc_id = str(gd).replace("/", "-")
    mem_dir = home / ".claude" / "projects" / cc_id / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "note.md").write_text("remembered\n")
    # A dotfile (e.g. a transient consolidate lock) — §4 stages it via `find`, so the
    # off-site upload must mirror it too (a shell glob would silently skip leading-dot names).
    (mem_dir / ".consolidate-lock").write_text("12345\n")
    (gd / "config").mkdir(parents=True)
    (gd / "config" / "sample.local.yaml").write_text("key: val\n")
    (gd / "secrets.env").write_text("FOO=bar\n")  # sourced by backup.sh; innocuous
    bare = tmp_path / "remote.git"
    _git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    seed = tmp_path / "seed"
    _git("-c", "init.defaultBranch=main", "clone", "-q", str(bare), str(seed), cwd=tmp_path)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=seed)
    _git("config", "user.email", "t@t.t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "README").write_text("seed\n")
    _git("add", "README", cwd=seed)
    _git("commit", "-qm", "init", cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)
    (home / "backups").mkdir(parents=True)
    _git("clone", "-q", str(bare), str(home / "backups" / "genesis-backups"), cwd=tmp_path)

    bind = tmp_path / "bin"
    bind.mkdir()
    smb_log = tmp_path / "smb_commands.log"
    # Log each invocation's initial directory alongside its command. The backend
    # uses -D for paths, keeping those paths out of smbclient's command parser.
    _make_stub(
        bind / "smbclient",
        "#!/usr/bin/env bash\n"
        'prev=""; directory=""; command=""\n'
        'for a in "$@"; do\n'
        '  [ "$prev" = "-D" ] && directory="$a"\n'
        '  [ "$prev" = "-c" ] && command="$a"\n'
        '  prev="$a"\n'
        "done\n"
        f'printf "%s\\t%s\\n" "$directory" "$command" >> "{smb_log}"\n'
        "exit 0\n",
    )
    # curl stub: SF3 existence probe answers 404 (collections genuinely absent
    # → benign skip; a bare connection failure now FAILS the backup);
    # everything else fails (no Telegram asserted here).
    _make_stub(
        bind / "curl",
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do [ "$a" = "-w" ] && { printf "404"; exit 0; }; done\n'
        "exit 1\n",
    )
    # systemctl stub: backup.sh and restore.sh call `systemctl --user` (restore stops
    # genesis-server before a SQLite restore). The real one, reached through an
    # inherited session bus, stopped a LIVE server on every run of the round-trip
    # test. Log every call and report every unit inactive.
    systemctl_log = tmp_path / "systemctl.log"
    _make_stub(
        bind / "systemctl",
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{systemctl_log}"\nexit 3\n',
    )
    return {
        "home": home,
        "gd": gd,
        "bind": bind,
        "smb_log": smb_log,
        "systemctl_log": systemctl_log,
        "tmp": tmp_path,
    }


# Never let a sandboxed script reach the real user manager.
_SESSION_BUS_VARS = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def _run(backup_env):
    env = dict(os.environ)
    env.pop("SECRETS_PATH", None)  # GENESIS_DIR names the secrets file, as on CI
    env.update(
        HOME=str(backup_env["home"]),
        GENESIS_DIR=str(backup_env["gd"]),
        GENESIS_BACKUP_PASSPHRASE="testpass",
        QDRANT_URL="http://127.0.0.1:1",
        GENESIS_BACKUP_NAS="//nas/share",
        GENESIS_BACKUP_NAS_USER="u",
        GENESIS_BACKUP_NAS_PASS="p",
        PATH=f"{backup_env['bind']}:{os.environ['PATH']}",
    )
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_FORUM_CHAT_ID", *_SESSION_BUS_VARS):
        env.pop(k, None)
    proc = subprocess.run(
        ["bash", str(_BACKUP)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    cmds = backup_env["smb_log"].read_text() if backup_env["smb_log"].exists() else ""
    return proc, cmds


def test_sqlite_uploaded_under_dated_snapshot_dir(backup_env):
    """genesis.sql.gpg is put into Genesis/<host>/<stamp>/data, not a fixed path."""
    proc, cmds = _run(backup_env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    put_sql = [ln for ln in cmds.splitlines() if "put" in ln and "genesis.sql.gpg" in ln]
    assert put_sql, f"no SQL upload command logged:\n{cmds}"
    # Assert the remote initial directory paired with this put, rather than
    # accepting the local source's 'data/' component as remote-path evidence.
    assert any(
        re.fullmatch(r"Genesis/[^/]+/\d{8}T\d{6}Z/data", ln.split("\t", 1)[0])
        and ln.split("\t", 1)[1] == 'put "data/genesis.sql.gpg" "genesis.sql.gpg"'
        for ln in put_sql
    ), f"SQL upload not under the dated remote data directory:\n{put_sql}"


def test_snapshot_dir_is_created(backup_env):
    """The dated snapshot dir (and its data/qdrant/transcripts subdirs) is mkdir'd."""
    proc, cmds = _run(backup_env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    mkdir_lines = [ln for ln in cmds.splitlines() if "mkdir" in ln]
    assert mkdir_lines, f"no mkdir commands logged:\n{cmds}"
    blob = "\n".join(mkdir_lines)
    assert _STAMP_RE.search(blob), f"no dated snapshot dir created:\n{blob}"
    # All three payload subdirs under the snapshot.
    for sub in ("data", "qdrant", "transcripts"):
        assert sub in blob, f"snapshot subdir '{sub}' not created:\n{blob}"


def _run_local(backup_env, offsite_root: Path, extra_env: dict | None = None):
    """Run backup.sh through the `local` Tier-2 backend (no smbclient stub)."""
    env = dict(os.environ)
    env.pop("SECRETS_PATH", None)  # GENESIS_DIR names the secrets file, as on CI
    env.update(
        HOME=str(backup_env["home"]),
        GENESIS_DIR=str(backup_env["gd"]),
        GENESIS_BACKUP_PASSPHRASE="testpass",
        QDRANT_URL="http://127.0.0.1:1",
        GENESIS_BACKUP_TIER2_BACKEND="local",
        GENESIS_BACKUP_LOCAL_PATH=str(offsite_root),
        PATH=f"{backup_env['bind']}:{os.environ['PATH']}",
    )
    for k in (
        "GENESIS_BACKUP_NAS",
        "GENESIS_BACKUP_NAS_USER",
        "GENESIS_BACKUP_NAS_PASS",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_FORUM_CHAT_ID",
        "GENESIS_BACKUP_EXTRA_DIRS",
        "GENESIS_BACKUP_EXTRA_EXCLUDES",
        *_SESSION_BUS_VARS,
    ):
        env.pop(k, None)
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(_BACKUP)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )


@pytest.mark.parametrize("failure", ["sqlite", "qdrant", "none", "capture", "mount", "alias"])
def test_guarded_verified_writer_captures_before_admission(backup_env, tmp_path, failure):
    home, gd = backup_env["home"], backup_env["gd"]
    project = home / ".claude/projects" / str(gd).replace("/", "-")
    (project / "during-outage.jsonl").write_text('{"type":"user"}\n')
    captures = home / "verified-captures"
    offsite = tmp_path / "offsite"
    if failure == "sqlite":
        (gd / "data/genesis.db").unlink()
    elif failure == "qdrant":
        _make_stub(backup_env["bind"] / "curl", "#!/bin/bash\nexit 1\n")
    elif failure == "capture":
        captures.mkdir(mode=0o700)
        (captures / ".capture-index.enc").write_bytes(b"unreadable retained index")
    elif failure == "mount":
        offsite.mkdir()
        _make_stub(
            backup_env["bind"] / "realpath",
            '#!/bin/bash\nif [[ "$1" != -msz && "${@: -1}" == "$GENESIS_BACKUP_LOCAL_PATH" ]]; then\n'
            '  test -f "$GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR/.capture-index.enc" || exit 1\n'
            '  touch "$HOME/mount-probed"\n  exit 124\nfi\nexec /usr/bin/realpath "$@"\n',
        )
    elif failure == "alias":
        offsite.symlink_to(captures)
    result = _run_local(
        backup_env,
        offsite,
        {
            "GENESIS_HOME": str(home / ".genesis"),
            "GENESIS_BACKUP_TIER2_BACKEND": (
                "local" if failure in ("mount", "alias") else "none"
            ),
            "GENESIS_BACKUP_TRANSCRIPT_POOL": "verified",
            "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(captures),
        },
    )
    assert not list(captures.glob(".writer.*"))
    status = json.loads((home / ".genesis/backup_status.json").read_text())
    assert not status["offsite_confirmed"]
    if failure == "capture":
        assert status["failure_stage"] == "transcript_capture" and not status["success"]
        assert status["tier1_pushed"]
        assert (captures / ".capture-index.enc").read_bytes() == b"unreadable retained index"
        return
    assert len(list(captures.glob("*.tar.gpg"))) == status["transcript_files"] == 1
    assert (captures / ".capture-index.enc").is_file()
    if failure == "sqlite":
        assert result.returncode != 0 and "SQLite source database not found" in result.stdout
    else:
        assert result.returncode == 0 and status["tier1_pushed"]
        assert status["success"] is (failure != "qdrant")
        if failure == "mount":
            assert (home / "mount-probed").is_file() and not list(offsite.iterdir())
            assert status["tier2_status"] == "partial"
        if failure == "alias":
            assert "resolved off-site root overlaps" in result.stdout
            assert status["tier2_status"] == "partial" and not (offsite / "Genesis").exists()
        if failure == "qdrant":
            assert status["failure_stage"] == "qdrant_probe"


@pytest.mark.parametrize("root", ["captures", "captures/subdir", ".", "other/../captures"])
def test_guarded_verified_writer_rejects_overlap_before_mount_access(backup_env, root):
    home = backup_env["home"]
    captures = home / "mounted/captures"
    _make_stub(
        backup_env["bind"] / "realpath",
        '#!/bin/bash\nif [[ "$1" != -msz && "${@: -1}" == "$HOME/mounted"* ]]; then\n'
        '  touch "$HOME/mount-probed"\n  exit 124\nfi\nexec /usr/bin/realpath "$@"\n',
    )
    result = _run_local(
        backup_env,
        home / "mounted" / root,
        {
            "GENESIS_HOME": str(home / ".genesis"),
            "GENESIS_BACKUP_TRANSCRIPT_POOL": "verified",
            "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(captures),
        },
    )
    assert result.returncode != 0 and "unsafe for backup collection" in result.stdout
    assert not (home / "mount-probed").exists() and not captures.exists()


def test_guarded_verified_writer_distinguishes_missing_from_unknown(tmp_path):
    (tmp_path / "missing-link").symlink_to("absent")
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "present").write_text("synthetic")
    (tmp_path / "valid-link").symlink_to("present")
    subprocess.run(
        [
            "bash", "-euc", r"""
source "$1"
log() { echo "$*"; }
_T2_POOL_MODE=verified
_T2_SOURCE_INCOMPLETE=false
_backup_source_available valid-link named
for missing in absent missing-link .; do
    rc=0
    _backup_source_available "$missing" named || rc=$?
    [ "$rc" = 3 ] && [ "$_T2_SOURCE_INCOMPLETE" = false ] || exit 1
done
if _backup_source_available loop named; then exit 1; fi
[ "$_T2_SOURCE_INCOMPLETE" = true ]
""",
            "named source fixture", str(_BACKUP.parent / "lib/backup_verified_pool.sh"),
        ],
        cwd=tmp_path, check=True,
    )


@pytest.mark.parametrize(
    "case",
    [
        "covered", "unrelated-gap", "unlisted", "alias", "missing", "excluded",
        "partial", "changed", "upload", "source",
    ],
)
def test_guarded_verified_writer_config_fallback(backup_env, tmp_path, case):
    home = backup_env["home"]
    real = home / "cfg-real"
    real.mkdir()
    (real / "ego.local.yaml").write_bytes(b"cadence: 2\n")
    (home / ".genesis/config").symlink_to(real, target_is_directory=True)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {
        "GENESIS_HOME": str(home / ".genesis"),
        "GENESIS_BACKUP_NAS_HOST": "writer-fixture",
        "GENESIS_BACKUP_TIER2_BACKEND": "local",
        "GENESIS_BACKUP_LOCAL_PATH": str(offsite),
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        "GENESIS_BACKUP_TRANSCRIPT_POOL": "verified",
        "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(home / "verified-captures"),
        "GENESIS_BACKUP_EXTRA_DIRS": "~/cfg-real",
    }
    subprocess.run(
        ["bash", str(_BACKUP.with_name("transcript_pool_migration.sh")), "commission"],
        env=env | {"HOME": str(home), "GENESIS_DIR": str(backup_env["gd"]), "PATH": os.environ["PATH"]},
        check=True, capture_output=True,
    )
    if case == "unrelated-gap":
        env["GENESIS_BACKUP_EXTRA_DIRS"] = f"{real}:~/missing"
    elif case == "unlisted":
        (home / "other").mkdir()
        env["GENESIS_BACKUP_EXTRA_DIRS"] = "~/other"
    elif case == "alias":
        env["GENESIS_BACKUP_EXTRA_DIRS"] = "~/.genesis/config"
    elif case == "missing":
        real.rename(home / "previous")
    elif case == "excluded":
        env["GENESIS_BACKUP_EXTRA_EXCLUDES"] = "cfg-real"
    elif case == "partial":
        (real / "outside").symlink_to(home / "elsewhere")
    elif case == "changed":
        _make_stub(backup_env["bind"] / "tar", f'#!/bin/bash\n{shutil.which("tar")} "$@" || exit $?\nexit 1\n')
    elif case == "upload":
        _fail_offsite_cp(backup_env, "extra")
    elif case == "source":
        overlays = backup_env["gd"] / "config"
        overlays.rename(home / "old-overlays")
        overlays.symlink_to(home / "old-overlays", target_is_directory=True)
    else:
        # An old flat copy from before the switch must stay out of the new date.
        retained = _repo(backup_env) / "user_config/ego.local.yaml.gpg"
        retained.parent.mkdir()
        retained.write_bytes(b"unreadable old copy")

    proc = _run_local(backup_env, offsite, env)
    status = _status(backup_env)
    assert proc.returncode == 0 and status["tier1_pushed"], proc.stdout + proc.stderr
    markers = list((offsite / "Genesis/writer-fixture").glob("*/COMPLETE"))
    if case not in {"covered", "unrelated-gap"}:
        assert not markers and not status["offsite_core_complete"], proc.stdout
        if case == "upload":
            assert status["extra_upload_failed"] == 1
        if case == "partial":
            assert status["extra_dirs_partial"] == 1
        if case in {"source", "changed", "unlisted"}:
            assert status["extra_dirs"] == 1
        return
    assert status["offsite_core_complete"] and len(markers) == 1, proc.stdout
    [marker] = markers
    [archive] = (marker.parent / "extra").glob("cfg-real-*.tar.gpg")
    assert f"extra {archive.name}" in marker.read_text().splitlines()
    assert not (marker.parent / "user_config/ego.local.yaml.gpg").exists()
    recovered = subprocess.run(
        ["tar", "-xOf", "-", "cfg-real/ego.local.yaml"], input=_gpg(home, "-d", str(archive)),
        check=True, capture_output=True,
    )
    assert recovered.stdout == b"cadence: 2\n"
    if case == "covered":
        assert status["offsite_confirmed"] and retained.read_bytes() == b"unreadable old copy"
    else:
        assert status["tier2_status"] == "partial" and "skipped missing" in marker.read_text()


def test_guarded_verified_writer_retains_conflicts_and_omits_retired_files(backup_env, tmp_path):
    home, gd = backup_env["home"], backup_env["gd"]
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_HOME": str(home / ".genesis"), "GENESIS_BACKUP_NAS_HOST": "writer-fixture"}
    source = home / ".claude/projects" / str(gd).replace("/", "-") / "session.jsonl"
    source.write_text('{"type":"user"}\n')
    settings = home / ".claude/settings.json"
    settings.write_text("{}")
    ssh = home / ".ssh"
    ssh.mkdir(mode=0o700)
    (ssh / "retired-fixture").write_text("retired")
    (ssh / "active-fixture").write_text("before")
    first = _run_local(backup_env, offsite, env)
    assert first.returncode == 0, first.stdout + first.stderr
    host = offsite / "Genesis/writer-fixture"
    [old_marker] = host.glob("*/COMPLETE")
    relative = "creds/claude_settings.json.gpg"
    old = old_marker.parent / relative
    original = old.read_bytes()
    retired = "creds/ssh/retired-fixture.gpg"
    retired_bytes = (old_marker.parent / retired).read_bytes()
    (ssh / "retired-fixture").unlink()
    (ssh / "active-fixture").write_text("after")
    settings.unlink()
    source.write_text(source.read_text() + '{"type":"assistant"}\n')
    captures = home / "verified-captures"
    env.update(
        GENESIS_BACKUP_TIER2_BACKEND="local",
        GENESIS_BACKUP_LOCAL_PATH=str(offsite),
        GENESIS_BACKUP_PASSPHRASE="testpass",
        GENESIS_BACKUP_TRANSCRIPT_POOL="verified",
        GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR=str(captures),
    )
    subprocess.run(
        ["bash", str(_BACKUP.with_name("transcript_pool_migration.sh")), "commission"],
        env=env | {"HOME": str(home), "GENESIS_DIR": str(gd), "PATH": os.environ["PATH"]},
        check=True, capture_output=True,
    )
    result = _run_local(backup_env, offsite, env)
    status = json.loads((home / ".genesis/backup_status.json").read_text())
    current = host / status["snapshot_id"]
    assert result.returncode == 0 and (current / "COMPLETE").is_file(), result.stdout + result.stderr
    assert status["tier1_pushed"] and status["tier2_status"] == "ok"
    assert not (current / relative).exists()
    assert f"omitted {relative}" in (current / "COMPLETE").read_text().splitlines()
    assert status["omitted_named_credentials"] == 1 and "omitting" in result.stdout
    assert not (current / retired).exists()
    assert (old_marker.parent / retired).read_bytes() == (_repo(backup_env) / retired).read_bytes() == retired_bytes
    assert _gpg(home, "-d", str(current / "creds/ssh/active-fixture.gpg")) == b"after"
    assert "omitted ssh 1" in (current / "COMPLETE").read_text().splitlines()
    assert "retired-fixture" not in (current / "COMPLETE").read_text() + result.stdout
    assert "omitting 1 retained SSH" in result.stdout
    assert old.read_bytes() == (home / "backups/genesis-backups" / relative).read_bytes() == original
    assert "--transcript-preference" in result.stderr
    assert (captures / "session.jsonl.gpg").is_file()
    assert len(list(captures.glob("*.tar.gpg"))) == 1

    # Rollback refreshes only the clone's flat capture. A retry must preserve
    # the conflicting working copy until the operator reconciles a new one.
    flat = captures / "session.jsonl.gpg"
    prior = flat.read_bytes()
    rollback = _run_local(backup_env, offsite, env | {"GENESIS_BACKUP_TRANSCRIPT_POOL": "flat"})
    rollback_status = json.loads((home / ".genesis/backup_status.json").read_text())
    assert rollback.returncode == 0 and rollback_status["tier2_status"] == "ok"
    refreshed = home / "backups/genesis-backups/transcripts" / flat.name
    rollback_copy = host / rollback_status["snapshot_id"] / "transcripts" / flat.name
    assert refreshed.read_bytes() == rollback_copy.read_bytes() != prior
    dates = set(host.glob("*/COMPLETE"))
    blocked = _run_local(backup_env, offsite, env)
    assert "retained flat capture differs" in blocked.stdout and flat.read_bytes() == prior
    assert set(host.glob("*/COMPLETE")) == dates
    before = {p.name: p.read_bytes() for p in captures.iterdir()}
    reconciled = shutil.copytree(captures, home / "reconciled")
    shutil.copy2(refreshed, reconciled / flat.name)
    ssh.rename(home / "previous-ssh")
    resumed = _run_local(
        backup_env, offsite, env | {"GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(reconciled)}
    )
    assert resumed.returncode == 0 and "--transcript-preference" not in resumed.stderr
    assert json.loads((home / ".genesis/backup_status.json").read_text())["tier2_status"] == "ok"
    assert dates < set(host.glob("*/COMPLETE"))
    [resumed_marker] = set(host.glob("*/COMPLETE")) - dates
    assert "omitted ssh 2" in resumed_marker.read_text().splitlines()
    assert not list((resumed_marker.parent / "creds/ssh").glob("*.gpg"))
    assert (_repo(backup_env) / retired).read_bytes() == retired_bytes
    assert before == {p.name: p.read_bytes() for p in captures.iterdir()}
    assert flat.read_bytes() == (old_marker.parent / "transcripts" / flat.name).read_bytes()


@pytest.mark.parametrize("alias", [True, False])
def test_guarded_verified_writer_flat_rollback_keeps_local_tiers(backup_env, tmp_path, alias):
    home = backup_env["home"]
    captures = home / "retained"
    captures.mkdir(mode=0o700)
    offsite = tmp_path / "drive"
    if alias:
        offsite.symlink_to(captures)
    else:
        offsite.mkdir()
        _make_stub(
            backup_env["bind"] / "realpath",
            '#!/bin/bash\nif [[ "$1" != -msz && "${@: -1}" == "$GENESIS_BACKUP_LOCAL_PATH" ]]; then\n'
            '  exit 124\nfi\nexec /usr/bin/realpath "$@"\n',
        )
    result = _run_local(
        backup_env, offsite,
        {
            "GENESIS_HOME": str(home / ".genesis"),
            "GENESIS_BACKUP_TRANSCRIPT_POOL": "flat",
            "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(captures),
        },
    )
    status = json.loads((home / ".genesis/backup_status.json").read_text())
    assert result.returncode == 0 and status["success"] and status["tier1_pushed"]
    assert status["tier2_status"] == "partial" and not list(offsite.iterdir())


def test_guarded_verified_writer_retries_smb_cleanup_after_git(backup_env, tmp_path):
    home = backup_env["home"]
    _make_stub(
        backup_env["bind"] / "mktemp",
        '#!/bin/bash\nif [ "$#" = 0 ]; then exec /usr/bin/mktemp "$HOME/smb.XXXXXXXX"; fi\n'
        'exec /usr/bin/mktemp "$@"\n',
    )
    _make_stub(
        backup_env["bind"] / "rm",
        '#!/bin/bash\nif [[ "${@: -1}" == "$HOME"/smb.* ]] && grep -q "^username=" "${@: -1}"; then\n'
        '  echo "${@: -1}" >> "$HOME/attempts"\n'
        '  if [ ! -e "$HOME/injected" ]; then touch "$HOME/injected"; exit 1; fi\n'
        'fi\nexec /usr/bin/rm "$@"\n',
    )
    result = _run_local(
        backup_env, tmp_path,
        {"GENESIS_HOME": str(home / ".genesis"), "GENESIS_BACKUP_TRANSCRIPT_POOL": "flat",
         "GENESIS_BACKUP_TIER2_BACKEND": "smb", "GENESIS_BACKUP_NAS": "//nas/share"},
    )
    attempts = (home / "attempts").read_text().splitlines()
    assert len(attempts) == 2 and attempts[0] == attempts[1] and not Path(attempts[0]).exists()
    assert "WARNING: could not remove temporary backend credentials" in result.stdout
    assert result.returncode == 0 and _status(backup_env)["tier1_pushed"]
    _git("cat-file", "-e", "HEAD:memory/note.md.gpg", cwd=tmp_path / "remote.git")


@pytest.mark.parametrize("failure", ["init", "mkdir", "receipt"])
def test_guarded_verified_writer_flat_failure_still_pushes(backup_env, tmp_path, failure):
    home = backup_env["home"]
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_HOME": str(home / ".genesis"), "GENESIS_BACKUP_TRANSCRIPT_POOL": "flat"}
    if failure == "init":
        env.update(GENESIS_BACKUP_TIER2_BACKEND="smb", GENESIS_BACKUP_NAS="//nas/share")
    if failure == "mkdir":
        _make_stub(
            backup_env["bind"] / "mkdir",
            '#!/bin/bash\nif [[ "${@: -1}" == "$GENESIS_BACKUP_LOCAL_PATH"/Genesis/*/*/data ]]; then\n'
            '  touch "$HOME/injected"\n  exit 124\nfi\nexec /usr/bin/mkdir "$@"\n',
        )
    else:
        # SMB credentials and the flat receipt are the two argument-free allocations.
        _make_stub(
            backup_env["bind"] / "mktemp",
            '#!/bin/bash\nif [ "$#" = 0 ] && [ ! -e "$HOME/injected" ]; then\n'
            '  touch "$HOME/injected"\n  exit 1\nfi\nexec /usr/bin/mktemp "$@"\n',
        )
    result = _run_local(backup_env, offsite, env)
    assert (home / "injected").exists()
    assert result.returncode == 0, result.stdout + result.stderr
    status = json.loads((home / ".genesis/backup_status.json").read_text())
    assert status["success"] and status["tier1_pushed"] and not status["offsite_confirmed"]
    assert status["tier2_status"] == "partial" and not list(offsite.rglob("COMPLETE"))
    _git("cat-file", "-e", "HEAD:memory/note.md.gpg", cwd=tmp_path / "remote.git")
    if failure == "init":
        assert not backup_env["smb_log"].exists()
    else:
        assert len(list(offsite.glob("Genesis/*/*"))) == 1


@pytest.mark.parametrize(("mode", "label"), [("flat", ".."), ("verified", "_historical")])
def test_guarded_verified_writer_invalid_host_is_not_configured(backup_env, tmp_path, mode, label):
    home = backup_env["home"]
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    project = home / ".claude/projects" / str(backup_env["gd"]).replace("/", "-")
    (project / "local.jsonl").write_text('{"type":"user"}\n')
    captures = home / "verified-captures"
    result = _run_local(
        backup_env,
        offsite,
        {
            "GENESIS_HOME": str(home / ".genesis"),
            "GENESIS_BACKUP_NAS_HOST": label,
            "GENESIS_BACKUP_TRANSCRIPT_POOL": mode,
            "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(captures) if mode == "verified" else "",
        },
    )
    status = json.loads((home / ".genesis/backup_status.json").read_text())
    assert result.returncode == 0 and status["success"] and status["tier1_pushed"]
    assert status["tier2_status"] == "not_configured" and not status["offsite_confirmed"]
    assert "WARNING: invalid backup host label" in result.stdout
    assert not status["snapshot_id"] and not list(offsite.iterdir())
    if mode == "verified":
        assert len(list(captures.glob("*.tar.gpg"))) == 1
    else:
        assert (home / "backups/genesis-backups/transcripts/local.jsonl.gpg").is_file()


def test_guarded_verified_writer_uses_commissioned_pool(backup_env, tmp_path):
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    home = backup_env["home"]
    clone = home / "backups/genesis-backups"
    clone.rename(tmp_path / "original-clone")
    empty_remote = tmp_path / "empty.git"
    _git("init", "-q", "--bare", "--initial-branch=main", str(empty_remote), cwd=tmp_path)
    _git("clone", "-q", str(empty_remote), str(clone), cwd=tmp_path)
    root = home / ".claude/projects"
    nested = root / "another-project/session/subagents/agent-test.jsonl"
    nested.parent.mkdir(parents=True)
    nested.write_text('{"type":"user","message":"synthetic"}\n')
    captures = home / "verified-captures"
    env = {
        "HOME": str(home),
        "GENESIS_DIR": str(backup_env["gd"]),
        "GENESIS_HOME": str(home / ".genesis"),
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        "GENESIS_BACKUP_NAS_HOST": "writer-fixture",
        "GENESIS_BACKUP_TIER2_BACKEND": "local",
        "GENESIS_BACKUP_LOCAL_PATH": str(offsite),
        "GENESIS_BACKUP_TRANSCRIPT_POOL": "verified",
        "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(captures),
        "PATH": os.environ["PATH"],
    }
    commissioned = subprocess.run(
        ["bash", str(_BACKUP.with_name("transcript_pool_migration.sh")), "commission"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    generation = commissioned.stdout.strip()
    _make_stub(
        backup_env["bind"] / "curl",
        "#!/bin/bash\n"
        'case "$*" in\n'
        '  *" -w "*episodic_memory) printf "200" ;;\n'
        '  *" -w "*knowledge_base) printf "404" ;;\n'
        '  *" -X POST "*episodic_memory/snapshots) '
        """printf '{"result":{"name":"fixture.snapshot"}}' ;;\n"""
        '  *episodic_memory/snapshots/fixture.snapshot*" -o "*) '
        'printf "synthetic snapshot" > "${@: -1}" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n",
    )
    result = _run_local(
        backup_env, offsite, env | {"PATH": f"{backup_env['bind']}:{os.environ['PATH']}"}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    host = offsite / "Genesis/writer-fixture"
    markers = list(host.glob("*/COMPLETE"))
    assert len(markers) == 1, result.stdout + result.stderr
    marker = markers[0]
    assert marker.read_text().splitlines()[:4] == [
        "genesis-snapshot 1",
        "transcript-pool 1",
        "transcript-pool-format 2",
        f"transcript-pool-generation {generation}",
    ]
    assert (marker.parent / "transcripts/manifest-v2.json.gpg").is_file()
    assert (marker.parent / "TRANSCRIPT_POOL").is_file()
    qdrant = marker.parent / "qdrant/episodic_memory.snapshot.gpg"
    assert _gpg(home, "-d", str(qdrant)) == b"synthetic snapshot"
    objects = host / "transcript-verified" / generation / "objects"
    [obj] = objects.glob("*.gpg")
    assert len(list(captures.glob("*.gpg"))) == 1
    status_path = home / ".genesis/backup_status.json"
    first_status = json.loads(status_path.read_text())
    assert first_status["tier2_status"] == "ok" and first_status["tier1_pushed"], (
        first_status,
        result.stdout,
        result.stderr,
    )
    tracked = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=empty_remote, text=True
    ).splitlines()
    assert "memory/note.md.gpg" in tracked
    assert "config_overrides/sample.local.yaml" in tracked
    assert not any(
        path.startswith(("data/", "transcripts/", "extra/", ".extra-manifest"))
        or path.endswith(".jsonl.gpg")
        for path in tracked
    )

    # An opted-in run cannot publish over this exact date or alter its bytes.
    clock = backup_env["bind"] / "date"
    _make_stub(
        clock,
        "#!/bin/bash\n"
        f'if [[ "$*" == "-u +%Y%m%dT%H%M%SZ" ]]; then echo {marker.parent.name}; '
        'else exec /usr/bin/date "$@"; fi\n',
    )
    marker_before = marker.read_bytes()
    sql = marker.parent / "data/genesis.sql.gpg"
    sql_before = sql.read_bytes()
    repeat_env = env | {"PATH": f"{backup_env['bind']}:{os.environ['PATH']}"}
    repeated = _run_local(backup_env, offsite, repeat_env)
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert "could not reserve its exact date" in repeated.stdout
    assert marker.read_bytes() == marker_before
    assert sql.read_bytes() == sql_before
    rollback = _run_local(
        backup_env,
        offsite,
        repeat_env
        | {
            "GENESIS_BACKUP_TRANSCRIPT_POOL": "flat",
            "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": "",
        },
    )
    assert rollback.returncode == 0, rollback.stdout + rollback.stderr
    assert "could not reserve its exact date" in rollback.stdout
    assert marker.read_bytes() == marker_before
    assert sql.read_bytes() == sql_before
    clock.unlink()

    # A corrupt object at the final name still appears in the listing.
    # The newer date must remain unconfirmed after reading its exact bytes.
    original = obj.read_bytes()
    damaged = bytes([original[0] ^ 1]) + original[1:]
    obj.write_bytes(damaged)
    _next_second()
    corrupt = _run_local(backup_env, offsite, repeat_env)
    assert corrupt.returncode == 0, corrupt.stdout + corrupt.stderr
    corrupt_status = json.loads(status_path.read_text())
    assert corrupt_status["tier2_status"] == "partial" and corrupt_status["tier1_pushed"]
    assert list(host.glob("*/COMPLETE")) == [marker]
    assert obj.read_bytes() == damaged

    # An occupied capture path inside Git is unsafe even before Tier 2.
    before = set(host.iterdir())
    unsafe_capture = clone / "private"
    unsafe_capture.mkdir()
    (unsafe_capture / "fixture.jsonl.gpg").write_bytes(b"test only")
    git_before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone)
    rejected = _run_local(
        backup_env,
        offsite,
        repeat_env
        | {
            "GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR": str(unsafe_capture),
        },
    )
    assert rejected.returncode == 1, rejected.stdout + rejected.stderr
    assert "capture directory is unsafe for backup collection" in rejected.stdout
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone) == git_before
    assert not subprocess.check_output(["git", "ls-files", "private"], cwd=clone)
    assert set(host.iterdir()) == before
    (unsafe_capture / "fixture.jsonl.gpg").unlink()
    unsafe_capture.rmdir()

    # A retained encrypted-looking memory file without a live source must
    # still be readable by this date's restore before the date can complete.
    obj.write_bytes(original)
    stale_memory = clone / "memory" / "vanished.md.gpg"
    # An unencrypted literal packet can exit zero under plain gpg --decrypt.
    # Apply the actual restore decoder before treating it as a usable backup.
    subprocess.run(
        ["gpg", "--no-options", "--batch", "--store", "--output", str(stale_memory)],
        env={"HOME": str(home), "PATH": os.environ["PATH"]},
        input=b"synthetic literal packet", capture_output=True, check=True,
    )
    stale_bytes = stale_memory.read_bytes()
    _next_second()
    unreadable = _run_local(backup_env, offsite, repeat_env)
    assert unreadable.returncode == 0, unreadable.stdout + unreadable.stderr
    assert "snapshot core ciphertext cannot be read" in unreadable.stdout
    unreadable_status = json.loads(status_path.read_text())
    assert unreadable_status["tier2_status"] == "partial" and unreadable_status["tier1_pushed"]
    assert list(host.glob("*/COMPLETE")) == [marker]
    assert stale_memory.read_bytes() == stale_bytes
    before = set(host.iterdir())

    # A reachable HTTP error is not equivalent to a confirmed missing Qdrant collection.
    _make_stub(backup_env["bind"] / "curl", '#!/bin/bash\nprintf "503"\n')
    unreachable = _run_local(backup_env, offsite, repeat_env)
    assert "off-site snapshot admission failed" in unreachable.stdout
    unreachable_status = json.loads(status_path.read_text())
    assert unreachable_status["tier2_status"] == "partial" and unreachable_status["tier1_pushed"]
    assert set(host.iterdir()) == before


def test_verified_writer_requires_exact_recovery_hierarchy():
    helper = _BACKUP.parent / "lib/backup_verified_pool.sh"
    result = subprocess.run(
        [
            "bash",
            "-euc",
            r"""
source "$1"
source "${1%/*}/payment_vault_backup.sh"
_backup_restore_can_select creds/ssh/config.gpg
for name in "$PAYMENT_VAULT_ARCHIVE" "$PAYMENT_VAULT_LAST_GOOD"; do
    _backup_restore_can_select "creds/$name"
    if _backup_restore_can_select "creds/ssh/$name"; then exit 1; fi
done
_T2_DIR=Genesis/fixture-host/20261221T000001Z
_T2_VERIFIED_PATHS=("$_T2_DIR/eval/golden/note.gpg")
eval_name=eval
golden_name=golden
backend_list_strict() {
    case "$1" in
        "$_T2_DIR") printf '%s\n' "$eval_name" ;;
        "$_T2_DIR/eval") printf '%s\n' "$golden_name" ;;
        "$_T2_DIR/eval/golden") printf '%s\n' note.gpg ;;
        *) return 1 ;;
    esac
}
_backup_verify_core_inventory
golden_name=GOLDEN
if _backup_verify_core_inventory; then exit 1; fi
golden_name=golden
eval_name=EVAL
if _backup_verify_core_inventory; then exit 1; fi
backend_list_dirs_strict() {
    case "$1" in
        Genesis) printf '%s\n' "${host_name:-fixture-host}" ;;
        Genesis/fixture-host) printf '%s\n' "${stamp:-20261221T000001Z}" ;;
        *) return 1 ;;
    esac
}
_backup_listing_has backend_list_dirs_strict Genesis/fixture-host
_backup_listing_has backend_list_dirs_strict "$_T2_DIR"
host_name=FIXTURE-HOST
if _backup_listing_has backend_list_dirs_strict Genesis/fixture-host; then exit 1; fi
stamp=20261221t000001z
if _backup_listing_has backend_list_dirs_strict "$_T2_DIR"; then exit 1; fi
""",
            "verified hierarchy fixture",
            str(helper),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_local_backend_writes_dated_snapshot_to_real_fs(backup_env, tmp_path):
    """End-to-end through the `local` backend (no stub): backup.sh writes a REAL
    dated snapshot tree to GENESIS_BACKUP_LOCAL_PATH with the encrypted SQL dump +
    a COMPLETE marker, and reports offsite_confirmed. Proves the Tier-2 abstraction
    is not smb-only — the `local` backend is the regression anchor for the whole
    backup path.
    """
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    # Exactly one host dir, one dated snapshot, COMPLETE-marked, with the SQL dump.
    host_dirs = list((offsite / "Genesis").iterdir())
    assert len(host_dirs) == 1, f"expected one host dir, got {[d.name for d in host_dirs]}"
    snaps = [d for d in host_dirs[0].iterdir() if _STAMP_RE.fullmatch(d.name)]
    assert len(snaps) == 1, f"expected one dated snapshot, got {[d.name for d in snaps]}"
    snap = snaps[0]
    assert (snap / "data" / "genesis.sql.gpg").is_file(), "SQL dump missing from local snapshot"
    assert (snap / "COMPLETE").is_file(), "COMPLETE marker not written for a full snapshot"

    status = json.loads((backup_env["home"] / ".genesis" / "backup_status.json").read_text())
    assert status["tier2_status"] == "ok", status
    assert status["offsite_confirmed"] is True, status


def test_a_live_transcript_backs_up_and_stale_partials_are_swept(backup_env, tmp_path):
    """#4391: encrypt_file writes a `.genesis-partial.<pid>.XXXXXX` partial beside
    its target and renames it on success. A run killed mid-encrypt leaves that
    partial behind: a later run sweeps it once its pid is gone, however young,
    keeps one whose pid is alive (a run under another GENESIS_HOME can share the
    repo), and git never commits one. A directory with a partial-like name, and a
    real file whose name merely contains `.partial.`, are neither swept nor
    ignored."""
    home = backup_env["home"]
    repo = home / "backups" / "genesis-backups"
    cc_dir = home / ".claude" / "projects" / str(backup_env["gd"]).replace("/", "-")
    (cc_dir / "session-a.jsonl").write_text('{"type":"user"}\n')
    (repo / "secrets").mkdir(exist_ok=True)
    (repo / "data").mkdir(exist_ok=True)
    dead = 4194301  # above any pid this test can observe alive (checked below)
    assert not Path(f"/proc/{dead}").exists(), "fixture: the 'dead' pid is alive"
    leftovers = [
        repo / "secrets" / f".genesis-partial.{dead}.Ab12Cd",  # written a moment ago
        repo / "data" / f".genesis.sql.gpg.partial.{dead}",  # the SQL dump's
    ]
    for leftover in leftovers:
        leftover.write_text("half-written")
    live = repo / "secrets" / f".genesis-partial.{os.getpid()}.Zz99Yy"
    live.write_text("another live run's partial")
    real = repo / "secrets" / ".notes.partial.2024.md.gpg"
    real.write_text("a real encrypted copy")
    # An encrypted copy of a source named like a partial: never swept or ignored.
    real_ns = repo / "secrets" / f".genesis-partial.{dead}.x.gpg"
    real_ns.write_text("a real encrypted copy")
    named_dir = repo / "secrets" / ".genesis-partial.archive"
    named_dir.mkdir()
    (named_dir / "kept.gpg").write_text("inside a partial-like directory")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    assert (repo / "transcripts" / "session-a.jsonl.gpg").is_file()
    assert "failed to encrypt" not in proc.stdout
    for leftover in leftovers:
        assert not leftover.exists(), f"{leftover.name} from a killed run was not swept"
    assert real.exists(), "a real file whose name contains .partial. was swept"
    assert live.exists(), "a live run's partial was swept"
    assert (named_dir / "kept.gpg").exists()
    lines = (repo / ".gitignore").read_text().splitlines()
    assert ".genesis-partial.*" in lines and "!.genesis-partial.*/" in lines
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert "secrets/.notes.partial.2024.md.gpg" in tracked
    assert "secrets/.genesis-partial.archive/kept.gpg" in tracked
    assert real_ns.exists() and f"secrets/{real_ns.name}" in tracked
    assert "!.genesis-partial.*.gpg" in lines
    assert not [t for t in tracked if "/.genesis-partial." in t and t.count("/") == 1 and not t.endswith(".gpg")], tracked


def test_local_backend_snapshot_includes_memory_config_secrets(backup_env, tmp_path):
    """A2a: the off-site snapshot must ALSO contain memory/, config_overrides/, and
    secrets/ (previously git-Tier-1 only), so the destination is a COMPLETE copy and a
    no-git fresh-box DR works. Real `local` backend, real fs."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    host_dirs = list((offsite / "Genesis").iterdir())
    assert len(host_dirs) == 1, f"expected one host dir, got {[d.name for d in host_dirs]}"
    snaps = [d for d in host_dirs[0].iterdir() if _STAMP_RE.fullmatch(d.name)]
    assert len(snaps) == 1, f"expected one dated snapshot, got {[d.name for d in snaps]}"
    snap = snaps[0]

    # memory: at least one flat .gpg under the snapshot's memory/.
    mem_gpgs = list((snap / "memory").glob("*.gpg")) if (snap / "memory").is_dir() else []
    assert mem_gpgs, f"no memory/*.gpg in the off-site snapshot: {[d.name for d in snap.iterdir()]}"
    # config_overrides: the overlay shipped as-is (plaintext, mirrors Tier-1).
    assert (snap / "config_overrides" / "sample.local.yaml").is_file(), (
        f"config overlay missing from off-site snapshot: {[d.name for d in snap.iterdir()]}"
    )
    # secrets: the encrypted secrets payload.
    assert (snap / "secrets" / "secrets.env.gpg").is_file(), (
        f"secrets payload missing from off-site snapshot: {[d.name for d in snap.iterdir()]}"
    )
    # COMPLETE still written (and only because all three landed too).
    assert (snap / "COMPLETE").is_file(), "COMPLETE marker not written"


def test_offsite_memory_includes_dotfiles(backup_env, tmp_path):
    """The off-site memory upload must include DOTFILES (e.g. .consolidate-lock.gpg) so the
    snapshot is a faithful mirror of Tier-1 (§4 stages dotfiles via `find`). A shell glob
    `memory/*.gpg` silently skips leading-dot names; the upload must enumerate like §4."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    host = next((offsite / "Genesis").iterdir())
    snaps = [d for d in host.iterdir() if _STAMP_RE.fullmatch(d.name)]
    assert len(snaps) == 1, [d.name for d in snaps]
    mem = snaps[0] / "memory"
    assert (mem / ".consolidate-lock.gpg").is_file(), (
        f"dotfile dropped from off-site memory mirror: {sorted(p.name for p in mem.iterdir())}"
    )
    assert (mem / "note.md.gpg").is_file()  # regular file still mirrored (no regression)


def test_large_temp_goes_to_dedicated_dir_not_inherited_tmpdir(backup_env, tmp_path):
    """The big SQLite .dump must be created in a dedicated dir (GENESIS_BACKUP_TMPDIR,
    default ~/tmp) — NOT the inherited TMPDIR, which in a CC session is the watchgod-
    policed ~/.genesis/cc-tmp 'oxygen' folder. Regression for the 2026-06-18 incident:
    a 269MB dump via bare `mktemp` filled cc-tmp and the watchgod killed CC sessions.
    The seeded `tmp_filesystem_limit` procedure already mandates ~/tmp for large temp."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    cctmp = tmp_path / "cc-tmp-sentinel"  # stand-in for the watchgod "oxygen" folder
    cctmp.mkdir()
    bigtmp = tmp_path / "dedicated-big-tmp"
    bigtmp.mkdir()
    env = dict(os.environ)
    env.pop("SECRETS_PATH", None)  # GENESIS_DIR names the secrets file, as on CI
    env.update(
        HOME=str(backup_env["home"]),
        GENESIS_DIR=str(backup_env["gd"]),
        GENESIS_BACKUP_PASSPHRASE="testpass",
        QDRANT_URL="http://127.0.0.1:1",
        GENESIS_BACKUP_TIER2_BACKEND="local",
        GENESIS_BACKUP_LOCAL_PATH=str(offsite),
        TMPDIR=str(cctmp),  # inherited — MUST NOT be used for the big dump
        GENESIS_BACKUP_TMPDIR=str(bigtmp),  # the dedicated dir the dump MUST use
        PATH=f"{backup_env['bind']}:{os.environ['PATH']}",
    )
    for k in (
        "GENESIS_BACKUP_NAS",
        "GENESIS_BACKUP_NAS_USER",
        "GENESIS_BACKUP_NAS_PASS",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_FORUM_CHAT_ID",
    ):
        env.pop(k, None)
    proc = subprocess.run(
        ["bash", str(_BACKUP)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    # The script announces where large temp goes; it must be the dedicated dir, not cc-tmp.
    assert f"big-temp dir: {bigtmp}" in proc.stdout, (
        f"backup did not route large temp to the dedicated dir (expected {bigtmp}):\n{proc.stdout}"
    )


# --------------------------------------------------------------------------- #
# Off-site transcript history
# --------------------------------------------------------------------------- #


def _seed_offsite_snapshot(host_dir: Path, stamp: str, *, complete: bool) -> None:
    snap = host_dir / stamp
    (snap / "data").mkdir(parents=True)
    (snap / "data" / "genesis.sql.gpg").write_text("x")
    (snap / "transcripts").mkdir()
    (snap / "transcripts" / "t.jsonl.gpg").write_text("x")
    if complete:
        (snap / "COMPLETE").write_text("")


def test_guarded_flat_backup_preserves_older_transcript_snapshots(backup_env, tmp_path):
    """A successful ordinary backup leaves historical transcript dates intact."""
    import hashlib
    from datetime import UTC, datetime, timedelta

    host = "_historical"
    offsite = tmp_path / "offsite"
    host_dir = offsite / "Genesis" / host
    day = datetime.now(UTC) - timedelta(days=15)
    flat, pooled, newer, incomplete = (
        day.replace(hour=hour).strftime("%Y%m%dT%H%M%SZ") for hour in (1, 2, 3, 4)
    )
    for stamp in (flat, pooled, newer, incomplete):
        _seed_offsite_snapshot(host_dir, stamp, complete=stamp != incomplete)

    home = backup_env["home"]
    flat_payload = host_dir / flat / "transcripts/t.jsonl.gpg"
    flat_bytes = _gpg(home, "--symmetric", data=b'{"type":"user","message":"older flat"}\n')
    flat_payload.write_bytes(flat_bytes)

    pool_dir = host_dir / "transcript-objects"
    pool_dir.mkdir()
    pool_bytes = _gpg(home, "--symmetric", data=b'{"type":"user","message":"older pooled"}\n')
    object_id = f"1-{hashlib.sha256(pool_bytes).hexdigest()}.gpg"
    object_path = pool_dir / object_id
    object_path.write_bytes(pool_bytes)
    manifest = host_dir / pooled / "transcripts/manifest-v1.json.gpg"
    inventory = {
        "version": 1,
        "snapshot": f"Genesis/{host}/{pooled}",
        "captures": [["t.jsonl.gpg", object_id, len(pool_bytes)]],
    }
    manifest_bytes = _gpg(home, "--symmetric", data=json.dumps(inventory).encode())
    manifest.write_bytes(manifest_bytes)
    (host_dir / pooled / "transcripts/t.jsonl.gpg").unlink()
    (host_dir / pooled / "COMPLETE").write_text("genesis-snapshot 1\ntranscript-pool 1\n")

    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_NAS_HOST": host})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert flat_payload.is_file(), "backup pruned the only copy of the older flat transcript"
    assert flat_payload.read_bytes() == flat_bytes
    assert manifest.read_bytes() == manifest_bytes
    assert object_path.read_bytes() == pool_bytes
    assert (host_dir / incomplete).is_dir()
    status = _status(backup_env)
    assert status["offsite_confirmed"] is True, status
    assert status["snapshot_count"] == 4 and status["pruned_count"] == 0, status
    assert (host_dir / status["snapshot_id"] / "COMPLETE").is_file()


# ── opt-in extra directories (GENESIS_BACKUP_EXTRA_DIRS) ──────────────────────


def _list_extra_archive(path: Path, home: Path) -> list[str]:
    """Decrypt an extra-dir archive and return its member names."""
    gpg = subprocess.run(
        ["gpg", "--batch", "--quiet", "--passphrase", "testpass", "-d", str(path)],
        env={**os.environ, "GNUPGHOME": str(home / ".gnupg")},
        check=True,
        capture_output=True,
    )
    tar = subprocess.run(["tar", "-tf", "-"], input=gpg.stdout, check=True, capture_output=True)
    return [m.rstrip("/") for m in tar.stdout.decode().splitlines()]


def _seed_extra_dir(home: Path) -> Path:
    d = home / "work" / "store"
    (d / "sub").mkdir(parents=True)
    (d / "a.parquet").write_bytes(b"PAR1-data")
    (d / "sub" / "b.txt").write_text("keep me\n")
    (d / ".venv" / "lib").mkdir(parents=True)  # rebuildable: excluded by default
    (d / ".venv" / "lib" / "big.so").write_bytes(b"x" * 64)
    (d / "sub" / "__pycache__").mkdir()
    (d / "sub" / "__pycache__" / "m.pyc").write_bytes(b"x")
    (d / "scratch").mkdir()
    (d / "scratch" / "tmp.bin").write_bytes(b"x")
    return d


def _repo(backup_env) -> Path:
    return backup_env["home"] / "backups" / "genesis-backups"


def test_extra_dirs_archived_encrypted_offsite_only_with_default_excludes(backup_env, tmp_path):
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(
        backup_env,
        offsite,
        {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store", "GENESIS_BACKUP_EXTRA_EXCLUDES": "scratch"},
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    archives = sorted((_repo(backup_env) / "extra").glob("*.tar.gpg"))
    assert len(archives) == 1, archives
    members = _list_extra_archive(archives[0], home)
    assert "work/store/a.parquet" in members and "work/store/sub/b.txt" in members
    assert not any(".venv" in m or "__pycache__" in m or "scratch" in m for m in members), members
    # No plaintext staging left behind, and never committed to the git (Tier-1) repo.
    assert not [
        p for p in (_repo(backup_env) / "extra").iterdir() if not p.name.endswith(".tar.gpg")
    ]
    ignored = (_repo(backup_env) / ".gitignore").read_text().splitlines()
    assert "extra/" in ignored and ".extra-manifest" in ignored, ignored
    tracked = subprocess.run(
        ["git", "ls-files", "extra"], cwd=_repo(backup_env), capture_output=True, text=True
    )
    assert tracked.stdout.strip() == ""
    # Off-site snapshot carries it.
    snap = next(
        d for d in next((offsite / "Genesis").iterdir()).iterdir() if _STAMP_RE.fullmatch(d.name)
    )
    assert (snap / "extra" / archives[0].name).is_file()
    status = json.loads((home / ".genesis" / "backup_status.json").read_text())
    assert status["extra_dirs"] == 1 and status["extra_dirs_skipped"] == 0, status


def test_extra_dirs_stream_into_encryption_without_a_plaintext_archive(backup_env, tmp_path):
    """The directory is archived to stdout straight into encryption: a plaintext tar
    on disk doubled the stage's writes (several GB per run on a large directory).
    A `tar` shim records where each archive is written; the result still lists."""
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    log = tmp_path / "tar-calls.log"
    real_tar = shutil.which("tar")
    _make_stub(
        backup_env["bind"] / "tar",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        f'exec {real_tar} "$@"\n',
    )
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    calls = [c for c in log.read_text().splitlines() if "--hard-dereference" in c]
    assert len(calls) == 1, calls
    assert " -cf - -- work/store" in calls[0], calls[0]
    archives = sorted((_repo(backup_env) / "extra").glob("*.tar.gpg"))
    assert len(archives) == 1, archives
    assert "work/store/sub/b.txt" in _list_extra_archive(archives[0], home)
    assert _status(backup_env)["extra_dirs"] == 1


@pytest.mark.parametrize(
    "where,said",
    [
        # Early: the stream breaks at once, so the check fails as well.
        ("40", "restore could not use the archive"),
        # The last byte: it lies in the integrity code after all the data, so the
        # check reads every member and passes; only the decrypt's authentication,
        # at the very end, can stop the archive shipping. (A byte a little earlier
        # can land in the compressed data, whose size varies with the members'
        # mtimes, and then the check fails first.)
        ('$(( $(stat -c %s "$out") - 1 ))', "the encrypted archive did not read back"),
    ],
    ids=["early", "at-the-end"],
)
def test_extra_archive_that_does_not_read_back_is_not_shipped(backup_env, tmp_path, where, said):
    """The check decrypts the encrypted archive that would ship. A damaged one (a
    `gpg` shim flips a byte in the extra archive it encrypts) fails authentication
    and is skipped, never moved into place or uploaded."""
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    real_gpg = shutil.which("gpg")
    _make_stub(
        backup_env["bind"] / "gpg",
        "#!/usr/bin/env bash\n"
        'out=""; prev=""\n'
        'for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done\n'
        f'{real_gpg} "$@"; rc=$?\n'
        'case "$out" in */extra/.* | extra/.*)\n'
        # Flip every bit of the chosen byte, so it changes whatever its value.
        f'    pos={where}; b=$(od -An -tu1 -j "$pos" -N1 "$out" | tr -d " ")\n'
        '    printf "\\\\x$(printf %02x $(( b ^ 255 )))"'
        ' | dd of="$out" bs=1 seek="$pos" conv=notrunc status=none ;;\n'
        "esac\n"
        'exit "$rc"\n',
    )
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    shipped = list((_repo(backup_env) / "extra").iterdir())
    assert not shipped, shipped
    assert said in proc.stdout, proc.stdout[-2000:]
    status = _status(backup_env)
    assert status["extra_dirs"] == 0 and status["extra_dirs_skipped"] == 1, status
    assert status["tier2_status"] == "partial", status


def test_extra_upload_failure_keeps_complete_but_marks_offsite_unconfirmed(backup_env, tmp_path):
    """Codex P1 on PR #2853: an extra archive that fails to upload must not leave the
    off-site copy reported as confirmed, and must not withhold COMPLETE either
    (restore would then skip the core data too). A `cp` shim on PATH fails only the
    uploads into an off-site extra/ dir; every other copy runs the real cp."""
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    shim = backup_env["bind"] / "cp"
    real_cp = shutil.which("cp")
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do case "$a" in */Genesis/*/extra/*) exit 1 ;; esac; done\n'
        f'exec {real_cp} "$@"\n'
    )
    shim.chmod(0o755)
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    snap = next(
        d for d in next((offsite / "Genesis").iterdir()).iterdir() if _STAMP_RE.fullmatch(d.name)
    )
    assert (snap / "COMPLETE").is_file(), "core snapshot must stay restorable"
    assert not list(snap.glob("extra/*.tar.gpg")), "the shim should have failed every extra upload"
    status = json.loads((home / ".genesis" / "backup_status.json").read_text())
    assert status["extra_upload_failed"] == 1, status
    assert status["tier2_status"] == "partial", status
    assert status["offsite_confirmed"] is False, status
    assert "extra dirs are incomplete (0 not archived, 0 partial, 1 not uploaded)" in proc.stdout, proc.stdout[
        -1500:
    ]
    # Codex round 3: the failed upload is named in COMPLETE, so restore reports the gap.
    lines = (snap / "COMPLETE").read_text().splitlines()
    assert any(ln.startswith("skipped ") and ln.endswith("(upload failed)") for ln in lines), lines


def _next_second() -> None:
    """Snapshot stamps have one-second resolution; two runs inside one second share a
    snapshot dir. Real runs are hours apart; tests that compare two runs wait."""
    time.sleep(1.1)


def _snaps(offsite: Path) -> list[Path]:
    """Dated off-site snapshot dirs, oldest first."""
    host = next((offsite / "Genesis").iterdir())
    return sorted(d for d in host.iterdir() if _STAMP_RE.fullmatch(d.name))


def test_extra_dirs_unsetting_the_variable_carries_nothing_forward(backup_env, tmp_path):
    """Fresh only: unsetting the variable means the next snapshot holds no extra
    archive, and the log says so. Older snapshots keep their archives."""
    _seed_extra_dir(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"}
    assert _run_local(backup_env, offsite, env).returncode == 0
    _next_second()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert not list((_repo(backup_env) / "extra").glob("*.tar.gpg"))
    assert "are not carried forward" in proc.stdout, proc.stdout[-1500:]
    assert not list(_snaps(offsite)[-1].glob("extra/*.tar.gpg"))


def test_extra_dirs_unset_is_a_noop(backup_env, tmp_path):
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert (
        not list((_repo(backup_env) / "extra").glob("*.gpg"))
        if (_repo(backup_env) / "extra").exists()
        else True
    )
    status = json.loads((backup_env["home"] / ".genesis" / "backup_status.json").read_text())
    assert status["extra_dirs"] == 0 and status["extra_dirs_skipped"] == 0, status


@pytest.mark.parametrize("entry", ["/etc", "~", "~/does/not/exist", "~/work/../../outside"])
def test_extra_dirs_refuses_outside_home_missing_or_home_itself(backup_env, tmp_path, entry):
    (backup_env["home"] / "work").mkdir(exist_ok=True)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": entry})
    assert proc.returncode == 0, (
        f"{proc.stdout}\n{proc.stderr}"
    )  # a bad entry never fails the backup
    assert "extra dir skipped" in proc.stdout, proc.stdout
    assert not list((_repo(backup_env) / "extra").glob("*.gpg"))
    status = json.loads((backup_env["home"] / ".genesis" / "backup_status.json").read_text())
    assert status["extra_dirs"] == 0 and status["extra_dirs_skipped"] == 1, status


def test_extra_missing_dir_is_absent_from_the_snapshot_and_marks_it_partial(backup_env, tmp_path):
    """Fresh only: a listed directory that is missing this run is not in this
    snapshot (no old archive under a new date), and the off-site copy is partial."""
    home = backup_env["home"]
    d = _seed_extra_dir(home)
    other = home / "work" / "other"
    other.mkdir()
    (other / "f").write_text("x")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store:~/work/other"}
    assert _run_local(backup_env, offsite, env).returncode == 0
    d.rename(home / "work" / "store.moved")
    _next_second()
    proc = _run_local(backup_env, offsite, env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    names = [p.name for p in (_repo(backup_env) / "extra").glob("*.tar.gpg")]
    assert len(names) == 1 and "other" in names[0], names
    assert "missing; not in this snapshot" in proc.stdout
    last = _snaps(offsite)[-1]
    assert [p.name for p in last.glob("extra/*.tar.gpg")] == names
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] == 1 and status["tier2_status"] == "partial", status
    snapshots = _snaps(offsite)
    assert len(snapshots) == 2
    assert len(list(snapshots[0].glob("extra/*.tar.gpg"))) == 2
    assert all((snapshot / "COMPLETE").is_file() for snapshot in snapshots)
    assert status["snapshot_count"] == 2 and status["pruned_count"] == 0, status


def test_extra_complete_marker_lists_the_uploaded_archives(backup_env, tmp_path):
    """restore.sh reads the COMPLETE marker to know which extras the snapshot holds."""
    _seed_extra_dir(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert (
        _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"}).returncode
        == 0
    )
    last = _snaps(offsite)[-1]
    lines = (last / "COMPLETE").read_text().splitlines()
    (archive,) = last.glob("extra/*.tar.gpg")
    assert lines == ["genesis-snapshot 1", f"extra {archive.name}"], lines


_RESTORE = _BACKUP.parent / "restore.sh"


def test_extra_round_trip_real_backup_into_real_restore_keeps_links(backup_env, tmp_path):
    """Producer -> consumer: what backup.sh writes, restore.sh must restore, incl. an
    in-tree relative symlink and a hard link (deep-review B1)."""
    home = backup_env["home"]
    d = home / "work" / "tool"
    (d / "snap1").mkdir(parents=True)
    (d / "snap1" / "v.parquet").write_bytes(b"PAR1-v")
    (d / "current").symlink_to("snap1")
    (d / "a.txt").write_text("alpha\n")
    os.link(d / "a.txt", d / "a-hardlink.txt")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/tool"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    fresh = tmp_path / "fresh"
    (fresh / "genesis" / "data").mkdir(parents=True)
    (fresh / ".genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    env = {
        # GENESIS_DIR names the secrets file, as on CI: SECRETS_PATH is dropped too.
        **{
            k: v
            for k, v in os.environ.items()
            if k not in (*_SESSION_BUS_VARS, "SECRETS_PATH")
        },
        "HOME": str(fresh),
        "GENESIS_DIR": str(fresh / "genesis"),
        "GENESIS_BACKUP_TMPDIR": str(fresh / "tmp"),
        "GENESIS_BACKUP_TIER2_BACKEND": "none",
        "QDRANT_URL": "http://127.0.0.1:1",
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        # This freshly created fixture is offline, not the installed DB.
        "GENESIS_RESTORE_HOLDER_SCAN": "none",
        "GNUPGHOME": str(fresh / ".gnupg"),
        "PATH": f"{backup_env['bind']}:{os.environ['PATH']}",
    }
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(_repo(backup_env)), "--force"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "extra archive refused" not in r.stdout, r.stdout
    t = fresh / "work" / "tool"
    assert (t / "a.txt").exists(), r.stdout[-3000:]
    assert (t / "a.txt").read_text() == "alpha\n" and (
        t / "a-hardlink.txt"
    ).read_text() == "alpha\n"
    assert (t / "current").is_symlink() and os.readlink(t / "current") == "snap1"
    assert (t / "current" / "v.parquet").read_bytes() == b"PAR1-v"
    status = json.loads((fresh / ".genesis" / "restore_status.json").read_text())
    assert status["extra_restored"] == 1, status
    # The SQLite section's server quiesce went through the stub, never the real unit.
    calls = backup_env["systemctl_log"].read_text()
    assert "is-active --quiet genesis-server" in calls, calls
    assert "stop genesis-server" not in calls, calls


def test_extra_dirs_symlinked_home_still_archives(backup_env, tmp_path):
    """A symlinked $HOME must not reject every entry (deep-review S1)."""
    _seed_extra_dir(backup_env["home"])
    link_home = tmp_path / "homelink"
    link_home.symlink_to(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(
        backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store", "HOME": str(link_home)}
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    status = json.loads((backup_env["home"] / ".genesis" / "backup_status.json").read_text())
    assert status["extra_dirs"] == 1 and status["extra_dirs_skipped"] == 0, (
        status,
        proc.stdout[-1500:],
    )


@pytest.mark.parametrize(
    "entry,reason",
    [
        ("work/store", "must be an absolute path"),  # relative: would resolve against the repo
        ("~/backups", "the backup's own output"),  # contains the backups repo
        ("~/backups/genesis-backups/memory", "the backup's own output"),  # inside it
        ("~/offsite-local", "the backup's own output"),  # contains a local off-site root
        ("~/work/link", "runs through, a symlink"),  # list the real directory instead
        (":", "the list has no entries"),
        ("~/work/venv", "excluded name"),  # would archive nothing
        # restore swaps an extra directory as a unit; these overlap core restore paths
        ("~/.genesis", "which the core backup restores"),  # contains ~/.genesis/eval
        ("~/genesis/data", "which the core backup restores"),  # inside GENESIS_DIR
    ],
)
def test_extra_dirs_refuses_risky_entries_with_a_reason(backup_env, tmp_path, entry, reason):
    home = backup_env["home"]
    _seed_extra_dir(home)
    (home / "work" / "venv").mkdir(parents=True, exist_ok=True)
    (home / "work" / "venv" / "f").write_text("x")
    (home / "work" / "link").symlink_to(home / "work" / "store")
    offsite = home / "offsite-local" / "root"  # a local off-site root under $HOME
    offsite.mkdir(parents=True)
    proc = _run_local(
        backup_env,
        offsite,
        {"GENESIS_BACKUP_EXTRA_DIRS": entry, "GENESIS_BACKUP_EXTRA_EXCLUDES": "venv"},
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "extra dir skipped" in proc.stdout and reason in proc.stdout, proc.stdout[-1500:]
    assert not list((_repo(backup_env) / "extra").glob("*.gpg"))


def _status(backup_env) -> dict:
    return json.loads((backup_env["home"] / ".genesis" / "backup_status.json").read_text())


def test_extra_core_inspection_failure_withholds_optional_archive(backup_env, tmp_path):
    home = backup_env["home"]
    _seed_extra_dir(home)
    native = shutil.which("realpath")
    assert native
    _make_stub(backup_env["bind"] / "realpath",
               '#!/usr/bin/env bash\n'
               'for arg in "$@"; do\n'
               '  if [ "$arg" = "$HOME/.genesis/shared" ]; then exit 2; fi\n'
               'done\n'
               f'exec "{native}" "$@"\n')
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "separation could not be established" in proc.stdout
    assert not list((_repo(backup_env) / "extra").glob("*.tar.gpg"))
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] == 1
    assert status["tier2_status"] == "partial"
    assert status["offsite_core_complete"] is True
    assert status["extras_complete"] is False


@pytest.mark.parametrize(
    "value,archived",
    [
        ("work/store", 0),  # every entry invalid
        ("~/work/store:work/typo", 1),  # one valid, one invalid
        ("~/work/store: ~/work/other", 1),  # a stray space makes the second entry relative
    ],
)
def test_extra_invalid_entry_is_skipped_and_marks_the_snapshot_partial(
    backup_env, tmp_path, value, archived
):
    """An invalid entry never stops a valid one being archived, and it is never
    silent: the off-site copy is partial."""
    home = backup_env["home"]
    _seed_extra_dir(home)
    (home / "work" / "other").mkdir()
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": value})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert len(list((_repo(backup_env) / "extra").glob("*.tar.gpg"))) == archived
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] >= 1 and status["tier2_status"] == "partial", status
    assert status["offsite_confirmed"] is False, status


def test_extra_list_with_a_newline_archives_and_removes_nothing(backup_env, tmp_path):
    """`IFS=: read` stops at a newline, which would silently drop later entries."""
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store\n~/work/x"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "the list contains a newline" in proc.stdout
    assert not list((_repo(backup_env) / "extra").glob("*.tar.gpg"))
    assert _status(backup_env)["tier2_status"] == "partial"


def test_extra_tar_failure_marks_the_offsite_copy_partial(backup_env, tmp_path):
    """Review S2: a directory tar cannot read (exit 2) is not archived, and that now
    reaches the signal people read (tier2_status), not just a log line."""
    home = backup_env["home"]
    d = _seed_extra_dir(home)
    (d / "secret.bin").write_bytes(b"x")
    (d / "secret.bin").chmod(0)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    try:
        proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    finally:
        (d / "secret.bin").chmod(0o600)
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "tar failed" in proc.stdout, proc.stdout[-1500:]
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] == 1 and status["extra_dirs"] == 0, status
    assert status["tier2_status"] == "partial" and status["offsite_confirmed"] is False, status


def test_extra_exclude_matching_the_root_is_refused_not_archived_empty(backup_env, tmp_path):
    """Review S3: tar excludes are wildcards; one matching the directory itself gives an
    archive without it, with rc 0. It is refused (partial) and never uploaded."""
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"}
    assert _run_local(backup_env, offsite, env).returncode == 0
    _next_second()
    proc = _run_local(backup_env, offsite, {**env, "GENESIS_BACKUP_EXTRA_EXCLUDES": "st*"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "does an exclude pattern match the directory itself" in proc.stdout, proc.stdout[-1500:]
    assert not list(_snaps(offsite)[-1].glob("extra/*.tar.gpg"))
    assert _status(backup_env)["tier2_status"] == "partial"


def test_extra_nested_entries_are_refused(backup_env, tmp_path):
    home = backup_env["home"]
    _seed_extra_dir(home)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work:~/work/store"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "another listed entry" in proc.stdout, proc.stdout[-1500:]
    assert len(list((_repo(backup_env) / "extra").glob("*.tar.gpg"))) == 1


def test_extra_entry_overlapping_a_relocated_override_store_is_refused(backup_env, tmp_path):
    """Codex round 2: the merge-gate override store can be relocated
    (GENESIS_MERGE_OVERRIDE_DIR); an entry overlapping the configured store is refused
    like one overlapping the default, so restore never swaps the live audit trail out."""
    home = backup_env["home"]
    store = home / "audit-custom"
    store.mkdir()
    (store / "x.jsonl").write_text("{}\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(
        backup_env,
        offsite,
        {"GENESIS_BACKUP_EXTRA_DIRS": "~/audit-custom", "GENESIS_MERGE_OVERRIDE_DIR": str(store)},
    )
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "which the core backup restores" in proc.stdout, proc.stdout[-1500:]
    assert not list((_repo(backup_env) / "extra").glob("*.tar.gpg"))


def _fail_offsite_cp(backup_env, part: str) -> None:
    """A `cp` shim on PATH failing only uploads into the off-site <part>/ dir."""
    shim = backup_env["bind"] / "cp"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'for a in "$@"; do case "$a" in */Genesis/*/{part}/*) exit 1 ;; esac; done\n'
        f'exec {shutil.which("cp")} "$@"\n'
    )
    shim.chmod(0o755)


_TELEGRAM = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_FORUM_CHAT_ID": "c"}
_ALERTED = "Telegram alert failed to send"  # the curl stub fails, so every alert logs this


def test_an_extras_gap_never_silences_a_later_real_offsite_failure(backup_env, tmp_path):
    """Audit S1: the core copy and the extras are deduplicated separately. Run 1 has
    only an extras gap (alerts once); run 2 keeps that gap AND fails the core upload,
    which must alert even though offsite_confirmed was already false."""
    home = backup_env["home"]
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/missing", **_TELEGRAM}
    first = _run_local(backup_env, offsite, env)
    assert first.returncode == 0, first.stdout[-1500:]
    assert _ALERTED in first.stdout, first.stdout[-1500:]
    s1 = _status(backup_env)
    assert s1["offsite_core_complete"] is True and s1["extras_complete"] is False, s1
    _next_second()
    third = _run_local(backup_env, offsite, env)  # same extras gap: deduplicated
    assert _ALERTED not in third.stdout, third.stdout[-1500:]
    _next_second()
    _fail_offsite_cp(backup_env, "data")
    proc = _run_local(backup_env, offsite, env)
    s2 = _status(backup_env)
    assert s2["offsite_core_complete"] is False, s2
    assert _ALERTED in proc.stdout, (
        f"the real off-site failure was silenced:\n{proc.stdout[-1500:]}"
    )
    assert home.exists()


def test_extra_dir_names_tar_would_escape_are_archived(backup_env, tmp_path):
    """Audit S2: the archive check uses restore's own reader, never `tar -t` output,
    which escapes backslashes and (under a C locale) non-ASCII names."""
    home = backup_env["home"]
    d = home / "work" / "café\\x"
    d.mkdir(parents=True)
    (d / "f.txt").write_text("x")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(
        backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": f"{d}", "LC_ALL": "C", "LANG": "C"}
    )
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert len(list((_repo(backup_env) / "extra").glob("*.tar.gpg"))) == 1, proc.stdout[-1500:]
    assert _status(backup_env)["extra_dirs_skipped"] == 0


def test_complete_marker_records_skipped_entries(backup_env, tmp_path):
    """Audit S3: a listed directory the run could not back up is named in COMPLETE,
    so restore can say the snapshot does not hold it."""
    _seed_extra_dir(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store:~/work/missing"}
    assert _run_local(backup_env, offsite, env).returncode == 0
    lines = (_snaps(offsite)[-1] / "COMPLETE").read_text().splitlines()
    assert lines[0] == "genesis-snapshot 1"
    assert "skipped work/missing" in lines, lines
    assert sum(1 for ln in lines if ln.startswith("extra ")) == 1, lines


def test_an_extras_gap_first_seen_during_a_core_outage_is_announced_after_it(backup_env, tmp_path):
    """Verification review: during a core outage only the core alert is sent, so an
    extras gap that started then must still be announced once the core recovers."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/missing", **_TELEGRAM}
    _fail_offsite_cp(backup_env, "data")
    first = _run_local(backup_env, offsite, env)
    assert _status(backup_env)["offsite_core_complete"] is False
    assert _ALERTED in first.stdout
    (backup_env["bind"] / "cp").unlink()
    _next_second()
    proc = _run_local(backup_env, offsite, env)
    s = _status(backup_env)
    assert s["offsite_core_complete"] is True and s["extras_complete"] is False, s
    assert _ALERTED in proc.stdout, f"the extras gap was never announced:\n{proc.stdout[-1500:]}"


def _shim(backup_env, name: str, fail_when: str, message: str = "") -> None:
    """A PATH shim for `name` that exits 3 (printing `message` to stderr) when its
    arguments contain `fail_when`, and runs the real command otherwise."""
    real = shutil.which(name)
    shim = backup_env["bind"] / name
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'case "$*" in *"{fail_when}"*) echo "{message}" >&2; exit 3 ;; esac\n'
        f'exec {real} "$@"\n'
    )
    shim.chmod(0o755)


def test_extra_skipped_when_this_python_could_not_restore_it(backup_env, tmp_path):
    """Codex round 4 P1: the restore helper refuses a Python without the 2025 tarfile
    fixes, so backup checks first and reports it as a partial backup, instead of
    writing archives a disaster recovery on this Python could not extract."""
    _seed_extra_dir(backup_env["home"])
    _shim(backup_env, "python3", "extra_restore.py check", "old tarfile")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "a restore could not extract it: old tarfile" in proc.stdout, proc.stdout[-1500:]
    assert not list((_repo(backup_env) / "extra").glob("*.tar.gpg"))
    assert _status(backup_env)["tier2_status"] == "partial"


def test_extra_temp_failure_skips_the_directory_not_the_backup(backup_env, tmp_path):
    """Codex round 4: a temp file that cannot be created (full temp filesystem) skips
    that extra directory; the core backup still completes."""
    _seed_extra_dir(backup_env["home"])
    _shim(backup_env, "mktemp", "extra.XXXXXX")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "cannot create a temp file" in proc.stdout, proc.stdout[-1500:]
    s = _status(backup_env)
    assert s["success"] is True and s["offsite_core_complete"] is True, s
    assert s["tier2_status"] == "partial", s


def test_an_inactive_local_offsite_path_does_not_refuse_entries(backup_env, tmp_path):
    """Codex round 4: GENESIS_BACKUP_LOCAL_PATH counts as backup output only when the
    local backend is the one in use."""
    home = backup_env["home"]
    d = home / "offsite-local"
    (d / "root").mkdir(parents=True)
    (d / "f.txt").write_text("x")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(
        backup_env,
        offsite,
        {
            "GENESIS_BACKUP_EXTRA_DIRS": "~/offsite-local",
            "GENESIS_BACKUP_TIER2_BACKEND": "none",
            "GENESIS_BACKUP_LOCAL_PATH": str(d / "root"),
        },
    )
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert len(list((_repo(backup_env) / "extra").glob("*.tar.gpg"))) == 1, proc.stdout[-1500:]


def test_the_extras_alert_refires_when_a_different_directory_goes_missing(backup_env, tmp_path):
    """CodeRabbit round 4: one known gap must not hide a second, different one."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    one = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/a", **_TELEGRAM}
    two = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/a:~/work/b", **_TELEGRAM}
    assert _ALERTED in _run_local(backup_env, offsite, one).stdout
    _next_second()
    assert _ALERTED not in _run_local(backup_env, offsite, one).stdout  # same gap
    _next_second()
    proc = _run_local(backup_env, offsite, two)
    assert _ALERTED in proc.stdout, (
        f"a new missing directory was not announced:\n{proc.stdout[-1500:]}"
    )


def test_a_non_ascii_entry_still_gets_a_named_skip_line(backup_env, tmp_path):
    """Class audit: labels are shell-quoted, not stripped, so an all-non-ASCII name
    never becomes an empty `skipped` line that restore would drop."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/\u76ee\u5f55"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    lines = (_snaps(offsite)[-1] / "COMPLETE").read_text().splitlines()
    skipped = [ln for ln in lines if ln.startswith("skipped ")]
    assert skipped and all(len(ln) > len("skipped ") for ln in skipped), lines
    manifest = (_repo(backup_env) / ".extra-manifest").read_text().splitlines()
    assert manifest[0] == "genesis-snapshot 1" and skipped[0] in manifest, manifest


def test_an_extras_gap_recorded_by_a_run_that_died_is_announced_next_run(backup_env, tmp_path):
    """Class audit: a run that dies after Tier 2 but before the alert block records the
    gap without announcing it; the next run with the same gap must alert."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/missing", **_TELEGRAM}
    _shim(backup_env, "git", "add -A")  # the Tier-1 commit step fails after Tier 2
    _run_local(backup_env, offsite, env)
    s1 = _status(backup_env)  # only the generic backup-failed alert went out
    assert s1["extras_complete"] is False and s1["extras_alerted_gap"] == "", s1
    (backup_env["bind"] / "git").unlink()
    _next_second()
    proc = _run_local(backup_env, offsite, env)
    assert _ALERTED in proc.stdout, f"the unannounced gap stayed silent:\n{proc.stdout[-1500:]}"


def test_a_missing_nested_entry_never_refuses_its_existing_parent(backup_env, tmp_path):
    """Class audit: nesting is judged among directories that exist."""
    home = backup_env["home"]
    (home / "work" / "a").mkdir(parents=True)
    (home / "work" / "a" / "f").write_text("x")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/a/b:~/work/a"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    names = [p.name for p in (_repo(backup_env) / "extra").glob("*.tar.gpg")]
    assert len(names) == 1 and names[0].startswith("work_a-"), names


@pytest.mark.parametrize("kind", ["link-out", "fifo"])
def test_a_directory_restore_would_refuse_members_of_is_kept_as_partial(backup_env, tmp_path, kind):
    """Codex P2 round 5: backup test-extracts each archive the way restore will, so a
    symlink leading out of the directory or a FIFO inside it is known at backup time.
    The archive is kept (the rest still restores) and recorded as partial, never as
    complete."""
    home = backup_env["home"]
    d = home / "work" / "a"
    d.mkdir(parents=True)
    (d / "f").write_text("x")
    if kind == "link-out":
        (d / "out").symlink_to("/etc/hostname")
    else:
        os.mkfifo(d / "pipe")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/a"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert "archived without members a restore would refuse" in proc.stdout, proc.stdout[-1500:]
    assert len(list((_repo(backup_env) / "extra").glob("work_a-*.tar.gpg"))) == 1
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_partial"] == 1, status
    assert status["tier2_status"] == "partial" and status["offsite_core_complete"] is True, status
    manifest = (_repo(backup_env) / ".extra-manifest").read_text().splitlines()
    assert "partial work/a" in manifest and any(ln.startswith("extra work_a-") for ln in manifest)
    snap = _snaps(offsite)[-1]
    marker = (snap / "COMPLETE").read_text().splitlines()
    assert "partial work/a" in marker, marker
    assert len(list((snap / "extra").glob("work_a-*.tar.gpg"))) == 1
    # #4304: the status file names the partial dir and why, and the WARNING stays prose.
    expected_class = "AbsoluteLinkError" if kind == "link-out" else "SpecialFileError"
    assert status["extra_dirs_partial_detail"] == [
        {"dir": "work/a", "refused": 1, "classes": {expected_class: 1}}
    ], status
    assert "REFUSED-SUMMARY" not in proc.stdout


def test_partial_detail_stays_valid_json_for_any_directory_name(backup_env, tmp_path):
    """#4304: the detail is built by json.dumps, never spliced into the heredoc, so a
    directory name with a quote, a backslash or a dollar sign keeps the file parseable."""
    home = backup_env["home"]
    name = 'we"ird\\dir$HOME'
    d = home / "work" / name
    d.mkdir(parents=True)
    (d / "f").write_text("x")
    (d / "out").symlink_to("/etc/hostname")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": f"~/work/{name}"})
    assert proc.returncode == 0, proc.stdout[-1500:]
    status = _status(backup_env)  # json.loads raises if the file is broken
    assert status["extra_dirs_partial"] == 1, status
    detail = status["extra_dirs_partial_detail"]
    assert len(detail) == 1 and detail[0]["refused"] == 1, detail
    assert "we" in detail[0]["dir"] and "dir" in detail[0]["dir"], detail


def test_any_python_virtualenv_under_an_extra_dir_is_excluded(backup_env, tmp_path):
    """#4304: a virtualenv is found by its pyvenv.cfg, whatever it is named, and only
    the absolute links in its bin/ are excluded: a restore would refuse them and
    report the whole directory partial. Everything else is kept, including relative
    links and a project's own files in an in-place venv, even ones named python-*.
    Names with tar wildcard characters mean themselves, a venv inside an excluded
    cache is left alone, and an extra dir that is itself a virtualenv keeps its
    links."""
    home = backup_env["home"]
    v = home / "work" / "v"
    (v / "proj" / "bin").mkdir(parents=True)  # `python -m venv .` in a project
    (v / "proj" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (v / "proj" / "bin" / "python").symlink_to("/usr/bin/python3")
    (v / "proj" / "main.py").write_text("print('mine')\n")
    (v / "proj" / "notes").mkdir()
    (v / "proj" / "notes" / "todo.md").write_text("mine\n")
    (v / "proj" / "bin" / "deploy.sh").write_text("#!/bin/sh\n")  # the project's own
    (v / "proj" / "bin" / "python-report").write_text("#!/bin/sh\n")  # named like python*
    (v / "proj" / "bin" / "python-tools").mkdir()
    (v / "proj" / "bin" / "python-tools" / "data.txt").write_text("kept\n")
    (v / "proj" / "bin" / "python3.12").symlink_to("python")  # relative: restorable
    (v / "proj" / "lib").mkdir()
    (v / "proj" / "lib" / "mymod.py").write_text("x = 1\n")
    (v / "odd[1]-venv" / "bin").mkdir(parents=True)
    (v / "odd[1]-venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (v / "odd[1]-venv" / "bin" / "python3").symlink_to("/usr/bin/python3")
    (v / "odd1-venv").mkdir()  # matches the class [1] would, but is no venv: kept
    (v / "odd1-venv" / "keep.txt").write_text("keep\n")
    (v / "deep" / "tool-env" / "bin").mkdir(parents=True)
    (v / "deep" / "tool-env" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (v / "deep" / "tool-env" / "bin" / "python").symlink_to("/usr/bin/python3")
    (v / "f.txt").write_text("x")
    (v / ".venv").mkdir()  # already dropped by the default excludes: never logged
    (v / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    root_venv = home / "work" / "rootvenv"
    (root_venv / "lib").mkdir(parents=True)
    (root_venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (root_venv / "lib" / "m.py").write_text("x = 1\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(
        backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/v:~/work/rootvenv"}
    )
    assert proc.returncode == 0, proc.stdout[-1500:]
    status = _status(backup_env)
    assert status["extra_dirs_partial"] == 0 and status["extras_complete"] is True, status
    extra = _repo(backup_env) / "extra"
    (v_archive,) = list(extra.glob("work_v-*.tar.gpg"))
    members = _list_extra_archive(v_archive, home)
    assert "work/v/f.txt" in members and "work/v/odd1-venv/keep.txt" in members, members
    for kept in (
        "main.py",
        "notes/todo.md",
        "bin/deploy.sh",
        "bin/python-report",
        "bin/python-tools/data.txt",
        "bin/python3.12",
        "lib/mymod.py",
        "pyvenv.cfg",
    ):
        assert f"work/v/proj/{kept}" in members, (kept, members)
    for link in (
        "work/v/odd[1]-venv/bin/python3",
        "work/v/deep/tool-env/bin/python",
        "work/v/proj/bin/python",
    ):
        assert link not in members, members
    (root_archive,) = list(extra.glob("work_rootvenv-*.tar.gpg"))
    assert "work/rootvenv/pyvenv.cfg" in _list_extra_archive(root_archive, home)
    excluded = "absolute link from ~/work/v: ~/work/v/odd[1]-venv/bin/python3"
    assert excluded in proc.stdout
    assert "~/work/v/.venv" not in proc.stdout, "a venv inside a default exclude was logged"


def test_extra_restore_diagnostics_preserve_all_long_member_names(backup_env, tmp_path):
    home = backup_env["home"]
    directory = home / "work" / "store"
    deep = directory / ("a" * 160) / ("b" * 160)
    deep.mkdir(parents=True)
    (directory / "keep.txt").write_text("retained evidence\n")
    (deep / "absolute-link").symlink_to("/synthetic/outside")
    (deep / "escaping-link").symlink_to("../../../../outside")
    os.mkfifo(deep / "pipe")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in ("absolute-link", "escaping-link", "pipe"):
        member = (deep / name).relative_to(home).as_posix()
        assert f"refused member {member!r}:" in proc.stdout
    assert "AbsoluteLinkError" in proc.stdout
    assert "link leaves work/store" in proc.stdout
    assert "SpecialFileError" in proc.stdout
    assert _status(backup_env)["extra_dirs_partial"] == 1


def test_the_local_manifest_is_rewritten_when_extras_are_unset(backup_env, tmp_path):
    """Codex P2 round 5: a run with the setting unset still writes .extra-manifest, so
    a local restore never reads an earlier run's skipped or extra lines."""
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    _seed_extra_dir(backup_env["home"])
    env = {"GENESIS_BACKUP_EXTRA_DIRS": "~/work/store:~/work/missing"}
    proc = _run_local(backup_env, offsite, env)
    assert proc.returncode == 0, proc.stdout[-1500:]
    manifest = _repo(backup_env) / ".extra-manifest"
    first = manifest.read_text().splitlines()
    assert any(ln.startswith("extra ") for ln in first) and "skipped work/missing" in first
    _next_second()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, proc.stdout[-1500:]
    assert manifest.read_text() == "genesis-snapshot 1\n"
    assert not list((manifest.parent / "extra").glob("*.tar.gpg"))
    assert not (manifest.parent / ".extra-manifest.tmp").exists()


def test_smb_offsite_refuses_a_name_that_could_leave_its_quotes(backup_env):
    """A payload name holding ';' (or a quote) never reaches `smbclient -c`: its put
    is refused, the snapshot is not COMPLETE (tier2 partial), and the run goes on."""
    cc_id = str(backup_env["gd"]).replace("/", "-")
    mem_dir = backup_env["home"] / ".claude" / "projects" / cc_id / "memory"
    (mem_dir / "semi;colon.md").write_text("x\n")
    (_repo(backup_env) / "creds").mkdir(exist_ok=True)
    (_repo(backup_env) / "creds" / 'q"uote.gpg').write_bytes(b"x")
    proc, cmds = _run(backup_env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "semi;colon" not in cmds and 'q"uote' not in cmds, cmds
    assert "refusing smb path" in proc.stderr
    assert "off-site upload failed for memory/semi;colon.md.gpg" in proc.stdout, proc.stdout
    assert 'off-site upload failed for creds/q"uote.gpg' in proc.stdout, proc.stdout
    status = json.loads((backup_env["home"] / ".genesis" / "backup_status.json").read_text())
    assert status["tier2_status"] == "partial", status
    assert not any("COMPLETE" in ln and "put" in ln for ln in cmds.splitlines()), cmds


def _skip_unless_unreadable(path: Path) -> None:
    """The permission cases need a runner that chmod 0 actually stops (not root)."""
    if os.access(path, os.R_OK):
        pytest.skip("this runner reads through chmod 0 (root or DAC override)")


def _own_identity_dir(backup_env) -> Path:
    """The sandbox's own identity directory (the fixture keeps it empty and apart
    from the repo's)."""
    ident = backup_env["gd"] / "src" / "genesis" / "identity"
    assert ident.is_dir() and not ident.is_symlink()
    return ident


def _gpg(home: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["gpg", "--batch", "--yes", "--quiet", "--passphrase", "testpass", *args],
        input=data,
        env={**os.environ, "GNUPGHOME": str(home / ".gnupg")},
        capture_output=True,
        check=True,
    ).stdout


def test_identity_files_backed_up_encrypted_and_kept(backup_env, tmp_path):
    """Backup section 6e: the per-install identity files (a .local.md, or a name
    whose .example ships beside it) are encrypted into Tier 1 and the off-site
    snapshot. A name with no .example (still tracked upstream) and the regenerated
    files are left out. A file deleted locally keeps its copy, as memory and eval
    copies do: a restore brings it back, where a wrong prune would lose it."""
    ident = _own_identity_dir(backup_env)
    (ident / "USER.md.example").write_text("# template\n")
    (ident / "USER.md").write_text("# owner profile\n")
    (ident / "VOICE.md.example").write_text("voice default\n")
    (ident / "VOICE.md").write_text("voice edited\n")
    (ident / "SOUL.md").write_text("tracked soul\n")  # no .example: the repo owns it
    (ident / "STEERING.local.md").write_text("rule one\n")
    (ident / "TRIAGE_CALIBRATION.md.example").write_text("x\n")
    (ident / "TRIAGE_CALIBRATION.md").write_text("regenerated\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    repo_ident = _repo(backup_env) / "identity"
    want = {"USER.md.gpg", "VOICE.md.gpg", "STEERING.local.md.gpg"}
    assert {p.name for p in repo_ident.iterdir()} == want, list(repo_ident.iterdir())
    assert _gpg(backup_env["home"], "-d", str(repo_ident / "USER.md.gpg")) == b"# owner profile\n"
    host = next((offsite / "Genesis").iterdir())
    snap = next(d for d in host.iterdir() if _STAMP_RE.fullmatch(d.name))
    assert {p.name for p in (snap / "identity").iterdir()} == want
    assert _status(backup_env)["identity_files"] == 3
    tracked = subprocess.run(
        ["git", "ls-files", "identity"],
        cwd=_repo(backup_env),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert sorted(tracked) == sorted(f"identity/{n}" for n in want), tracked

    (ident / "STEERING.local.md").unlink()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert {p.name for p in repo_ident.iterdir()} == want
    assert not list(ident.glob(".backup-seen*"))  # no record of any kind beside the files


def test_identity_unlistable_dir_keeps_every_copy(backup_env, tmp_path):
    """An unreadable identity dir leaves the kept copies alone, and the run reports
    the failed listing as a gap."""
    ident = _own_identity_dir(backup_env)
    (ident / "USER.md.example").write_text("# template\n")
    (ident / "USER.md").write_text("# owner profile\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    repo_ident = _repo(backup_env) / "identity"
    assert (repo_ident / "USER.md.gpg").is_file()
    ident.chmod(0o000)
    try:
        _skip_unless_unreadable(ident)
        proc = _run_local(backup_env, offsite)
    finally:
        ident.chmod(0o755)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "could not list" in proc.stdout, proc.stdout[-2000:]
    assert (repo_ident / "USER.md.gpg").is_file()


def test_identity_symlinks_are_never_followed_and_keep_their_copy(backup_env, tmp_path):
    """No symlink is followed, as in every other section: a symlinked identity
    file is not read (so it cannot pull an arbitrary file into the backup) but its
    last copy stays; a symlinked identity dir leaves every copy and reports a gap."""
    ident = _own_identity_dir(backup_env)
    (ident / "USER.md.example").write_text("# template\n")
    (ident / "USER.md").write_text("# owner profile\n")
    secret = tmp_path / "private_key"
    secret.write_text("KEY MATERIAL\n")
    (ident / "evil.local.md").symlink_to(secret)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    repo_ident = _repo(backup_env) / "identity"
    assert not (repo_ident / "evil.local.md.gpg").exists()
    assert "identity/evil.local.md is a symlink" in proc.stdout, proc.stdout[-2000:]
    assert (repo_ident / "USER.md.gpg").is_file()
    assert _status(backup_env)["extras_complete"] is False

    moved = tmp_path / "identity-real"
    ident.rename(moved)
    ident.symlink_to(moved, target_is_directory=True)
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "is a symlink — identity copies left as they are" in proc.stdout, proc.stdout[-2000:]
    assert (repo_ident / "USER.md.gpg").is_file()
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_skipped"] >= 1, status


def test_identity_fresh_seed_never_replaces_the_kept_profile(backup_env, tmp_path):
    """A rebuilt box can run a backup after bootstrap seeded USER.md and before the
    restore: the seed (byte-identical to its .example, and newer) must not be
    encrypted over the copy that holds the real profile."""
    ident = _own_identity_dir(backup_env)
    (ident / "USER.md.example").write_text("# template\n")
    (ident / "USER.md").write_text("# owner profile\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    copy = _repo(backup_env) / "identity" / "USER.md.gpg"
    (ident / "USER.md").write_text("# template\n")
    future = time.time() + 3600
    os.utime(ident / "USER.md", (future, future))
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert _gpg(backup_env["home"], "-d", str(copy)) == b"# owner profile\n"


def test_identity_round_trip_restores_over_a_seed_and_keeps_newer_edits(backup_env, tmp_path):
    """Producer to consumer for backup 6e and restore 4d: a fresh box whose
    bootstrap already seeded USER.md from its .example still gets the backed-up
    profile; a newer local edit survives without --force; and a name with no
    .example in the checkout is never restored over the shipped file."""
    ident = _own_identity_dir(backup_env)
    (ident / "USER.md.example").write_text("# template\n")
    (ident / "USER.md").write_text("# owner profile\n")
    (ident / "STEERING.local.md").write_text("backed-up rule\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    # A SOUL.md payload for a checkout that still ships SOUL.md tracked.
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(_repo(backup_env) / "identity" / "SOUL.md.gpg"),
        "-",
        data=b"stale soul\n",
    )
    # Without --force the SQLite restore would stop for a TTY confirmation, and
    # --force would also override the newer-edit rule under test, so drop the
    # other payloads: only identity/ (and the overlay and secrets) remain.
    shutil.rmtree(_repo(backup_env) / "data")

    fresh = tmp_path / "fresh"
    fident = fresh / "genesis" / "src" / "genesis" / "identity"
    fident.mkdir(parents=True)
    (fresh / "genesis" / "data").mkdir(parents=True)
    (fresh / ".genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    (fident / "USER.md.example").write_text("# template\n")
    (fident / "USER.md").write_text("# template\n")  # bootstrap's fresh seed, mtime now
    (fident / "SOUL.md").write_text("shipped soul\n")
    (fident / "STEERING.local.md").write_text("newer local rule\n")
    # Older than the copy on disk: a downloaded or cloned copy carries its transfer
    # time, so mtimes cannot say which is newer, and the local edit must still win.
    past = time.time() - 86400
    os.utime(fident / "STEERING.local.md", (past, past))
    env = {
        **{k: v for k, v in os.environ.items() if k not in (*_SESSION_BUS_VARS, "SECRETS_PATH")},
        "HOME": str(fresh),
        "GENESIS_DIR": str(fresh / "genesis"),
        "GENESIS_BACKUP_TMPDIR": str(fresh / "tmp"),
        "GENESIS_BACKUP_TIER2_BACKEND": "none",
        "QDRANT_URL": "http://127.0.0.1:1",
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        "GENESIS_RESTORE_HOLDER_SCAN": "none",
        "GNUPGHOME": str(fresh / ".gnupg"),
        "PATH": f"{backup_env['bind']}:{os.environ['PATH']}",
    }
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(_repo(backup_env))],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert (fident / "USER.md").read_text() == "# owner profile\n", r.stdout[-3000:]
    assert (fident / "STEERING.local.md").read_text() == "newer local rule\n"
    assert (fident / "SOUL.md").read_text() == "shipped soul\n"
    assert "SOUL.md ships tracked in this checkout" in r.stdout, r.stdout[-3000:]
    status = json.loads((fresh / ".genesis" / "restore_status.json").read_text())
    assert status["identity_restored"] == 1, status
    assert status["identity_kept"] == 1, status

    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(_repo(backup_env)), "--force"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert (fident / "STEERING.local.md").read_text() == "backed-up rule\n", r.stdout[-3000:]
    kept = list((fresh / ".genesis" / "restore-displaced").glob("*/STEERING.local.md"))
    assert [p.read_text() for p in kept] == ["newer local rule\n"], kept


def test_identity_capture_gaps_are_reported(backup_env, tmp_path):
    """A file the backup cannot capture (unreadable, or a name the off-site restore
    cannot read back) is reported as a gap, never silently left out."""
    ident = _own_identity_dir(backup_env)
    (ident / "STEERING.local.md").write_text("rule\n")
    (ident / "my rules.local.md").write_text("spaced\n")
    (ident / "-x.local.md").write_text("dashed\n")
    (ident / "LOCKED.local.md").write_text("secret\n")
    (ident / "LOCKED.local.md").chmod(0)
    locked = not os.access(ident / "LOCKED.local.md", os.R_OK)  # False as root
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    try:
        proc = _run_local(backup_env, offsite)
    finally:
        (ident / "LOCKED.local.md").chmod(0o600)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    names = {p.name for p in (_repo(backup_env) / "identity").iterdir()}
    assert names == {"STEERING.local.md.gpg"} | (set() if locked else {"LOCKED.local.md.gpg"}), names
    status = _status(backup_env)
    assert status["extras_complete"] is False, status
    assert status["extra_dirs_skipped"] == (3 if locked else 2), status
    assert (
        "not captured" in proc.stdout + proc.stderr
        or "failed to encrypt" in proc.stdout + proc.stderr
    )


def test_identity_stale_copy_is_reencrypted_whatever_its_mtime(backup_env, tmp_path):
    """A kept copy is compared by content: a freshly cloned copy is newer than the
    file by mtime, and must still be replaced when the file changed."""
    ident = _own_identity_dir(backup_env)
    (ident / "STEERING.local.md").write_text("first\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    copy = _repo(backup_env) / "identity" / "STEERING.local.md.gpg"
    (ident / "STEERING.local.md").write_text("second\n")
    past = time.time() - 86400
    os.utime(ident / "STEERING.local.md", (past, past))
    future = time.time() + 3600
    os.utime(copy, (future, future))
    assert _run_local(backup_env, offsite).returncode == 0
    assert _gpg(backup_env["home"], "-d", str(copy)) == b"second\n"


def test_identity_only_backup_is_a_restorable_payload(backup_env, tmp_path):
    """A backup whose only surviving payload is identity/ must still restore: the
    payload guard counts it, so the run never dies with 'no restorable payloads'."""
    src = tmp_path / "only-identity"
    (src / "identity").mkdir(parents=True)
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(src / "identity" / "USER.md.gpg"),
        "-",
        data=b"# owner profile\n",
    )
    fresh = tmp_path / "fresh"
    fident = fresh / "genesis" / "src" / "genesis" / "identity"
    fident.mkdir(parents=True)
    (fresh / ".genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    (fident / "USER.md.example").write_text("# template\n")
    env = {
        **{k: v for k, v in os.environ.items() if k not in (*_SESSION_BUS_VARS, "SECRETS_PATH")},
        "HOME": str(fresh),
        "GENESIS_DIR": str(fresh / "genesis"),
        "GENESIS_BACKUP_TMPDIR": str(fresh / "tmp"),
        "GENESIS_BACKUP_TIER2_BACKEND": "none",
        "QDRANT_URL": "http://127.0.0.1:1",
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        "GENESIS_RESTORE_HOLDER_SCAN": "none",
        "GNUPGHOME": str(fresh / ".gnupg"),
        "PATH": f"{backup_env['bind']}:{os.environ['PATH']}",
    }
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "no restorable payloads" not in r.stdout + r.stderr, r.stdout[-2000:]
    assert (fident / "USER.md").read_text() == "# owner profile\n", r.stdout[-3000:]

    # Without the passphrase, even a dry run says so up front, as for every other
    # encrypted payload, instead of listing files it could never decrypt.
    env.pop("GENESIS_BACKUP_PASSPHRASE")
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode != 0, r.stdout[:2500]
    assert "GENESIS_BACKUP_PASSPHRASE is unset" in r.stdout + r.stderr, r.stdout[-2000:]


def _identity_only_restore(backup_env, tmp_path, prepare):
    """Restore a backup holding only identity/SOUL.md.gpg into a fresh box that
    `prepare(fresh_genesis_dir, identity_dir)` shapes; returns (identity_dir, stdout)."""
    src = tmp_path / "only-identity"
    (src / "identity").mkdir(parents=True)
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(src / "identity" / "SOUL.md.gpg"),
        "-",
        data=b"backed-up soul\n",
    )
    fresh = tmp_path / "fresh"
    fident = fresh / "genesis" / "src" / "genesis" / "identity"
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    prepare(fresh / "genesis", fident)
    env = {
        **{k: v for k, v in os.environ.items() if k not in (*_SESSION_BUS_VARS, "SECRETS_PATH")},
        "HOME": str(fresh),
        "GENESIS_DIR": str(fresh / "genesis"),
        "GENESIS_BACKUP_TMPDIR": str(fresh / "tmp"),
        "GENESIS_BACKUP_TIER2_BACKEND": "none",
        "QDRANT_URL": "http://127.0.0.1:1",
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        "GENESIS_RESTORE_HOLDER_SCAN": "none",
        "GNUPGHOME": str(fresh / ".gnupg"),
        "PATH": f"{backup_env['bind']}:{os.environ['PATH']}",
    }
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return fident, r.stdout


def test_identity_restore_never_overwrites_a_file_git_tracks(backup_env, tmp_path):
    """Even where an .example ships, a name git tracks in the checkout is the repo's."""

    def prepare(gd, fident):
        fident.mkdir(parents=True)
        (fident / "SOUL.md").write_text("shipped soul\n")
        (fident / "SOUL.md.example").write_text("shipped soul\n")
        _git("-c", "init.defaultBranch=main", "init", "-q", str(gd), cwd=tmp_path)
        _git("add", "src/genesis/identity/SOUL.md", cwd=gd)
        _git("-c", "user.email=t@t.t", "-c", "user.name=t", "commit", "-qm", "seed", cwd=gd)

    fident, out = _identity_only_restore(backup_env, tmp_path, prepare)
    assert (fident / "SOUL.md").read_text() == "shipped soul\n", out[-3000:]
    assert "SOUL.md is tracked in this checkout" in out, out[-3000:]


def test_identity_restore_refuses_a_symlinked_target_dir(backup_env, tmp_path):
    """Restore never writes through a symlinked identity dir."""
    elsewhere = tmp_path / "elsewhere"

    def prepare(gd, fident):
        elsewhere.mkdir()
        (elsewhere / "SOUL.md.example").write_text("shipped soul\n")
        fident.parent.mkdir(parents=True)
        fident.symlink_to(elsewhere, target_is_directory=True)

    _fident, out = _identity_only_restore(backup_env, tmp_path, prepare)
    assert not (elsewhere / "SOUL.md").exists(), out[-3000:]
    assert "is a symlink; not restored through it" in out, out[-3000:]


def _seed_user_config(home: Path) -> Path:
    cfg = home / ".genesis" / "config"
    (cfg / "modules").mkdir(parents=True)
    (cfg / "ego.local.yaml").write_text("cadence: 2\n")
    (cfg / "modules" / "tool.yaml").write_text("enabled: true\n")
    (cfg / "genesis.yaml").write_text("left: to-creds\n")  # §8 owns it
    (cfg / "ego.local.yaml.bak-20260101").write_text("old\n")
    return cfg


def _fresh_restore_env(backup_env, fresh: Path) -> dict:
    return {
        **{k: v for k, v in os.environ.items() if k not in (*_SESSION_BUS_VARS, "SECRETS_PATH")},
        "HOME": str(fresh),
        "GENESIS_DIR": str(fresh / "genesis"),
        "GENESIS_BACKUP_TMPDIR": str(fresh / "tmp"),
        "GENESIS_BACKUP_TIER2_BACKEND": "none",
        "QDRANT_URL": "http://127.0.0.1:1",
        "GENESIS_BACKUP_PASSPHRASE": "testpass",
        "GENESIS_RESTORE_HOLDER_SCAN": "none",
        "GNUPGHOME": str(fresh / ".gnupg"),
        "PATH": f"{backup_env['bind']}:{os.environ['PATH']}",
    }


def test_user_config_backed_up_flat_encrypted_and_kept(backup_env, tmp_path):
    """Backup section 6g: every file in ~/.genesis/config is encrypted into Tier 1
    and the off-site snapshot as a FLAT copy (`/` written `__`), except genesis.yaml
    (section 8 owns it) and `*.bak-*`. A symlink and a name already holding `__` are
    refused with a warning. A deleted file keeps its copy (no section prunes): a
    restore brings it back."""
    cfg = _seed_user_config(backup_env["home"])
    target = tmp_path / "outside.yaml"
    target.write_text("not mine\n")
    (cfg / "linked.yaml").symlink_to(target)
    (cfg / "odd__name.yaml").write_text("x\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

    copies = _repo(backup_env) / "user_config"
    want = {"ego.local.yaml.gpg", "modules__tool.yaml.gpg"}
    assert {p.name for p in copies.iterdir()} == want, sorted(p.name for p in copies.iterdir())
    assert _gpg(backup_env["home"], "-d", str(copies / "modules__tool.yaml.gpg")) == b"enabled: true\n"
    assert "user config linked.yaml is a symlink" in proc.stdout, proc.stdout[-2000:]
    assert "user config odd__name.yaml has '__' or a '_' beside a '/'" in proc.stdout, proc.stdout[-2000:]
    host = next((offsite / "Genesis").iterdir())
    snap = next(d for d in host.iterdir() if _STAMP_RE.fullmatch(d.name))
    assert {p.name for p in (snap / "user_config").iterdir()} == want
    assert _status(backup_env)["user_config_files"] == 2

    (cfg / "ego.local.yaml").unlink()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert {p.name for p in copies.iterdir()} == want
    assert not list(cfg.glob(".backup-seen*"))


def test_user_config_skips_per_box_transient_and_section8_files(backup_env, tmp_path):
    """Files that hold this box's paths, writers' files in flight, and copies of
    genesis.yaml (section 8 owns it) are never backed up."""
    cfg = _seed_user_config(backup_env["home"])
    for name in ("codebase-managed.json", "codebase-managed.json.0a1b2c", "tmpab12.yaml.tmp",
                 "genesis.malformed-20260101T000000.yaml", ".gpg-restore-abcd1234",
                 ".genesis.yaml.restore-tmp-12125"):
        (cfg / name).write_text("x\n")
    staging = cfg / ".gpg-restore-credentials"
    staging.mkdir(mode=0o700)
    (staging / "restore-abcd1234.tmp").write_text("synthetic interrupted restore\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    names = {p.name for p in (_repo(backup_env) / "user_config").iterdir()}
    assert names == {"ego.local.yaml.gpg", "modules__tool.yaml.gpg"}, names
    assert _status(backup_env)["extras_complete"] is True


def test_user_config_subdir_extra_entry_is_covered_not_a_gap(backup_env, tmp_path):
    """An extra entry naming a directory INSIDE ~/.genesis/config is covered by
    section 6g too, so it is neither archived again nor a gap."""
    _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/.genesis/config/modules"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "which §6g backs up — not archived again" in proc.stdout, proc.stdout[-2000:]
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] == 0 and status["extras_complete"] is True, status


def test_user_config_unlistable_dir_keeps_every_copy(backup_env, tmp_path):
    """A failed listing prunes nothing."""
    cfg = _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    copy = _repo(backup_env) / "user_config" / "ego.local.yaml.gpg"
    assert copy.is_file()
    (cfg / "modules").chmod(0o000)
    try:
        _skip_unless_unreadable(cfg / "modules")
        proc = _run_local(backup_env, offsite)
    finally:
        (cfg / "modules").chmod(0o755)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "could not list" in proc.stdout, proc.stdout[-2000:]
    assert copy.is_file()
    assert (_repo(backup_env) / "user_config" / "modules__tool.yaml.gpg").is_file()
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_skipped"] >= 1, status


def test_user_config_round_trip_restores_nested_and_keeps_local_edits(backup_env, tmp_path):
    """Producer to consumer for backup 6g and restore 4e: nested files come back in
    their directory, a local file is kept without --force whatever its mtime (a
    downloaded copy carries its transfer time), --force replaces it and keeps a
    copy, and payload names
    that decode outside the directory, to genesis.yaml, or through a symlinked
    parent are refused."""
    _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    repo = _repo(backup_env)
    shutil.rmtree(repo / "data")  # see the identity round trip: no SQLite confirmation
    for bad in ("..__escape.yaml", "genesis.yaml", "linkdir__x.yaml"):
        _gpg(
            backup_env["home"],
            "--symmetric",
            "-o",
            str(repo / "user_config" / f"{bad}.gpg"),
            "-",
            data=b"bad\n",
        )

    fresh = tmp_path / "fresh"
    fcfg = fresh / ".genesis" / "config"
    fcfg.mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (fcfg / "linkdir").symlink_to(elsewhere, target_is_directory=True)
    (fcfg / "ego.local.yaml").write_text("cadence: 9\n")
    past = time.time() - 86400
    os.utime(fcfg / "ego.local.yaml", (past, past))
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(repo)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert (fcfg / "modules" / "tool.yaml").read_text() == "enabled: true\n", r.stdout[-3000:]
    assert (fcfg / "ego.local.yaml").read_text() == "cadence: 9\n"
    assert not (fresh / ".genesis" / "escape.yaml").exists()
    assert not (fcfg / "genesis.yaml").exists()
    assert not (elsewhere / "x.yaml").exists()
    assert "unexpected payload ..__escape.yaml.gpg" in r.stdout, r.stdout[-3000:]
    # Caught by the resolved-path containment check before the parent walk.
    assert "unexpected payload linkdir__x.yaml.gpg" in r.stdout, r.stdout[-3000:]
    status = json.loads((fresh / ".genesis" / "restore_status.json").read_text())
    assert status["user_config_restored"] == 1, status
    assert status["user_config_kept"] == 1, status

    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(repo), "--force"],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert (fcfg / "ego.local.yaml").read_text() == "cadence: 2\n", r.stdout[-3000:]
    kept = list((fresh / ".genesis" / "restore-displaced").glob("*/config/ego.local.yaml"))
    assert [p.read_text() for p in kept] == ["cadence: 9\n"], kept


def test_user_config_only_backup_is_a_restorable_payload(backup_env, tmp_path):
    """A backup whose only payload is user_config/ still restores."""
    src = tmp_path / "only-config"
    (src / "user_config").mkdir(parents=True)
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(src / "user_config" / "ego.local.yaml.gpg"),
        "-",
        data=b"cadence: 2\n",
    )
    fresh = tmp_path / "fresh"
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "no restorable payloads" not in r.stdout + r.stderr, r.stdout[-2000:]
    cfg = fresh / ".genesis" / "config" / "ego.local.yaml"
    assert cfg.read_text() == "cadence: 2\n", r.stdout[-3000:]


@pytest.mark.parametrize(("file_already_here", "dry_run"), [(False, False), (True, False), (False, True)])
def test_user_config_both_layouts_of_a_path_restore_without_failing(
    backup_env, tmp_path, file_already_here, dry_run
):
    """Nothing is pruned, so a path that turned from a file into a directory leaves
    copies of both. A clean restore lands the directory layout (deepest first) and
    skips the stale file; a box that already holds the file keeps it and skips
    the copies under it. Either way it is a layout conflict, not a failure."""
    src = tmp_path / "both-layouts"
    (src / "user_config").mkdir(parents=True)
    for name, data in (("modules.gpg", b"old file\n"), ("modules__tool.yaml.gpg", b"enabled: true\n")):
        _gpg(backup_env["home"], "--symmetric", "-o", str(src / "user_config" / name), "-", data=data)
    fresh = tmp_path / "fresh"
    cfg = fresh / ".genesis" / "config"
    cfg.mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    if file_already_here:
        (cfg / "modules").write_text("mine\n")
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src), *(["--dry-run"] if dry_run else [])],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    status = json.loads((fresh / ".genesis" / "restore_status.json").read_text())
    assert not [f for f in status["failures"] if "user config" in f.lower()], status
    # Already here: the stale copies under it conflict, and the file itself is kept.
    assert status["user_config_kept"] == (2 if file_already_here else 1), status
    if file_already_here:
        assert (cfg / "modules").read_text() == "mine\n", r.stdout[-3000:]
    elif dry_run:  # the preview meets the same conflict the real run does
        assert status["user_config_restored"] == 1, status
        assert not (cfg / "modules").exists()
    else:
        assert (cfg / "modules" / "tool.yaml").read_text() == "enabled: true\n", r.stdout[-3000:]
    assert "conflicts with the file or directory already at its path" in r.stdout, r.stdout[-3000:]


def test_a_kept_copy_the_new_passphrase_cannot_open_is_a_gap(backup_env, tmp_path):
    """A copy kept after its source was deleted is never re-encrypted. After a
    passphrase change restore cannot open it, so that run reports it once and sets
    it aside (kept, out of what restore and the off-site upload read); the next run
    is clean. Identity copies are handled the same way."""
    cfg = _seed_user_config(backup_env["home"])
    ident = _own_identity_dir(backup_env)
    (ident / "STEERING.local.md").write_text("rule\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    assert _status(backup_env)["extras_complete"] is True
    (cfg / "ego.local.yaml").unlink()
    (ident / "STEERING.local.md").unlink()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_PASSPHRASE": "newpass"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_skipped"] == 2, status
    repo = _repo(backup_env)
    assert not (repo / "user_config" / "ego.local.yaml.gpg").exists()
    assert not (repo / "identity" / "STEERING.local.md.gpg").exists()
    assert [p.name.rsplit(".", 2)[0] for p in (repo / "user_config" / "unopenable").iterdir()] == ["ego.local.yaml"]
    assert [p.name.rsplit(".", 2)[0] for p in (repo / "identity" / "unopenable").iterdir()] == ["STEERING.local.md"]
    assert proc.stdout.count("set aside in") == 2, proc.stdout[-3000:]
    host = next((offsite / "Genesis").iterdir())
    newest = sorted(d for d in host.iterdir() if _STAMP_RE.fullmatch(d.name))[-1]
    assert not (newest / "user_config" / "unopenable").exists()

    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_PASSPHRASE": "newpass"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert _status(backup_env)["extras_complete"] is True, _status(backup_env)
    # The set-aside copies survive the next run's plaintext purge (they end in .gpg).
    assert len(list((repo / "user_config" / "unopenable").iterdir())) == 1
    assert len(list((repo / "identity" / "unopenable").iterdir())) == 1


def test_a_kept_copy_that_fails_for_another_reason_stays_in_place(backup_env, tmp_path):
    """Only gpg's own wrong-passphrase verdict sets a copy aside. A damaged copy
    (or any other failure) is reported and left where restore can still try it."""
    cfg = _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    (cfg / "ego.local.yaml").unlink()
    copy = _repo(backup_env) / "user_config" / "ego.local.yaml.gpg"
    data = bytearray(copy.read_bytes())
    data[len(data) // 2] ^= 0xFF  # damaged data (zlib error), not a passphrase verdict
    copy.write_bytes(bytes(data))
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert copy.is_file(), "a copy that failed for another reason must stay in place"
    assert not (_repo(backup_env) / "user_config" / "unopenable").exists()
    assert "could not be verified with the current passphrase; left in place" in proc.stdout, proc.stdout[-3000:]
    assert _status(backup_env)["extras_complete"] is False


def test_no_backup_passphrase_is_a_gap_for_identity_and_config(backup_env, tmp_path):
    """Without a passphrase nothing per-install is captured (plaintext is refused),
    and the run says so instead of reading complete."""
    _seed_user_config(backup_env["home"])
    ident = _own_identity_dir(backup_env)
    (ident / "STEERING.local.md").write_text("rule\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_PASSPHRASE": ""})
    out = proc.stdout + proc.stderr
    assert "skipping identity files (refusing plaintext)" in out, out[-3000:]
    assert "skipping user config (refusing plaintext)" in out, out[-3000:]
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_skipped"] >= 2, status


def test_a_missing_config_subdir_extra_entry_is_a_skip_not_covered(backup_env, tmp_path):
    """An extra entry naming a config subdirectory that does not exist is reported,
    not waved through as covered."""
    _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/.genesis/config/gone"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "which §6g backs up — not archived again" not in proc.stdout, proc.stdout[-2000:]
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] == 1 and status["extras_complete"] is False, status


def test_user_config_extra_entry_is_covered_not_a_gap(backup_env, tmp_path):
    """An install that still lists ~/.genesis/config as an extra dir (from before
    section 6g) is told it is covered; it is not a skip, so no extras-gap alert."""
    _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/.genesis/config"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "which §6g backs up — not archived again" in proc.stdout, proc.stdout[-2000:]
    status = _status(backup_env)
    assert status["extra_dirs_skipped"] == 0, status
    assert status["user_config_files"] == 2, status


def test_user_config_backup_refuses_ambiguous_and_generated_names(backup_env, tmp_path):
    """A '_' beside a '/' would decode to another path, so it is refused; files
    bootstrap regenerates per box are never backed up."""
    cfg = _seed_user_config(backup_env["home"])
    (cfg / "x_").mkdir()
    (cfg / "x_" / "y.yaml").write_text("a\n")
    (cfg / "watchgod.conf").write_text("CC_TMP_DIR=/old/box\n")
    (cfg / "serena-shared.json").write_text("{}\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    names = {p.name for p in (_repo(backup_env) / "user_config").iterdir()}
    assert names == {"ego.local.yaml.gpg", "modules__tool.yaml.gpg"}, names
    assert "user config x_/y.yaml has '__' or a '_' beside a '/'" in proc.stdout, proc.stdout[-2000:]


@pytest.mark.parametrize(
    "payload",
    [
        "x\n..__..__evil.yaml",  # a newline must not end the check early
        "x___y.yaml",  # decodes to x/_y, which the backup never writes
        "",  # an empty name
    ],
)
def test_user_config_restore_refuses_names_the_backup_never_writes(backup_env, tmp_path, payload):
    src = tmp_path / "only-config"
    (src / "user_config").mkdir(parents=True)
    _gpg(
        backup_env["home"],
        "--symmetric",
        "-o",
        str(src / "user_config" / f"{payload}.gpg"),
        "-",
        data=b"bad\n",
    )
    fresh = tmp_path / "fresh"
    (fresh / ".genesis" / "config").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    before = {p for p in fresh.rglob("*")}
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "user config: unexpected payload" in r.stdout, r.stdout[-3000:]
    written = {p for p in fresh.rglob("*") if p.is_file()} - before
    assert not [p for p in written if p.read_bytes() == b"bad\n"], written


def test_old_layout_config_extra_archive_still_restores(backup_env, tmp_path):
    """A snapshot from before backup section 6g holds ~/.genesis/config only as an
    extra-dirs archive. With no user_config payload to restore it from, restore must
    let that archive through rather than refuse it as a core path."""
    old_home = tmp_path / "oldhome"
    (old_home / ".genesis" / "config").mkdir(parents=True)
    (old_home / ".genesis" / "config" / "ego.local.yaml").write_text("cadence: 2\n")
    tar = subprocess.run(
        ["tar", "-C", str(old_home), "-cf", "-", ".genesis/config"],
        capture_output=True,
        check=True,
    ).stdout
    rel = ".genesis/config"
    digest = subprocess.run(
        ["sha1sum"], input=rel.encode(), capture_output=True, check=True
    ).stdout.decode()[:8]
    name = f".genesis_config-{digest}.tar.gpg"
    src = tmp_path / "old-snapshot"
    (src / "extra").mkdir(parents=True)
    _gpg(backup_env["home"], "--symmetric", "-o", str(src / "extra" / name), "-", data=tar)
    (src / ".extra-manifest").write_text(f"genesis-snapshot 1\nextra {name}\n")
    fresh = tmp_path / "fresh"
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "which the core restore owns" not in r.stdout, r.stdout[-3000:]
    assert (fresh / ".genesis" / "config" / "ego.local.yaml").read_text() == "cadence: 2\n", r.stdout[-3000:]


def test_old_layout_config_subdir_extra_archive_still_restores(backup_env, tmp_path):
    """An opted-in directory UNDER ~/.genesis/config (e.g. research-profiles) was an
    extra archive before section 6g; with no user_config payload it is the only copy."""
    old_home = tmp_path / "oldhome"
    sub_dir = old_home / ".genesis" / "config" / "research-profiles"
    sub_dir.mkdir(parents=True)
    (sub_dir / "a.yaml").write_text("x: 1\n")
    tar = subprocess.run(
        ["tar", "-C", str(old_home), "-cf", "-", ".genesis/config/research-profiles"],
        capture_output=True,
        check=True,
    ).stdout
    rel = ".genesis/config/research-profiles"
    digest = subprocess.run(
        ["sha1sum"], input=rel.encode(), capture_output=True, check=True
    ).stdout.decode()[:8]
    name = f".genesis_config_research-profiles-{digest}.tar.gpg"
    src = tmp_path / "old-snapshot"
    (src / "extra").mkdir(parents=True)
    _gpg(backup_env["home"], "--symmetric", "-o", str(src / "extra" / name), "-", data=tar)
    (src / ".extra-manifest").write_text(f"genesis-snapshot 1\nextra {name}\n")
    fresh = tmp_path / "fresh"
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "which the core restore owns" not in r.stdout, r.stdout[-3000:]
    got = fresh / ".genesis" / "config" / "research-profiles" / "a.yaml"
    assert got.read_text() == "x: 1\n", r.stdout[-3000:]


def test_user_config_symlinked_subdir_keeps_its_childrens_copies(backup_env, tmp_path):
    """A subdirectory replaced by a symlink is not followed, and the copies of the
    files that were under it stay: its kept name is a prefix, not one file."""
    cfg = _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    copy = _repo(backup_env) / "user_config" / "modules__tool.yaml.gpg"
    assert copy.is_file()
    moved = tmp_path / "modules-real"
    (cfg / "modules").rename(moved)
    (cfg / "modules").symlink_to(moved, target_is_directory=True)
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "user config modules is a symlink" in proc.stdout, proc.stdout[-2000:]
    assert copy.is_file()


def test_symlinked_user_config_dir_listed_as_extra_is_not_called_covered(backup_env, tmp_path):
    """Section 6g refuses a symlinked config dir, so an extra entry naming its real
    target is not 'covered': it must not be waved through as if backed up."""
    home = backup_env["home"]
    real = home / "cfg-real"
    real.mkdir()
    (real / "ego.local.yaml").write_text("cadence: 2\n")
    (home / ".genesis" / "config").symlink_to(real, target_is_directory=True)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite, {"GENESIS_BACKUP_EXTRA_DIRS": "~/cfg-real"})
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "which §6g backs up — not archived again" not in proc.stdout, proc.stdout[-2000:]
    status = _status(backup_env)
    assert status["extra_dirs"] == 1 and status["extra_dirs_skipped"] == 0, status
    assert status["extras_complete"] is True, status


def test_symlinked_user_config_dir_with_no_extra_is_a_gap(backup_env, tmp_path):
    """Section 6g never follows a symlinked config dir; with no extra entry for its
    real directory, nothing backs it up, and the run says so."""
    home = backup_env["home"]
    real = home / "cfg-real"
    real.mkdir()
    (real / "ego.local.yaml").write_text("cadence: 2\n")
    (home / ".genesis" / "config").symlink_to(real, target_is_directory=True)
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_skipped"] == 1, status


def test_user_config_copy_from_before_a_passphrase_rotation_is_reencrypted(backup_env, tmp_path):
    """A kept copy is compared by decrypted content: one the current passphrase
    cannot open (made before a rotation) is re-encrypted, even with a newer mtime,
    so every copy in a snapshot opens with the passphrase restore will use."""
    _seed_user_config(backup_env["home"])
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    assert _run_local(backup_env, offsite).returncode == 0
    copy = _repo(backup_env) / "user_config" / "ego.local.yaml.gpg"
    copy.unlink()
    subprocess.run(
        ["gpg", "--batch", "--yes", "--quiet", "--passphrase", "oldpass", "--symmetric", "-o", str(copy), "-"],
        input=b"cadence: 3\n",
        env={**os.environ, "GNUPGHOME": str(backup_env["home"] / ".gnupg")},
        capture_output=True,
        check=True,
    )
    future = time.time() + 3600
    os.utime(copy, (future, future))
    assert _run_local(backup_env, offsite).returncode == 0
    assert _gpg(backup_env["home"], "-d", str(copy)) == b"cadence: 2\n"


def test_user_config_names_restore_cannot_read_are_gaps(backup_env, tmp_path):
    """A name outside the off-site restore rule is reported as a gap and never
    uploaded, rather than uploaded and then silently skipped on recovery."""
    cfg = _seed_user_config(backup_env["home"])
    (cfg / "network+dns.yaml").write_text("a\n")
    (cfg / "-dash.yaml").write_text("b\n")
    offsite = tmp_path / "offsite"
    offsite.mkdir()
    proc = _run_local(backup_env, offsite)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    names = {p.name for p in (_repo(backup_env) / "user_config").iterdir()}
    assert names == {"ego.local.yaml.gpg", "modules__tool.yaml.gpg"}, names
    status = _status(backup_env)
    assert status["extras_complete"] is False and status["extra_dirs_skipped"] == 2, status


def test_user_config_restore_refuses_a_bak_payload(backup_env, tmp_path):
    """Backup never writes *.bak-* copies, so restore refuses one."""
    src = tmp_path / "only-config"
    (src / "user_config").mkdir(parents=True)
    for name in ("ego.local.yaml.bak-20260101.gpg", "ego.local.yaml.gpg"):
        _gpg(backup_env["home"], "--symmetric", "-o", str(src / "user_config" / name), "-", data=b"c\n")
    fresh = tmp_path / "fresh"
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    cfg = fresh / ".genesis" / "config"
    assert (cfg / "ego.local.yaml").read_text() == "c\n", r.stdout[-3000:]
    assert not (cfg / "ego.local.yaml.bak-20260101").exists()
    assert "unexpected payload ego.local.yaml.bak-20260101.gpg" in r.stdout, r.stdout[-3000:]


def test_a_user_config_dir_holding_no_ciphertext_is_not_a_payload(backup_env, tmp_path):
    """A user_config/ with only a README is nothing restore can apply."""
    src = tmp_path / "readme-only"
    (src / "user_config").mkdir(parents=True)
    (src / "user_config" / "README").write_text("notes\n")
    fresh = tmp_path / "fresh"
    (fresh / ".genesis").mkdir(parents=True)
    (fresh / "genesis").mkdir()
    (fresh / "tmp").mkdir()
    (fresh / ".gnupg").mkdir(mode=0o700)
    r = subprocess.run(
        ["bash", str(_RESTORE), "--from", str(src)],
        env=_fresh_restore_env(backup_env, fresh),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode != 0 and "no restorable payloads" in r.stdout + r.stderr, r.stdout[-2000:]


def test_core_overlap_leaves_out_only_the_named_entry(tmp_path):
    """The legacy-archive exception sets aside the config entry alone: a config dir
    inside the checkout (GENESIS_DIR=~/.genesis) still overlaps the checkout."""
    home = tmp_path / "home"
    (home / ".genesis" / "config").mkdir(parents=True)
    core = _BACKUP.parent / "lib" / "backup_core_paths.sh"
    cfg = str(home / ".genesis" / "config")
    # The checkout at the config path itself: its own entry still protects it.
    for gdir, want_rc in ((home / "genesis", 1), (home / ".genesis", 0), (home / ".genesis" / "config", 0)):
        env = {
            **os.environ,
            "HOME": str(home),
            "GENESIS_DIR": str(gdir),
            "TRANSCRIPT_DIR": str(home / "t"),
            "_SCRIPT_DIR": str(_BACKUP.parent),
        }
        env.pop("GENESIS_HOME", None)
        proc = subprocess.run(
            ["bash", "-c", f'source "{core}"; backup_core_overlap "$1" config', "x", cfg],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == want_rc, (gdir, proc.stdout, proc.stderr)
    # Without the argument, the config dir is itself a core path.
    proc = subprocess.run(
        ["bash", "-c", f'source "{core}"; backup_core_overlap "$1"', "x", cfg],
        env={**env, "GENESIS_DIR": str(home / "genesis")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
