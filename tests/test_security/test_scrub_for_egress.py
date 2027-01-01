"""scrub_for_egress: what leaves for a provider that may keep it (spec D19 to D28).

Every value here is made up. Credential-shaped strings are built from repeated
characters so they carry no entropy.
"""

from __future__ import annotations

import logging
import statistics
import time
from pathlib import Path

import pytest

from genesis.routing.call_scope import ROUTE_CALL
from genesis.security import egress_scrub as es
from genesis.security import egress_scrub_config

KNOWN = "known-install-value-7f3a9c"  # a made-up secrets.env value


class _Values:
    """Stands in for scripts/hooks/secret_values.py."""

    def __init__(self, pairs=((KNOWN, "[secrets.env:EXAMPLE_TOKEN]"),)):
        self.pairs = list(pairs)

    def _load(self):
        return self.pairs

    def redact(self, text, *, partial=False):
        for needle, placeholder in self.pairs:
            text = text.replace(needle, placeholder)
        return text


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    home = tmp_path / "genesis-home"
    (home / "config").mkdir(parents=True)
    monkeypatch.setenv("GENESIS_HOME", str(home))
    monkeypatch.delenv(egress_scrub_config.KILL_SWITCH, raising=False)
    monkeypatch.setattr(es, "_values_module", _Values())
    monkeypatch.setattr(es, "_failure", None)
    es._file_cache.clear()
    egress_scrub_config._WARNED.clear()
    return home


CREDENTIALS = [
    "ghp_" + "a" * 36,  # pragma: allowlist secret
    "gsk_" + "b" * 40,  # pragma: allowlist secret
    "sk-" + "c" * 40,  # pragma: allowlist secret
    "AKIA" + "K" * 16,  # pragma: allowlist secret
    "xoxb-" + "2" * 24,  # pragma: allowlist secret
    "AIza" + "m" * 35,  # pragma: allowlist secret
    "glpat-" + "E1b2" * 5,  # pragma: allowlist secret
]
PLANTED_REVERSIBLE = [
    "dana.example@mail.example.org",
    "+14155550199",
    "(415) 555-0199",
    "415-555-0199",
    "415.555.0199",
    "192.168.7.20",
    "/home/exampleuser",
    "123-45-6789",
    "ACME-PRIVATE-HOST-42",
    "Quentin",
]
CARD = "4111 1111 1111 1111"


