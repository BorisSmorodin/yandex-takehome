"""Changed-file paths from a GitHub/git unified diff (spec §5.4, §8.3).

T-7 only needs the set of paths touched by the pull request: a finding path
must be one of them. Exact ``line``/``side`` hunk membership is T-8
(:mod:`app.diff_positions`), which reuses the header helpers exported here.

The parser reads the diff envelope, not the patch body. It tracks a
file-header state and stops reading ``---``/``+++`` once a hunk header
(``@@``) is seen; the next ``diff --git`` resets the state. Hunk-body lines
such as a deleted SQL comment ``--- ...`` or an added ``+++ ...`` line are
therefore never mistaken for paths.

* ``diff --git a/<path> b/<path>`` (also covers binary files, renames and
  submodules where ``---``/``+++`` lines are absent);
* ``--- a/<path>`` and ``+++ b/<path>`` in the file header only
  (``/dev/null`` is skipped);
* C-style quoted paths used by git for spaces and special characters.

The returned set is the union of old and new paths. A rename therefore exposes
both names; T-8 narrows positions to lines that actually exist on the chosen
side of the new path.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "changed_paths_from_diff",
    "diff_git_paths",
    "marker_path",
    "unquote_git_path",
]

_DIFF_GIT_PREFIX: Final[str] = "diff --git "
_HUNK_PREFIX: Final[str] = "@@"
_OLD_MARKER: Final[str] = "--- "
_NEW_MARKER: Final[str] = "+++ "
_DEV_NULL: Final[str] = "/dev/null"
_ESCAPE_BYTES: Final[dict[str, int]] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
}


def changed_paths_from_diff(diff: bytes | str) -> frozenset[str]:
    """Return every repository path mentioned by a unified diff."""
    text = diff.decode("utf-8", errors="surrogateescape") if isinstance(diff, bytes) else diff
    paths: set[str] = set()
    in_hunk = False
    for line in text.splitlines():
        if line.startswith(_DIFF_GIT_PREFIX):
            paths.update(diff_git_paths(line[len(_DIFF_GIT_PREFIX) :]))
            in_hunk = False
            continue
        if in_hunk:
            # Hunk body lines are prefixed with ' ', '+' or '-'; a deleted
            # '-- SQL ...' becomes '--- SQL ...' and must not look like a path.
            continue
        if line.startswith(_HUNK_PREFIX):
            in_hunk = True
            continue
        if line.startswith(_OLD_MARKER):
            path = marker_path(line[len(_OLD_MARKER) :], strip_prefix="a/")
            if path is not None:
                paths.add(path)
        elif line.startswith(_NEW_MARKER):
            path = marker_path(line[len(_NEW_MARKER) :], strip_prefix="b/")
            if path is not None:
                paths.add(path)
    return frozenset(path for path in paths if path)


def diff_git_paths(rest: str) -> tuple[str, ...]:
    """Return the old and new paths from one ``diff --git`` header.

    ``rest`` is everything after ``diff --git ``. A malformed header (for
    example unquoted whitespace) returns an empty tuple: git quotes paths with
    spaces, so guessing would invent a path.
    """
    tokens = _split_tokens(rest)
    if len(tokens) != 2:
        return ()
    old_token, new_token = tokens
    old_path = _strip_prefix(unquote_git_path(old_token), "a/")
    new_path = _strip_prefix(unquote_git_path(new_token), "b/")
    return (old_path, new_path)


def marker_path(rest: str, *, strip_prefix: str) -> str | None:
    """Return the path from a ``---``/``+++`` (or similar) header line.

    A timestamp after a tab and ``/dev/null`` are dropped; C-style quoting is
    decoded. ``strip_prefix`` is ``a/`` or ``b/`` for the two diff markers.
    """
    value = rest.split("\t", 1)[0].strip()
    if not value or value == _DEV_NULL:
        return None
    return _strip_prefix(unquote_git_path(value), strip_prefix)


def _strip_prefix(path: str, prefix: str) -> str:
    if path.startswith(prefix) and len(path) > len(prefix):
        return path[len(prefix) :]
    return path


def _split_tokens(value: str) -> list[str]:
    """Split a git header into whitespace-separated or double-quoted tokens."""
    tokens: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        while index < length and value[index].isspace():
            index += 1
        if index >= length:
            break
        if value[index] == '"':
            start = index
            index += 1
            escaped = False
            while index < length:
                char = value[index]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    index += 1
                    break
                index += 1
            tokens.append(value[start:index])
        else:
            start = index
            while index < length and not value[index].isspace():
                index += 1
            tokens.append(value[start:index])
    return tokens


def unquote_git_path(value: str) -> str:
    """Decode git's C-style quoting; unquoted values are returned unchanged."""
    if len(value) < 2 or not (value.startswith('"') and value.endswith('"')):
        return value
    inner = value[1:-1]
    result = bytearray()
    index = 0
    length = len(inner)
    while index < length:
        char = inner[index]
        if char != "\\":
            result.extend(char.encode("utf-8", errors="surrogateescape"))
            index += 1
            continue
        index += 1
        if index >= length:
            result.append(0x5C)
            break
        escaped = inner[index]
        index += 1
        if escaped in _ESCAPE_BYTES:
            result.append(_ESCAPE_BYTES[escaped])
            continue
        if escaped in "01234567":
            digits = escaped
            while index < length and len(digits) < 3 and inner[index] in "01234567":
                digits += inner[index]
                index += 1
            result.append(int(digits, 8) & 0xFF)
            continue
        result.extend(escaped.encode("utf-8", errors="surrogateescape"))
    return result.decode("utf-8", errors="surrogateescape")
