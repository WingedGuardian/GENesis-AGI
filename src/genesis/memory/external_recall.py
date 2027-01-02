"""Screen proactive recall for the two external terminals."""

from __future__ import annotations

import importlib.util
from collections.abc import Callable
from pathlib import Path

VERSION = 1
Screen = Callable[[str], str]


def request_screen() -> Screen:
    """Never share the short-lived hook's value cache across server requests."""
    path = Path(__file__).resolve().parents[3] / "scripts/hooks/secret_values.py"
    spec = importlib.util.spec_from_file_location("_recall_secret_values", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("external recall screening unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._load(strict=True)
    return module.checked_external


def safe(screen: Screen, *values: str) -> bool:
    """Only allow the exact values that passed. Never log rejected input."""
    try:
        return all(isinstance(text, str) and "\0" not in text and screen(text) == text for text in values)
    except Exception:
        return False


def verified(data: dict) -> bool:
    """Old servers can silently accept unsupported fields and send ordinary lines."""
    version = data.get("external_screening")
    lines = data.get("lines")
    cuts = data.get("cut_lines")
    return (
        data.get("status") == "ok" and type(version) is int and version == VERSION
        and isinstance(lines, list) and all(isinstance(line, str) and "\0" not in line for line in lines)
        and isinstance(cuts, list) and all(type(i) is int and 0 <= i < len(lines) for i in cuts)
        and len(set(cuts)) == len(cuts)
    )
