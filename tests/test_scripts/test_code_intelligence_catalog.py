"""Exercise the catalog through the same CLI used to regenerate its reference."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/render_code_intelligence_catalog.py"
CATALOG = ROOT / "config/code_intelligence_catalog.json"
REFERENCE = ROOT / "docs/reference/code-intelligence-catalog.md"


def run(*args):
    return subprocess.run(
        [sys.executable, SCRIPT, *args], cwd=ROOT, capture_output=True, text=True, timeout=10
    )


def test_checked_in_reference_matches_catalog():
    result = run("--check")
    assert result.returncode == 0, result.stderr
    text = REFERENCE.read_text()
    assert "`find_referencing_symbols`" in text
    baseline = next(line for line in text.splitlines() if line.startswith("| `quality_baseline`"))
    assert "| Writes a baseline |" in baseline
    assert "ToolSearch select:mcp__ripwire__explore" in text


def test_default_recipes_use_the_everyday_providers():
    catalog = json.loads(CATALOG.read_text())
    assert {r["provider"] for r in catalog["routes"]} == {"ripwire", "serena"}
    assert {"gitnexus", "codebase-memory-mcp"} <= catalog["providers"].keys()
    assert any(r["operation"] == "impact" for r in catalog["routes"])


def test_ripwire_file_recipes_use_comma_separated_strings():
    routes = json.loads(CATALOG.read_text())["routes"]
    checked = set()
    for route in routes:
        if route["provider"] != "ripwire" or "files" not in route["args"]:
            continue
        files = route["args"]["files"]
        assert isinstance(files, str), route["id"]
        assert all(path.strip() for path in files.split(",")), route["id"]
        checked.add(route["operation"])
    assert {"situational_awareness", "affected"} <= checked


def test_catalog_refuses_recipe_with_misspelled_argument(tmp_path):
    catalog = json.loads(CATALOG.read_text())
    recipe = catalog["routes"][0]
    recipe["args"]["misspelled_argument"] = True
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog))
    result = run("--catalog", str(path))
    assert result.returncode != 0
    assert "misspelled_argument" in result.stderr


def test_reference_check_reports_drift(tmp_path):
    path = tmp_path / "reference.md"
    path.write_text("out of date")
    result = run("--reference", str(path), "--check")
    assert result.returncode != 0
    assert "out of date" in result.stderr
    assert path.read_text() == "out of date"


def test_capture_compare_reports_added_and_removed_operations(tmp_path):
    catalog = json.loads(CATALOG.read_text())
    captured = {
        section: {operation: provider["schema"][operation] for operation in table}
        for provider in catalog["providers"].values()
        for section, table in provider["surfaces"].items()
        if table
    }
    ripwire = captured["ripwire/full"]
    ripwire["new_operation"] = ripwire.pop("analyze")
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(captured))
    result = run("--compare", str(path))
    assert result.returncode != 0
    assert "new_operation" in result.stderr
    assert "analyze" in result.stderr


def test_catalog_refuses_codex_only_operation_as_claude_recipe(tmp_path):
    catalog = json.loads(CATALOG.read_text())
    catalog["routes"][0].update(
        provider="serena", operation="search_for_pattern", args={"substring_pattern": "example"}
    )
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog))
    result = run("--catalog", str(path))
    assert result.returncode != 0
    assert "search_for_pattern, absent in the observed Claude profile" in result.stderr


def test_capture_compare_refuses_objects_in_place_of_field_lists(tmp_path):
    path = tmp_path / "capture.json"
    path.write_text(json.dumps({"ripwire/full": {"analyze": {"path": None}}}))
    result = run("--compare", str(path))
    assert result.returncode != 0
    assert "capture must map operations to lists of field names" in result.stderr


def test_catalog_refuses_surface_under_wrong_provider(tmp_path):
    catalog = json.loads(CATALOG.read_text())
    catalog["providers"]["serena"]["surfaces"]["ripwire/full"] = []
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog))
    result = run("--catalog", str(path))
    assert result.returncode != 0
    assert "ripwire/full is not a surface of serena" in result.stderr
