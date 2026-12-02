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
    study_report,
)
from .evidence import Campaign, Incomplete, check_directory, digest, sync_directory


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
        providers, params, directories, fingerprints = {}, {}, {}, set()
        for alias, probe in plan["probes"].items():
            manifest = probe["manifest"]
            binding = manifest["binding"]["transports"][alias]
            if pinned.frozen_credential_mode(binding) != "shared_existing" or pinned.frozen_receipt_policy(binding) != "single":
                raise Incomplete("judge screen probe requires exact shared-key receipt binding")
            providers[alias] = replace(base.providers["openrouter-mimo"], name=alias, model_id=alias, params=None)
            params[alias] = binding["params"]
            directories[alias] = Path(probe["directory"])
            fingerprints.add(binding["credential_fingerprint"])
        if len(fingerprints) != 1 or len({p.parent for p in directories.values()}) != 1:
            raise Incomplete("judge screen probes need one key and launch root")
        root = next(iter(directories.values())).parent
        if root.parent.resolve() != root.parent or any(p.name != digest(alias) for alias, p in directories.items()):
            raise Incomplete("judge screen probe paths are not canonical")
        check_directory(root.parent)
        config = replace(base, providers=providers)
        for alias, probe in plan["probes"].items():
            state = accounting.reconstruct([{"kind": "manifest", "manifest": probe["manifest"]}])
            pinned.PinnedRouter(SimpleNamespace(state=state), alias=alias, params=params[alias],
                                dispatch=False, config=config)
        if root.exists() or root.is_symlink():
            raise Incomplete("judge screen probes already launched")
        summary = {"status": "pass", "plan_sha256": digest(plan), "allocation": str(allocation),
                   "max_new_attempts": plan["max_new_attempts"]}
        if consent_path is None:
            plan_input.check(final=True)
            pricing.check(final=True)
            return {**summary, "scope": "offline gateway probe plan admission"}
        decision_input = execution.Input(consent_path)
        stack.callback(decision_input.close)
        decision = decision_input.value
        screen_plan.verify_probe_authority(plan, decision, pricing)

        def unchanged():
            for item in (plan_input, decision_input, pricing):
                item.check(final=True)
            if study_report.source_identity() != plan["source"]:
                raise Incomplete("judge screen probe source changed")

        async def admission(_router, _attempt, _info):
            unchanged()

        seen, charges = set(), []
        with execution.comparison_lock(next(iter(fingerprints))):
            unchanged()
            root.mkdir(mode=0o700)
            sync_directory(root.parent)
            with Campaign(root) as owner:
                owner.append("manifest", manifest={"kind": screen_plan.PROBE_PROTOCOL,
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
                        with lineage.History(ref) as history:
                            binding = manifest["binding"]["transports"][alias]
                            screen_plan.verify_gateway_evidence(alias, binding, history, plan, decision)
                            screen_history.claim(seen, history._state.attempts[spec["id"]])
                            charges.append(history._state.settled)
                    unchanged()
                    owner.append("answer", verified=len(charges))
                except BaseException as exc:
                    try:
                        owner.append("failure", error=type(exc).__name__)
                    except Exception as append_error:
                        exc.add_note("probe failure journal append failed: " + type(append_error).__name__)
                    raise
        return {**summary, "scope": "synthetic gateway identity", "verified": len(charges),
                "settled_receipt_cost": str(accounting.total(charges))}
