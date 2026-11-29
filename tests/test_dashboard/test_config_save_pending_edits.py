"""Run the real config-editor save against a delayed response.

Text typed while a save is pending must survive the response, and stay
marked unsaved; text unchanged since the save shows what the file now
resolves to.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_SOURCE = Path(__file__).parents[2] / "src/genesis/dashboard/webui/js/dashboard.js"
_SIGNATURE = "async saveConfigFile() {"

_HARNESS = r"""
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
let release;
globalThis.fetchApi = () => new Promise(r => { release = r; });
function makeStore(value) {
  const editor = {
    value,
    getValue() { return this.value; },
    setValue(v) { this.value = v; },
  };
  const store = {
    _configEditor: editor,
    configModal: {name: "STEERING.md", saving: false, version: "v1", dirty: true,
                  content: "", saveMessage: null, saveError: null},
  };
  store.saveConfigFile = new AsyncFunction(BODY).bind(store);
  return store;
}
const normalized = {ok: true, json: async () => ({version: "v2", content: "shipped\n\n---\n\ntyped", replaced: false})};
const tick = () => new Promise(r => setTimeout(r, 0));
const out = {};
(async () => {
  // Typing continues while the save is pending.
  let s = makeStore("shipped\ntyped");
  let p = s.saveConfigFile(); await tick();
  s._configEditor.value = "shipped\ntyped and more";
  release(normalized); await p;
  out.kept = s._configEditor.value;
  out.keptDirty = s.configModal.dirty;
  // Nothing typed meanwhile: the editor shows the resolved text, clean.
  s = makeStore("shipped\ntyped");
  p = s.saveConfigFile(); await tick();
  release(normalized); await p;
  out.shown = s._configEditor.value;
  out.shownDirty = s.configModal.dirty;
  console.log(JSON.stringify(out));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


def _body() -> str:
    source = _SOURCE.read_text()
    start = source.index(_SIGNATURE) + len(_SIGNATURE)
    return source[start : source.index("\n        },", start)]


def test_edits_typed_while_a_save_is_pending_survive_it():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = f"const BODY = {json.dumps(_body())};\n" + _HARNESS
    ran = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stderr
    result = json.loads(ran.stdout)
    assert result["kept"] == "shipped\ntyped and more"
    assert result["keptDirty"] is True
    assert result["shown"] == "shipped\n\n---\n\ntyped"
    assert result["shownDirty"] is False
