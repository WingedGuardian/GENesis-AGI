"""Decoded JSON credentials must obey the same scrub policy as labeled text."""

import json

import pytest

from genesis.transcript_analytics import extract, scrub


@pytest.mark.parametrize(
    "label", ["password", "DB_PASSWORD", "PIN", "api_key", "AWS_SECRET_ACCESS_KEY", "refresh_token"]
)
@pytest.mark.parametrize(
    "value",
    ["synthetic multiword value", 123456, {"nested": "synthetic-value"}, ["synthetic-value"]],
)
def test_credential_keys_redact_whole_decoded_value(label, value):
    text, failed = scrub.scrub_text(json.dumps({"diagnostic": "keep", "nested": [{label: value}]}))
    assert not failed
    result = json.loads(text)
    assert result == {"diagnostic": "keep", "nested": [{label: "[REDACTED]"}]}


def test_nested_string_json_and_escaped_secret_are_scrubbed():
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
    raw = json.dumps(
        {"content": json.dumps({"api_key": "opaquecredential123456"}), "diagnostic": token}
    )
    raw = raw.replace("ghp_", "\\u0067hp_")
    text, failed = scrub.scrub_text(raw)
    assert not failed and token not in text and "opaquecredential123456" not in text
    assert json.loads(json.loads(text)["content"])["api_key"] == "[REDACTED]"


def test_structured_failures_withhold_everything(monkeypatch):
    value = {"password": "synthetic-value"}
    monkeypatch.setattr(scrub, "_scrub", None)
    assert scrub.scrub_json(value) == (None, True)
    monkeypatch.setattr(scrub, "_scrub", lambda _: scrub._PLACEHOLDER)
    assert scrub.scrub_json(value) == (None, True)
    cyclic = []
    cyclic.append(cyclic)
    monkeypatch.setattr(scrub, "_scrub", lambda text: text)
    assert scrub.scrub_json(cyclic) == (None, True)


def test_event_detail_and_raw_timestamp_fields_are_scrubbed(tmp_path):
    path = tmp_path / "source.jsonl"
    records = [
        {
            "type": "system",
            "subtype": "api_error",
            "timestamp": "password: synthetic-value",
            "error": {"api_key": "opaquecredential123456"},
        },
        {
            "type": "assistant",
            "timestamp": "password: synthetic-value",
            "message": {
                "id": "m",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t",
                        "name": "Bash",
                        "input": {"command": json.dumps({"password": "synthetic-value"})},
                    }
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "password: synthetic-value",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t",
                        "is_error": True,
                        "content": json.dumps({"password": "synthetic-value"}),
                    }
                ]
            },
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    result = extract.extract_source(path, path.name)
    assert "synthetic-value" not in json.dumps(result.tables)
    assert "opaquecredential123456" not in json.dumps(result.tables)
    assert json.loads(result.tables["events"][0]["detail"])["error"]["api_key"] == "[REDACTED]"
    assert result.tables["tool_calls"][0]["tool_use_id"] == "t"


@pytest.mark.parametrize(
    "text",
    [
        'prefix {"password": "synthetic-value"} suffix',
        '{"password": "synthetic-value"',
        'prefix {"api_key": "opaquecredential123456"',
    ],
)
def test_embedded_and_malformed_structured_text_never_leaks(text):
    clean, failed = scrub.scrub_text(text)
    assert "synthetic-value" not in (clean or "")
    assert "opaquecredential123456" not in (clean or "")
    if text.endswith("suffix"):
        assert not failed and clean.startswith("prefix ") and clean.endswith(" suffix")
    else:
        assert clean is None and failed


def test_identity_objects_do_not_bypass_structured_scrub():
    text, failed = scrub.scrub_json(
        {"sessionId": {"password": "synthetic-value"}}, preserve_identity=True
    )
    assert not failed
    assert json.loads(text)["sessionId"] == {"password": "[REDACTED]"}
    assert scrub.scrub_text("[REDACTED]") == ("[REDACTED]", False)


