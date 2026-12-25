#!/usr/bin/env python3
"""Fail when Genesis's litellm surface reaches the proxy server, or when a CI
advisory exemption stops being accounted for.

WHY. ``pyproject.toml`` pins litellm, and the dependency audit in
``.github/workflows/ci.yml`` carries triaged ``--ignore-vuln`` IDs whose
unreachability argument is that Genesis never imports litellm's proxy server:
the exempted advisories include proxy-route path traversal, an OIDC file read,
guardrails code execution, an MCP OAuth2 auth bypass, and an SSTI-to-OS-command
issue whose sink is ``litellm/proxy/prompts/prompt_endpoints.py``. That
argument used to be a hand-written comment and a grep somebody ran once, so
nothing failed if it stopped being true -- and every exemption would silently
become wrong at once. This is the premise as a check.

WHAT IT CHECKS.

1. Every ``.py`` under ``src/`` and ``scripts/``: each litellm import and each
   attribute chain rooted at the name ``litellm`` must be on the allowlist
   below. It is an ALLOWLIST, not a denylist: a module nobody thought to
   forbid fails because it is not on the list, not because it matched a
   forbidden spelling.
2. The ``--ignore-vuln`` IDs in ``ci.yml`` must be exactly the keys of
   ``CI_EXEMPTIONS``. Adding, removing or re-triaging an exemption without
   updating the registry here fails. ``LITELLM_PROXY_EXEMPTIONS`` names the IDs
   whose unreachability argument is the invariant above; each must be
   registered and still present in ``ci.yml``, so the exemption list and this
   check cannot drift apart.

BOUNDS, STATED RATHER THAN IMPLIED.

* Static AST only. ``importlib.import_module("litellm.proxy")``,
  ``__import__``, ``exec``, ``getattr(litellm, "proxy")``, and attribute access
  through an alias not named ``litellm`` are invisible to this check.
* Only ``.py`` files under ``src/`` and ``scripts/``. ``tests/``,
  ``plugins/``, ``az_plugins/``, ``config/`` and non-Python files are not
  scanned.
* It checks the import surface, not litellm's internal reachability: an
  allowed symbol could still import proxy code inside litellm. The advisory
  argument is about what GENESIS imports and runs.

Exit: 0 clean / 1 violation / 2 refused to measure (missing tree, unreadable
or unparseable file, unreadable ci.yml).
"""

from __future__ import annotations

import argparse
import ast
import re
import shlex
import sys
from pathlib import Path

import yaml

TAG = "LITELLM-PROXY-FREE"

OK, VIOLATION, REFUSED = 0, 1, 2

#: The complete litellm import surface Genesis may use. Any other litellm
#: module fails, so the next proxy/MCP/JWT/UI spelling does not need to be
#: foreseen here. An entry is added deliberately, in review, with the reason it
#: is not proxy surface.
ALLOWED_MODULES = frozenset(
    {
        "litellm",
        "litellm._logging",
        "litellm._version",
        "litellm.llms.custom_httpx.http_handler",
    }
)

#: The first attribute after ``litellm.`` that Genesis may touch. Same
#: polarity: ``litellm.proxy`` fails because ``proxy`` is absent, whatever
#: module the proxy grows next. The exception types are listed because the
#: delegate maps them to Genesis errors; the rest is the call, pricing and
#: process-global state it reads before dispatch.
ALLOWED_ATTRIBUTE_ROOTS = frozenset(
    {
        "acompletion",
        "completion_cost",
        "get_llm_provider",
        "model_alias_map",
        "model_cost",
        "model_fallbacks",
        "set_verbose",
        "suppress_debug_info",
        "APIConnectionError",
        "AuthenticationError",
        "BadRequestError",
        "NotFoundError",
        "RateLimitError",
        "ServiceUnavailableError",
        "Timeout",
        "UnprocessableEntityError",
    }
)

#: Every ``--ignore-vuln`` ID in the dependency-audit step of ci.yml, with what
#: its unreachability argument rests on. The audit is advisory (it does not
#: block), but the exemptions are the written record of what was examined, and
#: the record is only worth keeping while it matches the workflow.
CI_EXEMPTIONS: dict[str, str] = {
    "CVE-2025-69872": (
        "diskcache pickle-by-default RCE; the only use is a JSON-only _SafeDisk subclass"
    ),
    "PYSEC-2026-2475": (
        "fastmcp Windows-only command injection via `fastmcp install`; never called"
    ),
    "PYSEC-2026-2476": (
        "fastmcp OAuthProxy confused deputy; Genesis uses no OAuth flow"
    ),
}

#: Exemption IDs whose argument is the litellm proxy-free invariant checked
#: here. Empty today (the 1.100.4 pin carries no litellm ignores). When one is
#: added it goes here AND in CI_EXEMPTIONS, so this check is what keeps it
#: honest: weakening the allowlist above must confront every ID listed here.
LITELLM_PROXY_EXEMPTIONS: frozenset[str] = frozenset()