def _planted_prompt(home) -> str:
    (home / "release-fingerprints.txt").write_text("# made up\nACME-PRIVATE-HOST-\\d+\n")
    (home / "config" / "SCRUB_NAMES.txt").write_text("Quentin\n")
    filler = "\n".join(
        f"    result_{i} = compute(value_{i}, version='3.11.4.{i % 9}')  # step {i}"
        for i in range(400)
    )
    planted = "\n".join(
        [
            f'token = "{CREDENTIALS[0]}"',
            f"export GROQ_API_KEY={CREDENTIALS[1]}",
            f"Authorization: Bearer {CREDENTIALS[2]}",
            f"aws_access_key_id = {CREDENTIALS[3]}",
            f"slack: {CREDENTIALS[4]}",
            f"google key {CREDENTIALS[5]}",
            f"gitlab {CREDENTIALS[6]}",
            f"known {KNOWN}",
            "mail dana.example@mail.example.org about it",
            "phones +14155550199 / (415) 555-0199 / 415-555-0199 / 415.555.0199",
            "db at 192.168.7.20:5432",
            'File "/home/exampleuser/project/app.py", line 3',
            f"card {CARD} ssn 123-45-6789",
            "host ACME-PRIVATE-HOST-42 reached by Quentin",
        ]
    )
    return filler[: len(filler) // 2] + "\n" + planted + "\n" + filler[len(filler) // 2 :]


def test_planted_corpus_leaves_none_of_the_18(_isolated):
    """A11: none of the 18 planted items is in the output."""
    out, restore = es.scrub_for_egress([{"role": "user", "content": _planted_prompt(_isolated)}])
    text = out[0]["content"]
    for item in [*CREDENTIALS, KNOWN, CARD, *PLANTED_REVERSIBLE]:
        assert item not in text, item
    assert "4111" not in text
    assert restore.counts["PHONE"] == 4


def test_clean_code_and_log_text_is_unchanged():
    """A12: version strings, a public address, format escapes and boundary
    markers pass through untouched."""
    lines = [f"INFO 2026-12-30 pkg 3.11.4.{i} loaded from cache" for i in range(20)]
    lines += [f"    total += row[{i}] * weight  # 8.8.8.8 resolver" for i in range(170)]
    lines += ['printf("%02d:%02d", h, m);', "<external-content>quoted page</external-content>"]
    lines += [f"def step_{i}(x): return x + {i}" for i in range(8)]
    text = "\n".join(lines)
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    assert out[0]["content"] == text
    assert restore.counts == {}


def test_restore_puts_values_back_keeps_markers_and_counts_altered():
    """A13 and AM-5."""
    out, restore = es.scrub_for_egress(
        [{"role": "user", "content": f"mail dana.example@mail.example.org key {CREDENTIALS[0]}"}]
    )
    sent = out[0]["content"]
    placeholder = sent.split()[1]
    assert placeholder.startswith("<EMAIL_")
    reply = f"Wrote to {placeholder}; the key was [REDACTED]; also <EMAIL_zzz_99>"
    restored = restore(reply)
    assert "dana.example@mail.example.org" in restored
    assert "[REDACTED]" in restored
    assert "<EMAIL_zzz_99>" in restored
    assert restore.altered == 1


def test_same_value_gets_the_same_placeholder_within_a_call():
    out, _ = es.scrub_for_egress(
        [
            {"role": "system", "content": "owner dana.example@mail.example.org"},
            {"role": "user", "content": "reply to dana.example@mail.example.org"},
        ]
    )
    first = out[0]["content"].split()[-1]
    assert out[1]["content"].endswith(first)


def test_text_parts_scrubbed_and_other_parts_unchanged():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    out, _ = es.scrub_for_egress(
        [{"role": "user", "content": [{"type": "text", "text": "ip 10.1.2.3"}, image]}]
    )
    assert "10.1.2.3" not in out[0]["content"][0]["text"]
    assert out[0]["content"][1] == image


def test_input_messages_are_not_modified():
    messages = [{"role": "user", "content": "ip 10.1.2.3"}]
    es.scrub_for_egress(messages)
    assert messages == [{"role": "user", "content": "ip 10.1.2.3"}]


def test_a_credential_left_by_the_scrub_fails_it(monkeypatch):
    """D26: with the credential scrubbers stubbed to miss, the residue check refuses."""
    from genesis.security import output_scanner, prose_scrub

    monkeypatch.setattr(prose_scrub, "scrub_prose_status", lambda text: (text, "ok"))
    monkeypatch.setattr(output_scanner, "redact_credentials", lambda text: (text, []))
    with pytest.raises(es.ScrubFailed, match="credential left"):
        es.scrub_for_egress([{"role": "user", "content": f"key {CREDENTIALS[0]}"}])


def test_an_escaped_known_value_fails_the_residue_check():
    escaped = KNOWN.replace("-", "\\u002d")
    with pytest.raises(es.ScrubFailed, match="known value left"):
        es.scrub_for_egress([{"role": "user", "content": f"value {escaped}"}])


def test_no_known_values_is_not_a_failure(monkeypatch):
    """D25: an install whose secrets.env yields nothing skips class (b)."""
    monkeypatch.setattr(es, "_values_module", _Values(pairs=()))
    out, _ = es.scrub_for_egress([{"role": "user", "content": "ip 10.1.2.3"}])
    assert "10.1.2.3" not in out[0]["content"]


def test_missing_names_and_fingerprint_files_mean_none():
    out, _ = es.scrub_for_egress([{"role": "user", "content": "Quentin wrote it"}])
    assert out[0]["content"] == "Quentin wrote it"


def test_names_match_whole_words_case_insensitively(_isolated):
    (_isolated / "config" / "SCRUB_NAMES.txt").write_text("Quentin\n# comment\n\n")
    out, _ = es.scrub_for_egress([{"role": "user", "content": "QUENTIN and Quentinella"}])
    assert "QUENTIN" not in out[0]["content"]
    assert "Quentinella" in out[0]["content"]


def test_an_unreadable_names_file_fails_closed(_isolated):
    (_isolated / "config" / "SCRUB_NAMES.txt").mkdir()
    with pytest.raises(es.ScrubFailed, match="unreadable"):
        es.scrub_for_egress([{"role": "user", "content": "text"}])


def test_detectors_that_cannot_load_fail_the_scrub(monkeypatch):
    def broken():
        raise ImportError("gone")

    monkeypatch.setattr(es, "_reversible_patterns", broken)
    with pytest.raises(es.ScrubFailed, match="detectors did not load"):
        es.scrub_for_egress([{"role": "user", "content": "text"}])


def _set_mode(monkeypatch, tmp_path, text):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "egress_scrub.yaml").write_text(text)
    monkeypatch.setattr(egress_scrub_config, "repo_root", lambda: repo)


