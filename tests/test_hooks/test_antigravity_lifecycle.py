"""Contract for attended Antigravity context. Use synthetic homes and content only."""

import json
import subprocess
from pathlib import Path

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("GENESIS_CC_SESSION", "GENESIS_SESSION_ORIGIN", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "scripts/hooks"))
    return private_module("agy_lifecycle", ROOT / "scripts/hooks/antigravity_lifecycle.py")


@pytest.fixture
def event(tmp_path):
    folder = tmp_path / ".gemini/antigravity-cli/brain/control"
    folder.mkdir(parents=True)
    return dict(conversationId="control", rootConversationId="control", cwd=str(tmp_path),
                artifactDirectoryPath=str(folder), hookEventName="SessionStart")


def test_rules_fit_and_reassemble(lifecycle):
    original = (ROOT / "CLAUDE.md").read_bytes()
    left, right = lifecycle.rules(original)
    assert right.startswith("## ")
    assert (left + right).encode() == original
    assert all(len(chunk.encode()) < 45_000 for chunk in (left, right))
    with pytest.raises(ValueError):
        lifecycle.rules(("😀" * 12_000 + "\n## Next\n").encode())


@pytest.mark.parametrize("args", [[], ["--no-server"], ["--model", "test"], ["--no-server", "--model", "test"],
                                  ["-i", "hello"], ["--prompt-interactive", "hello"],
                                  ["-c"], ["--continue"]])
def test_attended_grammar(lifecycle, args, tmp_path):
    assert lifecycle.interactive(args)
    settings = tmp_path / ".gemini/antigravity-cli/settings.json"
    settings.parent.mkdir(parents=True)
    for data in ('{"sharedServer":"on"}', '{"agentViewOnStart":true}', '[]', 'bad',
                 '{"sharedServer":"on","sharedServer":"off"}'):
        settings.write_text(data)
        assert not lifecycle.interactive(args)


@pytest.mark.parametrize("args", [["-p", "prompt"], ["--no-server", "--print", "p"], ["--model", "--prompt"],
                                  ["--unknown"], ["serve"], ["--model", "a", "--model", "b"],
                                  ["-i", "x", "-p", "y"], ["-i", "--print"], ["--prompt", "hi"], ["acp"]])
def test_ambiguous_launch(lifecycle, args):
    assert not lifecycle.interactive(args)


def test_resume_matches_root(lifecycle):
    cid = "12345678-0000-4000-9000-123456789abc"
    assert lifecycle.interactive(["--conversation", cid], cid)
    for args in (["--conversation", "a" + cid[1:]], ["--conversation"],
                 ["--conversation", cid, "-p"], ["--continue", "--print"], ["-c", "-c"]):
        assert not lifecycle.interactive(args, cid)
    assert not lifecycle.interactive(["--conversation", "bad"], "bad")


@pytest.mark.parametrize("change", ["GENESIS_CC_SESSION", "GENESIS_SESSION_ORIGIN", "GENESIS_BUILDER_KEY",
                                    "subagent", "missing", "wrong-dir", "background", "wrong-binary"])
def test_no_private_context(lifecycle, event, monkeypatch, change):
    monkeypatch.setattr(lifecycle, "attended", lambda pin, cid: change not in {"background", "wrong-binary"})
    monkeypatch.setattr(lifecycle, "startup", lambda *args: pytest.fail("private renderer called"))
    if change == "subagent":
        event["rootConversationId"] = "parent"
    elif change == "missing":
        del event["rootConversationId"]
    elif change == "wrong-dir":
        event["artifactDirectoryPath"] += "/elsewhere"
    else:
        monkeypatch.setenv(change, "1")
    messages = lifecycle.start(event)
    assert all("Genesis guards" in message for message in messages)


def test_one_message_per_part_and_no_cc_identity(lifecycle, event, monkeypatch):
    calls = []

    def run(argv, payload):
        assert not payload.get("session_id")
        calls.append(argv)
        return payload["external_tag"] if argv[-1] == "charter" else "fixture " + " ".join(argv)

    monkeypatch.setattr(lifecycle, "run", run)
    monkeypatch.setattr(lifecycle, "attended", lambda pin, cid: True)
    messages = lifecycle.start(event)
    assert len(messages) == 10
    assert all(len(text.encode()) < 45_000 for text in messages)
    assert "Genesis guards" in messages[0] and "pin " in messages[0]
    assert "registration unavailable" in messages[3] and "control" not in messages[3]
    expected = ["soul", "steering", "learned_rules_context.py", "identity-user", "knowledge", "surface_handoffs.py"]
    assert [msg.split()[-1] for msg in messages[4:]] == expected
    assert sorted(argv[-1] for argv in calls) == sorted(["charter", *expected])


