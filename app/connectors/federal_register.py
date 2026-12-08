"""Federal Register API connector (official, public, no key).

Federal Register documents are market-shaping events: a final rule creates a
compliance deadline for a whole industry. Signals here carry no company, only
an industry and agency, and are scored on strength/recency/industry fit.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..entity import industry_from_text
from .base import BaseConnector, HttpClient, RawSignal

FR_BASE = "https://www.federalregister.gov/api/v1/documents.json"

DEFAULT_TERMS = ["artificial intelligence", "data privacy", "cybersecurity"]
DOC_TYPES = ["RULE", "PRORULE", "NOTICE"]


class FederalRegisterConnector(BaseConnector):
    name = "federal_register"
    label = "Federal Register"
    official_url = "https://www.federalregister.gov/developers/documentation/api/v1"

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        terms: list[str] | None = None,
        days: int = 7,
        per_page: int = 10,
        doc_types: list[str] | None = None,
    ) -> None:
        super().__init__(client or HttpClient(user_agent="SignalPipe/1.0"))
        self.terms = terms or DEFAULT_TERMS
        self.days = days
        self.per_page = per_page
        self.doc_types = doc_types or DOC_TYPES

    def fetch(self) -> list[RawSignal]:
        signals: dict[str, RawSignal] = {}
        for term in self.terms[:4]:
            for signal in self.search(term=term):
                signals.setdefault(signal.source_id, signal)
        return list(signals.values())

    def search(self, term: str | None = None, days: int | None = None, per_page: int | None = None) -> list[RawSignal]:
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=days or self.days)
        params: list[tuple[str, str]] = [
            ("per_page", str(per_page or self.per_page)),
            ("order", "newest"),
            ("conditions[publication_date][gte]", start.isoformat()),
        ]
        if term:
            params.append(("conditions[term]", term))
        for doc_type in self.doc_types:
            params.append(("conditions[type][]", doc_type))
        for field in ("title", "publication_date", "html_url", "type", "abstract", "document_number", "agencies"):
            params.append(("fields[]", field))

        data = self.client.get_json(FR_BASE, params=params, source=self.name)
        return self.parse_documents(data.get("results") or [], term=term)

    def parse_documents(self, documents: list[dict[str, Any]], term: str | None = None) -> list[RawSignal]:
        signals: list[RawSignal] = []
        for doc in documents:
            doc_number = doc.get("document_number")
            title = (doc.get("title") or "").strip()
            if not doc_number or not title:
                continue
            agencies = [a.get("name") for a in (doc.get("agencies") or []) if isinstance(a, dict) and a.get("name")]
            agency = agencies[0] if agencies else "Federal agency"
            doc_type = doc.get("type") or "NOTICE"
            published = self.to_datetime(doc.get("publication_date"))
            abstract = (doc.get("abstract") or "").strip()
            industry = industry_from_text(f"{title} {abstract}")
            type_label = {"RULE": "final rule", "PRORULE": "proposed rule", "NOTICE": "notice"}.get(doc_type, doc_type.lower())

            signals.append(
                RawSignal(
                    source=self.name,
                    source_id=doc_number,
                    signal_type="federal_regulation",
                    title=f"{agency}: {title}"[:490],
                    published_at=published,
                    url=doc.get("html_url") or "",
                    summary=(abstract or f"{agency} published a {type_label}.")[:1500],
                    company_name=None,
                    industry=industry,
                    facts={
                        "agency": agency,
                        "agencies": agencies,
                        "document_type": doc_type,
                        "document_number": doc_number,
                        "keyword": term,
                        "detail": f"{agency} {type_label}",
                    },
                    tags=[doc_type, agency],
                    raw={"document_number": doc_number, "type": doc_type, "publication_date": doc.get("publication_date")},
                )
            )
        return signals
