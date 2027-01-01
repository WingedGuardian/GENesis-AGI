"""Tests for scripts/pr_shape.py — the PR size counter."""

from __future__ import annotations

import importlib.util
import random
import subprocess
import sys
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parent.parent.parent / "scripts" / "pr_shape.py"
_spec = importlib.util.spec_from_file_location("pr_shape", _MODULE_PATH)
assert _spec and _spec.loader
ps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ps)


def _diff(path: str, body: list[str], old: str | None = None) -> str:
    lines = [f"diff --git a/{old or path} b/{path}", f"--- a/{old or path}", f"+++ b/{path}"]
    lines.extend(body)
    return "\n".join(lines) + "\n"


def _hunk(lines: list[str], start: int = 1, count: int | None = None) -> list[str]:
    if count is not None:
        return [f"@@ -{start},{count} +{start},{count} @@", *lines]
    old = sum(1 for ln in lines if not ln or ln[0] in "- ")
    new = sum(1 for ln in lines if not ln or ln[0] in "+ ")
    return [f"@@ -{start},{old} +{start},{new} @@", *lines]


def test_three_added_lines_count_three():
    diff = _diff("x.py", _hunk(["+a = 1", "+b = 2", "+c = 3"]))
    result = ps.count_diff(diff)
    assert result["counted"] == 3
    assert result["by_file"] == {"x.py": 3}
    assert result["band"] == "ok"