def test_launcher_skips_python_for_empty_later_invocation(tmp_path, event):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    (tmp_path / ".agents").mkdir()
    event.update(hookEventName="PreInvocation", invocationNum=1)
    config = json.loads((ROOT / ".agents/hooks.json").read_text())
    command = config["genesis-safety-guards"]["PreInvocation"][0]["command"]
    output = subprocess.check_output(["sh", "-c", command], cwd=tmp_path, input=json.dumps(event), text=True)
    assert json.loads(output) == {}


def test_real_startup_is_read_only(lifecycle, event, tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "attended", lambda pin, cid: True)
    home = tmp_path / ".genesis"
    home.mkdir()
    (home / "cc_context_enabled").touch()
    (home / "essential_knowledge.md").write_text("local-knowledge-marker")
    (home / "cc_fallback_state.json").write_text(json.dumps(dict(is_fallback=True)))
    signal = home / "last_resume_signal.json"
    original = json.dumps(dict(signal="private-resume-marker")).encode()
    signal.write_bytes(original)
    messages = lifecycle.start(event)
    assert signal.read_bytes() == original
    assert "private-resume-marker" not in "".join(messages)
    for part in ("charter", "soul", "steering", "identity-user", "knowledge"):
        matches = [msg for msg in messages if msg.startswith(f"[genesis-ctx:{part}]")]
        assert len(matches) == 1, part
        assert len(matches[0].encode()) < 45_000
    assert "registration unavailable" in messages[3] and "control" not in messages[3]
    assert "local-knowledge-marker" in "".join(messages)
    assert "still runs on native Claude" not in "".join(messages)
    assert not (home / "session_start").exists()
    assert not (home / "sessions").exists()


def test_foreign_parent_cannot_request_context(lifecycle):
    assert not lifecycle.attended(lifecycle.antigravity_pin())


def test_over_budget_or_broken_part_degrades_separately(lifecycle, monkeypatch):
    for output in (b"a" * 45_000, b"\xff", b"a\x00"):
        monkeypatch.setattr(subprocess, "run", lambda *a, output=output, **kw: subprocess.CompletedProcess([], 0, stdout=output))
        assert lifecycle.run(("fixture.py",), {}) == "Genesis context unavailable for fixture.py."


def test_screen_each_part_and_fail_closed(lifecycle, monkeypatch):
    from genesis.security import output_scanner

    def simulate(argv, **kwargs):
        text = "ghp_" + "x" * 36 if "soul" in argv else "clean"
        return subprocess.CompletedProcess(argv, 0, stdout=text.encode())

    monkeypatch.setattr(subprocess, "run", simulate)
    parts = lifecycle.startup({})
    assert "unavailable" in parts[3]
    assert parts[4] == "clean"
    monkeypatch.setattr(output_scanner, "redact_credentials", lambda text: 1 / 0)
    assert "unavailable" in lifecycle.run(("fixture.py",), {})
    assert lifecycle.startup({})[0] == "Genesis withheld the project rules. Stop and tell the owner before acting."


def test_interrupted_external_input_never_launches_claude(lifecycle, tmp_path):
    home = tmp_path / ".genesis"
    home.mkdir()
    (home / "cc_context_enabled").touch()
    args = [lifecycle.sys.executable, "-E", "-B", str(ROOT / "scripts/genesis_session_context.py"),
            "--external-context", "--part", "charter"]
    assert not subprocess.check_output(args, input=b"{", timeout=10)
    assert not (home / "session_start").exists()


