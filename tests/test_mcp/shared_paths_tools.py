"""Real file loaders and wrappers; synthetic provider/CC/PageIndex boundaries."""

import importlib
from pathlib import Path
from types import SimpleNamespace


async def configure_tools(root, service, record):
    if service == "memory":
        documents = importlib.import_module("genesis.mcp.memory.documents")
        knowledge = importlib.import_module("genesis.mcp.memory.knowledge")
        from genesis.knowledge import tree_index
        from genesis.knowledge.applications import resume_review
        from genesis.knowledge.file_sources import check_file_origin
        from genesis.knowledge.manifest import ManifestManager
        from genesis.runtime._core import GenesisRuntime

        manifest = ManifestManager(root / "document-origins")
        documents.ManifestManager = lambda: manifest
        mismatch = (root / "caller/claimed.pdf").resolve()
        check_file_origin(manifest, str(mismatch), root / "synthetic-assigned-origin", reserve=True)
        # The index and query cases exercise cache-miss and cache-hit ownership
        # checks on files controlled by this fixture.
        cached_mismatch = (root / "caller/claimed-cached.pdf").resolve()
        check_file_origin(manifest, str(cached_mismatch), root / "synthetic-assigned-origin", reserve=True)
        for name in ["ordinary-indices", "shared-indices"]:
            tree_index._INDICES_DIR = root / name
            tree_index.save_tree_index(str(cached_mismatch), "pi-retained-fixture", {})
            seeded = tree_index.load_tree_index(str(cached_mismatch))
            assert seeded and seeded["doc_id"] == "pi-retained-fixture"
        tree_index._INDICES_DIR = root / "ordinary-indices"

        open_pdf = tree_index._open_ingest_pdf

        def observe_input(path, verified):
            origin = verified.origin.relative_to(root.resolve()) if verified.origin is not None else None
            record("ingest-input", origin=str(origin) if origin is not None else None, require_home=verified.require_home)
            return open_pdf(path, verified)

        tree_index._open_ingest_pdf = observe_input

        def observe_origin_check(manifest, source, origin, **kwargs):
            if kwargs.get("legacy_read"):
                record("cached-origin-check", source=Path(source).name)
            check_file_origin(manifest, source, origin, **kwargs)
            if kwargs.get("reserve"):
                record("origin-reserved")

        documents.check_file_origin = observe_origin_check

        class PageIndex:
            def submit_document(self, path):
                staged = Path(path)
                assert staged.parent.parent == root / "pageindex-tmp", staged
                assert staged.parent.name.startswith("pageindex-"), staged
                record("staged-upload", name=staged.name, text=staged.read_text())
                return {"doc_id": "pi-caller-fixture"}

            def get_document(self, doc_id):
                return {"status": "completed"}

            def get_tree(self, doc_id, *, node_summary):
                return {"result": [{"title": "Synthetic", "page_index": 1}]}

            def chat_completions(self, *, messages, doc_id, enable_citations):
                record("query", doc_id=doc_id, question=messages[0]["content"])
                return {"choices": [{"message": {"content": "Synthetic answer"}}]}

        class Reviewer:
            def __init__(self, **kwargs):
                record("reviewer")

            async def review(self, text, **kwargs):
                record("resume", text=text)
                return SimpleNamespace(pass1_analysis=text, pass2_augmented="synthetic",
                                       combined_output=text, knowledge_citations=[], error=None)

        tree_client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
        tree_client._client = PageIndex()
        documents._get_tree_client = lambda: tree_client
        # A record stored before origins were tracked, under the PDF's own canonical
        # path: the "index" case must bind it itself and upload, with no operator step.
        origin = (root / "caller/index.pdf").resolve()
        manifest.save_extracted_text(str(origin), "old extraction", "pdf")
        resume_review.ResumeReviewer = Reviewer
        GenesisRuntime.instance = classmethod(lambda cls: SimpleNamespace(_router=object()))
        modules = {"document_index": documents, "document_query": documents,
                   "resume_review": knowledge}
    else:
        from genesis.eval.skill_replay import persist
        from genesis.eval.skill_replay import runner as replay
        from genesis.experimentation import evo, persistence, runner
        from genesis.learning.skills import skill_gate_config, wiring

        evo_tool = importlib.import_module("genesis.mcp.health.evo_run")
        experiment_tool = importlib.import_module("genesis.mcp.health.experiment_run")
        replay_tool = importlib.import_module("genesis.mcp.health.skill_replay_run")
        task_tool = importlib.import_module("genesis.mcp.health.task_tools")
        health = importlib.import_module("genesis.mcp.health_mcp")
        health._service = SimpleNamespace(_db=object())

        class Generator:
            async def route_call(self, call_site, messages):
                record("generation", text=messages[-1]["content"])
                return SimpleNamespace(success=True, content="Synthetic reflection")

            async def close(self):
                pass

        class Judge:
            async def score_async(self, *args, **kwargs):
                return True, .8, "{}"

        class Invoker:
            async def run(self, invocation):
                record("replay", text=invocation.prompt)
                return SimpleNamespace(is_error=False, text="Synthetic replay", model_used="sonnet",
                                       duration_ms=0, cost_usd=0, input_tokens=0, output_tokens=0)

        async def persist_only(*args, **kwargs):
            record("persistence")  # No experiment/replay write outside the owned DB.

        experiment = runner.run_reflection_experiment

        async def injected_experiment(**kwargs):
            return await experiment(**{**kwargs, "gen_router": Generator(), "judge": Judge()})

        replay_run = replay.run_skill_replay

        async def injected_replay(**kwargs):
            return await replay_run(**kwargs, verify_prod=False, invoker=Invoker(), scorer=Judge(),
                                    run_root=root / "replay-runs")

        runner.run_reflection_experiment = injected_experiment
        replay.run_skill_replay = injected_replay
        # The executor is injected above: no native Claude process authenticates.
        # Keep task loading, invocation construction and paired runner intact.
        def bare_configuration(run_dir):
            directory = run_dir / "synthetic-cc-config"
            directory.mkdir()
            return directory

        replay.prepare_bare_config_dir = bare_configuration
        evo_tool._build_routers = lambda *args: (Generator(), Generator(), Judge())
        persistence.persist_experiment = persist_only
        evo.persist_evo_summary = persist_only
        persist.persist_skill_replay_summary = persist.log_replay_observation = persist_only
        skill_gate_config.skill_replay_mode = lambda: "shadow"
        wiring.get_skill_path = lambda name: root / "fixture-skill.md"
        modules = {"evo_run": evo_tool, "experiment_run": experiment_tool,
                   "skill_replay_run": replay_tool, "task_submit": task_tool}
    tools = {}
    for name, module in modules.items():
        tool = await module.mcp.get_tool(name)
        assert tool.fn.__module__ == module.__name__, (name, tool.fn.__module__)
        tools[name] = tool
    return tools
