from __future__ import annotations

from app.diff_positions import DiffFileStatus, DiffPositions, parse_diff_positions
from app.review_schema import Finding, Side

from tests.review_helpers import diff_text, finding


def _positions(diff: str) -> DiffPositions:
    return parse_diff_positions(diff)


def _finding(**overrides: object) -> Finding:
    return Finding.model_validate(finding(**overrides))


def test_fixture_positions_for_every_file() -> None:
    positions = _positions(diff_text())

    app = positions.file("src/app.py")
    assert app is not None
    assert app.status is DiffFileStatus.MODIFIED
    assert sorted(app.left) == [1, 2, 3]
    assert sorted(app.right) == [1, 2, 3, 4]

    new = positions.file("src/new_module.py")
    assert new is not None
    assert new.status is DiffFileStatus.ADDED
    assert new.left == frozenset()
    assert sorted(new.right) == [1, 2]

    deleted = positions.file("docs/old.md")
    assert deleted is not None
    assert deleted.status is DiffFileStatus.DELETED
    assert sorted(deleted.left) == [1, 2]
    assert deleted.right == frozenset()

    binary = positions.file("assets/logo.png")
    assert binary is not None
    assert binary.status is DiffFileStatus.BINARY
    assert binary.binary is True
    assert binary.left == frozenset()
    assert binary.right == frozenset()

    spaced = positions.file("docs/spaced name.md")
    assert spaced is not None
    assert spaced.status is DiffFileStatus.ADDED
    assert sorted(spaced.right) == [1, 2]


def test_quoted_paths_are_decoded() -> None:
    diff = (
        'diff --git "a/docs/a \\"quote\\".md" "b/docs/a \\"quote\\".md"\n'
        '--- "a/docs/a \\"quote\\".md"\n'
        '+++ "b/docs/a \\"quote\\".md"\n'
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )

    positions = _positions(diff)

    assert set(positions.files) == {'docs/a "quote".md'}
    assert positions.is_valid_position('docs/a "quote".md', Side.LEFT, 1)
    assert positions.is_valid_position('docs/a "quote".md', Side.RIGHT, 1)


def test_pure_insertion_and_deletion_hunks_are_supported() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -5,0 +6,2 @@\n"
        "+a\n"
        "+b\n"
        "@@ -20,2 +21,0 @@\n"
        "-c\n"
        "-d\n"
    )

    file = _positions(diff).file("file.py")

    assert file is not None
    assert sorted(file.left) == [20, 21]
    assert sorted(file.right) == [6, 7]


def test_multiple_hunks_keep_their_own_line_numbers() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1,2 +1,3 @@\n"
        " a\n"
        "-b\n"
        "+c\n"
        "+d\n"
        "@@ -10,2 +11,2 @@\n"
        " e\n"
        "-f\n"
        "+g\n"
    )

    file = _positions(diff).file("file.py")

    assert file is not None
    assert sorted(file.left) == [1, 2, 10, 11]
    assert sorted(file.right) == [1, 2, 3, 11, 12]


def test_no_newline_marker_is_not_a_line() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1,2 +1,2 @@\n"
        " a\n"
        "-b\n"
        "+c\n"
        "\\ No newline at end of file\n"
    )

    file = _positions(diff).file("file.py")

    assert file is not None
    assert sorted(file.left) == [1, 2]
    assert sorted(file.right) == [1, 2]


def test_rename_uses_the_new_path_but_keeps_left_old_lines() -> None:
    diff = (
        "diff --git a/old/name.py b/new/name.py\n"
        "similarity index 80%\n"
        "rename from old/name.py\n"
        "rename to new/name.py\n"
        "--- a/old/name.py\n"
        "+++ b/new/name.py\n"
        "@@ -1 +1,2 @@\n"
        " x\n"
        "+y\n"
    )

    positions = _positions(diff)

    assert "old/name.py" not in positions.files
    file = positions.file("new/name.py")
    assert file is not None
    assert file.status is DiffFileStatus.RENAMED
    assert file.left == frozenset({1})
    assert file.right == frozenset({1, 2})


def test_rename_only_has_no_text_positions() -> None:
    diff = (
        "diff --git a/old.py b/new.py\n"
        "similarity index 100%\n"
        "rename from old.py\n"
        "rename to new.py\n"
    )

    file = _positions(diff).file("new.py")

    assert file is not None
    assert file.status is DiffFileStatus.RENAMED
    assert file.left == frozenset()
    assert file.right == frozenset()


def test_binary_diff_has_no_text_positions() -> None:
    diff = (
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "index 5555555..6666666 100644\n"
        "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
    )

    file = _positions(diff).file("assets/logo.png")

    assert file is not None
    assert file.binary is True
    assert file.left == frozenset()
    assert file.right == frozenset()


def test_left_and_right_membership() -> None:
    positions = _positions(diff_text())

    assert positions.is_valid_position("src/app.py", Side.RIGHT, 4)
    assert positions.is_valid_position("src/app.py", Side.LEFT, 2)
    assert not positions.is_valid_position("src/app.py", Side.LEFT, 4)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 5)
    assert not positions.is_valid_position("src/new_module.py", Side.LEFT, 1)
    assert positions.is_valid_position("src/new_module.py", Side.RIGHT, 1)
    assert positions.is_valid_position("docs/old.md", Side.LEFT, 1)
    assert not positions.is_valid_position("docs/old.md", Side.RIGHT, 1)


def test_unknown_path_or_side_is_invalid() -> None:
    positions = _positions(diff_text())

    assert not positions.is_valid_position("missing.py", Side.RIGHT, 1)
    assert not positions.is_valid_position("src/app.py", "BOTH", 1)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 0)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, True)