@pytest.mark.parametrize(
    "text", ['if [[ -z "$X" ]]; then echo ok; fi', "[1-4]", "[true condition]", "echo [ordinary]"]
)
def test_shell_brackets_remain_diagnostic_text(text):
    assert scrub.scrub_text(text) == (text, False)


def test_json_scalar_string_decodes_escaped_secret():
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
    text, failed = scrub.scrub_text(json.dumps(token).replace("ghp_", "\\u0067hp_"))
    assert not failed and token not in text and "A1b2C3d4E5" not in text


@pytest.mark.parametrize("first", [0, True, False, None, {"diagnostic": "keep"}, [], "keep"])
@pytest.mark.parametrize("prefix", ["", "error: ", 'if [[ -z "$X" ]]; then echo '])
def test_all_array_first_types_decode_after_plain_brackets(first, prefix):
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
    raw = prefix + json.dumps([first, token]).replace("ghp_", "\\u0067hp_")
    text, failed = scrub.scrub_text(raw)
    assert not failed and token not in text and "A1b2C3d4E5" not in text
    assert text.startswith(prefix)
    assert json.loads(text[len(prefix) :])[0] == first


@pytest.mark.parametrize("kind", ["text", "thinking", "tool_use", "tool_result"])
def test_only_semantic_tool_reference_ids_are_preserved(kind):
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret
    text, failed = scrub.scrub_json(
        {"message": {"content": [{"type": kind, "id": token, "tool_use_id": token}]}},
        preserve_identity=True,
    )
    assert not failed
    block = json.loads(text)["message"]["content"][0]
    assert (block["id"] == token) is (kind == "tool_use")
    assert (block["tool_use_id"] == token) is (kind == "tool_result")


def test_nonsecret_json_keeps_original_diagnostic_bytes():
    for text in [
        '{"error":"Invalid status"}',
        'prefix [1,true,{"diagnostic":"keep"}] suffix',
        '"\\u0061"',
    ]:
        assert scrub.scrub_text(text) == (text, False)


@pytest.mark.parametrize("wrap", ["{}", "prefix {} suffix", "[0,{}]", '{{"nested":{}}}'])
@pytest.mark.parametrize("string_encoded", [False, True])
def test_duplicate_key_population_cannot_restore_shadowed_secret(wrap, string_encoded):
    token = "sk-" + "A" * 40  # pragma: allowlist secret
    duplicate = '{"content":' + json.dumps(token) + ',"content":"harmless"}'
    raw = wrap.format(duplicate)
    if string_encoded:
        raw = json.dumps({"content": raw})
    text, failed = scrub.scrub_text(raw)
    assert failed and text is None


def test_duplicate_identity_and_credential_keys_have_same_preservation_rule():
    token = "sk-" + "A" * 40  # pragma: allowlist secret
    text, failed = scrub.scrub_text(
        '{"id":'
        + json.dumps(token)
        + ',"id":"harmless","password":"synthetic-value","password":"other"}'
    )
    assert failed and text is None


@pytest.mark.parametrize(
    "raw, secret",
    [
        # A quoted span the scrubber changes, ending in a credential label whose
        # separator and value follow the span. Hiding the span behind a
        # placeholder hid the label from the whole-text pass.
        ('"password=abcd cookie"=SESSIONSECRET9', "SESSIONSECRET9"),
        ("\"--password 'hunter2x' cookie\"=abcSESSION9", "abcSESSION9"),
        ('"curl -u bob:pw4567 cookie"=abcSESSION9', "abcSESSION9"),
        ('"--token \\"api_key"=SECRETVALUE1234', "SECRETVALUE1234"),
    ],
)
def test_label_ending_a_scrubbed_span_still_redacts_the_value_after_it(raw, secret):
    text, failed = scrub.scrub_text(raw)
    assert not failed
    assert secret not in text


