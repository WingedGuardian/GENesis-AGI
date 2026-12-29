"""Qualification admission, approved serial comparison and aggregate private reports."""

import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path


def _study_arguments(command, name):
    command.add_argument("--study-plan", type=Path, required=True)
    if name == "study-run":
        command.add_argument("--spending-approval", type=Path, required=True)
    else:
        command.add_argument("--study-root", type=Path)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("check", "run", "report", "study-check", "study-report", "study-run", "screen-check",
                 "screen-plan-check", "screen-report", "screen-run"):
        command = commands.add_parser(name)
        for flag in ("corpus", "temp-root", "reference-policy", "current-reference-policy",
                     "reference-approval", "source-files", "params"):
            command.add_argument("--" + flag, type=Path, required=flag in ("corpus", "temp-root"))
        if name.startswith("study-"):
            _study_arguments(command, name)
        elif name == "screen-check":
            command.add_argument("--sample-sha256", required=True)
        elif name.startswith("screen-"):
            command.add_argument("--screen-plan", type=Path, required=True)
            if name == "screen-run":
                command.add_argument("--spending-approval", type=Path, required=True)
            if name == "screen-report":
                command.add_argument("--expense-attachments", type=Path)
                # The saved result a later continuation names as its interrupted screen report.
                command.add_argument("--record", type=Path)
        else:
            command.add_argument("--alias", required=name != "check")
        if name in ("run", "report"):
            command.add_argument("--campaign", type=Path, required=True)
            command.add_argument("--against")
            command.add_argument("--against-campaign", type=Path)
        if name == "run":
            command.add_argument("--operating-plan", type=Path)
            command.add_argument("--spending-approval", type=Path)
    review = commands.add_parser("review-references")
    review.add_argument("--spec", type=Path, required=True)
    archive = commands.add_parser("archive-sources")
    archive.add_argument("--source-files", type=Path, required=True)
    archive.add_argument("--generation", required=True)
    for name in ("screen-probe-check", "screen-probe-run"):
        probe = commands.add_parser(name)
        probe.add_argument("--probe-plan", type=Path, required=True)
        if name == "screen-probe-run":
            probe.add_argument("--spending-approval", type=Path, required=True)
    return result


async def admit(args, cases, configured, options):
    from genesis.eval.qualification import corpus, execution, preflight
    from genesis.eval.qualification.evidence import Incomplete

    paths = {}
    if args.command == "run":
        if (bool(args.against) != bool(args.against_campaign)
                or args.against == args.alias):
            raise Incomplete("paired_campaigns_invalid")
        paths = {args.alias: args.campaign}
        if args.against:
            paths[args.against] = args.against_campaign
        aliases = execution.selected_aliases(paths)
        if (set(configured) != set(aliases)
                or len({path.resolve() for path in paths.values()}) != len(aliases)):
            raise Incomplete("paired_campaigns_invalid")
    else:
        alias = getattr(args, "alias", None)
        aliases = [alias] if alias else list(configured)
    checked = await preflight.check(
        cases, args.temp_root, reference_policy=options["reference_policy"],
        current_policy=options["current_reference_policy"],
        reference_approval=options["reference_approval"], source_files=options["source_files"],
        candidates={alias: configured[alias] for alias in aliases},
    )
    if args.command == "check":
        return {"status": "pass", "scope": "offline admission only", "corpus": corpus.counts(cases)}
    if args.command == "screen-check":
        from . import run, screen
        from .evidence import digest

        result = screen.check(cases, checked, args.sample_sha256)
        return {**result, "admission_sha256": digest(run.admission_identity(checked))}
    if not args.operating_plan or not args.spending_approval:
        raise Incomplete("financial_eligibility_unavailable")
    return await execution.execute(
        cases, checked, paths,
        args.temp_root, plan_path=args.operating_plan, approval_path=args.spending_approval,
        options=options,
    )


async def run(args):
    if args.command in ("screen-probe-check", "screen-probe-run"):
        from .screen_probe import process

        return await process(args.probe_plan, getattr(args, "spending_approval", None))
    if args.command not in ("study-run", "screen-run", "screen-report", "screen-plan-check"):
        return await _run(args)
    from .execution import Input

    # Freeze before loading corpus/options, so a later file generation cannot
    # silently stand in for the generation rendered by complete preflight.
    with contextlib.ExitStack() as stack:
        paths = [getattr(args, flag) for flag in (
            "params", "reference_policy", "current_reference_policy", "reference_approval", "source_files")]
        paths += list(args.corpus.glob("*.jsonl"))
        inputs = []
        for path in paths:
            if path is not None:
                item = Input(path, decode=bytes)
                stack.callback(item.close)
                inputs.append(item)
        return await _run(args, study_inputs=inputs)