def test_blank_and_comment_lines_not_counted():
    diff = _diff(
        "x.py",
        _hunk(["+a = 1", "+", "+   ", "+# a comment", "-# another comment", "-", "+b = 2"]),
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 2


def test_slash_comments_not_counted_in_js():
    diff = _diff("x.js", _hunk(["+const a = 1;", "+// comment", "+const b = 2;"]))
    assert ps.count_diff(diff)["counted"] == 2


def test_excluded_files_carry_reasons():
    diff = (
        _diff("tests/test_x.py", _hunk(["+assert True"]))
        + _diff("docs/a.md", _hunk(["+# Heading"]))
        + _diff("changelog.d/x.md", _hunk(["+- entry"]))
        + "diff --git a/blob.bin b/blob.bin\nBinary files a/blob.bin and b/blob.bin differ\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 0
    assert result["excluded"] == {
        "tests/test_x.py": "test",
        "docs/a.md": "prose",
        "changelog.d/x.md": "changelog",
        "blob.bin": "binary",
    }


def test_changelog_md_excluded():
    diff = _diff("CHANGELOG.md", _hunk(["+- entry"]))
    assert ps.count_diff(diff)["excluded"] == {"CHANGELOG.md": "changelog"}


def test_moved_block_counts_once():
    block = [f"line_{i}" for i in range(10)]
    diff = _diff("a.py", _hunk([f"-{line}" for line in block])) + _diff(
        "b.py", _hunk([f"+{line}" for line in block])
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 10
    assert result["moved"] == 10


def test_pure_rename_counts_zero():
    diff = (
        "diff --git a/old.py b/new.py\n"
        "similarity index 100%\n"
        "rename from old.py\n"
        "rename to new.py\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 0
    assert result["moved"] == 0


def _diff_with_adds(path: str, n: int) -> str:
    return _diff(path, _hunk([f"+x{i} = 1" for i in range(n)]))


def test_band_boundaries():
    assert ps.count_diff(_diff_with_adds("x.py", 499))["band"] == "ok"
    assert ps.count_diff(_diff_with_adds("x.py", 500))["band"] == "shape"
    assert ps.count_diff(_diff_with_adds("x.py", 1000))["band"] == "shape"
    assert ps.count_diff(_diff_with_adds("x.py", 1001))["band"] == "override"


def test_parse_shape_returns_text():
    assert ps.parse_shape("Body\nShape: one mechanism, the parsers move\nMore") == (
        "one mechanism, the parsers move"
    )


def test_parse_shape_inside_fence_returns_none():
    assert ps.parse_shape("```\nShape: hidden\n```") is None


def test_parse_shape_empty_returns_none():
    assert ps.parse_shape("Shape:") is None
    assert ps.parse_shape("Shape:   ") is None
    assert ps.parse_shape(None) is None
    assert ps.parse_shape("no shape line") is None


def test_garbage_does_not_raise():
    result = ps.count_diff("this is not a diff at all\n\x00\x01random\n@@@")
    assert result["counted"] == 0


def test_malformed_hunk_recorded_unparseable():
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ nonsense @@\n+a = 1\n"
    result = ps.count_diff(diff)
    assert result["excluded"] == {"x.py": "unparseable"}


def test_prefixed_lines_inside_hunk_are_content():
    # `+++counter` and a `---` YAML separator inside a hunk are content, not
    # headers — counted, and the hunk keeps consuming until its counts run out.
    diff = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n"
        "+++ b/x.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-a\n"
        "+++counter\n"
        " b\n"
        "@@ -5,3 +5,2 @@\n"
        "-old\n"
        "--- yaml separator\n"
        "+x\n"
        " c\n"
        "@@ -9,0 +9,1 @@\n"
        "+after\n"
    )
    result = ps.count_diff(diff)
    assert result["excluded"] == {}
    # added: ++counter, x, after; removed: a, old, -- yaml separator
    assert result["counted"] == 6
    assert result["by_file"] == {"x.py": 6}


def test_header_count_mismatch_unparseable():
    # Fewer body lines than the header declares: counts remain at the next
    # `diff --git` / EOF.
    truncated = _diff("x.py", ["@@ -1,5 +1,5 @@", "+a = 1"])
    assert ps.count_diff(truncated)["excluded"] == {"x.py": "unparseable"}
    # More body lines than declared: a count goes negative.
    overflow = _diff("x.py", ["@@ -1,1 +1,1 @@", "+a = 1", "+b = 2"])
    assert ps.count_diff(overflow)["excluded"] == {"x.py": "unparseable"}


def test_empty_context_line_tolerated():
    diff = _diff("x.py", ["@@ -1,2 +1,3 @@", "", "+x = 1", " y = 2"])
    result = ps.count_diff(diff)
    assert result["excluded"] == {}
    assert result["counted"] == 1


def test_quoted_path_with_space_excluded_as_prose():
    diff = (
        'diff --git "a/docs/my page.md" "b/docs/my page.md"\n'
        '--- "a/docs/my page.md"\n'
        '+++ "b/docs/my page.md"\n'
        "@@ -0,0 +1,1 @@\n"
        "+# Heading\n"
    )
    result = ps.count_diff(diff)
    assert result["excluded"] == {"docs/my page.md": "prose"}


def test_quoted_octal_path_decoded():
    diff = (
        'diff --git "a/src/caf\\303\\251.py" "b/src/caf\\303\\251.py"\n'
        '--- "a/src/caf\\303\\251.py"\n'
        '+++ "b/src/caf\\303\\251.py"\n'
        "@@ -0,0 +1,1 @@\n"
        "+x = 1\n"
    )
    result = ps.count_diff(diff)
    assert result["by_file"] == {"src/café.py": 1}


def test_deleted_file_keyed_by_old_path():
    diff = (
        "diff --git a/gone.py b/gone.py\n"
        "deleted file mode 100644\n"
        "--- a/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-a = 1\n"
        "-b = 2\n"
    )
    result = ps.count_diff(diff)
    assert result["excluded"] == {}
    assert result["by_file"] == {"gone.py": 2}


def test_unicode_separator_inside_line_stays_one_line():
    diff = _diff("x.py", ["@@ -0,0 +1,1 @@", "+x = 1  y = 2"])
    result = ps.count_diff(diff)
    assert result["counted"] == 1


def test_parse_shape_empty_then_nonempty():
    assert ps.parse_shape("Shape:\nShape: real explanation") == "real explanation"


def test_parse_shape_fenced_line_ignored_via_readable_body():
    assert ps.parse_shape("```\nShape: hidden\n```\nShape: shown") == "shown"
    assert ps.parse_shape("```\nShape: hidden\n```") is None


def test_shell_test_scripts_excluded():
    diff = _diff("scripts/test_cc_cli.sh", _hunk(["+echo hi"])) + _diff(
        "scripts/spike_caveat_fixes_test.sh", _hunk(["+echo hi"])
    )
    result = ps.count_diff(diff)
    assert result["excluded"] == {
        "scripts/test_cc_cli.sh": "test",
        "scripts/spike_caveat_fixes_test.sh": "test",
    }


def test_txt_counts_as_code_now():
    diff = _diff("requirements.txt", _hunk(["+flask==3.0"])) + _diff(
        "config/az-pip-constraints.txt", _hunk(["+urllib3>=2.7"])
    )
    result = ps.count_diff(diff)
    assert result["excluded"] == {}
    assert result["counted"] == 2


def test_other_prose_spellings_excluded():
    diff = _diff("docs/guide.markdown", _hunk(["+# T"])) + _diff("COPYING", _hunk(["+text"]))
    result = ps.count_diff(diff)
    assert result["excluded"] == {"docs/guide.markdown": "prose", "COPYING": "prose"}


def test_dot_test_js_is_a_test():
    diff = _diff("web/foo.test.js", _hunk(["+it('x')"]))
    assert ps.count_diff(diff)["excluded"] == {"web/foo.test.js": "test"}


def test_change_lines_after_completed_hunk_unparseable():
    diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+a = 1\n+b = 2\n"
    assert ps.count_diff(diff)["excluded"] == {"x.py": "unparseable"}


def test_misplaced_file_headers_after_hunk_unparseable():
    # A `---`/`+++` header after the file's hunk has completed is malformed:
    # it must diagnose the original file as unparseable, not replace its
    # path (and with it the exclusion reason) with the fake one.
    for header in ("+++ b/tests/test_fake.py", "--- a/tests/test_fake.py"):
        diff = (
            "diff --git a/src/x.py b/src/x.py\n"
            "--- a/src/x.py\n"
            "+++ b/src/x.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+code\n"
            f"{header}\n"
        )
        result = ps.count_diff(diff)
        assert result["counted"] == 0, header
        assert result["excluded"] == {"src/x.py": "unparseable"}, header


def test_header_looking_lines_inside_hunk_are_content():
    # The valid opposite: header-looking lines while the hunk counts still
    # run are ordinary added/removed content under the original path.
    added = (
        "diff --git a/src/x.py b/src/x.py\n"
        "--- a/src/x.py\n"
        "+++ b/src/x.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+code\n"
        "+++ b/tests/test_fake.py\n"
    )
    result = ps.count_diff(added)
    assert result["excluded"] == {}
    assert result["by_file"] == {"src/x.py": 2}
    removed = (
        "diff --git a/src/x.py b/src/x.py\n"
        "--- a/src/x.py\n"
        "+++ b/src/x.py\n"
        "@@ -1,2 +0,0 @@\n"
        "-code\n"
        "--- a/tests/test_fake.py\n"
    )
    result = ps.count_diff(removed)
    assert result["excluded"] == {}
    assert result["by_file"] == {"src/x.py": 2}


def test_excessive_hunk_counts_unparseable():
    # 5,000 digits exceeds Python's default integer-conversion limit (4,300):
    # both count positions must land on the unparseable path, not raise, and
    # the interpreter-global limit must be left as found.
    huge = "9" * 5000
    limit_before = sys.get_int_max_str_digits()
    for header in (f"@@ -1,{huge} +1,1 @@", f"@@ -1,1 +1,{huge} @@"):
        result = ps.count_diff(_diff("x.py", [header, "+a = 1"]))
        assert result["counted"] == 0, header[:20]
        assert result["excluded"] == {"x.py": "unparseable"}, header[:20]
    assert sys.get_int_max_str_digits() == limit_before
    # Valid opposite: an ordinary one-line hunk still counts.
    result = ps.count_diff(_diff("x.py", ["@@ -1,1 +1,1 @@", "-a = 1", "+b = 2"]))
    assert result["counted"] == 2
    assert result["excluded"] == {}


def test_unquote_decodes_c_escapes():
    for esc, byte in (("a", 7), ("b", 8), ("v", 11), ("f", 12), ("r", 13), ("n", 10), ("t", 9)):
        out = ps._unquote(f'"a/x\\{esc}y"')
        assert out == f"a/x{chr(byte)}y", (esc, out)


def test_c_escapes_table_decodes_all_nine_escapes():
    expected = {
        "n": "\n",
        "t": "\t",
        "a": "\a",
        "b": "\b",
        "v": "\v",
        "f": "\f",
        "r": "\r",
        "\\": "\\",
        '"': '"',
    }
    for esc, char in expected.items():
        assert ps._C_ESCAPES[esc] == char.encode("utf-8")
        assert ps._unquote(f'"a/x\\{esc}y"') == f"a/x{char}y"


def test_load_failure_raises_runtime_error(monkeypatch):
    def boom(filename, name):
        raise RuntimeError(f"cannot load {filename}")

    monkeypatch.setattr(ps, "_load_sibling", boom)
    import pytest

    with pytest.raises(RuntimeError, match="cannot load review_scope.py"):
        ps.count_diff(_diff("x.py", _hunk(["+a = 1"])))
    with pytest.raises(RuntimeError, match="cannot load check_cc_pin_receipts.py"):
        ps.parse_shape("Shape: x")


def test_parse_shape_fence_mismatch_does_not_close():
    body = "```\n~~~\nShape: hidden\n```\nShape: shown"
    assert ps.parse_shape(body) == "shown"


def test_extensionless_script_hash_comments_not_counted():
    diff = _diff("scripts/watchgod", ["@@ -0,0 +1,2 @@", "+# a comment", "+echo hi"])
    result = ps.count_diff(diff)
    assert result["counted"] == 1


def test_parse_shape_strips_format_chars():
    assert ps.parse_shape("Shape: \u200b") is None
    assert ps.parse_shape("Shape: \u200b\nShape: real reason") == "real reason"
    assert ps.parse_shape("Shape: a\u200bb") == "ab"


def test_removed_lines_classified_by_pre_rename_path():
    diff = (
        "diff --git a/old.py b/new.js\n"
        "similarity index 50%\n"
        "rename from old.py\n"
        "rename to new.js\n"
        "--- a/old.py\n"
        "+++ b/new.js\n"
        "@@ -1,1 +1,1 @@\n"
        "-# old comment\n"
        "+// new comment\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 0


def test_unquoted_same_path_with_spaces():
    diff = (
        "diff --git a/blob file.bin b/blob file.bin\n"
        "Binary files a/blob file.bin and b/blob file.bin differ\n"
    )
    assert ps.count_diff(diff)["excluded"] == {"blob file.bin": "binary"}


def test_unquoted_new_file_with_spaces():
    diff = (
        "diff --git a/docs/my page.md b/docs/my page.md\n"
        "new file mode 100644\n"
        "index 0000000..e69de29\n"
        "--- /dev/null\n"
        "+++ b/docs/my page.md\n"
        "@@ -0,0 +1 @@\n"
        "+# T\n"
    )
    result = ps.count_diff(diff)
    keys = set(result["excluded"]) | set(result["by_file"])
    assert "docs/my page.md" in keys


def test_config_template_comments_not_counted():
    for path in (
        "config/genesis.yaml.example",
        "x.service",
        "x.service.template",
        ".gitignore",
        ".gitattributes",
    ):
        diff = _diff(path, ["@@ -0,0 +1,2 @@", "+# a comment", "+key = 1"])
        assert ps.count_diff(diff)["counted"] == 1, path


def test_json5_slash_comments_not_counted():
    diff = _diff("x.json5", ["@@ -0,0 +1,2 @@", "+// a comment", "+key: 1,"])
    assert ps.count_diff(diff)["counted"] == 1


def test_example_suffix_stripped_once():
    # `x.yaml.example.example` strips ONE suffix → `.example` basename →
    # counted as code, comments included.
    diff = _diff("x.yaml.example.example", ["@@ -0,0 +1,2 @@", "+# c", "+y = 1"])
    assert ps.count_diff(diff)["counted"] == 2


def test_rename_classifies_each_side_by_its_own_path():
    diff = (
        "diff --git a/src/foo.py b/tests/test_foo.py\n"
        "similarity index 50%\n"
        "rename from src/foo.py\n"
        "rename to tests/test_foo.py\n"
        "--- a/src/foo.py\n"
        "+++ b/tests/test_foo.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-x = 1\n"
        "-y = 2\n"
        "+a = 3\n"
        "+b = 4\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 2
    assert result["by_file"] == {"src/foo.py": 2}
    assert result["excluded"] == {"tests/test_foo.py": "test"}


def test_rename_into_counted_path_counts_additions_only():
    diff = (
        "diff --git a/tests/test_foo.py b/src/foo.py\n"
        "similarity index 50%\n"
        "rename from tests/test_foo.py\n"
        "rename to src/foo.py\n"
        "--- a/tests/test_foo.py\n"
        "+++ b/src/foo.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-x = 1\n"
        "-y = 2\n"
        "+a = 3\n"
        "+b = 4\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 2
    assert result["by_file"] == {"src/foo.py": 2}
    assert result["excluded"] == {"tests/test_foo.py": "test"}


def test_same_path_test_file_still_fully_excluded():
    diff = _diff("tests/test_foo.py", _hunk(["+a = 1", "-x = 2"]))
    result = ps.count_diff(diff)
    assert result["counted"] == 0
    assert result["excluded"] == {"tests/test_foo.py": "test"}
    assert result["by_file"] == {}


def test_rename_with_both_sides_counted_unchanged():
    diff = (
        "diff --git a/src/a.py b/src/b.py\n"
        "similarity index 50%\n"
        "rename from src/a.py\n"
        "rename to src/b.py\n"
        "--- a/src/a.py\n"
        "+++ b/src/b.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-x = 1\n"
        "+y = 2\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 2
    assert result["by_file"] == {"src/b.py": 2}
    assert result["excluded"] == {}


def test_repeated_result_path_accumulates_by_file():
    # Handwritten form of the git -M -B fixture below: the counted side of a
    # code->test rename and both sides of another rename into the same path
    # all contribute under src/old.py, and none may overwrite the others.
    diff = (
        "diff --git a/src/other.py b/src/old.py\n"
        "similarity index 50%\n"
        "rename from src/other.py\n"
        "rename to src/old.py\n"
        "--- a/src/other.py\n"
        "+++ b/src/old.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-b0 = 0\n"
        "+b0 = 999\n"
        "diff --git a/src/old.py b/tests/test_old.py\n"
        "similarity index 50%\n"
        "rename from src/old.py\n"
        "rename to tests/test_old.py\n"
        "--- a/src/old.py\n"
        "+++ b/tests/test_old.py\n"
        "@@ -1,1 +1,1 @@\n"
        "-a0 = 0\n"
        "+a0 = 999\n"
    )
    result = ps.count_diff(diff)
    assert result["counted"] == 3
    assert result["by_file"] == {"src/old.py": 3}
    assert sum(result["by_file"].values()) == result["counted"]
    assert result["excluded"] == {"tests/test_old.py": "test"}
    assert result["moved"] == 0


def test_duplicate_moved_lines_stay_multiset():
    diff = _diff("a.py", _hunk(["-same = 1", "-same = 1", "-unique = 2"])) + _diff(
        "b.py", _hunk(["+same = 1"])
    )
    result = ps.count_diff(diff)
    # One duplicate pairs with the addition (a move); the other, and the
    # unique removal, still count where they were removed.
    assert result["counted"] == 3
    assert result["moved"] == 1
    assert result["by_file"] == {"a.py": 2, "b.py": 1}
    assert sum(result["by_file"].values()) == result["counted"]


def test_real_git_rename_reuse_accumulates_by_file(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    old_lines = [f"a{i} = {i}" for i in range(100)]
    other_lines = [f"b{i} = {i}" for i in range(100)]
    (tmp_path / "src" / "old.py").write_text("\n".join(old_lines) + "\n")
    (tmp_path / "src" / "other.py").write_text("\n".join(other_lines) + "\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    # Move old's contents to a test path (one line changed), then reuse
    # src/old.py for other's contents (one line changed).
    moved_old = list(old_lines)
    moved_old[0] = "a0 = 999"
    (tmp_path / "tests" / "test_old.py").write_text("\n".join(moved_old) + "\n")
    moved_other = list(other_lines)
    moved_other[0] = "b0 = 999"
    (tmp_path / "src" / "old.py").write_text("\n".join(moved_other) + "\n")
    (tmp_path / "src" / "other.py").unlink()
    git("add", "-A")
    git("commit", "-q", "-m", "work")

    # -B breaks the rewrites apart so -M finds both renames: the excluded
    # test destination's counted old side (1 line) and the other rename
    # into src/old.py (2 lines) share one result path.
    result_mb = ps.count_diff(git("diff", "-M", "-B", "HEAD^", "HEAD"))
    assert result_mb["counted"] == 3
    assert result_mb["by_file"] == {"src/old.py": 3}
    assert sum(result_mb["by_file"].values()) == result_mb["counted"] == 3
    assert result_mb["excluded"] == {"tests/test_old.py": "test"}
    assert result_mb["moved"] == 0
    assert result_mb["plain"] == 3

    # Normal -M finds no renames here; its metric is its own (201), not the
    # -B metric, but its per-file map must still reconcile with its total.
    result_m = ps.count_diff(git("diff", "-M", "HEAD^", "HEAD"))
    assert result_m["counted"] == 201
    assert sum(result_m["by_file"].values()) == result_m["counted"] == 201


def test_non_utf8_quoted_paths_stay_distinct():
    diff = (
        'diff --git "a/x\\376.py" "b/x\\376.py"\n'
        '--- "a/x\\376.py"\n'
        '+++ "b/x\\376.py"\n'
        "@@ -0,0 +1 @@\n"
        "+a = 1\n"
        'diff --git "a/x\\377.py" "b/x\\377.py"\n'
        '--- "a/x\\377.py"\n'
        '+++ "b/x\\377.py"\n'
        "@@ -0,0 +1 @@\n"
        "+b = 2\n"
    )
    result = ps.count_diff(diff)
    assert result["by_file"] == {"x\\376.py": 1, "x\\377.py": 1}


def test_binary_file_under_tests_excluded_as_test():
    diff = (
        "diff --git a/tests/blob.bin b/tests/blob.bin\n"
        "Binary files a/tests/blob.bin and b/tests/blob.bin differ\n"
    )
    assert ps.count_diff(diff)["excluded"] == {"tests/blob.bin": "test"}


def test_random_diffs_never_raise_and_count_nonnegative():
    rng = random.Random(2737)
    fragments = [
        "diff --git a/f.py b/f.py",
        "--- a/f.py",
        "+++ b/f.py",
        "@@ -1,3 +1,3 @@",
        "+code",
        "-other",
        "+# comment",
        "+",
        " context",
        "garbage",
        "Binary files a/x b/x differ",
        "similarity index 100%",
        "@@ broken @@",
    ]
    for _ in range(200):
        diff = "\n".join(rng.choice(fragments) for _ in range(rng.randint(0, 40)))
        result = ps.count_diff(diff)
        assert result["counted"] >= 0


# --- --diff-file: size a diff GitHub produced, with no local copy of the commits ---


def test_diff_file_counts_the_saved_diff(tmp_path, capsys):
    diff = _diff_with_adds("src/genesis/x.py", 7)
    saved = tmp_path / "pr.diff"
    saved.write_text(diff)
    assert ps.main(["--diff-file", str(saved)]) == 0
    assert (
        capsys.readouterr().out.strip()
        == f"{ps.count_diff(diff)['counted']} {ps.count_diff(diff)['band']}"
    )


def test_diff_file_from_stdin(monkeypatch, capsys):
    import io

    diff = _diff_with_adds("src/genesis/x.py", 3)
    monkeypatch.setattr("sys.stdin", io.StringIO(diff))
    assert ps.main(["--diff-file", "-"]) == 0
    assert capsys.readouterr().out.strip().startswith("3 ")


def test_diff_file_that_is_empty_or_not_a_diff_exits_2(tmp_path, capsys):
    """An empty file is what a failed `gh pr diff > file` leaves; reading it as
    `0 ok` would report a broken read as a small change."""
    for text in ("", "   \n", "HTTP 406: diff exceeded the maximum\n"):
        saved = tmp_path / "pr.diff"
        saved.write_text(text)
        assert ps.main(["--diff-file", str(saved)]) == 2
        assert "not a unified diff" in capsys.readouterr().err


def test_diff_file_missing_exits_2(tmp_path, capsys):
    assert ps.main(["--diff-file", str(tmp_path / "absent.diff")]) == 2
    assert "could not read" in capsys.readouterr().err


def test_diff_file_cut_off_part_way_exits_2(tmp_path, capsys):
    """A download cut part way through a file leaves a hunk shorter than its
    header says; counting the rest would report a broken read as a small change."""
    whole = _diff_with_adds("src/genesis/a.py", 3) + _diff_with_adds("src/genesis/b.py", 40)
    saved = tmp_path / "pr.diff"
    part = whole[: len(whole) - 200]
    saved.write_text(part[: part.rindex("\n") + 1])  # cut at a line end
    assert ps.main(["--diff-file", str(saved)]) == 2
    assert "does not parse (src/genesis/b.py)" in capsys.readouterr().err
    saved.write_text(whole)
    assert ps.main(["--diff-file", str(saved)]) == 0


@pytest.mark.parametrize("path", ["docs/a.md", "tests/test_a.py", "changelog.d/x.md"])
def test_diff_file_cut_inside_an_uncounted_file_exits_2(path, tmp_path, capsys):
    """A cut inside a file the count leaves out still drops every file after it
    (GitHub lists files in path order), so it refuses like any other cut."""
    whole = _diff_with_adds(path, 40) + _diff_with_adds("src/genesis/z.py", 5)
    part = whole[: whole.index("diff --git a/src/genesis/z.py") - 200]
    cut = part[: part.rindex("\n") + 1]  # cut at a line end
    saved = tmp_path / "pr.diff"
    saved.write_text(cut)
    assert ps.main(["--diff-file", str(saved)]) == 2
    assert f"does not parse ({path})" in capsys.readouterr().err


def test_diff_file_from_stdin_that_is_not_utf8(monkeypatch, capsys):
    import io

    raw = _diff("src/genesis/x.py", _hunk(["+a = 1", "+b = 'caf\xe9'"])).encode("latin-1")
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert ps.main(["--diff-file", "-"]) == 0
    assert capsys.readouterr().out.strip().startswith("2 ")


def test_diff_file_keeps_a_lone_carriage_return_inside_its_line(tmp_path, monkeypatch, capsys):
    """A lone CR inside an added line is content, as git and stdin read it; read as a
    line break it would forge a docs file header over the code lines after it."""
    import io

    forged = "+x = 1\r" + "diff --git a/docs/a.md b/docs/a.md"
    raw = _diff("src/genesis/x.py", _hunk([forged] + [f"+y{i} = 1" for i in range(6)]))
    expected = ps.count_diff(raw)["counted"]
    saved = tmp_path / "pr.diff"
    saved.write_bytes(raw.encode())
    assert ps.main(["--diff-file", str(saved)]) == 0
    from_file = capsys.readouterr().out.split()[0]
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw.encode()), encoding="utf-8"))
    assert ps.main(["--diff-file", "-"]) == 0
    from_stdin = capsys.readouterr().out.split()[0]
    assert int(from_file) == int(from_stdin) == expected == 7


def test_diff_file_cut_inside_a_line_exits_2(tmp_path, capsys):
    """A cut inside a hunk's last line still satisfies its line count, so the
    refusal is that a complete diff ends with a newline."""
    whole = _diff_with_adds("src/genesis/a.py", 3)
    saved = tmp_path / "pr.diff"
    saved.write_text(whole.rstrip("\n")[:-2])
    assert ps.main(["--diff-file", str(saved)]) == 2
    assert "ends part way through a line" in capsys.readouterr().err


def test_the_token_after_the_final_newline_is_not_a_missing_context_line():
    """A download that stops right after a line still owes the hunk's last
    context line; the empty string after the final newline must not pay it."""
    diff = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        "@@ -1,2 +1,3 @@\n ctx\n+added = 1\n"
    )
    assert ps.count_diff(diff)["unparseable"] == ["src/a.py"]
    complete = diff + " last\n"
    assert ps.count_diff(complete)["unparseable"] == []
    assert ps.count_diff(complete)["counted"] == 1


def test_a_complete_hunk_ending_in_a_blank_context_line_still_parses():
    """The dropped token is only the one after the final newline: a real blank
    context line at the end of the last hunk, as " " or as a bare empty line,
    still pays its count."""
    head = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,3 @@\n a\n+b = 1\n"
    for ending in (" \n", "\n"):
        result = ps.count_diff(head + ending)
        assert result["unparseable"] == [], repr(ending)
        assert result["counted"] == 1


def test_headers_that_reach_no_hunk_are_a_cut():
    cut = "diff --git a/src/a.py b/src/a.py\nindex 1..2 100644\n--- a/src/a.py\n+++ b/src/a.py\n"
    assert ps.count_diff(cut)["unparseable"] == ["src/a.py"]
    tail = cut + _diff_with_adds("src/b.py", 2)
    assert ps.count_diff(tail)["unparseable"] == ["src/a.py"]
    # Files git writes with no headers and no hunk are complete.
    for whole in (
        "diff --git a/x b/x\nnew file mode 100644\nindex 0000000..e69de29\n",
        "diff --git a/x b/y\nsimilarity index 100%\nrename from x\nrename to y\n",
        "diff --git a/x b/x\nold mode 100644\nnew mode 100755\n",
        "diff --git a/x.png b/x.png\nindex 1..2 100644\nBinary files a/x.png and b/x.png differ\n",
    ):
        assert ps.count_diff(whole)["unparseable"] == [], whole


def test_diff_file_keeps_distinct_invalid_bytes_distinct(tmp_path, capsys):
    """Two lines that differ only in invalid UTF-8 bytes are a change, not a move:
    a lossy decode would make them equal and the move pairing would drop them."""
    import json

    hunk = _hunk(["-const x = 'caf\xe9';", "+const x = 'caf\xea';"])
    raw = _diff("src/genesis/x.js", hunk).encode("latin-1")
    saved = tmp_path / "pr.diff"
    saved.write_bytes(raw)
    assert ps.main(["--diff-file", str(saved), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["moved"] == 0
    assert result["counted"] == ps.count_diff(raw.decode("latin-1"))["counted"]


def test_diff_file_reads_no_git(tmp_path, monkeypatch):
    def no_git(*_a, **_kw):
        raise AssertionError("--diff-file must not read the local repository")

    monkeypatch.setattr(ps, "branch_diff", no_git)
    saved = tmp_path / "pr.diff"
    saved.write_text(_diff_with_adds("src/genesis/x.py", 1))
    assert ps.main(["--diff-file", str(saved)]) == 0


# The parser accepts only the lines git writes outside a hunk, in git's order; each
# case below is a shape git never writes, and before this rule each counted small.
_HEAD_A = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"


@pytest.mark.parametrize(
    "diff",
    [
        # a header line after a completed hunk rewrites the path (the round-2 finding)
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\n+++ b/docs/a.md\n",
        _HEAD_A + "@@ -1 +1 @@\n-x = 1\n+x = 2\n--- a/docs/z.md\n",
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\nBinary files a/src/a.py and b/src/a.py differ\n",
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\nGIT binary patch\n",
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\nrename to docs/x.md\n",
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\n ctx\n",
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\n\n",
        # header lines out of git's order
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n+++ b/docs/a.md\n@@ -0,0 +1 @@\n+x = 1\n",
        "diff --git a/src/a.py b/src/a.py\n+++ b/docs/a.md\n--- a/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        "diff --git a/src/a.py b/src/a.py\nBinary files a/x and b/x differ\n--- a/src/a.py\n+++ b/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\nrename to docs/x.md\n@@ -0,0 +1 @@\n+x = 1\n",
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\nindex 1..2 100644\n+++ b/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        # one rule each: `+++` needs `---` just before it, `---` comes once, `@@`
        # needs `+++`, nothing follows `Binary files`, a binary patch body is letters
        "diff --git a/src/a.py b/src/a.py\n+++ b/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        _HEAD_A + "--- a/src/a.py\n+++ b/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        "diff --git a/src/a.py b/src/a.py\nindex 1..2 100644\n@@ -0,0 +1 @@\n+x = 1\n",
        "diff --git a/x.bin b/x.bin\nindex 1..2\nBinary files a/x.bin and b/x.bin differ\nrename to y\n",
        "diff --git a/x.bin b/x.bin\nindex 1..2\nGIT binary patch\nliteral 5\n+x = 1\n",
        # `@@` right after `---`; `Binary files` or `GIT binary patch` after `+++`;
        # an unknown line among the extended headers; a malformed later `@@`
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        _HEAD_A + "Binary files a/src/a.py and b/src/a.py differ\n",
        _HEAD_A + "GIT binary patch\nliteral 0\n",
        "diff --git a/src/a.py b/src/a.py\nindex 1..2 100644\nsomething else\n"
        + _HEAD_A[33:]
        + "@@ -0,0 +1 @@\n+x = 1\n",
        _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\n@@ nonsense @@\n",
        # change lines with no hunk header
        "diff --git a/src/a.py b/src/a.py\nnew file mode 100644\nindex 0..1\n+x = 1\n+y = 2\n",
        # a record with no header line at all
        "diff --git a/src/big.py b/src/big.py\n",
        "diff --git a/src/big.py b/src/big.py\n" + _HEAD_A + "@@ -0,0 +1 @@\n+x = 1\n",
    ],
)
def test_a_line_git_never_writes_in_that_position_is_unparseable(diff):
    assert ps.count_diff(diff)["unparseable"], diff


def test_text_before_the_first_record_is_unparseable(tmp_path, capsys):
    diff = "+x = 1\n+y = 2\n" + _HEAD_A + "@@ -0,0 +1 @@\n+z = 1\n"
    assert ps.count_diff(diff)["unparseable"] == [ps.PREAMBLE]
    saved = tmp_path / "pr.diff"
    saved.write_text(diff)
    assert ps.main(["--diff-file", str(saved)]) == 2
    assert ps.PREAMBLE in capsys.readouterr().err


def test_every_shape_git_writes_still_parses(tmp_path):
    """Binary (with and without --binary), rename with and without an edit, copy,
    mode-only, new and deleted empty files, no newline at end of file, -U0, and
    content lines that look like headers: real git output, all parsing."""

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        ).stdout.decode("utf-8", errors="surrogateescape")

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (tmp_path / "src").mkdir()
    body = "\n".join(f"v{i} = {i}" for i in range(40)) + "\n"
    (tmp_path / "src" / "keep.py").write_text(body)
    (tmp_path / "src" / "move.py").write_text(body.replace("v", "m"))
    (tmp_path / "src" / "edit.py").write_text(body.replace("v", "e"))
    (tmp_path / "src" / "mode.sh").write_text("echo hi\n")
    (tmp_path / "src" / "gone.txt").write_text("")
    (tmp_path / "blob.bin").write_bytes(bytes(range(256)))
    (tmp_path / "src" / "tail.py").write_text("a = 1\nb = 2")
    (tmp_path / "src" / "rewrite.py").write_text(body.replace("v", "r"))
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    (tmp_path / "src" / "move.py").rename(tmp_path / "src" / "moved.py")
    (tmp_path / "src" / "edit.py").write_text(
        body.replace("v", "e").replace("e3 = 3", "e3 = 33")
        + "+++ b/docs/a.md\n--- a/docs/b.md\ndiff --git a/q b/q\n@@ -1 +1 @@\n"
    )
    (tmp_path / "src" / "copy.py").write_text(body)
    (tmp_path / "src" / "mode.sh").chmod(0o755)
    (tmp_path / "src" / "gone.txt").unlink()
    (tmp_path / "src" / "empty.txt").write_text("")
    (tmp_path / "blob.bin").write_bytes(bytes(range(255, -1, -1)))
    (tmp_path / "src" / "tail.py").write_text("a = 1\nb = 3")
    (tmp_path / "src" / "rewrite.py").write_text(
        "\n".join(f"w{i} = {i * 7}" for i in range(40)) + "\n"
    )
    git("add", "-A")
    git("commit", "-q", "-m", "work")
    for flags in (
        ["-M"],
        ["-M", "--binary"],
        ["-M", "-C", "--find-copies-harder"],
        ["-B", "-M"],
        ["-U0"],
        [],
    ):
        result = ps.count_diff(git("diff", "--no-color", *flags, "HEAD^", "HEAD"))
        assert result["unparseable"] == [], flags
        assert result["counted"] > 0, flags


def test_dissimilarity_index_is_a_header_git_writes(tmp_path):
    diff = (
        "diff --git a/src/r.py b/src/r.py\ndissimilarity index 100%\nindex 1..2 100644\n"
        "--- a/src/r.py\n+++ b/src/r.py\n@@ -1 +1 @@\n-a = 1\n+b = 2\n"
    )
    assert ps.count_diff(diff)["unparseable"] == []


def test_the_git_route_pins_the_submodule_format(monkeypatch):
    """A `diff.submodule=log` setting writes lines the parser refuses, so the
    git route asks for the short form whatever the config says."""
    seen = []

    class _Scope:
        @staticmethod
        def _git(args, cwd):
            seen.append(args)
            return ""

    monkeypatch.setattr(ps, "_load_sibling", lambda *_a: _Scope)
    ps.branch_diff("origin/main", "HEAD", "/x")
    assert "--submodule=short" in seen[0]


_TWO = _diff_with_adds("src/a.py", 3) + _diff_with_adds("src/b.py", 2)


def test_expect_accepts_a_diff_whose_totals_match(tmp_path, capsys):
    saved = tmp_path / "pr.diff"
    saved.write_text(_TWO)
    assert (
        ps.main(
            [
                "--diff-file",
                str(saved),
                "--expect",
                '{"additions":5,"changedFiles":2,"deletions":0}',
            ]
        )
        == 0
    )
    assert ps.count_diff(_TWO)["totals"] == {"additions": 5, "deletions": 0, "files": 2}


def test_expect_refuses_a_download_cut_between_two_files(tmp_path, capsys):
    saved = tmp_path / "pr.diff"
    saved.write_text(_diff_with_adds("src/a.py", 3))
    assert ps.main(["--diff-file", str(saved)]) == 0, "without --expect the cut parses"
    capsys.readouterr()
    assert (
        ps.main(
            [
                "--diff-file",
                str(saved),
                "--expect",
                '{"additions":5,"changedFiles":2,"deletions":0}',
            ]
        )
        == 2
    )
    assert "cut between two files" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    [
        "5,0,2",
        "",
        "[5, 0, 2]",
        '{"additions": 5, "deletions": 0}',
        '{"additions": 5, "deletions": 0, "changedFiles": -1}',
        '{"additions": true, "deletions": 0, "changedFiles": 2}',
        '{"additions": 5.0, "deletions": 0, "changedFiles": 2}',
        '{"additions": "5", "deletions": 0, "changedFiles": 2}',
    ],
)
def test_expect_refuses_a_malformed_value(tmp_path, value):
    saved = tmp_path / "pr.diff"
    saved.write_text(_TWO)
    with pytest.raises(SystemExit) as exc:
        ps.main(["--diff-file", str(saved), "--expect", value])
    assert exc.value.code == 2


def test_expect_needs_a_saved_diff():
    with pytest.raises(SystemExit) as exc:
        ps.main(["--expect", '{"additions":5,"changedFiles":2,"deletions":0}'])
    assert exc.value.code == 2


def test_totals_count_every_added_and_removed_line_and_every_file():
    """GitHub counts blank and comment lines too, so the totals do as well."""
    diff = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        "@@ -1,3 +1,2 @@\n-a = 1\n-\n-# old\n+b = 2\n+\n"
        "diff --git a/x.bin b/x.bin\nindex 1..2\nBinary files a/x.bin and b/x.bin differ\n"
    )
    assert ps.count_diff(diff)["totals"] == {"additions": 2, "deletions": 3, "files": 2}


def test_expect_reads_the_totals_by_key_in_any_order(tmp_path):
    """gh prints its keys sorted; the totals are read by name, never by position."""
    saved = tmp_path / "pr.diff"
    saved.write_text(_TWO)
    for value in (
        '{"additions":5,"changedFiles":2,"deletions":0}',
        '{"changedFiles": 2, "deletions": 0, "additions": 5, "headRefOid": "abc"}',
    ):
        assert ps.main(["--diff-file", str(saved), "--expect", value]) == 0, value


def test_the_study_pins_the_submodule_format_too():
    study = (Path(ps.__file__).parent / "pr_shape_study.py").read_text(encoding="utf-8")
    assert '"--submodule=short"' in study