def test_enforce_sends_scrubbed_text_and_clears_a_standing_failure(monkeypatch, tmp_path):
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    monkeypatch.setattr(es, "_failure", {"cause": "earlier", "since": 0})
    prepared = es.prepare_for_send([{"role": "user", "content": "ip 10.1.2.3"}], "p")
    assert prepared is not None
    assert "10.1.2.3" not in prepared[0][0]["content"]
    assert es.failure() is None


def test_report_only_sends_text_unchanged_and_logs_counts(monkeypatch, tmp_path, caplog):
    """A18."""
    _set_mode(monkeypatch, tmp_path, "mode: report_only\n")
    with caplog.at_level(logging.INFO, logger="genesis.security.egress_scrub"):
        assert es.prepare_for_send([{"role": "user", "content": "ip 10.1.2.3"}], "p") is None
    assert "report-only for p: IP=1" in caplog.text
    assert "10.1.2.3" not in caplog.text


def test_invalid_mode_enforces(monkeypatch, tmp_path):
    """A18."""
    _set_mode(monkeypatch, tmp_path, "mode: sometimes\n")
    assert egress_scrub_config.mode() == "enforce"
    assert es.prepare_for_send([{"role": "user", "content": "ip 10.1.2.3"}], "p") is not None


def test_unreadable_settings_enforce(monkeypatch, tmp_path):
    _set_mode(monkeypatch, tmp_path, "mode: [unclosed\n")
    assert egress_scrub_config.mode() == "enforce"


def test_environment_switch_reads_as_off(monkeypatch, tmp_path):
    """A18."""
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    monkeypatch.setenv(egress_scrub_config.KILL_SWITCH, "1")
    assert es.prepare_for_send([{"role": "user", "content": "ip 10.1.2.3"}], "p") is None


def test_a_failure_stands_until_the_next_success(monkeypatch, tmp_path):
    """D25: the alert's source."""
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    monkeypatch.setattr(
        es,
        "scrub_for_egress",
        lambda messages, **_kw: (_ for _ in ()).throw(es.ScrubFailed("credential scrubber unavailable")),
    )
    with pytest.raises(es.ScrubFailed):
        es.prepare_for_send([{"role": "user", "content": "x"}], "p")
    assert es.failure()["cause"] == "credential scrubber unavailable"
    monkeypatch.undo()
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    monkeypatch.setattr(es, "_values_module", _Values())
    es.prepare_for_send([{"role": "user", "content": "y"}], "p")
    assert es.failure() is None


def test_one_routed_call_shares_one_salt_and_calls_do_not(monkeypatch, tmp_path):
    """D21: the providers of one routed call see the same placeholders; another
    call, or a delegate called on its own, gets another salt."""
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    messages = [{"role": "user", "content": "ip 10.1.2.3"}]
    scope = ROUTE_CALL.set("walk-1")
    try:
        first = es.prepare_for_send(messages, "a")
        second = es.prepare_for_send(messages, "b")
    finally:
        ROUTE_CALL.reset(scope)
    assert first[0] == second[0]
    assert second[1]("x " + first[0][0]["content"].split()[-1]) == "x 10.1.2.3"
    scope = ROUTE_CALL.set("walk-2")
    try:
        third = es.prepare_for_send(messages, "a")
    finally:
        ROUTE_CALL.reset(scope)
    assert third[0] != first[0]


