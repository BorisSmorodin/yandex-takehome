"""Local bare-repository fixtures for offline checkout tests."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

_GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


@dataclass(frozen=True)
class BareRepo:
    work_dir: Path
    bare_dir: Path
    base_sha: str
    head_sha: str

    @property
    def uri(self) -> str:
        return self.bare_dir.resolve().as_uri()


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
    )
    return completed.stdout.strip()


def _write_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def create_bare_repo(
    root: Path,
    *,
    base_files: dict[str, str] | None = None,
    head_files: dict[str, str] | None = None,
) -> BareRepo:
    """Create a bare origin with two commits (base and PR head)."""
    work = root / "work"
    work.mkdir(parents=True)
    _git("init", "--quiet", "--initial-branch=main", cwd=work)
    _git("config", "user.email", "reviewer-test@example.com", cwd=work)
    _git("config", "user.name", "Reviewer Test", cwd=work)

    _write_files(
        work,
        base_files
        if base_files is not None
        else {
            "src/app.py": "value = 1\n",
            "README.md": "base\n",
        },
    )
    _git("add", "--all", cwd=work)
    _git("commit", "--quiet", "--message", "base commit", cwd=work)
    base_sha = _git("rev-parse", "HEAD", cwd=work)

    _write_files(
        work,
        head_files
        if head_files is not None
        else {
            "src/app.py": "value = 2\n",
            "src/new_module.py": "print('new')\n",
        },
    )
    _git("add", "--all", cwd=work)
    _git("commit", "--quiet", "--message", "head commit", cwd=work)
    head_sha = _git("rev-parse", "HEAD", cwd=work)

    bare = root / "origin.git"
    _git("clone", "--quiet", "--bare", str(work), str(bare), cwd=root)
    # Local file transport refuses unadvertised SHAs by default; the base
    # commit is not a branch tip, and local_diff must fetch it by SHA.
    _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    return BareRepo(
        work_dir=work,
        bare_dir=bare,
        base_sha=base_sha,
        head_sha=head_sha,
    )
