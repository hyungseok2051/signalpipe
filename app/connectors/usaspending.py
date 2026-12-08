"""USAspending.gov connector - official federal award API, no key required.

Docs: https://api.usaspending.gov/docs/endpoints
Only new awards (date_type=new_awards_only) are treated as intent signals: a
fresh federal contract means a vendor module, a staffing ramp and a compliance
clock starting at the recipient.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..entity import industry_from_text
from .base import BaseConnector, HttpClient, RawSignal

USA_BASE = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
AWARD_URL = "https://www.usaspending.gov/award/{award_id}"

DEFAULT_FIELDS = [
    "Award ID",
    "Recipient Name",
    "Award Amount",
    "Start Date",
    "End Date",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Award Type",
    "Description",
    "generated_internal_id",
]


def _money(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class UsaSpendingConnector(BaseConnector):
    name = "usaspending"
    label = "USAspending.gov"
    official_url = "https://www.usaspending.gov/search"

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        keywords: list[str] | None = None,
        agencies: list[str] | None = None,
        recipients: list[str] | None = None,
        days: int = 1,
        min_amount: float = 1_000_000,
        limit: int = 20,
    ) -> None:
        super().__init__(client or HttpClient(user_agent="SignalPipe/1.0"))
        self.keywords = keywords or []
        self.agencies = agencies or []
        self.recipients = recipients or []
        self.days = days
        self.min_amount = min_amount
        self.limit = limit

    # -- search (reused by the free tool) -------------------------------
    def search_awards(
        self,
        *,
        keyword: str | None = None,
        agency: str | None = None,
        days: int = 30,
        min_amount: float = 0,
        limit: int = 25,
        page: int = 1,
    ) -> dict[str, Any]:
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=max(1, min(days, 365)))
        filters: dict[str, Any] = {
            "award_type_codes": ["A", "B", "C", "D"],
            "time_period": [{"start_date": start.isoformat(), "end_date": end.isoformat(), "date_type": "new_awards_only"}],
        }
        if min_amount and min_amount > 0:
            filters["award_amounts"] = [{"lower_bound": float(min_amount)}]
        if keyword:
            filters["keywords"] = [keyword]
        if agency:
            filters["agencies"] = [{"type": "awarding", "tier": "toptier", "name": agency}]

        body = {
            "filters": filters,
            "fields": DEFAULT_FIELDS,
            "page": page,
            "limit": max(1, min(limit, 100)),
            "sort": "Award Amount",
            "order": "desc",
            "subawards": False,
        }
        data = self.client.post_json(USA_BASE, json_body=body, source=self.name)
        return {
            "results": data.get("results", []) or [],
            "page_metadata": data.get("page_metadata", {}) or {},
            "messages": data.get("messages", []) or [],
            "window": {"start": start.isoformat(), "end": end.isoformat()},
        }

    # -- connector interface -------------------------------------------
    def fetch(self) -> list[RawSignal]:
        queries: list[dict[str, Any]] = []
        for keyword in self.keywords[:5]:
            queries.append({"keyword": keyword})
        for agency in self.agencies[:3]:
            queries.append({"agency": agency})
        if not queries:
            queries.append({"keyword": None})
        if self.recipients:
            queries.append({"keyword": None, "recipients": self.recipients})

        signals: dict[str, RawSignal] = {}
        for query in queries:
            recipients = query.pop("recipients", None)
            data = self.search_awards(
                keyword=query.get("keyword"),
                agency=query.get("agency"),
                days=max(self.days, 7),
                min_amount=self.min_amount,
                limit=self.limit,
            )
            rows = data["results"]
            if recipients:
                wanted = [r.lower() for r in recipients]
                rows = [r for r in rows if any(w in (r.get("Recipient Name") or "").lower() for w in wanted)]
            for row in rows:
                signal = self._to_signal(row, keyword=query.get("keyword"))
                if signal:
                    signals.setdefault(signal.source_id, signal)
        return list(signals.values())

    def _to_signal(self, row: dict[str, Any], keyword: str | None = None) -> RawSignal | None:
        recipient = (row.get("Recipient Name") or "").strip()
        if not recipient:
            return None
        award_id = row.get("Award ID") or ""
        internal_id = row.get("generated_internal_id") or award_id
        amount = _money(row.get("Award Amount"))
        agency = row.get("Awarding Agency") or "Federal agency"
        sub_agency = row.get("Awarding Sub Agency") or ""
        description = (row.get("Description") or "").strip()
        start = row.get("Start Date")
        published = self.to_datetime(start)
        industry = industry_from_text(f"{description} {recipient}")

        detail = description[:120] if description else f"a {agency} award"
        title = f"{recipient} won a federal award" + (f" from {sub_agency or agency}" if (sub_agency or agency) else "")
        summary_bits = [f"{agency}" + (f" / {sub_agency}" if sub_agency else "") + f" awarded {award_id}."]
        if amount:
            summary_bits.append(f"Value: ${amount:,.0f}.")
        if description:
            summary_bits.append(description[:400])
        summary_bits.append(f"Period of performance starts {start}.")
        if keyword:
            summary_bits.append(f'Matched keyword "{keyword}".')

        return RawSignal(
            source=self.name,
            source_id=str(internal_id or award_id),
            signal_type="federal_award",
            title=title[:490],
            published_at=published,
            url=AWARD_URL.format(award_id=internal_id or award_id),
            summary=" ".join(summary_bits)[:1500],
            company_name=recipient,
            industry=industry,
            value_usd=amount,
            facts={
                "award_id": award_id,
                "agency": agency,
                "sub_agency": sub_agency,
                "award_amount": amount,
                "period_start": start,
                "period_end": row.get("End Date"),
                "description": description[:400],
                "keyword": keyword,
                "detail": detail,
            },
            tags=[t for t in [agency, sub_agency] if t],
            raw={k: row.get(k) for k in ("Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date", "Awarding Agency")},
        )
