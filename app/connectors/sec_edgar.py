"""SEC EDGAR full-text search connector (official, documented, rate-friendly).

Endpoint: https://efts.sec.gov/LATEST/search-index  (EDGAR full-text search API)
Docs/behaviour: JSON Elasticsearch-style response; SEC asks for a descriptive
User-Agent and <=10 requests/second. We send one request per keyword and
de-duplicate by accession number.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from ..entity import parse_edgar_display_name
from ..scoring import classify_text
from .base import BaseConnector, ConnectorError, HttpClient, RawSignal

SEC_BASE = "https://efts.sec.gov/LATEST/search-index"

# 8-K item codes mapped to buying-signal types (highest-intent first).
ITEM_SIGNAL_TYPES: dict[str, str] = {
    "2.01": "ma_acquisition",          # completion of acquisition/disposition
    "1.01": "material_agreement",      # entry into a material definitive agreement
    "5.02": "exec_change",             # officer departure/appointment
    "2.02": "earnings",                # results of operations
    "2.05": "layoffs",                 # costs associated with exit/disposal
    "5.01": "other_event",             # change in control
    "7.01": "other_event",             # Reg FD disclosure
    "8.01": "other_event",             # other events
    "3.01": "other_event",             # delisting notice
}

ITEM_DESCRIPTIONS: dict[str, str] = {
    "1.01": "Material definitive agreement",
    "2.01": "Completed acquisition or disposition",
    "2.02": "Results of operations",
    "2.05": "Exit or disposal costs (restructuring)",
    "5.01": "Change in control",
    "5.02": "Executive officer change",
    "7.01": "Regulation FD disclosure",
    "8.01": "Other events",
    "9.01": "Financial statements and exhibits",
}

FORM_SIGNAL_TYPES: dict[str, str] = {
    "S-1": "ipo_filing",
    "S-1/A": "ipo_filing",
    "S-11": "ipo_filing",
    "424B4": "ipo_filing",
    "424B3": "ipo_filing",
    "10-K": "earnings",
    "10-Q": "earnings",
    "SC 13D": "other_event",
    "SC 13D/A": "other_event",
    "8-K": "other_event",
    "8-K/A": "other_event",
}

DEFAULT_FORMS = ["8-K", "8-K/A", "S-1", "S-1/A", "424B4"]


def signal_type_for(form: str, items: Iterable[str] | None, context: str = "") -> str:
    items = list(items or [])
    # 8-K item codes are the most precise signal we can get from EDGAR.
    for item in items:
        code = str(item).strip()
        if code in ITEM_SIGNAL_TYPES and ITEM_SIGNAL_TYPES[code] != "other_event":
            return ITEM_SIGNAL_TYPES[code]
    base_form = (form or "").replace("/A", "").strip()
    if base_form in FORM_SIGNAL_TYPES:
        mapped = FORM_SIGNAL_TYPES[form] if form in FORM_SIGNAL_TYPES else FORM_SIGNAL_TYPES.get(base_form, "other_event")
        if mapped != "other_event":
            return mapped
    if items:
        first = str(items[0]).strip()
        if first in ITEM_SIGNAL_TYPES:
            return ITEM_SIGNAL_TYPES[first]
    return classify_text(context)


class SecEdgarConnector(BaseConnector):
    name = "sec_edgar"
    label = "SEC EDGAR"
    official_url = "https://efts.sec.gov/LATEST/"

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        keywords: list[str] | None = None,
        forms: list[str] | None = None,
        days: int = 3,
        max_results_per_query: int = 25,
        ciks: list[str] | None = None,
    ) -> None:
        # SEC allows 10 req/s; stay at 5/s to be polite.
        super().__init__(client or HttpClient(user_agent=self._ua(), min_interval=0.2))
        self.keywords = keywords or []
        self.forms = forms or DEFAULT_FORMS
        self.days = days
        self.max_results_per_query = max_results_per_query
        self.ciks = [str(c).zfill(10) for c in (ciks or [])]

    @staticmethod
    def _ua() -> str:
        from ..config import settings

        return settings.sec_user_agent

    # -- main ----------------------------------------------------------
    def fetch(self) -> list[RawSignal]:
        seen: dict[str, RawSignal] = {}
        for keyword in self.keywords[:8]:
            for signal in self._search(keyword=keyword):
                seen.setdefault(signal.source_id, signal)
        if self.ciks:
            for signal in self._search(ciks=self.ciks):
                seen.setdefault(signal.source_id, signal)
        return list(seen.values())

    def _search(self, keyword: str | None = None, ciks: list[str] | None = None) -> list[RawSignal]:
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=self.days)
        params: dict[str, Any] = {
            "forms": ",".join(self.forms),
            "dateRange": "custom",
            "startdt": start.isoformat(),
            "enddt": end.isoformat(),
        }
        if keyword:
            params["q"] = f'"{keyword}"'
        else:
            params["q"] = ""
        if ciks:
            params["ciks"] = ",".join(ciks)

        try:
            data = self.client.get_json(SEC_BASE, params=params, source=self.name)
        except ConnectorError:
            raise
        return self.parse_response(data, keyword=keyword)

    # -- parsing -------------------------------------------------------
    def parse_response(self, data: dict[str, Any], keyword: str | None = None) -> list[RawSignal]:
        hits = (data or {}).get("hits", {}).get("hits", []) or []
        grouped: dict[str, dict[str, Any]] = {}
        for hit in hits:
            source = hit.get("_source") or {}
            adsh = source.get("adsh")
            if not adsh:
                continue
            file_type = (source.get("file_type") or "").upper()
            prev = grouped.get(adsh)
            # Prefer the primary document over exhibits (EX-99.x).
            is_primary = file_type.replace("/A", "") in {f.upper().replace("/A", "") for f in self.forms}
            if prev is None:
                grouped[adsh] = {"source": source, "id": hit.get("_id", ""), "primary": is_primary}
            elif is_primary and not prev["primary"]:
                grouped[adsh] = {"source": source, "id": hit.get("_id", ""), "primary": True}

        signals: list[RawSignal] = []
        for adsh, entry in grouped.items():
            source = entry["source"]
            signal = self._to_signal(adsh, source, keyword)
            if signal:
                signals.append(signal)
            if len(signals) >= self.max_results_per_query:
                break
        return signals

    def _to_signal(self, adsh: str, source: dict[str, Any], keyword: str | None) -> RawSignal | None:
        displays = source.get("display_names") or []
        raw_name, ticker, cik = parse_edgar_display_name(displays[0] if displays else "")
        if not raw_name:
            return None
        ciks = source.get("ciks") or []
        if not cik and ciks:
            cik = str(ciks[0]).zfill(10)
        form = source.get("form") or source.get("root_forms", [""])[0]
        items = source.get("items") or []
        file_date = source.get("file_date")
        published = self.to_datetime(file_date)
        description = source.get("file_description") or ""
        context = " ".join([description, " ".join(str(i) for i in items)])
        signal_type = signal_type_for(form, items, context=context)

        item_desc = [ITEM_DESCRIPTIONS.get(str(i).strip(), str(i)) for i in items]
        title = f"{raw_name} filed {form}"
        if item_desc and item_desc[0]:
            title = f"{raw_name} filed {form} - {item_desc[0]}"

        article = "an" if form[:1].upper() in {"A", "E", "I", "O", "S", "8"} else "a"
        if item_desc:
            detail = f"Item {items[0]} ({item_desc[0].lower()})" if items else item_desc[0].lower()
        elif signal_type == "ipo_filing":
            detail = f"{article} {form} registration statement"
        else:
            detail = f"{article} {form} filing"

        summary_parts = [f"Form {form} filed {file_date}."]
        if item_desc:
            summary_parts.append("Items: " + "; ".join(item_desc) + ".")
        if source.get("biz_locations"):
            summary_parts.append("Location: " + ", ".join(source["biz_locations"]) + ".")
        if keyword:
            summary_parts.append(f'Matched EDGAR full-text search for "{keyword}".')
        if source.get("sics"):
            summary_parts.append(f"SIC {source['sics'][0]}.")

        cik_int = str(int(cik)) if cik and str(cik).isdigit() else (cik or "")
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{adsh.replace('-', '')}/{adsh}-index.htm"
            if cik_int
            else "https://www.sec.gov/cgi-bin/browse-edgar"
        )

        return RawSignal(
            source=self.name,
            source_id=adsh,
            signal_type=signal_type,
            title=title[:490],
            published_at=published,
            url=url,
            summary=" ".join(summary_parts)[:1500],
            company_name=raw_name,
            cik=cik,
            ticker=ticker,
            value_usd=None,
            facts={
                "form": form,
                "items": items,
                "item_descriptions": item_desc,
                "file_date": file_date,
                "keyword": keyword,
                "location": (source.get("biz_locations") or [None])[0],
                "sic": (source.get("sics") or [None])[0],
                "detail": detail,
            },
            tags=[form] + [f"item:{i}" for i in items],
            raw={k: source.get(k) for k in ("adsh", "form", "file_date", "items", "display_names", "biz_locations", "sics")},
        )
