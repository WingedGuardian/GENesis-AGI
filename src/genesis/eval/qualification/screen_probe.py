"""One explicitly authorized synthetic OpenRouter probe per hosted screen arm."""

from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from . import (
    accounting,
    execution,
    lineage,
    pinned,
    preflight,
    screen_history,
    screen_plan,
    screen_probe_lineage,
    study_report,
)
from .evidence import Campaign, Incomplete, digest, sync_directory


async def process(plan_path, consent_path=None, *, transport=None):
    with ExitStack() as stack:
        plan_input = execution.Input(plan_path)
        stack.callback(plan_input.close)
        plan = plan_input.value
        ref = plan["price_evidence"]
        pricing = stack.enter_context(lineage.Frozen(ref["path"], ref["sha256"]))
        allocation = screen_plan.verify_probe_plan(plan, pricing)
        if plan["source"] != study_report.source_identity():
            raise Incomplete("judge screen probe source changed")
        base = pinned.routing()
        continuation = plan["protocol"] == screen_plan.PROBE_CONTINUATION
        probes = plan["probes"]
        providers, params, directories, fingerprints = {}, {}, {}, set()
        for alias in sorted(probes) if continuation else probes:
            probe = probes[alias]
            manifest = probe["manifest"]
            binding = manifest["binding"]["transports"][alias]
            providers[alias] = replace(base.providers["openrouter-mimo"], name=alias, model_id=alias, params=None)
            params[alias] = binding["params"]
            directories[alias] = Path(probe["directory"])
            fingerprints.add(binding["credential_fingerprint"])
        if len(fingerprints) != 1:
            raise Incomplete("judge screen probes need one key")
        root = screen_probe_lineage.probe_root(plan)
        config = replace(base, providers=providers)
        for alias, probe in plan["probes"].items():
            state = accounting.reconstruct([{"kind": "manifest", "manifest": probe["manifest"]}])
            pinned.PinnedRouter(SimpleNamespace(state=state), alias=alias, params=params[alias],
                                dispatch=False, config=config)
        if root.exists() or root.is_symlink():
            raise Incomplete("judge screen probes already launched")
        inputs = [plan_input, pricing]
        seen, carried = set(), {}
        if continuation:
            _, history, _ = screen_probe_lineage.prior_proof(stack, plan, inputs)
            row, = history.state.attempts.values()
            screen_history.claim(seen, row)
            carried = {"carried_proofs": 1, "carried_receipt_cost": str(history.state.settled)}
        summary = {"status": "pass", "plan_sha256": digest(plan), "allocation": str(allocation),
                   "max_new_attempts": plan["max_new_attempts"], **carried}
        if consent_path is None:
            for item in inputs:
                item.check(final=True)
            return {**summary, "scope": "offline gateway probe plan admission"}
        decision_input = execution.Input(consent_path)
        stack.callback(decision_input.close)
        decision = decision_input.value
        inputs.append(decision_input)
        screen_plan.verify_probe_authority(plan, decision, pricing)

        def unchanged():
            for item in inputs:
                item.check(final=True)
            if study_report.source_identity() != plan["source"]:
                raise Incomplete("judge screen probe source changed")

        async def admission(_router, _attempt, _info):
            unchanged()

        charges, children = [], {}
        with execution.comparison_lock(next(iter(fingerprints))):
            unchanged()
            root.mkdir(mode=0o700)
            sync_directory(root.parent)
            with Campaign(root) as owner:
                owner.append("manifest", manifest={"kind": plan["protocol"],
                                                   "plan_hash": digest(plan), "decision_hash": digest(decision)})
                try:
                    for alias, directory in directories.items():
                        manifest = screen_plan.authorized_probe_manifest(alias, plan, decision)
                        spec, = manifest["attempts"]
                        with accounting.Journal(directory, manifest) as journal:
                            adapter = pinned.PinnedRouter(
                                journal, alias=alias, params=params[alias], config=config, dispatch=True,
                                credential_mode="shared_existing", dispatch_admission=admission, transport=transport,
                            )
                            adapter.bind(spec["contract"], 1, case_id=spec["case_id"])
                            await adapter.route_call("judge", [{"role": "user", "content": screen_plan.PROBE_MESSAGE}])
                        ref = {"directory": str(directory), "journal_sha256": preflight.file_hash(directory / "answers.jsonl"),
                               "manifest_hash": digest(manifest), "closure": None}
                        history = stack.enter_context(lineage.History(ref))
                        inputs.append(history)
                        binding = manifest["binding"]["transports"][alias]
                        screen_plan.verify_gateway_evidence(alias, binding, history, plan, decision)
                        screen_history.claim(seen, history._state.attempts[spec["id"]])
                        charges.append(history._state.settled)
                        children[alias] = history.hash
                    unchanged()
                    closure = {"children": children} if carried else {}
                    owner.append("answer", verified=len(charges), **closure)
                except BaseException as exc:
                    try:
                        owner.append("failure", error=type(exc).__name__)
                    except Exception as append_error:
                        exc.add_note("probe failure journal append failed: " + type(append_error).__name__)
                    raise
        return {**summary, "scope": "synthetic gateway identity", "verified": len(charges),
                "settled_receipt_cost": str(accounting.total(charges))}
