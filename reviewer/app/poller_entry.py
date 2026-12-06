"""Process entrypoint for the poller (``python -m app.poller_entry``).

Symmetric to ``app.worker_entry``: the package module is imported under its
canonical name and is never re-executed as ``__main__`` (T-10).
"""

from __future__ import annotations

from app.poller import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
