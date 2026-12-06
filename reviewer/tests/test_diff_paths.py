from __future__ import annotations

from app.diff_paths import changed_paths_from_diff

from tests.review_helpers import diff_text


def test_standard_git_diff_paths_are_collected() -> None:
    paths = changed_paths_from_diff(diff_text())

    assert paths == frozenset(
        {
            "src/app.py",
            "src/new_module.py",
            "docs/old.md",
            "assets/logo.png",
            "docs/spaced name.md",
        }
    )


def test_new_and_deleted_files_never_expose_dev_null() -> None:
    paths = changed_paths_from_diff(diff_text())

    assert "/dev/null" not in paths
    assert "src/new_module.py" in paths
    assert "docs/old.md" in paths


def test_binary_and_rename_headers_are_collected() -> None:
    diff = (
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "index 5555555..6666666 100644\n"
        "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
        "diff --git a/old/name.py b/new/name.py\n"
        "similarity index 100%\n"
        "rename from old/name.py\n"
        "rename to new/name.py\n"
    )

    assert changed_paths_from_diff(diff) == frozenset(
        {"assets/logo.png", "old/name.py", "new/name.py"}
    )


def test_quoted_paths_and_escapes_are_decoded() -> None:
    diff = (
        'diff --git "a/docs/a \\"quote\\".md" "b/docs/a \\"quote\\".md"\n'
        '--- "a/docs/a \\"quote\\".md"\n'
        '+++ "b/docs/a \\"quote\\".md"\n'
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )

    assert changed_paths_from_diff(diff) == frozenset({'docs/a "quote".md'})


def test_hunk_body_deleted_and_added_markers_are_not_paths() -> None:
    diff = (
        "diff --git a/query.sql b/query.sql\n"
        "--- a/query.sql\n"
        "+++ b/query.sql\n"
        "@@ -1,2 +1,2 @@\n"
        "--- SQL comment removed\n"
        "+++ SQL comment added\n"
        " SELECT 1;\n"
    )

    assert changed_paths_from_diff(diff) == frozenset({"query.sql"})


def test_file_like_lines_inside_a_hunk_are_ignored_until_the_next_header() -> None:
    diff = (
        "diff --git a/real.py b/real.py\n"
        "--- a/real.py\n"
        "+++ b/real.py\n"
        "@@ -1 +1 @@\n"
        "--- a/fake.py\n"
        "+++ b/fake.py\n"
        "diff --git a/next.py b/next.py\n"
        "--- a/next.py\n"
        "+++ b/next.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )

    assert changed_paths_from_diff(diff) == frozenset({"real.py", "next.py"})


def test_marker_timestamps_are_ignored() -> None:
    diff = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\t2026-12-02 10:00:00 +0000\n"
        "+++ b/src/app.py\t2026-12-02 10:00:00 +0000\n"
    )

    assert changed_paths_from_diff(diff) == frozenset({"src/app.py"})


def test_double_prefix_is_stripped_only_once() -> None:
    diff = "+++ b/a/real/path.py\n"

    assert changed_paths_from_diff(diff) == frozenset({"a/real/path.py"})


def test_bytes_input_and_empty_diff() -> None:
    assert changed_paths_from_diff(b"") == frozenset()
    assert changed_paths_from_diff(b"--- a/x.py\n+++ b/x.py\n") == frozenset({"x.py"})


def test_malformed_headers_do_not_invent_paths() -> None:
    diff = (
        "diff --git a/path with unquoted spaces.py b/path with unquoted spaces.py\n"
        "+++\n"
        "--- /dev/null\n"
    )

    assert changed_paths_from_diff(diff) == frozenset()


def test_exact_paths_are_case_sensitive() -> None:
    diff = "+++ b/Src/App.py\n"

    assert changed_paths_from_diff(diff) == frozenset({"Src/App.py"})
