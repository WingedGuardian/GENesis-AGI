"""The dashboard Settings form for ``file_viewer_secrets`` (dashboard.js).

Behavioural: the store's real ``saveSettings`` body and its choice and
description helpers are executed under node with the real maps, so a rewrite
that keeps the tokens and loses the behaviour still fails. Skipped where node
is absent; the backend half (``has_form``, the whole-config PUT) is in
``test_files_secrets_lever.py``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from genesis.mcp.health.settings import FILE_VIEWER_SECRETS_ON_WARNING

DASHBOARD_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "genesis"
    / "dashboard"
    / "webui"
    / "js"
    / "dashboard.js"
)
_MEMBER_INDENT = "        "


def _member_body(js: str, signature: str) -> str:
    """The body of the store method whose line starts with *signature*."""
    i = js.index(_MEMBER_INDENT + signature)
    start = js.index("{", i) + 1
    return js[start : js.index("\n" + _MEMBER_INDENT + "},", start)]


def _member_object(js: str, name: str) -> str:
    """The object literal of the store member *name* (``name: { ... },``)."""
    i = js.index(_MEMBER_INDENT + name + ": {")
    start = js.index("{", i)
    return js[
        start : js.index("\n" + _MEMBER_INDENT + "},", start) + len("\n" + _MEMBER_INDENT + "}")
    ]


def _confirm_text(js: str) -> str:
    i = js.index(_MEMBER_INDENT + "_FILE_VIEWER_SECRETS_CONFIRM:")
    line = js[js.index("\n", i) + 1 : js.index("\n", js.index("\n", i) + 1)].strip()
    assert line.endswith(","), line
    return json.loads(line[:-1])


def _node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _run(script: str) -> list:
    r = subprocess.run([_node(), "-e", script], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"node failed: {r.stderr[:1500]}"
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_the_confirm_carries_the_servers_warning():
    """The confirm says what the server's own enable warning says."""
    clause = FILE_VIEWER_SECRETS_ON_WARNING.split("ON: ", 1)[1].split(" until", 1)[0]
    assert clause in _confirm_text(DASHBOARD_JS.read_text())


# (label, domain, form data, shown config, confirm answer, asked, saved)
_SAVE_CASES = [
    (
        "turning it on asks, and a no saves nothing",
        "file_viewer_secrets",
        {"enabled": True, "mode": "on"},
        {"enabled": True, "mode": "off"},
        False,
        1,
        0,
    ),
    (
        "turning it on asks, and a yes saves",
        "file_viewer_secrets",
        {"enabled": True, "mode": "on"},
        {"enabled": True, "mode": "off"},
        True,
        1,
        1,
    ),
    # The server writes only changed keys, so re-saving a form that loaded on
    # turns nothing on (test_files_secrets_lever covers the stale case).
    (
        "a form that loaded on saves without asking",
        "file_viewer_secrets",
        {"enabled": True, "mode": "on"},
        {"enabled": True, "mode": "on"},
        False,
        0,
        1,
    ),
    (
        "switching the master switch back on asks",
        "file_viewer_secrets",
        {"enabled": True, "mode": "on"},
        {"enabled": False, "mode": "on"},
        False,
        1,
        0,
    ),
    (
        "with no snapshot of the form it asks",
        "file_viewer_secrets",
        {"enabled": True, "mode": "on"},
        None,
        False,
        1,
        0,
    ),
    (
        "saving it off never asks",
        "file_viewer_secrets",
        {"enabled": True, "mode": "off"},
        {"enabled": True, "mode": "on"},
        False,
        0,
        1,
    ),
    (
        "master switch off never asks",
        "file_viewer_secrets",
        {"enabled": False, "mode": "on"},
        {"enabled": True, "mode": "on"},
        False,
        0,
        1,
    ),
    (
        "another domain's mode never asks",
        "graphstore",
        {"enabled": True, "mode": "on"},
        {"enabled": True, "mode": "off"},
        False,
        0,
        1,
    ),
]


