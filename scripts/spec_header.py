#!/usr/bin/env python3
"""Create a spec, or change one line of a spec's header.

    python3 scripts/spec_header.py new <topic> "<title>"
    python3 scripts/spec_header.py set <spec file name> <field> <value>
    python3 scripts/spec_header.py set <spec file name> <field> --remove
    python3 scripts/spec_header.py set <spec file name> <field> -- "-a value starting with a dash"

``new`` creates ``<today>-<topic>-design.md`` in the specs folder (the only
place a spec goes) with ``status: draft`` and ``updated``, and refuses a name
that already exists. ``set`` changes one header field of one spec and leaves
every other byte of the file as it was, so the spec's body hash does not move.
It refuses a ``status`` outside draft / approved / dropped / superseded, and a
``verified`` value that would not count or whose evidence sits somewhere that
does not keep files. Sessions write headers with this command; the owner never
edits a header by hand.

Exit 0 on success (prints the file path), 2 on a refusal (reason on stderr).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from genesis.env import specs_dir  # noqa: E402
from genesis.session_awareness.spec_header import (  # noqa: E402
    SpecHeaderError,
    new_spec,
    set_field,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="verb", required=True)
    p_new = sub.add_parser("new", help="create a spec in the specs folder")
    p_new.add_argument("topic")
    p_new.add_argument("title")
    p_set = sub.add_parser("set", help="set or remove one header field of a spec")
    p_set.add_argument("spec")
    p_set.add_argument("field")
    group = p_set.add_mutually_exclusive_group(required=True)
    group.add_argument("value", nargs="?")
    group.add_argument("--remove", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.verb == "new":
            print(new_spec(args.topic, args.title))
            return 0
        changed = set_field(args.spec, args.field, None if args.remove else args.value)
        path = specs_dir() / args.spec
        print(f"{path}{'' if changed else ' (unchanged)'}")
        return 0
    except SpecHeaderError as exc:
        print(f"spec_header: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"spec_header: nothing written: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
