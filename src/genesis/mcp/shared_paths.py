"""Caller-file interpretation and ephemeral identity binding for shared calls."""

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from genesis.caller_context import in_shared_service

BASE_ENDPOINT = "/mcp"
FORWARDER_ENDPOINT = "/mcp/v1"
HEALTH_READ_ENDPOINT = "/mcp/health/v2"
HEALTH_CATALOG_HEADER = "x-genesis-health-catalog"
HEALTH_SCOPE_HEADER = "x-genesis-health-scope"
IDENTITY_META = "genesis/callerPath"
INPUT_META = "genesis/callerFileIntent"
RESUME_FILE = "resume-file"
RESUME_TEXT = "resume-text"
_UNRESOLVED_PLAN_HOME = "unresolved-plan-home"


class SharedPathError(ValueError):
    """A caller-file request cannot be interpreted without guessing."""


def health_read_headers(revision, database, status):
    """Bind the prepared paths without exposing their spellings on the wire."""
    paths = (Path.home(), Path(database), Path(status))
    if not paths[1].is_file() or any(not p.is_absolute() or p.resolve() != p for p in paths):
        raise SharedPathError("Health sources unavailable or noncanonical")
    encoded = json.dumps([str(p) for p in paths], separators=(",", ":")).encode("ascii")
    # Earlier catalog-only v2 backends ignore unknown headers. Change the
    # existing comparison too so rollback refuses even a stateless first call.
    return {
        HEALTH_CATALOG_HEADER: hashlib.sha256(b"genesis.health.catalog/2\0" + revision.encode("ascii")).hexdigest(),
        HEALTH_SCOPE_HEADER: hashlib.sha256(b"genesis.health.scope/1\0" + encoded).hexdigest(),
    }


@dataclass(frozen=True)
class _Rule:
    argument: str
    mode: str
    optional_empty: bool = False


_RULES = {
    ("health", "evo_run"): _Rule("golden_set_path", "literal", True),
    ("health", "experiment_run"): _Rule("golden_set_path", "literal", True),
    ("health", "skill_replay_run"): _Rule("suite_path", "literal", True),
    ("health", "task_submit"): _Rule("plan_path", "plan"),
    ("memory", "document_index"): _Rule("path", "user"),
    ("memory", "document_query"): _Rule("path_or_doc_id", "document"),
    ("memory", "knowledge_ingest_source"): _Rule("source", "source"),
    ("memory", "knowledge_ingest_batch"): _Rule("directory", "directory"),
    ("memory", "resume_review"): _Rule("resume_source", "resume"),
}


@cache
def _registry():
    # Stateless processors only; their fetch/extract/provider paths stay lazy.
    from genesis.knowledge.processors.registry import build_default_registry

    return build_default_registry()


def forwarder_url(base, *, health_reads=False):
    """Derive one protocol endpoint after trusted base configuration validation."""
    if not isinstance(base, str) or not base.endswith(BASE_ENDPOINT):
        raise SharedPathError("Invalid shared MCP base endpoint")
    endpoint = HEALTH_READ_ENDPOINT if health_reads else FORWARDER_ENDPOINT
    return base.removesuffix(BASE_ENDPOINT) + endpoint


def task_submit_input_error(plan_path, description):
    """Return the first tool validation error before interpreting its plan path."""
    if not plan_path or not plan_path.strip():
        return "plan_path is required"
    if not description or not description.strip():
        return "description is required"
    return None


def _unchanged(rule, value, arguments):
    description = arguments.get("description")
    return ((rule.optional_empty and value == "")
            or (rule.mode == "plan" and
                (description is None or isinstance(description, str)) and
                task_submit_input_error(value, description) is not None)
            or (rule.mode == "document" and value.startswith("pi-"))
            or (rule.mode == "source" and _registry().get_url_processor(value) is not None))


def _with_input_kind(params, metadata, kind):
    return {**params, "_meta": {**(metadata or {}), INPUT_META: kind}}


def _prepare_resume(params, metadata, argument, path):
    try:
        if not path.exists():
            return _with_input_kind(params, metadata, RESUME_TEXT)
        actual = str(path.absolute())
    except OSError:
        raise SharedPathError("Resume input could not be checked for a file") from None
    prepared = {**params, "arguments": {**params["arguments"], argument: actual}}
    return _with_input_kind(prepared, metadata, RESUME_FILE)