def test_unattended_launcher_serializes_status_only(lifecycle, tmp_path, event):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    (tmp_path / ".agents").mkdir()
    venv = tmp_path / ".venv/bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(lifecycle.sys.executable)
    config = json.loads((ROOT / ".agents/hooks.json").read_text())
    command = config["genesis-safety-guards"]["SessionStart"][0]["command"]
    output = subprocess.check_output(["sh", "-c", command], cwd=tmp_path, input=json.dumps(event), text=True)
    (status,) = lifecycle.start(event)
    assert "withheld" in status
    assert json.loads(output) == {"injectSteps": [{"systemMessage": {"systemMessage": status}}]}


@pytest.mark.parametrize("number", [1, 100, False, -1, 0.0, "0", None])
def test_later_or_malformed_turn_never_calls_renderers(lifecycle, event, monkeypatch, number):
    monkeypatch.setattr(lifecycle, "run", lambda *_: pytest.fail("unexpected context"))
    monkeypatch.setattr(lifecycle, "attended", lambda pin, cid: True)
    event.update(hookEventName="PreInvocation", invocationNum=number, lastUserInput="fixture")
    assert lifecycle.turn(event) == []


@pytest.mark.parametrize("mode", ["subagent", "dispatch", "unverified", "top", "confirmed"])
def test_turn_zero_routes_once(lifecycle, event, monkeypatch, mode, tmp_path):
    calls = []
    path = tmp_path / "confirmed.db"
    if mode == "confirmed":
        monkeypatch.setattr(lifecycle, "session_tag", lambda _: ("context withheld", path))

    def run(argv, payload):
        expected = dict(hook_event_name="UserPromptSubmit", cwd=event["cwd"], prompt="one marker")
        if argv[0] == "proactive_memory_hook.py" and mode == "confirmed":
            expected.update(external_client="antigravity", session_id=event["conversationId"],
                            heartbeat_db_path=str(path))
        assert payload == expected
        calls.append(argv)
        return argv[0]

    monkeypatch.setattr(lifecycle, "run", run)
    monkeypatch.setattr(lifecycle, "attended", lambda pin, cid: mode != "unverified")
    event.update(hookEventName="PreInvocation", invocationNum=0, lastUserInput="one marker")
    if mode == "subagent":
        event["rootConversationId"] = "parent"
    if mode == "dispatch":
        monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    result = lifecycle.turn(event)
    if mode in ("top", "confirmed"):
        expected_tag = "registration unavailable" if mode == "top" else "context withheld"
        assert expected_tag in result[0] and "control" not in result[0]
        assert result[1:] == ["genesis_urgent_alerts.py", "proactive_memory_hook.py",
                              "hooks/skill_injection_hook.py", "review_enforcement_prompt.py"]
        assert ("proactive_memory_hook.py", "--recall-only") in calls
        assert len(calls) == 4
    else:
        assert not result and not calls


def test_turn_uses_real_readers_without_cc_state(lifecycle, event, tmp_path, monkeypatch):
    home = tmp_path / ".genesis"
    home.mkdir()
    (home / "cc_context_enabled").touch()
    (home / "session_start").write_text("other-session")
    monkeypatch.setenv("GENESIS_PROACTIVE_HOOK_MODE", "off")
    monkeypatch.setattr(lifecycle, "attended", lambda pin, cid: True)
    event.update(hookEventName="PreInvocation", invocationNum=0, lastUserInput="implement a feature")
    result = lifecycle.turn(event)
    assert any("Clock:" in msg and "Started:" not in msg for msg in result)
    assert any("[Process]" in msg for msg in result)
    assert (home / "session_start").read_text() == "other-session"
    assert not (home / "sessions").exists()
    assert not (home / "skill_catalog.json").exists()


def test_review_runs_in_worktree_without_prompt_input(lifecycle, event, monkeypatch):
    payload = dict(cwd=event["cwd"], prompt="private user input")

    def inspect(argv, *, input, cwd, **kwargs):
        if argv[3].endswith("review_enforcement_prompt.py"):
            assert cwd == Path(event["cwd"])
            assert input == b""
        else:
            assert cwd == ROOT
            assert json.loads(input) == payload
        return subprocess.CompletedProcess(argv, 0, stdout=b"ok")

    monkeypatch.setattr(subprocess, "run", inspect)
    for argv in lifecycle._TURN:
        assert lifecycle.run(argv, payload) == "ok"