def test_multiline_start_line_must_exist_on_the_same_side() -> None:
    positions = _positions(diff_text())

    assert positions.is_valid_position("src/app.py", Side.RIGHT, 3, 2, Side.RIGHT)
    assert positions.is_valid_position("src/app.py", Side.RIGHT, 3, 3, Side.RIGHT)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 3, 4, Side.RIGHT)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 3, 2, Side.LEFT)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 3, 2, None)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 3, None, Side.RIGHT)
    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 3, 0, Side.RIGHT)


def test_invalid_start_line_order_is_rejected() -> None:
    positions = _positions(diff_text())

    assert not positions.is_valid_position("src/app.py", Side.RIGHT, 2, 3, Side.RIGHT)


def test_undercounted_hunk_invalidates_the_file() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1,2 +1,2 @@\n"
        " a\n"
        "@@ -10,2 +10,2 @@\n"
        " e\n"
        "-f\n"
    )

    positions = _positions(diff)

    assert positions.file("file.py") is None
    assert not positions.is_valid_position("file.py", Side.LEFT, 1)


def test_overrun_body_after_declared_counts_invalidates_the_file() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1,1 +1,1 @@\n"
        " a\n"
        "-b\n"
        "+c\n"
    )

    positions = _positions(diff)

    assert positions.file("file.py") is None
    assert not positions.is_valid_position("file.py", Side.LEFT, 1)
    assert not positions.is_valid_position("file.py", Side.RIGHT, 1)


def test_next_section_before_hunk_completion_invalidates_the_previous_file() -> None:
    diff = (
        "diff --git a/first.py b/first.py\n"
        "--- a/first.py\n"
        "+++ b/first.py\n"
        "@@ -1,2 +1,2 @@\n"
        " a\n"
        "diff --git a/second.py b/second.py\n"
        "--- a/second.py\n"
        "+++ b/second.py\n"
        "@@ -1 +1 @@\n"
        "-x\n"
        "+y\n"
    )

    positions = _positions(diff)
    second = positions.file("second.py")

    assert positions.file("first.py") is None
    assert second is not None
    assert second.left == frozenset({1})
    assert second.right == frozenset({1})


def test_unparseable_hunk_header_invalidates_the_file() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ not a hunk @@\n"
        " a\n"
        "@@ -5 +5 @@\n"
        " b\n"
    )

    positions = _positions(diff)

    assert positions.file("file.py") is None
    assert not positions.is_valid_position("file.py", Side.LEFT, 5)
    assert not positions.is_valid_position("file.py", Side.RIGHT, 5)


def test_deleted_and_added_file_markers_override_diff_git_paths() -> None:
    added = (
        "diff --git a/new.py b/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/new.py\n"
        "@@ -0,0 +1 @@\n"
        "+x\n"
    )
    deleted = (
        "diff --git a/old.py b/old.py\n"
        "deleted file mode 100644\n"
        "--- a/old.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-x\n"
    )

    added_file = _positions(added).file("new.py")
    deleted_file = _positions(deleted).file("old.py")

    assert added_file is not None
    assert added_file.status is DiffFileStatus.ADDED
    assert added_file.left == frozenset()
    assert added_file.right == frozenset({1})
    assert deleted_file is not None
    assert deleted_file.status is DiffFileStatus.DELETED
    assert deleted_file.left == frozenset({1})
    assert deleted_file.right == frozenset()


def test_plain_unified_diff_without_git_header() -> None:
    diff = "--- old.py\n+++ new.py\n@@ -1 +1 @@\n-a\n+b\n"

    file = _positions(diff).file("new.py")

    assert file is not None
    assert file.left == frozenset({1})
    assert file.right == frozenset({1})


def test_hunk_body_text_that_looks_like_a_header_is_not_a_path() -> None:
    diff = (
        "diff --git a/query.sql b/query.sql\n"
        "--- a/query.sql\n"
        "+++ b/query.sql\n"
        "@@ -1,2 +1,2 @@\n"
        "--- SQL removed\n"
        "+++ SQL added\n"
        " SELECT 1;\n"
    )

    positions = _positions(diff)

    assert set(positions.files) == {"query.sql"}
    assert positions.is_valid_position("query.sql", Side.LEFT, 1)
    assert positions.is_valid_position("query.sql", Side.RIGHT, 1)


def test_bytes_input_is_supported() -> None:
    positions = parse_diff_positions(diff_text().encode())

    assert positions.is_valid_position("src/app.py", Side.RIGHT, 1)


def test_empty_diff_has_no_files() -> None:
    positions = _positions("")

    assert positions.files == {}


def test_filter_findings_preserves_order_and_counts_drops() -> None:
    positions = _positions(diff_text())
    findings = (
        _finding(id="F-1", line=3),
        _finding(id="F-2", line=99),
        _finding(id="F-3", path="missing.py", line=1),
        _finding(id="F-4", path="src/new_module.py", line=2, side="RIGHT"),
    )

    kept, dropped = positions.filter_findings(findings)

    assert [item.id for item in kept] == ["F-1", "F-4"]
    assert dropped == 2
    assert positions.is_valid_finding(kept[0])


def test_duplicate_sections_for_the_same_path_are_merged() -> None:
    diff = (
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
        "diff --git a/file.py b/file.py\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -3 +3 @@\n"
        "-c\n"
        "+d\n"
    )

    file = _positions(diff).file("file.py")

    assert file is not None
    assert file.left == frozenset({1, 3})
    assert file.right == frozenset({1, 3})
