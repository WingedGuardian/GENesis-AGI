"""Local operator management; credential names only, never credential values."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys

from genesis.peers import remotes
from genesis.peers.registry import CAPABILITIES, MODES, PeerRegistry


async def execute(args: argparse.Namespace, registry: PeerRegistry) -> None:
    action = args.peer_action
    if action == "configure":
        await registry.configure(args.mode, args.sam_realm, args.service_url)
    elif action == "register":
        await registry.register(
            args.peer_id,
            same_owner=args.same_owner,
            daily_allowance=args.daily_allowance,
            token_name=args.token_name,
            sam_realm=args.sam_realm,
            sam_node=args.sam_node,
            principal=args.principal,
        )
    elif action == "grant":
        await registry.grant(args.peer_id, args.capability, args.decision)
    elif action == "revoke":
        await registry.revoke(args.peer_id)
    elif action == "list":
        peers = [
            {key: value for key, value in row.items() if key != "daily_allowance"}
            for row in await registry.rows()
        ]
        print(json.dumps({"settings": await registry.settings(), "peers": peers}))
    elif action == "remote":
        await _remote(args, registry)
    elif action == "collected":
        await _collected(args, registry)


async def _remote(args: argparse.Namespace, registry: PeerRegistry) -> None:
    step = args.remote_action
    if step == "add":
        await remotes.add(registry, args.peer_id, args.url, args.token_name)
    elif step == "list":
        print(json.dumps({"remotes": await remotes.rows(registry)}))
    elif step == "remove":
        print(json.dumps(await remotes.remove(registry, args.peer_id, drop_held=args.drop_held)))
    elif step in ("disable", "enable"):
        await remotes.set_enabled(registry, args.peer_id, step == "enable")
    else:
        raise ValueError("unknown remote command")


async def _collected(args: argparse.Namespace, registry: PeerRegistry) -> None:
    step = args.collected_action
    if step == "list":
        print(
            json.dumps({"collected": await remotes.collected(registry, args.peer_id, args.state)})
        )
    elif step == "show":
        # Local and owner-only: the one way to read or forward a held text.
        print(json.dumps({"messages": await remotes.show(registry, args.peer_id, args.message)}))
    elif step in ("release", "drop"):
        marked = await remotes.mark(registry, args.peer_id, step, args.message, args.epoch)
        print(json.dumps({"marked": marked, "carried_out_by": "the collector's next tick"}))
    else:
        raise ValueError("unknown collected command")


def _cmd(args: argparse.Namespace) -> int:
    try:
        asyncio.run(execute(args, PeerRegistry()))
    except remotes.Refusal as exc:
        # Fixed strings naming the rule, so `remote add` says which check failed.
        print(f"Peer operation refused: {exc}.", file=sys.stderr)
        return 1
    except (ValueError, sqlite3.Error, OSError):
        # SQLite and input diagnostics can contain operator-supplied text.
        print("Peer operation refused; check arguments and migrated database.", file=sys.stderr)
        return 1
    return 0


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("peers", help="Manage trusted peer relationships locally")
    actions = parser.add_subparsers(dest="peer_action", required=True)
    configure = actions.add_parser("configure", help="Select authentication explicitly")
    configure.add_argument("mode", choices=sorted(MODES))
    configure.add_argument("--sam-realm")
    configure.add_argument("--service-url")
    register = actions.add_parser("register", help="Register identity without capability grants")
    register.add_argument("peer_id")
    owners = register.add_mutually_exclusive_group(required=True)
    owners.add_argument("--same-owner", dest="same_owner", action="store_true")
    owners.add_argument("--cross-owner", dest="same_owner", action="store_false")
    register.add_argument(
        "--daily-allowance",
        type=int,
        default=1,
        help="Deprecated database compatibility value; does not impose a task quota",
    )
    register.add_argument("--token-name")
    register.add_argument("--sam-realm")
    register.add_argument("--sam-node")
    register.add_argument("--principal")
    grant = actions.add_parser("grant", help="Set one capability or resource decision")
    grant.add_argument("peer_id")
    grant.add_argument("capability", help=f"{', '.join(sorted(CAPABILITIES))}, or resource:<id>")
    grant.add_argument("decision", choices=("allow", "ask", "deny"))
    revoke = actions.add_parser("revoke", help="Immediately deactivate a relationship")
    revoke.add_argument("peer_id")
    actions.add_parser("list", help="List identities, configuration and credential names")
    remote = actions.add_parser("remote", help="Another Genesis this install collects from")
    remote_actions = remote.add_subparsers(dest="remote_action", required=True)
    add = remote_actions.add_parser("add", help="Record its A2A URL and our credential's name")
    add.add_argument("peer_id")
    add.add_argument("--url", required=True, help="https://HOST/v1/agent/a2a")
    add.add_argument("--token-name", required=True, help="GENESIS_REMOTE_<PEER>_TOKEN")
    remote_actions.add_parser("list", help="List remotes; credential names only")
    remove = remote_actions.add_parser("remove", help="Remove once no collected work is open")
    remove.add_argument("peer_id")
    remove.add_argument("--drop-held", action="store_true", help="Disable and drop open work")
    for name in ("disable", "enable"):
        remote_actions.add_parser(name, help=f"{name.title()} collection").add_argument("peer_id")
    collected = actions.add_parser("collected", help="Messages collected from a remote")
    collected_actions = collected.add_subparsers(dest="collected_action", required=True)
    listing = collected_actions.add_parser("list", help="Ids, states and sizes; never text")
    listing.add_argument("peer_id")
    listing.add_argument("--state", choices=remotes.STATES)
    show = collected_actions.add_parser("show", help="Print one message's texts locally")
    show.add_argument("peer_id")
    show.add_argument("--message", required=True)
    for name, accepts in (
        ("release", "limited, reply_held"),
        ("drop", "limited, reply_pending, reply_held"),
    ):
        command = collected_actions.add_parser(name, help=f"Mark for the collector ({accepts})")
        command.add_argument("peer_id")
        which = command.add_mutually_exclusive_group(required=True)
        which.add_argument("--message")
        which.add_argument("--all", action="store_true")
        command.add_argument("--epoch", help="With --message: the epoch `show` lists for it")
    parser.set_defaults(func=_cmd)
