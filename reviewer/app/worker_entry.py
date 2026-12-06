"""Process entrypoint for the durable worker (``python -m app.worker_entry``).

The worker package module must never be executed as ``__main__``: that creates a
second copy of ``app.worker`` (and its ``ExecutionStatus``/``JobStatus`` enums)
next to the one imported by ``app.executor`` (T-10, live-run regression). This
thin module imports the package module once, under its canonical name, and only
then calls ``main``.
"""

from __future__ import annotations

from app.worker import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