def test_save_asks_before_saving_the_setting_on():
    js = DASHBOARD_JS.read_text()
    body = _member_body(js, "async saveSettings(domain, confirmGateDisable = false) {")
    confirm = _confirm_text(js)
    script = (
        "let fetches = [];\n"
        "globalThis.alert = () => {};\n"
        "globalThis.window = { confirm: () => false };\n"
        "const fetchApi = async (url, opts) => {\n"
        "  fetches.push({ url, body: JSON.parse(opts.body) });\n"
        "  return { ok: true, status: 200, json: async () => ({ config: JSON.parse(opts.body) }) };\n"
        "};\n"
        "async function save(domain, confirmGateDisable = false) {" + body + "\n}\n"
        "(async () => {\n"
        "  const out = [];\n"
        "  for (const [label, domain, data, shown, answer] of " + json.dumps(_SAVE_CASES) + ") {\n"
        "    fetches = [];\n"
        "    const asked = [];\n"
        "    const self = {\n"
        "      settingsData: { [domain]: { ...data } }, settingsShown: { [domain]: shown },\n"
        "      settingsSaving: false, settingsEditing: domain, fetchAutonomousCliPolicy() {},\n"
        "      _FILE_VIEWER_SECRETS_CONFIRM: " + json.dumps(confirm) + ",\n"
        "      showConfirm: async (title, msg) => { asked.push(msg); return answer; },\n"
        "    };\n"
        "    await save.call(self, domain);\n"
        "    out.push([label, asked.length, fetches.length, self.settingsSaving,\n"
        "              asked.every(m => m === self._FILE_VIEWER_SECRETS_CONFIRM),\n"
        "              fetches.map(f => f.body.mode)]);\n"
        "  }\n"
        "  console.log(JSON.stringify(out));\n"
        "})();\n"
    )
    results = _run(script)
    assert len(results) == len(_SAVE_CASES)
    for (label, _d, data, _s, _a, asked, saved), (
        got_label,
        got_asked,
        got_saved,
        saving,
        same_text,
        modes,
    ) in zip(_SAVE_CASES, results, strict=True):
        assert got_label == label
        assert (got_asked, got_saved) == (asked, saved), label
        assert saving is False, f"{label}: the form stayed in its saving state"
        assert same_text, f"{label}: asked with another text"
        assert modes == [data["mode"]] * saved, f"{label}: saved {modes}"


def test_the_settings_choices_and_descriptions_are_per_domain():
    """``mode`` gets an off/on choice in this domain only, and its ``enabled``
    gets its own description instead of the ego's."""
    js = DASHBOARD_JS.read_text()
    maps = {
        name: _member_object(js, name)
        for name in (
            "_SETTING_CHOICES",
            "_DOMAIN_SETTING_CHOICES",
            "_SETTING_DESCS",
            "_DOMAIN_SETTING_DESCS",
        )
    }
    choices = _member_body(js, "_settingChoices(key, domain) {")
    desc = _member_body(js, "_settingDesc(key, domain) {")
    script = (
        "const self = {" + ",".join(f"{k}: {v}" for k, v in maps.items()) + "};\n"
        "const pick = function (key, domain) {" + choices + "\n};\n"
        "const describe = function (key, domain) {" + desc + "\n};\n"
        "console.log(JSON.stringify([\n"
        "  pick.call(self, 'mode', 'file_viewer_secrets'),\n"
        "  pick.call(self, 'mode', 'graphstore') ?? null,\n"
        "  pick.call(self, 'model', 'channels'),\n"
        "  describe.call(self, 'enabled', 'file_viewer_secrets'),\n"
        "  describe.call(self, 'enabled', 'ego'),\n"
        "  describe.call(self, 'nope', 'file_viewer_secrets'),\n"
        "]));\n"
    )
    fvs_mode, other_mode, channels_model, fvs_enabled, ego_enabled, missing = _run(script)
    assert fvs_mode == ["off", "on"]
    assert other_mode is None
    assert channels_model == ["fable", "opus", "sonnet", "haiku"]
    assert "secrets.env" in fvs_enabled
    assert ego_enabled == "Enable autonomous ego sessions (proposal pipeline)"
    assert missing == ""


def test_the_settings_form_template_uses_the_per_domain_helpers():
    """Every choice and description lookup in the form passes the domain, so the
    per-domain maps reach the page (the helpers above are only half of it)."""
    html = (DASHBOARD_JS.parents[2] / "templates" / "partials" / "tabs" / "config.html").read_text()
    assert "_SETTING_CHOICES[" not in html
    assert "_settingDesc(key)" not in html and "_settingDesc(sk)" not in html
    assert html.count("_settingChoices(key, domain.name)") == 3
    assert html.count("_settingChoices(sk, domain.name)") == 3
    assert html.count("_settingDesc(key, domain.name)") == 1
    assert html.count("_settingDesc(sk, domain.name)") == 1