class Refusal(Exception):
    """Could not measure. Never shares an exit code with a measured violation."""


def _say(message: str) -> None:
    print(f"{TAG}: {message}")


def _refuse(message: str) -> int:
    print(f"{TAG}: REFUSING: {message}", file=sys.stderr)
    return REFUSED


def _attribute_chain(node: ast.Attribute) -> str | None:
    """``litellm.proxy.proxy_server`` for the outermost Attribute, else None."""
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _litellm_uses(tree: ast.AST) -> set[tuple[int, str]]:
    """Every (line, dotted name) litellm import or ``litellm.<attr>`` chain."""
    uses: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "litellm" or alias.name.startswith("litellm."):
                    uses.add((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "litellm":
                for alias in node.names:
                    uses.add((node.lineno, f"litellm.{alias.name}"))
            elif module.startswith("litellm."):
                uses.add((node.lineno, module))
        elif isinstance(node, ast.Attribute):
            chain = _attribute_chain(node)
            if chain is not None and chain.startswith("litellm."):
                uses.add((node.lineno, "litellm." + chain.split(".")[1]))
    return uses


def _allowed(dotted: str) -> bool:
    if dotted in ALLOWED_MODULES:
        return True
    parts = dotted.split(".")
    return len(parts) > 1 and parts[1] in ALLOWED_ATTRIBUTE_ROOTS


def check_sources(root: Path) -> list[str]:
    """Every litellm use under ``root/src`` and ``root/scripts`` must be allowed."""
    problems: list[str] = []
    for base_name in ("src", "scripts"):
        base = root / base_name
        if not base.is_dir():
            raise Refusal(f"{base} is missing")
        for path in sorted(base.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                raise Refusal(f"cannot parse {path}: {exc}") from exc
            for lineno, dotted in sorted(_litellm_uses(tree)):
                if not _allowed(dotted):
                    problems.append(
                        f"{path.relative_to(root)}:{lineno}: {dotted} is not on the "
                        "allowed litellm surface"
                    )
    return problems


_IGNORE_FLAG = "--ignore-vuln"
_ADVISORY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: The anchor at the start of a YAML value, after its tag if it has one.
_ANCHOR = re.compile(r"(?:!\S*\s+)?&([\w-]+)")
_TRAILING_COMMENT = re.compile(r"[ \t]+#.*")
#: Escapes and quoted text (kept), or a comment: ``#`` where a word would start.
#: ``shlex`` is not left to do this, because it also cuts a word at an inner ``#``.
_QUOTED_OR_COMMENT = re.compile(r"""\\.#?|'[^']*'|"(?:\\.|[^"\\])*"|(?<![^\s;&|()<>])#.*""")


def _values(node: yaml.Node | None, *keys: str) -> list[yaml.Node]:
    """The values under ``keys`` in a YAML mapping, or all of them without ``keys``."""
    if not isinstance(node, yaml.MappingNode):
        return []
    return [value for key, value in node.value if not keys or key.value in keys]


def _without_labels(ci_text: str) -> str:
    """The workflow without the names of itself, its jobs and its steps.

    They are labels the runner never executes. YAML decides where each one ends, so
    a name written over several lines is removed whole. A name whose anchor is reused
    stays, because a ``run:`` can be what reuses it.
    """
    try:
        root = yaml.compose(ci_text, Loader=yaml.SafeLoader)
        events = list(yaml.parse(ci_text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as exc:
        raise Refusal(f"cannot parse ci.yml: {exc}") from exc
    reused = {event.anchor for event in events if isinstance(event, yaml.AliasEvent)}
    labels = _values(root, "name", "run-name")
    for jobs in _values(root, "jobs"):
        for job in _values(jobs):
            labels += _values(job, "name")
            for steps in _values(job, "steps"):
                if isinstance(steps, yaml.SequenceNode):
                    for step in steps.value:
                        labels += _values(step, "name")
    spans = {(label.start_mark.index, label.end_mark.index) for label in labels}
    for start, end in sorted(spans, reverse=True):
        anchor = _ANCHOR.match(ci_text, start)
        if anchor and anchor[1] in reused:
            continue
        comment = _TRAILING_COMMENT.match(ci_text, end)
        ci_text = f"{ci_text[:start]}\n{ci_text[comment.end() if comment else end :]}"
    return ci_text


def _split_comment(line: str) -> tuple[str, str]:
    for match in _QUOTED_OR_COMMENT.finditer(line):
        if match[0].startswith("#"):
            return line[: match.start()], match[0]
    return line, ""


def _shell_lines(ci_text: str) -> tuple[list[str], list[str]]:
    """Lines without comments or labels, joined where a trailing ``\\`` continues them.

    Also the comments cut from the end of a line. Quotes nested in ``$(...)`` are not
    parsed, so such a "comment" can be live code.
    """
    lines: list[str] = []
    comments: list[str] = []
    pending = ""
    for line in _without_labels(ci_text).splitlines():
        if line.lstrip().startswith("#"):
            continue
        line, comment = _split_comment(line)
        if comment:
            comments.append(comment)
        if line.endswith("\\"):
            pending += line[:-1]
            continue
        lines.append(pending + line)
        pending = ""
    if pending:
        lines.append(pending)
    return lines, comments


def _shell_words(line: str) -> list[str]:
    """Split as the shell does, with operators such as ``;`` as words of their own."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _names_flag(text: str) -> bool:
    """Whether ``text`` spells the flag once quotes, ``\\`` and ``$`` are dropped."""
    return _IGNORE_FLAG in re.sub(r"[\"'\\$]", "", text)


def _ignored_advisories(ci_text: str) -> tuple[set[str], list[str]]:
    """The IDs passed as ``--ignore-vuln``, and a problem for each use not readable.

    Words are split the way the shell splits them, so quoting an ID does not hide
    it. A use whose ID is still not literal (a variable, a command quoted as one
    YAML string) is a problem rather than a silent pass.
    """
    found: set[str] = set()
    problems: list[str] = []
    lines, comments = _shell_lines(ci_text)
    for comment in comments:
        if _names_flag(comment):
            problems.append(
                f"cannot read {_IGNORE_FLAG} after a # in ci.yml: {comment!r}; put a "
                "comment that names the flag on its own line"
            )
    for line in lines:
        try:
            words = _shell_words(line)
        except ValueError as exc:
            # Most of the file is not shell, so only a line that names the flag matters.
            if _names_flag(line):
                problems.append(f"cannot read the {_IGNORE_FLAG} line {line.strip()!r}: {exc}")
            continue
        for index, word in enumerate(words):
            if _IGNORE_FLAG not in word:
                if _names_flag(word):
                    problems.append(
                        f"cannot read {_IGNORE_FLAG} in ci.yml from {word!r}; write "
                        "the flag without quotes or $"
                    )
                continue
            if word == _IGNORE_FLAG:
                value = words[index + 1] if index + 1 < len(words) else ""
            else:
                value = word.removeprefix(f"{_IGNORE_FLAG}=")
            if _ADVISORY_ID.fullmatch(value):
                found.add(value)
            else:
                problems.append(
                    f"cannot read the advisory ID of {_IGNORE_FLAG} in ci.yml from "
                    f"{value!r}; write it as a literal ID"
                )
    return found, problems


def check_exemptions(ci_text: str) -> list[str]:
    """ci.yml's ignore list and the registry here must name the same IDs."""
    found, problems = _ignored_advisories(ci_text)
    # An unreadable use may hold a registered ID, so nothing can be called missing.
    all_read = not problems
    for advisory in sorted(found - CI_EXEMPTIONS.keys()):
        problems.append(
            f"ci.yml exempts {advisory} with --ignore-vuln but CI_EXEMPTIONS here "
            "does not register it; add it with its unreachability argument (and to "
            "LITELLM_PROXY_EXEMPTIONS if that argument is the proxy-free invariant)"
        )
    for advisory in sorted(CI_EXEMPTIONS.keys() - found if all_read else ()):
        problems.append(
            f"CI_EXEMPTIONS here registers {advisory} but ci.yml no longer exempts "
            "it; remove the stale registration (or restore the exemption)"
        )
    for advisory in sorted(LITELLM_PROXY_EXEMPTIONS - found if all_read else ()):
        problems.append(
            f"{advisory} rests on the litellm proxy-free invariant but is not "
            "exempted in ci.yml; the registry and the workflow have drifted"
        )
    for advisory in sorted(LITELLM_PROXY_EXEMPTIONS - CI_EXEMPTIONS.keys()):
        problems.append(
            f"{advisory} rests on the litellm proxy-free invariant but has no "
            "CI_EXEMPTIONS rationale; register it there too"
        )
    return problems


def check(root: Path) -> list[str]:
    problems = check_sources(root)
    ci = root / ".github" / "workflows" / "ci.yml"
    try:
        ci_text = ci.read_text(encoding="utf-8")
    except OSError as exc:
        raise Refusal(f"cannot read {ci}: {exc}") from exc
    return problems + check_exemptions(ci_text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Enforce the litellm proxy-free invariant and bind the CI advisory "
            "exemptions to it."
        )
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="repository root (default: this script's checkout)",
    )
    args = parser.parse_args(argv)
    try:
        problems = check(args.root)
    except Refusal as exc:
        return _refuse(str(exc))
    if problems:
        for problem in problems:
            _say(problem)
        _say(f"{len(problems)} violation(s)")
        return VIOLATION
    _say("ok: litellm surface is proxy-free; every CI exemption is registered")
    return OK


if __name__ == "__main__":
    sys.exit(main())
