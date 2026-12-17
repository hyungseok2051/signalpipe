"""First-run bootstrap for a fresh, empty database.

Render's free tier gives the container an ephemeral disk, so the SQLite file
starts empty after every deploy or restart. This module makes such an instance
useful without shell access:

1. seed the demo watchlist (real companies with real CIKs) if it is empty;
2. hand the internal ingest pipeline to the collector (``app/collector.py``),
   which runs a pass now when the database is empty or stale and then keeps
   running on a schedule for as long as the process lives.

Both steps are skipped outside production unless explicitly enabled, so tests
and local development keep behaving exactly as before.
"""

from __future__ import annotations

import logging
import os

from sqlalchemy import func, select

from .config import settings
from .db import session_scope
from .models import WatchlistItem

log = logging.getLogger("signalpipe.bootstrap")


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def ensure_watchlist() -> dict[str, int]:
    """Seed the demo watchlist once. Returns what was created."""
    with session_scope() as session:
        existing = session.scalar(select(func.count(WatchlistItem.id))) or 0
        if existing:
            return {"skipped": existing}
        from .seed import seed

        return seed(session)


def bootstrap(blocking: bool = False) -> None:
    """Prepare a production instance. Safe to call on every startup."""
    if not (settings.is_production or _flag("SIGNALPIPE_AUTO_BOOTSTRAP", False)):
        return

    try:
        seeded = ensure_watchlist()
        log.info("bootstrap watchlist: %s", seeded)
    except Exception as exc:  # noqa: BLE001 - startup must never crash on data
        log.warning("bootstrap seed failed: %s", exc)

    from .collector import enabled, run_pass, start_collector

    if not enabled():
        return

    if blocking:
        run_pass()
        return
    start_collector()