async def _run(args, *, study_inputs=()):
    from genesis.eval.qualification import corpus, execution, preflight, references
    from genesis.eval.qualification import run as qualification
    from genesis.eval.qualification.evidence import Incomplete, load_json

    def read(name):
        path = getattr(args, name, None)
        return load_json(path.read_bytes()) if path else None

    if args.command == "archive-sources":
        from genesis.eval.qualification.sources import archive

        archive(read("source_files"), args.generation)
        return {"status": "pass", "scope": "source retention only; no approval or backup claim"}

    if args.command == "review-references":
        reviewed = references.review(read("spec"), corpus.versions())
        # Reference IDs and issue text can contain private user data.
        return {"status": reviewed["status"], "counts": reviewed["counts"],
                "scope": "reference admission only"}
    policy = read("reference_policy")
    cases = corpus.load(args.corpus, reference_policy=policy)
    issues = corpus.coverage(cases, complete=True)
    if issues:
        if args.command == "check":
            await preflight.prepare(cases, args.temp_root, reference_policy=policy)
        return {"status": "incomplete", "reason": "coverage_incomplete",
                "corpus": corpus.counts(cases), "coverage_issues": issues}
    options = {
        "reference_policy": policy, "current_reference_policy": read("current_reference_policy"),
        "reference_approval": read("reference_approval"), "source_files": read("source_files"),
    }
    if args.command.startswith("screen-") and args.command != "screen-check":
        from .screen_acquisition import process

        return await process(args.command, args.screen_plan, getattr(args, "spending_approval", None),
                             cases, args.temp_root, options=options, input_descriptors=study_inputs,
                             expense_attachments_path=getattr(args, "expense_attachments", None))
    configured = read("params")
    if not isinstance(configured, dict) or not configured:
        raise Incomplete("admission_inputs_missing")
    if args.command.startswith("study-"):
        if args.command == "study-run":
            from .continuation import execute

            return await execute(args.study_plan, args.spending_approval, cases, args.temp_root,
                                 candidates=configured, options=options,
                                 input_descriptors=study_inputs)
        from .study_report import inspect

        return await inspect(args.study_plan, cases, args.temp_root, candidates=configured,
                             options=options, scoring=args.command == "study-report", root_path=args.study_root)
    if args.command in ("check", "run", "screen-check"):
        return await admit(args, cases, configured, options)
    against = args.against
    if bool(against) != bool(args.against_campaign) or against == args.alias:
        raise Incomplete("paired_campaigns_invalid")
    paths = [args.campaign] + ([args.against_campaign] if against else [])
    if len(paths) == 2 and paths[0].resolve() == paths[1].resolve():
        raise Incomplete("paired_campaigns_invalid")
    reports, records = {}, {}
    aliases = [args.alias] + ([against] if against else [])
    # Pair scoring and financial ownership must use the same immutable snapshots.
    views = {alias: qualification.ReadView(path) for alias, path in zip(aliases, paths, strict=True)} \
        if against else {}
    for alias, path in zip(aliases, paths, strict=True):
        reports[alias], records[alias] = await qualification.qualify(
            alias, cases, configured[alias], views.get(alias, path), args.temp_root, **options
        )
    if not against:
        return reports[args.alias]
    if reports[args.alias]["admission"] != reports[against]["admission"]:
        raise Incomplete("paired_admission_changed")
    financial = execution.cost_report({alias: view.state for alias, view in views.items()})
    from .sampling import comparison

    return comparison(cases, reports, records,
                      {a: v.state for a, v in views.items()}, financial)


def _write_record(path, plan_path, plan_bytes, report, exit_code):
    from genesis.util.atomic import atomic_write_text

    from .evidence import canonical, load_json
    from .screen_interrupted import record

    if "closure" not in report:
        return "not_a_screen_report"
    if plan_bytes is None:
        return "plan_unreadable"
    try:
        # The record names the plan by digest, so it must be the plan the report read.
        if plan_path.read_bytes() != plan_bytes:
            return "plan_changed"
        # A later plan pins the record by hash, so never replace an existing file.
        atomic_write_text(path, canonical(record(load_json(plan_bytes), report, exit_code)).decode(),
                          overwrite=False)
    except (OSError, ValueError, KeyError, TypeError):
        return "not_written"
    return "written"


def main(argv=None):
    args = parser().parse_args(argv)
    plan_bytes = None
    if getattr(args, "record", None) is not None:
        with contextlib.suppress(OSError):
            plan_bytes = args.screen_plan.read_bytes()
    previous = os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP")
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    try:
        # Dedicated serial CLI: SDK/scorer warnings and logs may echo private answers.
        # Only the fixed aggregate result is public; campaign evidence stays private.
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            result = asyncio.run(run(args))
    except Exception as exc:
        allowed = {"financial_eligibility_unavailable", "admission_inputs_missing",
                   "paired_campaigns_invalid", "paired_admission_changed"}
        reason = str(exc) if str(exc) in allowed else "admission_or_processing_failed"
        result = {"status": "incomplete", "reason": reason}
    finally:
        if previous is None:
            os.environ.pop("LITELLM_LOCAL_MODEL_COST_MAP", None)
        else:
            os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = previous
    exit_code = {"pass": 0, "fail": 1}.get(result["status"], 2)
    if getattr(args, "record", None) is not None:
        result = {**result, "record": _write_record(args.record, args.screen_plan, plan_bytes, result, exit_code)}
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
