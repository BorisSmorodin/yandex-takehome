from __future__ import annotations

from pathlib import Path

REVIEWER_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = REVIEWER_ROOT / "containers" / "Dockerfile"


def _dockerfile() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def test_worker_runtime_packages_are_installed() -> None:
    dockerfile = _dockerfile()

    assert "apt-get update" in dockerfile
    assert "git" in dockerfile
    assert "ca-certificates" in dockerfile
    assert "git=1:2.47.3-0+deb13u1" in dockerfile
    assert "ca-certificates=20250419+deb13u1" in dockerfile
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile
    assert "--no-install-recommends" in dockerfile


def test_image_stays_pinned_and_non_root() -> None:
    dockerfile = _dockerfile()

    assert dockerfile.startswith("# syntax=")
    assert "python:3.13-slim@sha256:" in dockerfile
    assert "uv==0.12.5" in dockerfile
    assert "USER reviewer" in dockerfile
    assert "useradd" in dockerfile

    # The final user must not be root and the checkout root must be writable
    # by the unprivileged worker.
    assert dockerfile.rfind("USER reviewer") > dockerfile.rfind("RUN groupadd")
    assert "mkdir -p /var/lib/reviewer/runs" in dockerfile
    assert "chown -R reviewer:reviewer /var/lib/reviewer" in dockerfile