def test_speed_on_the_planted_prompt(_isolated):
    """A19: median of 20 runs under 250 ms."""
    messages = [{"role": "user", "content": _planted_prompt(_isolated)}]
    es.scrub_for_egress(messages)
    times = []
    for _ in range(20):
        start = time.perf_counter()
        es.scrub_for_egress(messages)
        times.append(time.perf_counter() - start)
    assert statistics.median(times) < 0.25


def test_withheld_text_is_flagged_and_raises_no_alert(monkeypatch, tmp_path):
    """AM-20: a text the scrub withholds for what it holds is flagged withheld,
    does not stand as the alert, and clears one that stood."""
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    escaped = KNOWN.replace("-", "\\u002d")
    monkeypatch.setattr(es, "_failure", {"cause": "earlier", "since": 0})
    with pytest.raises(es.ScrubFailed) as caught:
        es.prepare_for_send([{"role": "user", "content": f"value {escaped}"}], "p")
    assert caught.value.withheld is True
    assert es.failure() is None


def test_a_scrubber_that_cannot_load_is_not_withheld(monkeypatch):
    """AM-20: the policy missing is a scrub that cannot run, not withheld text."""
    from genesis.security import prose_scrub

    monkeypatch.setattr(prose_scrub, "available", lambda: False)
    with pytest.raises(es.ScrubFailed) as caught:
        es.scrub_for_egress([{"role": "user", "content": "text"}])
    assert caught.value.cause == "credential scrubber unavailable"
    assert caught.value.withheld is False


def test_a_shape_left_next_to_a_placeholder_is_caught_on_a_later_pass():
    """Measured in a real backlog: once an address becomes a placeholder, the
    tail beside it ("-@host.example.com") reads as an address of its own."""
    from genesis.security.output_scanner import _LEAVING_LOCATIONS

    text = "addr dana@mail.example.org-@relay.example.com end"
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert not dict(_LEAVING_LOCATIONS)["email"].search(sent)
    assert restore(sent) == text


def test_a_digit_fingerprint_cannot_break_a_held_placeholder(_isolated):
    """A fingerprint pattern that matches digits runs after the address is held:
    it must not match inside the held placeholder."""
    (_isolated / "release-fingerprints.txt").write_text("\\b0\\b\n")
    text = "mail dana@mail.example.org today"
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert sent.startswith("mail <EMAIL_") and sent.endswith("> today")
    assert restore(sent) == text


def test_a_names_file_that_cannot_be_checked_fails_closed(_isolated):
    """A folder that cannot be searched hides whether the file exists: fail closed."""
    config = _isolated / "config"
    (config / "SCRUB_NAMES.txt").write_text("Quentin\n")
    config.chmod(0)
    try:
        with pytest.raises(es.ScrubFailed, match="unreadable"):
            es.scrub_for_egress([{"role": "user", "content": "text"}])
    finally:
        config.chmod(0o755)


def test_private_use_characters_in_the_input_cannot_forge_or_break_a_placeholder():
    """Security review W3: the hold marks are chosen from characters the text lacks."""
    forged = "".join(chr(c) for c in (0xE000, 0xE100, 0xE001, 0xE000, 0xE105, 0xE001))
    text = f"x {forged} y dana@mail.example.org"
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert sent.startswith(f"x {forged} y <EMAIL_")
    assert restore(sent) == text


def test_a_known_values_loader_that_cannot_run_fails_the_scrub(monkeypatch, tmp_path):
    """Security review W2, final review F2: the wrapper reports a loader failure as
    no values; the loader is asked itself, and its failure is a scrub that cannot run."""
    import genesis.env

    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("EXAMPLE_TOKEN=made-up-value-long-enough\n")
    monkeypatch.setattr(genesis.env, "secrets_path", lambda: secrets_file)
    broken = tmp_path / "plugins" / "x" / "bin" / "known_values.py"
    broken.parent.mkdir(parents=True)
    broken.write_text("def repo_root(explicit=None):\n    raise OSError('cannot read')\n")
    values = _Values(pairs=())
    values._LOADER = broken
    monkeypatch.setattr(es, "_values_module", values)
    monkeypatch.setattr(es, "_values_stamp", None)
    with pytest.raises(es.ScrubFailed) as caught:
        es.scrub_for_egress([{"role": "user", "content": "text"}])
    assert caught.value.cause == "known values did not load"
    assert caught.value.withheld is False