def test_boundary_probe_runs_after_the_prose_pass_so_it_cannot_eat_a_label():
    # The protected span (it holds a token) ends in 'cookie"'; the text after it
    # carries a second label whose value is on the next line. Probing before the
    # prose pass redacted 'cookie's value, swallowing the second label, and the
    # next-line value leaked; main's own prose pass redacts it.
    token = "sk-" + "a" * 24
    raw = f'"{token} cookie"=--http-password authorization"=\r\nSECRETNEXTLINE9'
    text, failed = scrub.scrub_text(raw)
    assert not failed
    assert token not in text and "SECRETNEXTLINE9" not in text


_SWALLOW_TOKEN = "sk-" + "Ab1" * 10  # synthetic, built from parts


@pytest.mark.parametrize(
    "raw, kept",
    [
        # #4641: the prose pass swallows the only protected span; nothing is left to
        # probe, so the redacted text is stored instead of withheld whole.
        (f'Authorization: "{_SWALLOW_TOKEN}" then more text', "Authorization:"),
        (f'password: "{_SWALLOW_TOKEN}"\nsecond line', "second line"),
        (f'Cookie: "x {_SWALLOW_TOKEN}" next', "Cookie:"),
    ],
)
def test_a_text_whose_only_span_was_swallowed_is_stored(raw, kept):
    text, failed = scrub.scrub_text(raw)
    assert not failed and text is not None
    assert _SWALLOW_TOKEN not in text and kept in text


@pytest.mark.parametrize("extra_span", ["", f'echo "{_SWALLOW_TOKEN}" ok '])
@pytest.mark.parametrize(
    "label, separator",
    [
        (" session_cookie", " = "),
        # The quoted-key arm reads line breaks between the label's quote and `=`.
        (" 'password", "\n="),
        (" 'password", "\r="),
        (" 'password", "\r\n= "),
        (" 'password", "\t\n="),
        (' \\"password', "\n="),
    ],
)
def test_a_swallowed_span_ending_in_a_label_never_exposes_the_value_after_it(
    extra_span, label, separator
):
    # #5164: an arm takes the quoted span as PASSWORD's value, so the span's own
    # trailing label never gets its boundary probe. The plain scrubber redacts the
    # value; the adapter must not store it. With an extra span main stored it
    # visibly; alone, main withheld it only through the #4641 crash.
    raw = f'{extra_span}PASSWORD="{_SWALLOW_TOKEN}{label}"{separator}SWALLOWEDSECRET9'
    assert "SWALLOWEDSECRET9" not in scrub._scrub(raw)  # control: plain policy redacts it
    text, failed = scrub.scrub_text(raw)
    assert text is None or "SWALLOWEDSECRET9" not in text
    assert failed and text is None


@pytest.mark.parametrize("separator", ["\n=", "\r=", "\r\n= ", "\t\n=", "\n\n: "])
def test_a_surviving_span_label_never_exposes_a_value_past_its_line(separator):
    # #5168: the span survives the prose pass (echo does not take it as a value),
    # but the quoted-key arm reads line breaks between the label's quote and its
    # separator. The line probe stops at the newline, so the policy decides for
    # the rest: the value the plain scrubber redacts is never stored.
    raw = f'echo "{_SWALLOW_TOKEN} \'password"{separator}SURVIVINGSECRET9 more'
    assert "SURVIVINGSECRET9" not in scrub._scrub(raw)  # control: plain policy redacts it
    text, failed = scrub.scrub_text(raw)
    assert failed and text is None


def test_a_surviving_span_label_on_its_own_line_is_still_redacted_in_place():
    # Unchanged: a separator on the span's own line keeps main's line probe, which
    # stores the text with only the value redacted.
    raw = f'echo "{_SWALLOW_TOKEN} \'password" = SURVIVINGSECRET9\nnext line'
    text, failed = scrub.scrub_text(raw)
    assert not failed and text is not None
    assert "SURVIVINGSECRET9" not in text and "next line" in text


def test_a_surviving_span_with_no_label_keeps_the_next_line():
    raw = f'echo "{_SWALLOW_TOKEN} ok"\n=plainvalue next'
    text, failed = scrub.scrub_text(raw)
    assert not failed and text is not None and "plainvalue next" in text