def test_unshaped_known_value_and_broken_loader_are_withheld(lifecycle, tmp_path, monkeypatch):
    import secret_values

    private = "sample-value-without-a-key-prefix"
    fixture = tmp_path / "secrets.env"
    fixture.write_text(f"TEST_PASSWORD={private}\n")
    monkeypatch.setenv("SECRETS_PATH", str(fixture))
    monkeypatch.setattr(secret_values, "_pairs", None)
    with pytest.raises(ValueError):
        lifecycle.checked(private)
    assert lifecycle.checked("safe sibling") == "safe sibling"
    monkeypatch.setattr(secret_values, "_pairs", None)
    monkeypatch.setattr(secret_values, "_LOADER", tmp_path / "missing.py")
    with pytest.raises(ValueError):
        lifecycle.checked("unknown")


def test_rendered_parts_withhold_clipped_tokens(lifecycle, monkeypatch):
    import secret_values

    private = "fixture-value-with-no-provider-prefix"
    monkeypatch.setattr(secret_values, "_pairs", [(private, "[filtered]")])
    for fragment in (private, private[:-1], private[:secret_values.PARTIAL_MIN], "safe sibling"):
        monkeypatch.setattr(subprocess, "run", lambda *_a, value=fragment, **_kw: subprocess.CompletedProcess(
            [], 0, stdout=f"{value} … truncated".encode()
        ))
        rendered = lifecycle.run(("child.py",), {})
        if fragment == "safe sibling":
            assert fragment in rendered
        else:
            assert fragment not in rendered and "unavailable" in rendered


def test_identity_screened_before_clipping(lifecycle, tmp_path, monkeypatch, capsys):
    import io
    import sys

    import secret_values

    child = private_module("identity_child", ROOT / "scripts/genesis_session_context.py")
    flag = tmp_path / "enabled"
    flag.touch()
    monkeypatch.setattr(child, "_FLAG", flag)
    monkeypatch.setattr(child, "_IDENTITY_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["child", "--external-context", "--part", "identity-user"])
    private = "synthetic known value with spaces"
    monkeypatch.setattr(secret_values, "_pairs", [(private, "[filtered]")])

    def emit(text):
        (tmp_path / "USER.md").write_text(text)
        monkeypatch.setattr(sys, "stdin", io.StringIO('{"genesis_external":true}'))
        child._finish_part(*child._emit_body())
        return capsys.readouterr().out

    room = emit("z" * 14000).count("z")
    assert 8000 < room < 10000
    (tmp_path / "CONVERSATION.md").write_text("sibling in same part")
    for shift in (0, 1, len(private) // 2):
        text = "z" * (room - len(private) + shift) + private + "a" * 5000
        with pytest.raises(SystemExit):
            emit(text)
        output = capsys.readouterr().out
        assert "synthetic" not in output and "sibling in same part" not in output
    assert "safe sibling" in emit("safe sibling")


def test_relative_secrets_bound_to_primary(lifecycle, tmp_path, monkeypatch):
    import secret_values

    primary = tmp_path / "primary"
    primary.mkdir()
    linked = tmp_path / "linked"
    linked.mkdir()
    monkeypatch.chdir(linked)
    monkeypatch.setattr(lifecycle, "SCRIPTS", primary / "scripts")
    monkeypatch.setattr(secret_values, "_pairs", None)
    private = "opaque-fixture-value-not-shaped"
    (primary / "fixture.env").write_text(f"TEST_PASSWORD={private}\n")
    monkeypatch.setenv("SECRETS_PATH", "fixture.env")
    lifecycle.bind_secrets()
    with pytest.raises(ValueError):
        lifecycle.checked(private)
    assert lifecycle.os.environ["SECRETS_PATH"] == str(primary / "fixture.env")


def test_bad_override_does_not_drop_guard_notes(lifecycle, event, monkeypatch, capsys):
    import io
    import sys

    import secret_values

    monkeypatch.setenv("SECRETS_PATH", "~nonexistent-genesis-fixture/fixture.env")
    monkeypatch.setattr(secret_values, "_pairs", None)
    event.update(hookEventName="PreInvocation", invocationNum=1)
    lifecycle.notes.append(event, "control note")
    monkeypatch.setattr(sys, "argv", ["hook", "PreInvocation"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(event).encode())))
    lifecycle.main()
    assert "control note" in capsys.readouterr().out
    with pytest.raises(ValueError):
        lifecycle.checked("cannot verify")