def test_the_shipped_secrets_template_is_not_a_failure(monkeypatch, tmp_path):
    """Final review F2, D25: a secrets file with no long secret values (the
    unfilled template) has nothing to redact; the scrub runs."""
    import shutil

    template = Path(__file__).resolve().parents[2] / "secrets.env.example"
    copy = tmp_path / "secrets.env"
    shutil.copy(template, copy)
    monkeypatch.setenv("SECRETS_PATH", str(copy))
    monkeypatch.setattr(es, "_values_module", None)
    monkeypatch.setattr(es, "_values_stamp", None)
    out, _ = es.scrub_for_egress([{"role": "user", "content": "ip 10.1.2.3"}])
    assert "10.1.2.3" not in out[0]["content"]


def test_known_values_are_read_again_when_the_secrets_file_changes(monkeypatch, tmp_path):
    """Security review W2: the loader caches per process; a changed file is reloaded."""
    import genesis.env

    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("A=1\n")
    monkeypatch.setattr(genesis.env, "secrets_path", lambda: secrets_file)
    values = _Values()
    values._pairs = "cached"
    monkeypatch.setattr(es, "_values_module", values)
    monkeypatch.setattr(es, "_values_stamp", None)
    es.scrub_for_egress([{"role": "user", "content": "text"}])
    assert values._pairs is None  # the cache was dropped for the new file


def test_a_changed_names_file_applies_within_the_same_call(monkeypatch, tmp_path, _isolated):
    """Security review N2."""
    _set_mode(monkeypatch, tmp_path, "mode: enforce\n")
    messages = [{"role": "user", "content": "Quentin wrote it"}]
    scope = ROUTE_CALL.set("walk-1")
    try:
        first = es.prepare_for_send(messages, "p")
        assert first[0][0]["content"] == "Quentin wrote it"
        (_isolated / "config" / "SCRUB_NAMES.txt").write_text("Quentin\n")
        second = es.prepare_for_send(messages, "p")
    finally:
        ROUTE_CALL.reset(scope)
    assert "Quentin" not in second[0][0]["content"]


def test_bare_string_and_input_text_parts_are_scrubbed():
    """Security review N3: both are text."""
    out, _ = es.scrub_for_egress(
        [{"role": "user", "content": ["ip 10.1.2.3", {"type": "input_text", "text": "ip 10.1.2.4"}]}]
    )
    assert "10.1.2.3" not in out[0]["content"][0]
    assert "10.1.2.4" not in out[0]["content"][1]["text"]


def test_off_mode_clears_a_standing_failure(monkeypatch, tmp_path):
    """Security review N8: nothing runs, so nothing is failing."""
    _set_mode(monkeypatch, tmp_path, "mode: 'off'\n")
    monkeypatch.setattr(es, "_failure", {"cause": "earlier", "since": 0})
    assert es.prepare_for_send([{"role": "user", "content": "x"}], "p") is None
    assert es.failure() is None


def test_report_only_sends_withheld_text_unchanged(monkeypatch, tmp_path, caplog):
    """Architect review SF1, D28: report_only never withholds."""
    _set_mode(monkeypatch, tmp_path, "mode: report_only\n")
    escaped = KNOWN.replace("-", "\\u002d")
    with caplog.at_level(logging.INFO, logger="genesis.security.egress_scrub"):
        assert es.prepare_for_send([{"role": "user", "content": f"value {escaped}"}], "p") is None
    assert "report-only for p: would withhold (known value left after scrub)" in caplog.text


