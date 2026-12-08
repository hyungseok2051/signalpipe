"""Seed a small, well-known watchlist so the dashboard is never empty.

These are real public companies with real CIKs, so live EDGAR signals resolve
onto them immediately (match by ticker or CIK, not by fuzzy name).
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from .entity import Resolver
from .models import WatchlistItem

log = logging.getLogger("signalpipe.seed")

SEED_COMPANIES: list[dict] = [
    {"name": "Microsoft Corporation", "ticker": "MSFT", "cik": "0000789019", "industry": "Software", "band": "1001-5000"},
    {"name": "NVIDIA Corporation", "ticker": "NVDA", "cik": "0001045810", "industry": "Information Technology", "band": "1001-5000"},
    {"name": "Salesforce, Inc.", "ticker": "CRM", "cik": "0001108524", "industry": "Software", "band": "1001-5000"},
    {"name": "Palantir Technologies Inc.", "ticker": "PLTR", "cik": "0001321655", "industry": "Software", "band": "1001-5000"},
    {"name": "The Boeing Company", "ticker": "BA", "cik": "0000012927", "industry": "Manufacturing", "band": "1001-5000"},
    {"name": "Snowflake Inc.", "ticker": "SNOW", "cik": "0001640147", "industry": "Software", "band": "201-1000"},
    {"name": "Cloudflare, Inc.", "ticker": "NET", "cik": "0001477333", "industry": "Information Technology", "band": "201-1000"},
    {"name": "Datadog, Inc.", "ticker": "DDOG", "cik": "0001561550", "industry": "Software", "band": "201-1000"},
]


def seed(session: Session) -> dict[str, int]:
    resolver = Resolver(session)
    created_companies = 0
    created_watch = 0
    for row in SEED_COMPANIES:
        company, created = resolver.resolve(
            row["name"],
            cik=row["cik"],
            ticker=row["ticker"],
            industry=row["industry"],
            name_hint=row["name"],
        )
        if created:
            created_companies += 1
        company.industry = company.industry or row["industry"]
        company.employee_band = company.employee_band or row["band"]
        company.icp_favored = True
        existing = session.scalar(select(WatchlistItem).where(WatchlistItem.company_id == company.id))
        if not existing:
            session.add(WatchlistItem(company_id=company.id, note="Seed watchlist", min_score=0, signal_types=[]))
            created_watch += 1
    session.flush()
    return {"companies_created": created_companies, "watchlist_created": created_watch}
