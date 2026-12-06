"""Process entrypoint and duplicate-module regression tests (T-10).

Live-run regression: Compose started ``python -m app.worker``, so the module was
executed once as ``__main__`` and imported again as ``app.worker`` (by
``app.executor``), producing two distinct ``ExecutionStatus`` classes. Enum
members compared with ``is`` then never matched, and ``runs.review_id`` /
``published_at`` were lost.

These tests pin both halves of the fix:

* the process entrypoints import the package module once, under its canonical
  name, and call ``main`` only from the ``__main__`` guard;
* the worker persists a published result whose enum members come from a
  *second* copy of ``app.worker``.
"""

from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from app.models import JobStatus as ModelsJobStatus

from tests.test_worker import _load_duplicate_worker_module

REVIEWER_ROOT = Path(__file__).resolve().parents[1]
APP = REVIEWER_ROOT / "app"


def test_duplicate_worker_module_has_distinct_enum_classes() -> None:
    from app import worker as canonical_worker

    duplicate_worker = _load_duplicate_worker_module()

    assert duplicate_worker is not canonical_worker
    # ExecutionStatus lives in app.worker itself, so the copy has its own class.
    assert duplicate_worker.ExecutionStatus is not canonical_worker.ExecutionStatus
    # JobStatus comes from app.models and stays a single shared class.
    assert duplicate_worker.JobStatus is ModelsJobStatus
    # StrEnum members compare by value, so the duplicated class is harmless.
    assert duplicate_worker.ExecutionStatus.PUBLISHED == canonical_worker.ExecutionStatus.PUBLISHED


def test_entrypoints_import_package_module_under_canonical_name() -> None:
    from app import poller, worker

    sys.modules.pop("app.worker_entry", None)
    sys.modules.pop("app.poller_entry", None)
    try:
        worker_entry = importlib.import_module("app.worker_entry")
        poller_entry = importlib.import_module("app.poller_entry")

        assert worker_entry.main is worker.main
        assert poller_entry.main is poller.main
        assert sys.modules["app.worker"] is worker
        assert sys.modules["app.poller"] is poller
        # No second copy of the package module snuck in under another name.
        worker_copies = [
            name
            for name, module in sys.modules.items()
            if name != "app.worker" and getattr(module, "__file__", None) == worker.__file__
        ]
        assert worker_copies == []
    finally:
        sys.modules.pop("app.worker_entry", None)
        sys.modules.pop("app.poller_entry", None)


@pytest.mark.parametrize(
    ("entrypoint", "package_module"),
    [
        ("worker_entry.py", "app.worker"),
        ("poller_entry.py", "app.poller"),
    ],
)
def test_entrypoint_is_a_thin_guarded_shim(entrypoint: str, package_module: str) -> None:
    tree = ast.parse((APP / entrypoint).read_text(encoding="utf-8"))
    imports = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module != "__future__"
    ]
    others = [
        node
        for node in tree.body
        if not isinstance(node, (ast.ImportFrom, ast.Expr))
        and not (
            isinstance(node, ast.Assign)
            and [target.id for target in node.targets if isinstance(target, ast.Name)]
            == ["__all__"]
        )
    ]

    assert len(imports) == 1
    assert imports[0].module == package_module
    assert [alias.name for alias in imports[0].names] == ["main"]
    assert len(others) == 1
    guard = others[0]
    assert isinstance(guard, ast.If)
    assert guard.body != []
    # ``main`` is referenced only inside the guard, never at import time.
    assert not any(
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "main"
        for node in tree.body
    )


@pytest.mark.parametrize(
    ("module_name", "entrypoint"),
    [("worker", "app.worker_entry"), ("poller", "app.poller_entry")],
)
def test_package_modules_refuse_direct_main_execution(
    module_name: str,
    entrypoint: str,
) -> None:
    """``python -m app.worker`` must fail loudly, not start a duplicate module."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(REVIEWER_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-m", f"app.{module_name}"],
        cwd=REVIEWER_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=60,
    )

    assert result.returncode != 0
    assert entrypoint in result.stderr
    # The worker/poller loop must never have started.
    assert "worker_claimed" not in result.stderr
    assert "poller_started" not in result.stderr


@pytest.mark.parametrize("module", ["app.worker_entry", "app.poller_entry"])
def test_importing_entrypoint_does_not_start_the_process(module: str) -> None:
    """Import must be side-effect free: no settings load, no process start.

    The subprocess only imports the entrypoint; if the import started the
    worker/poller loop it would block until the 60s timeout, so the timeout is
    part of the assertion.

    The settings-load detector is observable in two independent ways:

    * the child process gets a deliberately invalid environment
      (``ALLOWLIST_REPOS``/``OPENCODE_IMAGE``/``B_CA_CERT_HOST_PATH``), so a
      ``load_settings()`` at import time raises and the import fails;
    * ``app.config.load_settings`` is replaced by a spy *before* the entrypoint
      is imported, so even a valid-environment settings load would be recorded.

    A mutation that adds ``load_settings()`` to the shim therefore turns this
    test red instead of silently passing.
    """
    script = (
        "import sys\n"
        "import app.config as config\n"
        "calls = []\n"
        "_real = config.load_settings\n"
        "def _spy(*args, **kwargs):\n"
        "    calls.append(1)\n"
        "    return _real(*args, **kwargs)\n"
        "config.load_settings = _spy\n"
        f"import {module}\n"
        f"entry = {module!r} if {module!r} in sys.modules else 'missing'\n"
        "print('entry=' + entry)\n"
        "print('load_settings_calls=' + str(len(calls)))\n"
        "raise SystemExit(1 if calls else 0)\n"
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(REVIEWER_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        # Deliberately invalid: a load_settings() call would raise on these
        # (ALLOWLIST_REPOS/OPENCODE_IMAGE/B_CA_CERT_HOST_PATH are validated).
        "ALLOWLIST_REPOS": "",
        "OPENCODE_IMAGE": "not a valid image reference",
        "B_CA_CERT_HOST_PATH": "relative/ca.pem",
        # Extra dirty value; DATABASE_URL format is not validated, so this is
        # not itself a detector.
        "DATABASE_URL": "not-a-url",
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REVIEWER_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert f"entry={module}" in result.stdout
    assert "load_settings_calls=0" in result.stdout