def prepare_params(service, method, params):
    """Copy only known caller-file arguments; retain all unrelated wire values."""
    if method != "tools/call" or not isinstance(params, dict):
        return params
    name = params.get("name")
    rule = _RULES.get((service, name)) if isinstance(name, str) else None
    arguments, metadata = params.get("arguments"), params.get("_meta")
    if metadata is not None and not isinstance(metadata, dict):
        raise SharedPathError("Invalid shared tool metadata")
    if isinstance(metadata, dict) and (IDENTITY_META in metadata or INPUT_META in metadata):
        raise SharedPathError("Caller file metadata is reserved for the forwarder")
    if rule is None or not isinstance(arguments, dict):
        return params
    value = arguments.get(rule.argument)
    if not isinstance(value, str) or _unchanged(rule, value, arguments):
        return params
    path = Path(value.strip() if rule.mode == "plan" else value)
    if rule.mode == "resume":
        return _prepare_resume(params, metadata, rule.argument, path)
    if rule.mode in {"user", "document", "plan"}:
        try:
            path = path.expanduser()
        except RuntimeError:
            if rule.mode != "plan":
                raise
            return _with_input_kind(params, metadata, _UNRESOLVED_PLAN_HOME)
    actual = str(path.absolute())
    if actual == value:
        return params
    prepared = {**params, "arguments": {**arguments, rule.argument: actual}}
    if rule.mode in {"source", "directory"}:
        prepared["_meta"] = {**(metadata or {}), IDENTITY_META: {
            "argument": rule.argument, "original": value, "actual": actual,
        }}
    return prepared


@dataclass(frozen=True)
class _Scope:
    tool: str
    rule: _Rule | None
    actual: object
    original: str | None
    input_kind: str | None


_SCOPE: ContextVar[_Scope | None] = ContextVar("genesis_shared_file_scope", default=None)


def _original(rule, value, hint, versioned):
    if (not versioned or rule is None or rule.mode not in {"source", "directory"}
            or not isinstance(hint, dict) or set(hint) != {"argument", "original", "actual"}
            or hint["argument"] != rule.argument or not isinstance(hint["original"], str)
            or not isinstance(hint["actual"], str) or hint["actual"] != value
            or not isinstance(value, str) or not Path(value).is_absolute()):
        raise SharedPathError("Invalid caller file identity metadata")
    if rule.mode == "source" and _registry().get_url_processor(hint["original"]) is not None:
        raise SharedPathError("URL identity cannot replace a file source")
    return hint["original"]


def _input_kind(rule, value, kind, versioned):
    if versioned and rule is not None and isinstance(value, str):
        if rule.mode == "resume" and (
            kind == RESUME_TEXT or (kind == RESUME_FILE and Path(value).is_absolute())
        ):
            return kind
        if rule.mode == "plan" and kind == _UNRESOLVED_PLAN_HOME and value.strip().startswith("~"):
            return kind
    raise SharedPathError("Invalid caller file intent metadata")


@contextmanager
def request_paths(service, tool, arguments, metadata, *, versioned, metadata_available=True):
    """Admit the actual HTTP interpretation and reset its request-local binding."""
    rule = _RULES.get((service, tool))
    if rule is not None and not metadata_available:
        raise SharedPathError("Shared file request metadata is unavailable")
    arguments = arguments or {}
    value = arguments.get(rule.argument) if rule is not None else None
    original = None
    kind = None
    if isinstance(metadata, dict) and IDENTITY_META in metadata:
        original = _original(rule, value, metadata[IDENTITY_META], versioned)
    if isinstance(metadata, dict) and INPUT_META in metadata:
        kind = _input_kind(rule, value, metadata[INPUT_META], versioned)
    if (
        kind is None and rule is not None and isinstance(value, str)
        and not _unchanged(rule, value, arguments) and (rule.mode != "resume" or not versioned)
        and not Path(value.strip() if rule.mode == "plan" else value).is_absolute()
    ):
        raise SharedPathError("Shared file calls require an absolute path or updated forwarder")
    token = _SCOPE.set(_Scope(tool, rule, value, original, kind))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def _current(tool, argument, value):
    scope = _SCOPE.get()
    if scope is None:
        if in_shared_service():
            raise SharedPathError("Shared file request context is unavailable")
        return None
    if scope.tool != tool or scope.rule is None or scope.rule.argument != argument or scope.actual != value:
        raise SharedPathError("Shared file request context does not match this input")
    return scope


def original_identity(tool, argument, value):
    scope = _current(tool, argument, value)
    return scope.original if scope is not None else None


def ingestion_input(tool, argument, value):
    """Keep original identity and add a read option only for rewritten input."""
    original = original_identity(tool, argument, value)
    options = {} if original is None else {
        "read_path" if argument == "source" else "read_directory": value,
    }
    return (value if original is None else original), options


def resume_read_mode(value):
    scope = _current("resume_review", "resume_source", value)
    if scope is None:
        return "ordinary"
    if scope.input_kind is not None:
        return scope.input_kind
    return "shared-auto" if Path(value).is_absolute() else RESUME_TEXT


def task_plan_home_unresolved(value):
    scope = _current("task_submit", "plan_path", value)
    return scope is not None and scope.input_kind == _UNRESOLVED_PLAN_HOME
