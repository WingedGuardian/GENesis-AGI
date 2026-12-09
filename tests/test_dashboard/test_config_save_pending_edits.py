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


def test_yaml_confirmation_retries_the_same_version_and_text():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = f"const BODY = {json.dumps(_body())};\n" + r"""
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const payloads = [];
const editor = {value: "original", getValue() { return this.value; }};
const store = {_configEditor: editor, configModal: {
  name: "policy.yaml", syntax: "yaml", editable: true, version: "v1",
}};
globalThis.window = {confirm: () => { editor.value = "newer"; return true; }};
globalThis.fetchApi = async (url, req) => {
  payloads.push(JSON.parse(req.body));
  if (payloads.length === 1) return {
    status: 409, json: async () => ({error: "confirmation required", details: "Confirm edit"}),
  };
  return {status: 409, json: async () => ({error: "Reopen the configuration"})};
};
new AsyncFunction(BODY).call(store).then(() => {
  console.log(JSON.stringify({payloads, error: store.configModal.saveError}));
}).catch(err => { console.error(err); process.exitCode = 1; });
"""
    ran = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stderr
    result = json.loads(ran.stdout)
    assert result["payloads"] == [
        {"content": "original", "version": "v1"},
        {"content": "original", "version": "v1", "confirm_disable_approval_gate": True},
    ]
    assert result["error"] == "Reopen the configuration"


