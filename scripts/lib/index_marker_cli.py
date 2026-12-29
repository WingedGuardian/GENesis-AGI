"""CLI transport for the queue facade; receives its current API per call."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys


def pending_record(row: dict, machine_hash, legs) -> tuple[str, ...]:
    h = machine_hash(row["hash"])
    repo, provider, age = row["repo_path"], row["provider"], row["age_s"]
    if (
        not legs.stored_repo(repo)
        or legs.stored_hash(repo) != h
        or provider not in legs.PROVIDERS
        or type(age) is not int
        or not 0 <= age <= legs.INTEGER_MAX
    ):
        raise ValueError("invalid machine pending snapshot")
    return "1", "pending", h, repo, provider, str(age)


def main(argv: list[str] | None, api: dict, *, supervisor=None) -> int:
    parser = argparse.ArgumentParser(description="Code-intel provider-leg queue")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("write")
    p.add_argument("--repo", required=True)
    p.add_argument("--tools", default="both", choices=api['VALID_TOOLS'])
    p.add_argument("--mode", default="fast", choices=api['VALID_MODES'])
    p = sub.add_parser("hash")
    p.add_argument("--repo", required=True)
    sub.add_parser("list")
    p = sub.add_parser("list-legs")
    p.add_argument("--nul", action="store_true")
    sub.add_parser("automatic-ready")
    sub.add_parser("strict-cutover")
    p = sub.add_parser("import-status")
    p.add_argument("--limit", type=int, default=20)
    for name in ("claim", "claim-native"):
        p = sub.add_parser(name)
        p.add_argument("--hash", required=True)
        p.add_argument("--provider", choices=api['_legs'].PROVIDERS, required=True)
        p.add_argument("--nul", action="store_true")
    for name in ("deferral-age", "provider-held"):
        p = sub.add_parser(name)
        p.add_argument("--hash", required=True)
        p.add_argument("--provider", choices=api['_legs'].PROVIDERS, required=True)
        p.add_argument("--nul", action="store_true")
    for name in ("consume", "restore", "remember-outcome", "apply-outcome"):
        p = sub.add_parser(name)
        p.add_argument("--context", required=True)
        if name == "restore":
            p.add_argument("--attempts-inc", action="store_true")
        if name == "remember-outcome":
            p.add_argument("--action", choices=api['VALID_OUTCOMES'], required=True)
    for name in ("should-escalate", "stamp-full", "mark-full-backoff"):
        p = sub.add_parser(name)
        p.add_argument("--hash", required=True)
        if name == "should-escalate":
            p.add_argument("--nul", action="store_true")
    sub.add_parser("reconcile-inflight")
    sub.add_parser("reconcile-orphans")
    p = sub.add_parser("reconcile-native")
    p.add_argument('--context')
    api['_native'].add_commands(sub)
    api['_retry'].add_commands(sub, api['_legs'])
    args = parser.parse_args(argv)
    if args.cmd == "strict-cutover":
        try:
            result = api['strict_cutover']()
        except api['_recovery'].CutoverRetirementError as error:
            print(
                f"index_marker: strict cutover committed; artifact retirement failed: {error}; "
                "rerun strict-cutover under the freeze to retry remaining cleanup",
                file=sys.stderr,
            )
            return 2
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
            print(f"index_marker: strict cutover refused: {error}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=True))
        return 0
    if args.cmd in api['_retry'].COMMANDS:
        return api['_retry'].dispatch(args, api, supervisor)
    if args.cmd in api['_native'].COMMANDS:
        return api['_native'].dispatch(args, api, api['_proof'])
    machine = getattr(args, "nul", False)
    if machine and args.cmd in ("claim", "claim-native", "should-escalate", "deferral-age",
                                 "provider-held"):
        api['_machine_hash'](args.hash)
    if args.cmd == "deferral-age":
        try:
            seconds = api['deferred_seconds'](args.hash, args.provider)
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            print(f"index_marker: deferral-age unavailable: {exc}", file=sys.stderr)
            return api['BUSY_STATUS'] if api['_queue_busy'](exc) else 2
        if machine:
            api['_write_machine']([("1", "deferral-age", args.hash, args.provider, str(seconds))])
        else:
            print(seconds)
        return 0
    if args.cmd == "provider-held":
        try:
            held = "1" if api['provider_held'](args.hash, args.provider) else "0"
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            print(f"index_marker: provider-held unavailable: {exc}", file=sys.stderr)
            return api['BUSY_STATUS'] if api['_queue_busy'](exc) else 2
        if machine:
            api['_write_machine']([("1", "provider-held", args.hash, args.provider, held)])
        else:
            print(held)
        return 0
    if args.cmd in ("automatic-ready", "import-status"):
        automatic = args.cmd == "automatic-ready"
        try:
            result = api['_legacy'].import_status(
                api['database_path'](),
                limit=getattr(args, "limit", 0),
                protocol_only=automatic,
                schema_check=lambda db: api['_recovery'].validate_schema(db, api['_native']),
                protocol_check=(
                    lambda db: api['_recovery'].cutover_status(db, api['_native'])
                ) if automatic else None,
            )
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            print(
                json.dumps({"state": "error", "error": str(exc)}, ensure_ascii=True),
                file=sys.stderr if automatic else sys.stdout,
            )
            # Only the runner's observer reports busy apart; import-status keeps 2.
            return api['BUSY_STATUS'] if automatic and api['_queue_busy'](exc) else 2
        print(json.dumps(result, ensure_ascii=True))
        return api['AUTOMATIC_PROTOCOL_INCOMPLETE'] if automatic and result.get("automatic_protocol_ready") != 1 else 0
    if args.cmd == "write":
        print(api['write_marker'](args.repo, args.tools, args.mode))
        return 0
    if args.cmd == "hash":
        print(api['marker_hash'](args.repo))
        return 0
    if args.cmd in ("list", "list-legs"):
        rows = api['list_markers']()
        if machine:
            records = []
            for row in rows:
                if row["legacy_unqualified"] and not api['_legs'].stored_repo_matches(
                    row["hash"], row["repo_path"]
                ):
                    print("index_marker: skipped retained legacy pending row with unmatched repository identity",
                          file=sys.stderr)
                    continue
                records.append(api['_pending_record'](row))
            api['_write_machine'](records)
        elif args.cmd == "list":
            # Legacy human view only; list-legs is lossless JSON per line.
            for row in rows:
                print(
                    f"{row['hash']}\t{row['repo_path']}\t{row['provider']}\t{row['mode']}\t{row['attempts']}\t{row['age_s']}"
                )
        else:
            for row in rows:
                print(json.dumps(row, ensure_ascii=True))
        return 0
    if args.cmd in ("claim", "claim-native"):
        operation = api['claim_native'] if args.cmd == "claim-native" else api['claim']
        row = operation(args.hash, provider=args.provider)
        if row is None:
            if machine:
                api['_write_machine']([("1", "unclaimed", args.hash, args.provider)])
            return 1
        if machine:
            api['_write_machine']([api['_claim_record'](row, args.hash, args.provider,
                                         protocol=3 if args.cmd == "claim-native" else 2)])
        else:
            print(json.dumps(row, ensure_ascii=True))
        return 0
    if args.cmd == "consume":
        api['consume'](api['_cli_context'](args))
        return 0
    if args.cmd == "restore":
        print(api['restore'](api['_cli_context'](args), attempts_inc=args.attempts_inc))
        return 0
    if args.cmd == "remember-outcome":
        api['remember_outcome'](api['_cli_context'](args), args.action)
        return 0
    if args.cmd == "apply-outcome":
        state = api['apply_remembered_outcome'](api['_cli_context'](args))
        if state is None:
            return 1
        print(state)
        return 0
    if args.cmd == "should-escalate":
        due = api['should_escalate_full'](args.hash)
        if machine:
            if type(due) is not bool:
                raise ValueError("invalid machine escalation answer")
            api['_write_machine']([("1", "escalation", args.hash, "1" if due else "0")])
            return 0
        return 0 if due else 1
    if args.cmd == "stamp-full":
        api['stamp_full'](args.hash)
        return 0
    if args.cmd == "mark-full-backoff":
        api['mark_full_backoff'](args.hash)
        return 0
    if args.cmd == "reconcile-inflight":
        rows = api['repend_stale_inflight']()
        if rows:
            print(f"re-pended {len(rows)} protocol2 claims without native intent")
        return 0
    if args.cmd == "reconcile-orphans":
        if supervisor is None:
            raise RuntimeError("captured supervised reconciliation is required")
        try:
            busy = supervisor.reconcile_orphans()
        except api['_legacy'].QueueBusy:
            busy = True
        except sqlite3.OperationalError as error:
            if not api['_is_busy'](error):
                raise
            busy = True
        return api['BUSY_STATUS'] if busy else 0
    if args.cmd == "reconcile-native":
        if args.context is not None:
            if supervisor is None:
                raise RuntimeError('captured supervised reconciliation is required')
            value = json.loads(args.context, object_pairs_hook=api['_proof']._unique)
            print(json.dumps(supervisor.reconcile_context(
                api['_native'].context(value, api['_legs'], api['marker_hash']))))
        else:
            print(json.dumps(api['reconcile_native']()))
        return 0
    return 2
