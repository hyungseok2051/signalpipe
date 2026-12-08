"""First-run bootstrap for a fresh, empty database.

Render's free tier gives the container an ephemeral disk, so the SQLite file
starts empty after every deploy or restart. This module makes such an instance
useful without shell access:

1. seed the demo watchlist (real companies with real CIKs) if it is empty;
2. run one ingest pass in a background thread if there are no signals yet, so
   the landing page, dashboard and API show live public-data signals.

Both steps are skipped outside production unless explicitly enabled, so tests
and local development keep behaving exactly as before.
"""

from __future__ import annotations

import logging
import os
import threading

from sqlalchemy import func, select

from .config import settings
from .db import session_scope
from .models import Signal, WatchlistItem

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


def signal_count() -> int:
    with session_scope() as session:
        return int(session.scalar(select(func.count(Signal.id))) or 0)


def _ingest_once(days: int) -> None:
    """One ingest pass in its own session; failures are logged, never raised."""
    try:
        from .connectors import build_default_connectors
        from .pipeline import Pipeline

        connectors = build_default_connectors(days=days)
        with session_scope() as session:
            report = Pipeline(session, connectors=connectors).run(deliver=False)
        log.info(
            "bootstrap ingest: fetched=%d new=%d errors=%d",
            report.fetched,
            report.new_signals,
            len(report.errors),
        )
    except Exception as exc:  # noqa: BLE001 - startup must never crash on data
        log.warning("bootstrap ingest failed: %s", exc)


def bootstrap(blocking: bool = False) -> None:
    """Prepare an empty production instance. Safe to call on every startup."""
    if not (settings.is_production or _flag("SIGNALPIPE_AUTO_BOOTSTRAP", False)):
        return

    try:
        seeded = ensure_watchlist()
        log.info("bootstrap watchlist: %s", seeded)
    except Exception as exc:  # noqa: BLE001
        log.warning("bootstrap seed failed: %s", exc)

    if not _flag("SIGNALPIPE_AUTO_INGEST", True):
        return
    try:
        if signal_count() > 0:
            return
    except Exception as exc:  # noqa: BLE001
        log.warning("bootstrap signal count failed: %s", exc)
        return

    try:
        days = int(os.getenv("SIGNALPIPE_AUTO_INGEST_DAYS", "7"))
    except ValueError:
        days = 7

    if blocking:
        _ingest_once(days)
    else:
        threading.Thread(target=_ingest_once, args=(days,), name="bootstrap-ingest", daemon=True).start()
        log.info("bootstrap ingest started in background (days=%d)", days)
