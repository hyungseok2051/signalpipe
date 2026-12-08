"""Connector registry."""

from __future__ import annotations

from ..config import settings
from .base import BaseConnector, ConnectorError, HttpClient, RawSignal, TTLCache
from .federal_register import FederalRegisterConnector
from .gdelt import GdeltConnector
from .github_events import GitHubEventsConnector
from .sec_edgar import SecEdgarConnector
from .usaspending import UsaSpendingConnector

CONNECTOR_CLASSES: dict[str, type[BaseConnector]] = {
    "sec_edgar": SecEdgarConnector,
    "usaspending": UsaSpendingConnector,
    "github": GitHubEventsConnector,
    "gdelt": GdeltConnector,
    "federal_register": FederalRegisterConnector,
}

SOURCE_LABELS: dict[str, str] = {
    "sec_edgar": "SEC EDGAR",
    "usaspending": "USAspending.gov",
    "github": "GitHub Events",
    "gdelt": "GDELT News",
    "federal_register": "Federal Register",
}


def build_default_connectors(
    *,
    keywords: list[str] | None = None,
    days: int = 3,
    ciks: list[str] | None = None,
    orgs: list[str] | None = None,
    include: list[str] | None = None,
) -> list[BaseConnector]:
    """Instantiate the standard five-source stack."""
    icp = settings.icp
    kw = keywords or list(icp.get("watch_keywords") or []) or ["artificial intelligence"]
    wanted = include or list(CONNECTOR_CLASSES.keys())
    connectors: list[BaseConnector] = []

    if "sec_edgar" in wanted:
        connectors.append(SecEdgarConnector(keywords=kw, days=max(days, 3), ciks=ciks))
    if "usaspending" in wanted:
        connectors.append(UsaSpendingConnector(days=max(days, 1), min_amount=1_000_000, limit=25))
    if "github" in wanted:
        connectors.append(GitHubEventsConnector(orgs=orgs, days=7))
    if "gdelt" in wanted:
        connectors.append(GdeltConnector(keywords=kw + ["funding round", "expansion", "layoffs"], days=max(days, 2)))
    if "federal_register" in wanted:
        connectors.append(FederalRegisterConnector(days=max(days, 7), per_page=10))
    return connectors


__all__ = [
    "BaseConnector",
    "ConnectorError",
    "HttpClient",
    "RawSignal",
    "TTLCache",
    "SecEdgarConnector",
    "UsaSpendingConnector",
    "GitHubEventsConnector",
    "GdeltConnector",
    "FederalRegisterConnector",
    "CONNECTOR_CLASSES",
    "SOURCE_LABELS",
    "build_default_connectors",
]
