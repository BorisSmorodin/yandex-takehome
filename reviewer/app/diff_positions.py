"""Line/side positions that GitHub accepts for inline review comments.

Spec §8.3: C must build valid ``(path, side, line)`` positions from the PR
diff. A finding whose line is not part of a hunk on the chosen side is dropped,
the review stays publishable and is marked incomplete with
``inline_position_invalid``.

Unified diff rules implemented here:

* ``diff --git a/<old> b/<new>`` starts a file section; ``---``/``+++`` header
  markers override the old/new names and are never read inside a hunk;
* ``new file mode``/``deleted file mode`` and ``/dev/null`` mark added/deleted
  files; ``rename from``/``rename to`` mark renames;
* binary diffs (``Binary files ...``, ``GIT binary patch``) have no text
  positions;
* hunks start with ``@@ -<old_start>[,<old_count>] +<new_start>[,<new_count>] @@``
  and body lines are counted strictly: a context line exists on both sides,
  ``-`` only on ``LEFT`` (old file), ``+`` only on ``RIGHT`` (new file);
* ``\\ No newline at end of file`` is a marker, not a line.

A malformed section or a hunk whose body does not match its declared counts is
discarded instead of producing guessed positions: this module fails closed.

For renamed files GitHub publishes comments under the new (HEAD) path even for
``LEFT`` lines; for deleted files the old path is the only one. ``DiffPositions``
therefore exposes one canonical path per file section.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from app.diff_paths import diff_git_paths, marker_path
from app.review_schema import Finding, Side

__all__ = [
    "DiffFileStatus",
    "DiffPositions",
    "FilePositions",
    "parse_diff_positions",
]

_DIFF_GIT_PREFIX: Final[str] = "diff --git "
_HUNK_PREFIX: Final[str] = "@@"
_OLD_MARKER: Final[str] = "--- "
_NEW_MARKER: Final[str] = "+++ "
_DEV_NULL: Final[str] = "/dev/null"
_MAX_LINE_NUMBER: Final[int] = 1_000_000_000

# The trailing part after the closing @@ is an optional section heading and is
# not part of the position arithmetic.
_HUNK_RE: Final[re.Pattern[str]] = re.compile(
    r"^@@ -(?P<old_start>\d{1,10})(?:,(?P<old_count>\d{1,10}))? "
    r"\+(?P<new_start>\d{1,10})(?:,(?P<new_count>\d{1,10}))? @@"
)


class DiffFileStatus(StrEnum):
    """The change kind of one diff file section."""

    MODIFIED = "modified"
    ADDED = "added"
    DELETED = "deleted"
    RENAMED = "renamed"
    BINARY = "binary"


@dataclass(frozen=True)
class FilePositions:
    """Valid line numbers for one canonical file path."""

    path: str
    left: frozenset[int]
    right: frozenset[int]
    added: bool = False
    deleted: bool = False
    renamed: bool = False
    binary: bool = False

    @property
    def status(self) -> DiffFileStatus:
        if self.deleted:
            return DiffFileStatus.DELETED
        if self.added:
            return DiffFileStatus.ADDED
        if self.renamed:
            return DiffFileStatus.RENAMED
        if self.binary:
            return DiffFileStatus.BINARY
        return DiffFileStatus.MODIFIED

    def lines(self, side: Side) -> frozenset[int]:
        return self.left if side == Side.LEFT else self.right


@dataclass(frozen=True)
class DiffPositions:
    """Every canonical file path and its valid LEFT/RIGHT line numbers."""

    files: Mapping[str, FilePositions]

    @classmethod
    def parse(cls, diff: bytes | str) -> DiffPositions:
        return parse_diff_positions(diff)

    def file(self, path: str) -> FilePositions | None:
        return self.files.get(path)

    def lines(self, path: str, side: Side) -> frozenset[int]:
        item = self.files.get(path)
        return item.lines(side) if item is not None else frozenset()

    def is_valid_line(self, path: str, side: Side, line: int) -> bool:
        if not _is_positive_int(line):
            return False
        return line in self.lines(path, side)

    def is_valid_position(
        self,
        path: str,
        side: Side | str,
        line: int,
        start_line: int | None = None,
        start_side: Side | str | None = None,
    ) -> bool:
        """Validate the exact tuple sent to the GitHub review API.

        ``start_line`` and ``line`` both have to exist on the chosen side.
        Equality is accepted because spec §5.3/§8.3 says ``start_line <= line``;
        the publisher's 422 fallback protects against a stricter GitHub rule.
        """
        parsed_side = _parse_side(side)
        if parsed_side is None or not _is_positive_int(line):
            return False
        lines = self.lines(path, parsed_side)
        if line not in lines:
            return False
        if start_line is None:
            return start_side is None
        if not _is_positive_int(start_line) or start_line > line:
            return False
        if start_side is None:
            return False
        parsed_start_side = _parse_side(start_side)
        if parsed_start_side is None or parsed_start_side is not parsed_side:
            return False
        return start_line in lines

    def is_valid_finding(self, finding: Finding) -> bool:
        return self.is_valid_position(
            finding.path,
            finding.side,
            finding.line,
            finding.start_line,
            finding.start_side,
        )

    def filter_findings(
        self,
        findings: Iterable[Finding],
    ) -> tuple[tuple[Finding, ...], int]:
        """Return findings with a valid position and the number dropped."""
        kept: list[Finding] = []
        dropped = 0
        for finding in findings:
            if self.is_valid_finding(finding):
                kept.append(finding)
            else:
                dropped += 1
        return tuple(kept), dropped


@dataclass
class _FileBuilder:
    old_path: str | None = None
    new_path: str | None = None
    added: bool = False
    deleted: bool = False
    renamed: bool = False
    binary: bool = False
    invalid: bool = False
    left: set[int] = field(default_factory=set)
    right: set[int] = field(default_factory=set)

    def canonical_path(self) -> str | None:
        if self.deleted:
            return self.old_path or self.new_path
        return self.new_path or self.old_path

    def merge(self, other: _FileBuilder) -> None:
        self.left.update(other.left)
        self.right.update(other.right)
        self.added = self.added or other.added
        self.deleted = self.deleted or other.deleted
        self.renamed = self.renamed or other.renamed
        self.binary = self.binary or other.binary
        self.invalid = self.invalid or other.invalid


@dataclass
class _Hunk:
    old_line: int
    new_line: int
    old_remaining: int
    new_remaining: int
    left: set[int] = field(default_factory=set)
    right: set[int] = field(default_factory=set)
    valid: bool = True


def parse_diff_positions(diff: bytes | str) -> DiffPositions:
    """Parse a unified diff into valid LEFT/RIGHT line numbers per file."""
    text = diff.decode("utf-8", errors="surrogateescape") if isinstance(diff, bytes) else diff
    files: dict[str, _FileBuilder] = {}
    current: _FileBuilder | None = None
    hunk: _Hunk | None = None

    for line in text.splitlines():
        if line.startswith(_DIFF_GIT_PREFIX):
            _finish_hunk(current, hunk)
            _store_file(files, current)
            current = _new_builder_from_git_header(line[len(_DIFF_GIT_PREFIX) :])
            hunk = None
            continue

        if current is None:
            if line.startswith(_OLD_MARKER):
                old_path = marker_path(line[len(_OLD_MARKER) :], strip_prefix="a/")
                current = _FileBuilder(old_path=old_path)
                if _is_dev_null(line[len(_OLD_MARKER) :]):
                    current.old_path = None
                    current.added = True
                continue
            if line.startswith(_NEW_MARKER):
                new_path = marker_path(line[len(_NEW_MARKER) :], strip_prefix="b/")
                current = _FileBuilder(new_path=new_path)
                if _is_dev_null(line[len(_NEW_MARKER) :]):
                    current.new_path = None
                    current.deleted = True
                continue
            continue

        if line.startswith(_HUNK_PREFIX):
            _finish_hunk(current, hunk)
            hunk = _parse_hunk(line)
            continue

        if hunk is not None:
            _consume_hunk_line(hunk, line)
            continue

        _read_file_header_line(current, line)

    _finish_hunk(current, hunk)
    _store_file(files, current)
    parsed: dict[str, FilePositions] = {}
    for path, builder in files.items():
        parsed[path] = FilePositions(
            path=path,
            left=frozenset(builder.left),
            right=frozenset(builder.right),
            added=builder.added,
            deleted=builder.deleted,
            renamed=builder.renamed,
            binary=builder.binary,
        )
    return DiffPositions(files=MappingProxyType(parsed))


def _new_builder_from_git_header(rest: str) -> _FileBuilder:
    paths = diff_git_paths(rest)
    if len(paths) != 2:
        return _FileBuilder()
    old_path, new_path = paths
    return _FileBuilder(old_path=old_path or None, new_path=new_path or None)


def _read_file_header_line(builder: _FileBuilder, line: str) -> None:
    if line.startswith("new file mode"):
        builder.added = True
        builder.deleted = False
    elif line.startswith("deleted file mode"):
        builder.deleted = True
        builder.added = False
    elif line.startswith("rename from "):
        builder.renamed = True
        path = marker_path(line[len("rename from ") :], strip_prefix="")
        if path is not None:
            builder.old_path = path
    elif line.startswith("rename to "):
        builder.renamed = True
        path = marker_path(line[len("rename to ") :], strip_prefix="")
        if path is not None:
            builder.new_path = path
    elif line.startswith(_OLD_MARKER):
        if _is_dev_null(line[len(_OLD_MARKER) :]):
            builder.old_path = None
            builder.added = True
        else:
            path = marker_path(line[len(_OLD_MARKER) :], strip_prefix="a/")
            if path is not None:
                builder.old_path = path
    elif line.startswith(_NEW_MARKER):
        if _is_dev_null(line[len(_NEW_MARKER) :]):
            builder.new_path = None
            builder.deleted = True
        else:
            path = marker_path(line[len(_NEW_MARKER) :], strip_prefix="b/")
            if path is not None:
                builder.new_path = path
    elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
        builder.binary = True


def _is_dev_null(value: str) -> bool:
    return value.split("\t", 1)[0].strip() == _DEV_NULL


def _parse_hunk(header: str) -> _Hunk:
    match = _HUNK_RE.match(header)
    if match is None:
        return _Hunk(0, 0, 0, 0, valid=False)
    old_start = int(match.group("old_start"))
    new_start = int(match.group("new_start"))
    old_count = int(match.group("old_count") or "1")
    new_count = int(match.group("new_count") or "1")
    valid = (
        old_start <= _MAX_LINE_NUMBER
        and new_start <= _MAX_LINE_NUMBER
        and old_count <= _MAX_LINE_NUMBER
        and new_count <= _MAX_LINE_NUMBER
    )
    return _Hunk(
        old_line=old_start,
        new_line=new_start,
        old_remaining=old_count,
        new_remaining=new_count,
        valid=valid,
    )


def _consume_hunk_line(hunk: _Hunk, line: str) -> None:
    if not hunk.valid:
        return
    if line.startswith("\\"):
        return
    if hunk.old_remaining == 0 and hunk.new_remaining == 0:
        # The hunk is complete. A separator line is not part of the patch;
        # any real body line means the declared counts were lower than the
        # actual body, so the hunk and its file must fail closed.
        if line == "":
            return
        hunk.valid = False
        return
    if line.startswith(" "):
        if hunk.old_remaining <= 0 or hunk.new_remaining <= 0:
            hunk.valid = False
            return
        hunk.left.add(hunk.old_line)
        hunk.right.add(hunk.new_line)
        hunk.old_line += 1
        hunk.new_line += 1
        hunk.old_remaining -= 1
        hunk.new_remaining -= 1
        return
    if line.startswith("-"):
        if hunk.old_remaining <= 0:
            hunk.valid = False
            return
        hunk.left.add(hunk.old_line)
        hunk.old_line += 1
        hunk.old_remaining -= 1
        return
    if line.startswith("+"):
        if hunk.new_remaining <= 0:
            hunk.valid = False
            return
        hunk.right.add(hunk.new_line)
        hunk.new_line += 1
        hunk.new_remaining -= 1
        return
    hunk.valid = False


def _finish_hunk(builder: _FileBuilder | None, hunk: _Hunk | None) -> None:
    if builder is None or hunk is None:
        return
    if not hunk.valid or hunk.old_remaining != 0 or hunk.new_remaining != 0:
        builder.invalid = True
        return
    builder.left.update(hunk.left)
    builder.right.update(hunk.right)


def _store_file(files: dict[str, _FileBuilder], builder: _FileBuilder | None) -> None:
    if builder is None:
        return
    path = builder.canonical_path()
    if not path:
        return
    if builder.invalid:
        files.pop(path, None)
        return
    existing = files.get(path)
    if existing is None:
        files[path] = builder
    else:
        existing.merge(builder)
        if existing.invalid:
            files.pop(path, None)


def _parse_side(side: Side | str) -> Side | None:
    if isinstance(side, Side):
        return side
    try:
        return Side(side)
    except ValueError:
        return None


def _is_positive_int(value: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= _MAX_LINE_NUMBER
