"""Cached SEC company_tickers.json index (CIK <-> ticker <-> legal name).

The file is public, updated regularly by the SEC, and used only for entity
resolution. A failure here is non-fatal: the pipeline keeps working without it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from .config import BASE_DIR, settings
from .connectors.base import HttpClient
from .entity import TickerIndex

log = logging.getLogger("signalpipe.company_index")

DATA_DIR = BASE_DIR / "data"
TICKERS_FILE = DATA_DIR / "company_tickers.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
MAX_AGE_DAYS = 30

_cached: TickerIndex | None = None


def _is_stale(path: Path) -> bool:
    if not path.exists():
        return True
    age = datetime.now(timezone.utc) - datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return age.days >= MAX_AGE_DAYS


def refresh_tickers_file(force: bool = False) -> bool:
    """Download the SEC ticker map when missing or older than 30 days."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not force and not _is_stale(TICKERS_FILE):
        return True
    client = HttpClient(user_agent=settings.sec_user_agent, min_interval=0.2)
    try:
        response = client.request("GET", TICKERS_URL, source="sec_tickers")
        TICKERS_FILE.write_bytes(response.content)
        log.info("refreshed %s (%d bytes)", TICKERS_FILE, len(response.content))
        return True
    except Exception as exc:  # noqa: BLE001 - optional enrichment
        log.warning("could not refresh SEC ticker file: %s", exc)
        return False


def get_ticker_index(refresh: bool = False) -> TickerIndex:
    global _cached
    if _cached is not None and not refresh:
        return _cached
    refresh_tickers_file(force=refresh)
    index = TickerIndex(TICKERS_FILE).load()
    _cached = index
    return index