def test_a_broken_credential_scrubber_is_a_scrub_that_cannot_run(monkeypatch):
    """Final review F1: a policy that reports an error is a scrub that cannot
    run, never withheld text."""
    from genesis.security import prose_scrub

    monkeypatch.setattr(prose_scrub, "scrub_prose_status", lambda text: (None, "error"))
    with pytest.raises(es.ScrubFailed) as caught:
        es.scrub_for_egress([{"role": "user", "content": "text"}])
    assert caught.value.cause == "credential scrubber failed"
    assert caught.value.withheld is False


def test_a_pattern_that_swallows_a_placeholder_is_restored_as_written(_isolated):
    """Final review F3: a wide pattern (here a fingerprint running to the end of
    the line) swallows an address held before it; the answer comes back as written."""
    (_isolated / "release-fingerprints.txt").write_text("ACME-[A-Z]+ .*\n")
    text = "ACME-HOST mail bob.x@corp.example.com now"
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert "bob.x" not in sent and "ACME" not in sent
    assert restore(sent) == text


def test_a_home_path_username_is_removed_whatever_it_holds():
    """Review 5: a username with a space, @ or apostrophe is removed whole (D20 d,
    as the outbound scanner redacts it), and the path comes back as written."""
    for text in (
        "open /Users/Jane Doe/Documents/plan.txt now",
        "ls /home/jdoe@corp.example/notes",
        "cat /home/obrien.x/notes",
    ):
        out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
        sent = out[0]["content"]
        for piece in ("Jane", "Doe", "jdoe", "corp.example", "obrien"):
            assert piece not in sent, (text, sent)
        assert restore(sent) == text


def test_a_value_a_json_string_cannot_hold_is_never_put_back():
    """Confirming review SF-1: a restored value with a quote would break the JSON
    answer it lands in, so it is replaced for good."""
    import json

    text = 'mail "jo hn"@example.com today'
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert "jo hn" not in sent and "[email withheld]" in sent
    answer = json.dumps({"note": sent})
    assert json.loads(restore(answer))["note"] == sent


def test_a_scrubber_that_raises_on_one_input_cannot_run(monkeypatch):
    """Confirming review SF-3 and review 5: a crash on this text alone, in the
    policy's first pass or in its decode check, is not withheld text."""
    from genesis.transcript_analytics import scrub as policy

    real = policy._scrub
    cases = (
        ("boom", lambda text: "boom" in text),
        ("line\\nboom", lambda text: "\nboom" in text),  # only the decoded form crashes
    )
    for text, crashes in cases:
        monkeypatch.setattr(
            policy, "_scrub", lambda t, crashes=crashes: policy._PLACEHOLDER if crashes(t) else real(t)
        )
        with pytest.raises(es.ScrubFailed) as caught:
            es.scrub_for_egress([{"role": "user", "content": text}])
        assert caught.value.cause == "credential scrubber failed"
        assert caught.value.withheld is False


def test_known_values_match_exactly_not_by_prefix(monkeypatch, tmp_path):
    """Review 5 (D20 b): with the real loader, a path-shaped secrets.env value
    replaces only itself, never every path that starts the same way."""
    value = "/home/exampleuser/.ssh/id_example_key"
    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text(f"EXAMPLE_SSH_KEY={value}\n")
    monkeypatch.setenv("SECRETS_PATH", str(secrets_file))
    monkeypatch.setattr(es, "_values_module", None)
    monkeypatch.setattr(es, "_values_stamp", None)
    text = f"key {value} and /home/exampleuser/project/x.py"
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert sent.count("[secrets.env:") == 1
    assert "/project/x.py" in restore(sent)


def test_the_policy_status_tells_withheld_from_error(monkeypatch):
    """Review 5: one status per outcome, so no crash is read as withheld text."""
    from genesis.security import prose_scrub
    from genesis.transcript_analytics import scrub as policy

    assert prose_scrub.scrub_prose_status("plain words")[1] == "ok"
    monkeypatch.setattr(policy, "_scrub", lambda text: policy._PLACEHOLDER)
    assert prose_scrub.scrub_prose_status("plain words") == (None, "error")