_STALE_HARNESS = r"""
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const pending = [];
globalThis.fetchApi = () => new Promise(r => pending.push(r));
globalThis.requestAnimationFrame = () => {};
const editorOf = v => ({value: v, getValue() { return this.value; }, setValue(x) { this.value = x; }});
const store = {
  _configEditor: editorOf("steering text"),
  configModal: {name: "STEERING.md", saving: false, version: "s1", dirty: true, content: "",
                loadedName: "STEERING.md", saveMessage: null, saveError: null, open: true},
  resetModalFetch() {}, startModalFetch() {}, finishModalFetch() {}, failModalFetch() {},
  _initConfigEditor() {},
};
store.saveConfigFile = new AsyncFunction(SAVE).bind(store);
store.openConfigFile = new AsyncFunction("file", OPEN).bind(store);
const ok = body => ({ok: true, json: async () => body});
const tick = () => new Promise(r => setTimeout(r, 0));
const out = {};
(async () => {
  // A save is pending; the modal is reopened (a new editor) on another file.
  const save = store.saveConfigFile(); await tick();
  store._configEditor = editorOf("conversation text");
  store.configModal.name = "CONVERSATION.md"; store.configModal.version = "c1";
  pending.shift()(ok({version: "s2", content: "steering resolved"})); await save;
  out.version = store.configModal.version;
  out.editor = store._configEditor.value;
  // A save that fails after the modal moved on leaves the new file's message alone.
  // (_initConfigEditor clears `saving` when it builds the new editor.)
  store._configEditor = editorOf("conversation text");
  store.configModal.saveError = null; store.configModal.saving = false;
  const failing = store.saveConfigFile(); await tick();
  // The response arrives for the current editor; the editor changes while its body is read.
  let body;
  const parsed = new Promise(r => { body = r; });
  pending.shift()({ok: false, json: () => parsed}); await tick();
  store._configEditor = editorOf("another file");
  body({error: "STEERING.md changed since you opened it"});
  await failing;
  out.staleError = store.configModal.saveError;
  // Two opens answered out of order: the newest one wins.
  const a = store.openConfigFile({name: "A.yaml"}); await tick();
  const b = store.openConfigFile({name: "B.yaml"}); await tick();
  const [ra, rb] = pending.splice(0, 2);
  rb(ok({content: "B text", version: null, syntax: "yaml"})); await b;
  ra(ok({content: "A text", version: null, syntax: "yaml"})); await a;
  out.opened = [store.configModal.loadedName, store.configModal.content];
  console.log(JSON.stringify(out));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


def _body_of(signature: str) -> str:
    source = _SOURCE.read_text()
    start = source.index(signature) + len(signature)
    return source[start : source.index("\n        },", start)]


def test_a_late_response_never_touches_another_editor_or_file():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = (
        f"const SAVE = {json.dumps(_body())};\n"
        f"const OPEN = {json.dumps(_body_of('async openConfigFile(file) {'))};\n" + _STALE_HARNESS
    )
    ran = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stderr
    result = json.loads(ran.stdout)
    assert result["version"] == "c1"
    assert result["editor"] == "conversation text"
    assert result["opened"] == ["B.yaml", "B text"]
    assert result["staleError"] is None


_FILE_SAVE_HARNESS = r"""
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
let release;
const reads = {
  "/id/STEERING.md": {path: "/id/STEERING.md", content: "steering reopened", version: "s9"},
  "/id/CONVERSATION.md": {path: "/id/CONVERSATION.md", content: "conversation text", version: "c1"},
};
globalThis.fetchApi = (url) => {
  if (url.includes("/files/read")) {
    const path = decodeURIComponent(url.split("path=")[1]);
    if (!reads[path]) return Promise.resolve({ok: false, json: async () => ({error: "not found"})});
    return Promise.resolve({ok: true, json: async () => ({...reads[path], mode: "text", writable: true})});
  }
  return new Promise(r => { release = r; });
};
globalThis.alert = () => {};
const store = {
  fileBrowser: {selectedFile: "/id/STEERING.md", fileContent: "steering text", fileVersion: "s1",
                fileDirty: true, saving: false},
  // Distinct counters, as after a session of opens: an open token and a selection
  // generation that are equal only by accident must not decide anything.
  _fileOpenSeq: 7, _fileSelSeq: 3,
};
store.saveFile = new AsyncFunction(SAVE).bind(store);
store.openFile = new AsyncFunction("filePath", OPEN).bind(store);
const tick = () => new Promise(r => setTimeout(r, 0));
(async () => {
  const p = store.saveFile(); await tick();
  // A file is (re)opened while the save is pending.
  await store.openFile(REOPEN);
  release({ok: true, json: async () => ({version: "s2", content: "steering resolved"})}); await p;
  console.log(JSON.stringify(store.fileBrowser));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


def _handler_body(source: str, sig: str) -> str:
    start = source.index(sig) + len(sig)
    return source[start : source.index("\n        },", start)]


@pytest.mark.parametrize(
    "reopen,content,version",
    [
        ("/id/CONVERSATION.md", "conversation text", "c1"),
        # The same file reopened: the old save's response is still not this open's.
        ("/id/STEERING.md", "steering reopened", "s9"),
        # A failed open leaves the selection, so the pending save still lands in it.
        ("/id/MISSING.md", "steering resolved", "s2"),
    ],
)
def test_a_file_browser_save_never_writes_into_a_later_open(reopen, content, version):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    source = _SOURCE.read_text()
    script = (
        f"const SAVE = {json.dumps(_handler_body(source, 'async saveFile() {'))};\n"
        f"const OPEN = {json.dumps(_handler_body(source, 'async openFile(filePath) {'))};\n"
        f"const REOPEN = {json.dumps(reopen)};\n" + _FILE_SAVE_HARNESS
    )
    ran = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stderr
    state = json.loads(ran.stdout)
    assert state["fileVersion"] == version
    assert state["fileContent"] == content
    assert state["fileDirty"] is False and state["saving"] is False


_FILE_OPEN_HARNESS = r"""
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const pending = {};
globalThis.fetchApi = (url) => new Promise(r => { pending[decodeURIComponent(url.split("path=")[1])] = r; });
const store = {fileBrowser: {selectedFile: null}};
store.openFile = new AsyncFunction("filePath", OPEN).bind(store);
const answer = (path, content) => pending[path]({ok: true, json: async () =>
  ({path, content, version: content, mode: "text", writable: true})});
(async () => {
  const first = store.openFile("/id/A.md");
  const second = store.openFile("/id/B.md");
  answer("/id/B.md", "B text"); await second;
  answer("/id/A.md", "A text"); await first;
  console.log(JSON.stringify(store.fileBrowser));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


def test_a_late_open_response_never_replaces_a_later_open():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = (
        f"const OPEN = {json.dumps(_handler_body(_SOURCE.read_text(), 'async openFile(filePath) {'))};\n"
        + _FILE_OPEN_HARNESS
    )
    ran = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stderr
    state = json.loads(ran.stdout)
    assert state["selectedFile"] == "/id/B.md" and state["fileContent"] == "B text"
