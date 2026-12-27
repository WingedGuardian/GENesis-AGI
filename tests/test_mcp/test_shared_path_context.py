"""Actual ingestion/resume wrappers refuse lost scope before constructors."""

from tests.shared_mcp_qualification import QUALIFIED_TEST_STACK as QUALIFIED_TEST_STACK

# isort: split
import asyncio
import importlib
from contextvars import Context
from types import SimpleNamespace

import pytest

from genesis import caller_context
from genesis.mcp.shared_paths import SharedPathError, prepare_params, request_paths


@pytest.mark.parametrize("tool,arguments", [
    ("knowledge_ingest_source", {"source": "/owned/nonexistent.txt", "project_type": "synthetic"}),
    ("knowledge_ingest_batch", {"directory": "/owned/nonexistent", "project_type": "synthetic"}),
    ("resume_review", {"resume_source": "literal resume"}),
])
@pytest.mark.parametrize("worker", [False, True], ids=["missing-request", "lost-worker-context"])
async def test_actual_wrappers_refuse_missing_scope_before_consumers(monkeypatch, tool, arguments, worker):
    knowledge = importlib.import_module("genesis.mcp.memory.knowledge")
    from genesis.runtime._core import GenesisRuntime

    reached = []

    def forbidden(*args, **kwargs):
        reached.append("consumer")
        raise AssertionError("missing shared scope reached a consumer")

    monkeypatch.setattr(caller_context, "_shared_service", True)
    monkeypatch.setattr(knowledge, "_get_orchestrator", forbidden)
    monkeypatch.setattr(GenesisRuntime, "instance", forbidden)
    actual = await knowledge.mcp.get_tool(tool)
    assert actual.fn.__module__ == knowledge.__name__
    with pytest.raises(SharedPathError, match="context is unavailable"):
        if worker:
            await asyncio.get_running_loop().run_in_executor(
                None, Context().run, lambda: asyncio.run(actual.fn(**arguments)),
            )
        else:
            await actual.fn(**arguments)
    assert reached == []


@pytest.mark.parametrize("scenario", ["missing-text", "missing-pdf", "directory"])
async def test_selected_unreadable_resume_stops_before_shared_review(monkeypatch, tmp_path, scenario):
    knowledge = importlib.import_module("genesis.mcp.memory.knowledge")
    from genesis.runtime._core import GenesisRuntime

    source = tmp_path / ("resume.pdf" if scenario == "missing-pdf" else "resume.txt")
    source.write_text("synthetic resume")
    monkeypatch.chdir(tmp_path)
    prepared = prepare_params("memory", "tools/call", {
        "name": "resume_review", "arguments": {"resume_source": source.name},
    })
    source.unlink()
    if scenario == "directory":
        source.mkdir()
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: pytest.fail("unreadable resume reached router"))
    tool = await knowledge.mcp.get_tool("resume_review")
    arguments = prepared["arguments"]
    with request_paths("memory", tool.name, arguments, prepared.get("_meta"), versioned=True):
        assert await tool.fn(**arguments) == {"error": "Resume file could not be read"}


async def test_absolute_resume_text_stays_text_if_file_appears(monkeypatch, tmp_path):
    knowledge = importlib.import_module("genesis.mcp.memory.knowledge")
    from genesis.knowledge.applications import resume_review
    from genesis.runtime._core import GenesisRuntime

    class Reviewer:
        def __init__(self, *, router):
            pass

        async def review(self, text, **kwargs):
            return SimpleNamespace(pass1_analysis=text, pass2_augmented="", combined_output=text,
                                   knowledge_citations=[], error=None)

    source = tmp_path / "literal-resume"
    prepared = prepare_params("memory", "tools/call", {
        "name": "resume_review", "arguments": {"resume_source": str(source)},
    })
    source.write_text("synthetic file with the same name")
    monkeypatch.setattr(GenesisRuntime, "instance", lambda: SimpleNamespace(_router=object()))
    monkeypatch.setattr(resume_review, "ResumeReviewer", Reviewer)
    tool = await knowledge.mcp.get_tool("resume_review")
    arguments = prepared["arguments"]
    with request_paths("memory", tool.name, arguments, prepared.get("_meta"), versioned=True):
        assert (await tool.fn(**arguments))["combined_output"] == str(source)
