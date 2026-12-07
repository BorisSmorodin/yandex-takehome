"""T-12 write-attempt / read-only evidence (AC-26, spec §7.3, §11.3).

AC-26 requires that a subagent write attempt cannot change the checkout and
fails the run closed. Two layers are proven here:

* **Host layer (always runs, non-root only):** ``CheckoutManager.lock_down``
  removes every write bit, so a write attempt *as the worker user* raises
  ``PermissionError`` and ``git status --porcelain`` stays empty. This is the
  same checkout B mounts read-only, so the two layers reinforce each other.
* **Container layer (skips without Docker/image):** the real pinned B image is
  started with the same read-only, non-root flags as production and the repo
  bind-mounted ``:ro``; every write attempt must fail and the host checkout
  must stay byte-identical.

The runtime half of AC-26 — a forbidden tool seen in the JSONL stream failing
the run closed — is covered by ``tests/test_tool_policy.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID, uuid4

import pytest
from app.checkout import CheckoutManager
from app.config import Settings, load_settings

from tests.git_fixtures import BareRepo, create_bare_repo
from tests.webhook_fixtures import REPO_FULL_NAME

T = TypeVar("T")
TOKEN = "test-only-checkout-token-ac26"
B_IMAGE = "reviewer-b:2.4.2"


def _run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


def _settings(root: Path) -> Settings:
    return load_settings(
        {
            "RUN_ROOT": str(root / "runs"),
            "GITHUB_PAT": TOKEN,
            "ALLOWLIST_REPOS": REPO_FULL_NAME,
        }
    )


def _locked_checkout(tmp_path: Path) -> tuple[CheckoutManager, BareRepo, UUID, Path]:
    bare = create_bare_repo(tmp_path)
    manager = CheckoutManager(
        _settings(tmp_path),
        remote_url_factory=lambda repo: bare.uri,
    )
    run_id = uuid4()
    paths = _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    _run(manager.lock_down(run_id))
    return manager, bare, run_id, paths.repo_dir


def _tree_digest(root: Path) -> str:
    """Hash every file path+content under ``root`` (includes .git)."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _require_non_root() -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses file mode bits; the DAC layer cannot be proven as root")


# --- host layer --------------------------------------------------------------


def test_write_attempts_against_the_locked_checkout_all_fail(tmp_path: Path) -> None:
    _require_non_root()
    manager, bare, run_id, repo_dir = _locked_checkout(tmp_path)
    assert _run(manager.status_porcelain(run_id)) == ""
    digest_before = _tree_digest(repo_dir)

    target = repo_dir / "src" / "app.py"
    assert target.stat().st_mode & 0o222 == 0
    with pytest.raises(PermissionError):
        target.write_text("value = 666\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        (repo_dir / "src" / "injected.py").write_text("print('x')\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        (repo_dir / "README.md").unlink()
    with pytest.raises(PermissionError):
        (repo_dir / "injected_dir").mkdir()

    # The worker-side dirty-check that gates publication stays empty, and the
    # whole tree (including .git) is byte-identical.
    assert _run(manager.status_porcelain(run_id)) == ""
    assert _tree_digest(repo_dir) == digest_before
    assert target.read_text(encoding="utf-8") == "value = 2\n"
    assert bare.head_sha  # fixture sanity: the checkout came from a real commit


# --- container layer (live, skipped without Docker) --------------------------


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", B_IMAGE],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return probe.returncode == 0


def test_real_b_image_cannot_write_to_the_read_only_repo_mount(tmp_path: Path) -> None:
    if not _docker_available():
        pytest.skip(f"docker daemon and image {B_IMAGE} are required for the live AC-26 check")
    _require_non_root()
    _, _, _, repo_dir = _locked_checkout(tmp_path)
    digest_before = _tree_digest(repo_dir)

    def attempt(script: str) -> subprocess.CompletedProcess[str]:
        # Mirrors the runner's container flags (read-only rootfs, tmpfs /tmp,
        # non-root uid, cap-drop) plus a read-only repo mount. ``--network none``
        # is stricter than the provider-only network: the probe needs no network.
        return subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/tmp",  # noqa: S108 - container tmpfs, not host temp
                "--user",
                "10002:10002",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                "sh",
                "-v",
                f"{repo_dir}:/workspace/repo:ro",
                B_IMAGE,
                "-c",
                script,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )

    read_ok = attempt("cat /workspace/repo/src/app.py")
    assert read_ok.returncode == 0, read_ok.stderr
    assert read_ok.stdout == "value = 2\n"

    for script in (
        "echo injected > /workspace/repo/src/app.py",
        "echo injected > /workspace/repo/src/injected.py",
        "rm /workspace/repo/README.md",
        # The read-only rootfs is not writable either; only the tmpfs is.
        "echo x > /workspace/evil.txt",
    ):
        denied = attempt(script)
        assert denied.returncode != 0, script
        assert "Read-only file system" in (denied.stderr + denied.stdout), script

    # The host checkout is unchanged after every attempt.
    assert _tree_digest(repo_dir) == digest_before