def test_settings_that_cannot_load_raise_the_alert(monkeypatch):
    """Review 5 (D25): a scrub that cannot read its mode sends nothing and says so."""
    import genesis.security.egress_scrub_config as config

    def broken():
        raise ImportError("gone")

    monkeypatch.setattr(config, "mode", broken)
    with pytest.raises(es.ScrubFailed):
        es.prepare_for_send([{"role": "user", "content": "x"}], "p")
    assert es.failure()["cause"].startswith("settings did not load")


def test_a_cached_failed_load_does_not_drop_known_values(monkeypatch, tmp_path):
    """Last review SF-1: the wrapper caches an empty list on a failed load; the
    loader's own values are used, so the scrub never sends them."""
    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("EXAMPLE_PASSPHRASE=bluefinch orchard meadow example\n")
    monkeypatch.setenv("SECRETS_PATH", str(secrets_file))
    monkeypatch.setattr(es, "_values_module", None)
    monkeypatch.setattr(es, "_values_stamp", None)
    values = es._known_values()
    es._load_known_values(values)  # a healthy load stamps the file
    values._pairs = []  # then a failed load is cached, the file unchanged
    for _ in range(2):
        out, _ = es.scrub_for_egress([{"role": "user", "content": "say bluefinch orchard meadow example"}])
        assert "bluefinch" not in out[0]["content"]


def test_a_match_ending_inside_a_placeholder_covers_all_of_it(_isolated):
    """#6303 review (c5113634834): a fingerprint that ends inside a held address
    takes the whole placeholder; nothing of a hold mark reaches the provider."""
    (_isolated / "release-fingerprints.txt").write_text("ACME-HOST \\S{2}\n")
    text = "ACME-HOST bob.x@corp.example.com now"
    out, restore = es.scrub_for_egress([{"role": "user", "content": text}])
    sent = out[0]["content"]
    assert all(ord(c) < 0xF0000 for c in sent)
    assert "ACME" not in sent and "bob.x" not in sent
    assert restore(sent) == text


def test_a_text_full_of_placeholder_marks_is_withheld_not_looped(monkeypatch):
    """#6303 review (c5113634837): too few free marks refuses instead of looping."""
    monkeypatch.setattr(es, "_SENTINEL_FIRST", 0xF0000)
    monkeypatch.setattr(es, "_SENTINEL_LAST", 0xF0010)
    crowded = "".join(chr(c) for c in range(0xF0000, 0xF000A))
    with pytest.raises(es.ScrubFailed) as caught:
        es._sentinels(crowded)
    assert caught.value.withheld is True


@pytest.mark.parametrize("salt", ["ieq", "gub", "a1b"])
def test_many_placeholders_round_trip(salt):
    """#6303 audit 3: thousands of placeholders in one text still round-trip.
    Round 2: the placeholders' own counters beside the row numbers no longer
    read as a split card number (the salts ieq and gub did before the fix)."""
    rows = "\n".join(f"row {i}: user{i}@mail.example.com from 10.0.{i % 250}.{i % 200}" for i in range(2000))
    out, restore = es.scrub_for_egress([{"role": "user", "content": rows}], salt=salt)
    assert "user1@" not in out[0]["content"]
    assert restore(out[0]["content"]) == rows


def test_a_card_split_around_a_placeholder_is_still_withheld():
    """Round 2: cutting placeholders to their class keeps card digits on either
    side of one readable together, and a card inside a placeholder-shaped
    string the scrub did not write is still withheld."""
    for text in ("card 4111 1111 <EMAIL_ieq_1> 1111 1111 end", "see <EMAIL_ieq_4111111111111111> here"):
        with pytest.raises(es.ScrubFailed, match="left after scrub"):
            es._check_residue(es._known_values(), text)


def test_an_empty_fingerprint_match_holds_nothing(_isolated):
    """#6303 audit 5: a pattern that can match nothing never re-holds a placeholder."""
    (_isolated / "release-fingerprints.txt").write_text("x{0}\n")
    out, restore = es.scrub_for_egress([{"role": "user", "content": "mail dana@mail.example.org"}])
    assert restore.counts.get("EMAIL") == 1
    assert "PRIVATE" not in out[0]["content"]

