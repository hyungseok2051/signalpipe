"""GDELT 2.0 DOC API connector (official public API, no key).

GDELT explicitly asks for at most one request every 5 seconds, so this
connector throttles to 6s and backs off on HTTP 429. When a shared/cloud IP is
already over the limit, the connector fails fast with a clear error instead of
hammering the endpoint - the pipeline records it and continues with the other
sources.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..scoring import classify_text
from .base import BaseConnector, ConnectorError, HttpClient, RawSignal

GDELT_BASE = "https://api.gdeltproject.org/api/v2/doc/doc"

_MONEY = re.compile(r"\$\s?(\d+(?:[\.,]\d+)?)\s*(billion|million|bn|mn|b|m|k)\b", re.IGNORECASE)
_SCALE = {"billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mn": 1e6, "m": 1e6, "k": 1e3}


def parse_money(text: str | None) -> float | None:
    """'$45 million Series B' -> 45_000_000.0"""
    if not text:
        return None
    match = _MONEY.search(text)
    if not match:
        return None
    try:
        amount = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    return amount * _SCALE.get(match.group(2).lower(), 1.0)


class GdeltConnector(BaseConnector):
    name = "gdelt"
    label = "GDELT Global News"
    official_url = "https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/"

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        keywords: list[str] | None = None,
        days: int = 2,
        max_records: int = 40,
    ) -> None:
        from ..config import settings

        super().__init__(
            client or HttpClient(min_interval=settings.gdelt_min_interval, retries=1, backoff=4.0, user_agent="SignalPipe/1.0")
        )
        self.keywords = keywords or ["acquisition", "funding round", "expansion"]
        self.days = days
        self.max_records = max_records

    def build_query(self) -> str:
        terms = [f'"{kw}"' for kw in self.keywords[:8]]
        joined = " OR ".join(terms)
        return f"({joined}) sourcelang:english"

    def fetch(self) -> list[RawSignal]:
        query = self.build_query()
        params = {
            "query": query,
            "mode": "artlist",
            "format": "json",
            "maxrecords": str(min(self.max_records, 250)),
            "timespan": f"{max(1, self.days)}d",
            "sort": "hybridrel",
        }
        response = self.client.request("GET", GDELT_BASE, params=params, source=self.name)
        text = (response.text or "").strip()
        if "limit requests to one every" in text.lower() or text.lower().startswith("please limit"):
            raise ConnectorError(
                self.name,
                "GDELT is rate-limiting this IP (its public limit is one request every 5 seconds). "
                "Skipped this cycle; the other sources still delivered.",
                response.status_code,
            )
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConnectorError(self.name, f"unexpected GDELT response: {text[:120]!r}") from exc
        if not isinstance(data, dict) or "articles" not in data:
            raise ConnectorError(self.name, "unexpected GDELT payload")
        return self.parse_articles(data.get("articles") or [])

    def parse_articles(self, articles: list[dict[str, Any]]) -> list[RawSignal]:
        signals: list[RawSignal] = []
        seen: set[str] = set()
        for article in articles:
            url = article.get("url") or ""
            title = (article.get("title") or "").strip()
            if not url or not title or url in seen:
                continue
            seen.add(url)
            seen_date = article.get("seendate") or ""
            published = self._parse_seendate(seen_date)
            signal_type = classify_text(title)
            value = parse_money(title)
            signals.append(
                RawSignal(
                    source=self.name,
                    source_id=url,
                    signal_type=signal_type,
                    title=title[:490],
                    published_at=published,
                    url=url,
                    summary=(
                        f"{title} - reported by {article.get('domain') or 'unknown outlet'}"
                        f" ({article.get('sourcecountry') or 'n/a'})."
                    )[:1500],
                    company_name=None,
                    value_usd=value,
                    facts={
                        "domain": article.get("domain"),
                        "sourcecountry": article.get("sourcecountry"),
                        "language": article.get("language"),
                        "seendate": seen_date,
                        "detail": title[:120],
                    },
                    tags=["news"],
                    raw={"url": url, "domain": article.get("domain"), "seendate": seen_date},
                )
            )
        return signals

    @staticmethod
    def _parse_seendate(value: str):
        from datetime import datetime, timezone

        try:
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return datetime.now(timezone.utc)
