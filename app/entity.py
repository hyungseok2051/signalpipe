"""Company entity resolution.

Turns the messy company strings that arrive from public APIs ("MICROSOFT CORP",
"Microsoft Corporation", "MSFT (CIK 0000789019)") into one canonical Company row.

Resolution order (first hit wins):
    1. CIK exact match
    2. Ticker exact match
    3. Normalized legal name exact match
    4. Alias exact match
    5. Token-index candidate + similarity score >= threshold
    6. Create a new company

Everything is local/deterministic - no external calls, so it is unit-testable.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Company

LEGAL_SUFFIXES = {
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "co",
    "company",
    "llc",
    "l l c",
    "ltd",
    "limited",
    "plc",
    "lp",
    "llp",
    "holdings",
    "holding",
    "group",
    "the",
    "sa",
    "ag",
    "nv",
    "bv",
    "se",
    "spa",
    "gmbh",
    "pty",
    "trust",
    "fund",
    "partners",
}

_PUNCT = re.compile(r"[^a-z0-9& ]+")
_WS = re.compile(r"\s+")

# Coarse SIC -> industry buckets used for ICP fit.
SIC_BUCKETS: list[tuple[int, int, str]] = [
    (7370, 7379, "Software"),
    (3670, 3679, "Information Technology"),
    (3570, 3579, "Information Technology"),
    (3660, 3669, "Information Technology"),
    # Specific healthcare ranges must come before the broad manufacturing bands.
    (2830, 2836, "Healthcare"),
    (3840, 3851, "Healthcare"),
    (8000, 8099, "Healthcare"),
    (2000, 2199, "Manufacturing"),
    (2800, 2899, "Manufacturing"),
    (3300, 3399, "Manufacturing"),
    (3400, 3499, "Manufacturing"),
    (3500, 3599, "Manufacturing"),
    (3600, 3699, "Manufacturing"),
    (3710, 3719, "Manufacturing"),
    (3800, 3899, "Manufacturing"),
    (6000, 6199, "Financial Services"),
    (6200, 6299, "Financial Services"),
    (6300, 6411, "Financial Services"),
    (6500, 6599, "Financial Services"),
    (4900, 4999, "Logistics"),
    (4510, 4581, "Logistics"),
    (4700, 4799, "Logistics"),
    (4200, 4299, "Logistics"),
    (8700, 8799, "Professional Services"),
    (7300, 7369, "Professional Services"),
    (7380, 7399, "Professional Services"),
    (8100, 8199, "Professional Services"),
]

INDUSTRY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "Software": ("software", "saas", "platform", "cloud", "app", "analytics", "artificial intelligence", "data platform"),
    "Information Technology": ("technology", "technologies", "systems", "semiconductor", "networks", "cyber"),
    "Manufacturing": ("manufactur", "industrial", "machinery", "steel", "chemical", "packaging", "equipment", "fabricat"),
    "Professional Services": ("consult", "advisory", "agency", "legal services", "accounting", "professional services"),
    "Healthcare": ("health", "medical", "biotech", "pharma", "therapeutics", "clinic"),
    "Financial Services": ("bank", "capital", "financial", "insurance", "asset management", "credit", "invest"),
    "Logistics": ("logistics", "freight", "transport", "shipping", "supply chain", "distribution", "warehouse"),
}


def normalize_name(name: str) -> str:
    """Lowercase, strip punctuation and legal suffixes, collapse whitespace."""
    if not name:
        return ""
    text = name.lower().replace("&", " and ")
    text = text.replace("'", "").replace("’", "")
    text = _PUNCT.sub(" ", text)
    tokens = [t for t in _WS.sub(" ", text).strip().split(" ") if t]
    while tokens and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    tokens = [t for t in tokens if t not in {"inc", "llc", "ltd", "plc", "corp", "corporation", "incorporated"}]
    if tokens and tokens[0] == "the":
        tokens = tokens[1:]
    if not tokens:
        # Everything was a legal suffix - keep the raw cleaned text.
        tokens = [t for t in _WS.sub(" ", _PUNCT.sub(" ", name.lower())).strip().split(" ") if t]
    return " ".join(tokens)


def name_similarity(a: str, b: str) -> float:
    """Blend token Jaccard with a character ratio for robustness."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = set(a.split()), set(b.split())
    jaccard = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    ratio = SequenceMatcher(None, a, b).ratio()
    return round(0.55 * jaccard + 0.45 * ratio, 4)


def industry_from_sic(sic: str | int | None) -> str | None:
    if sic is None:
        return None
    try:
        code = int(str(sic).strip()[:4])
    except (TypeError, ValueError):
        return None
    for low, high, bucket in SIC_BUCKETS:
        if low <= code <= high:
            return bucket
    return None


def industry_from_text(text: str | None) -> str | None:
    """Pick the industry with the strongest keyword evidence (longest matches win)."""
    if not text:
        return None
    low = text.lower()
    best: tuple[int, str] = (0, "")
    for industry, keywords in INDUSTRY_KEYWORDS.items():
        score = sum(len(k) for k in keywords if k in low)
        if score > best[0]:
            best = (score, industry)
    return best[1] or None


@dataclass
class CompanyRef:
    """Compact view of a company used by the scoring layer."""

    id: int | None
    name: str
    normalized: str
    industry: str | None = None
    employee_band: str | None = None
    country: str | None = "US"
    ticker: str | None = None
    cik: str | None = None
    aliases: list[str] | None = None


def to_ref(company: Company | None) -> CompanyRef | None:
    if company is None:
        return None
    return CompanyRef(
        id=company.id,
        name=company.name,
        normalized=company.normalized,
        industry=company.industry,
        employee_band=company.employee_band,
        country=company.country,
        ticker=company.ticker,
        cik=company.cik,
        aliases=list(company.aliases or []),
    )


class NameIndex:
    """Inverted token index for fast candidate lookup over many names."""

    def __init__(self) -> None:
        self._token_map: dict[str, list[str]] = {}
        self._payloads: dict[str, Any] = {}

    def add(self, name: str, payload: Any) -> str:
        key = normalize_name(name)
        if not key:
            return ""
        self._payloads[key] = payload
        for token in set(key.split()):
            self._token_map.setdefault(token, []).append(key)
        return key

    def __len__(self) -> int:
        return len(self._payloads)

    def exact(self, name: str) -> Any | None:
        return self._payloads.get(normalize_name(name))

    def match(self, name: str, threshold: float = 0.9) -> tuple[Any, float] | None:
        key = normalize_name(name)
        if not key:
            return None
        if key in self._payloads:
            return self._payloads[key], 1.0
        tokens = [t for t in key.split() if len(t) > 2]
        candidates: dict[str, int] = {}
        for token in tokens:
            for cand in self._token_map.get(token, []):
                candidates[cand] = candidates.get(cand, 0) + 1
        best: tuple[Any, float] | None = None
        for cand, _hits in sorted(candidates.items(), key=lambda kv: -kv[1])[:25]:
            score = name_similarity(key, cand)
            if best is None or score > best[1]:
                best = (self._payloads[cand], score)
        if best and best[1] >= threshold:
            return best
        return None


class TickerIndex:
    """Lookup over SEC's official company_tickers.json (CIK/ticker/name)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.index = NameIndex()
        self._by_ticker: dict[str, dict] = {}
        self.loaded = False

    def load(self, path: Path | None = None) -> "TickerIndex":
        target = path or self.path
        if target and Path(target).exists():
            try:
                data = json.loads(Path(target).read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return self
            if isinstance(data, dict):
                for row in data.values():
                    if not isinstance(row, dict) or "title" not in row:
                        continue
                    entry = {
                        "cik": str(row.get("cik_str", "")).zfill(10),
                        "ticker": (row.get("ticker") or "").upper() or None,
                        "name": row.get("title", ""),
                    }
                    self.index.add(entry["name"], entry)
                    if entry["ticker"]:
                        self._by_ticker[entry["ticker"]] = entry
                self.loaded = True
        return self

    def by_ticker(self, ticker: str | None) -> dict | None:
        if not ticker:
            return None
        return self._by_ticker.get(ticker.upper())

    def match(self, name: str, threshold: float = 0.92) -> dict | None:
        hit = self.index.match(name, threshold=threshold)
        return hit[0] if hit else None

    def exact(self, name: str) -> dict | None:
        return self.index.exact(name)


class Resolver:
    """Resolves raw company strings against the companies table."""

    def __init__(self, session: Session, tracked_only: bool = False) -> None:
        self.session = session
        self.tracked_only = tracked_only
        self._by_cik: dict[str, Company] = {}
        self._by_ticker: dict[str, Company] = {}
        self._by_norm: dict[str, Company] = {}
        self._name_index = NameIndex()
        self._tracking_index = NameIndex()
        self._load()

    def _load(self) -> None:
        companies: Iterable[Company] = self.session.scalars(select(Company)).all()
        for company in companies:
            if company.cik:
                self._by_cik[company.cik.zfill(10)] = company
            if company.ticker:
                self._by_ticker[company.ticker.upper()] = company
            self._by_norm[company.normalized] = company
            self._name_index.add(company.name, company)
            for alias in company.aliases or []:
                self._name_index.add(alias, company)
        if self.tracked_only:
            from .models import WatchlistItem

            tracked_ids = set(self.session.scalars(select(WatchlistItem.company_id)).all())
            for company in companies:
                if company.id in tracked_ids or company.signals:
                    self._tracking_index.add(company.name, company)
                    for alias in company.aliases or []:
                        self._tracking_index.add(alias, company)

    # -- resolution ----------------------------------------------------
    def find(self, raw_name: str | None, cik: str | None = None, ticker: str | None = None) -> tuple[Company | None, str, float]:
        """Find an existing company without creating one."""
        if cik:
            key = str(cik).zfill(10)
            if key in self._by_cik:
                return self._by_cik[key], "cik", 1.0
        if ticker:
            hit = self._by_ticker.get(ticker.upper())
            if hit:
                return hit, "ticker", 1.0
        if not raw_name:
            return None, "none", 0.0
        norm = normalize_name(raw_name)
        if norm in self._by_norm:
            return self._by_norm[norm], "name", 1.0
        hit = self._name_index.match(raw_name, threshold=0.9)
        if hit:
            return hit[0], "fuzzy", hit[1]
        return None, "none", 0.0

    def resolve(
        self,
        raw_name: str | None,
        cik: str | None = None,
        ticker: str | None = None,
        industry: str | None = None,
        sic: str | None = None,
        hq: str | None = None,
        country: str | None = None,
        name_hint: str | None = None,
    ) -> tuple[Company, bool]:
        """Return (company, created). Creates the company when unmatched."""
        found, _method, _conf = self.find(raw_name, cik=cik, ticker=ticker)
        if found:
            changed = False
            if cik and not found.cik:
                found.cik = str(cik).zfill(10)
                self._by_cik[found.cik] = found
                changed = True
            if ticker and not found.ticker:
                found.ticker = ticker.upper()
                self._by_ticker[found.ticker] = found
                changed = True
            if industry and not found.industry:
                found.industry = industry
                changed = True
            if sic and not found.sic:
                found.sic = str(sic)
                changed = True
            if hq and not found.hq:
                found.hq = hq
                changed = True
            if changed:
                self.session.flush()
            return found, False

        display = (name_hint or raw_name or "").strip() or "Unknown Company"
        clean = re.sub(r"\(.*?\)", "", display).strip() or display
        company = Company(
            name=clean[:255],
            normalized=normalize_name(clean)[:255],
            ticker=ticker.upper() if ticker else None,
            cik=str(cik).zfill(10) if cik else None,
            industry=industry or industry_from_sic(sic) or industry_from_text(clean),
            sic=str(sic) if sic else None,
            hq=hq,
            country=country,
            aliases=[],
        )
        self.session.add(company)
        self.session.flush()
        self._by_norm[company.normalized] = company
        self._name_index.add(company.name, company)
        if company.cik:
            self._by_cik[company.cik] = company
        if company.ticker:
            self._by_ticker[company.ticker] = company
        return company, True

    def companies_in_text(self, text: str, limit: int = 3) -> list[Company]:
        """Find tracked companies mentioned in a headline (for GDELT)."""
        if not text:
            return []
        haystack = normalize_name(text)
        found: list[tuple[int, Company]] = []
        for company in self._tracking_companies():
            name = company.normalized
            if not name or len(name) < 4:
                continue
            if name in haystack:
                found.append((len(name), company))
        found.sort(key=lambda item: -item[0])
        deduped: list[Company] = []
        for _length, company in found:
            if company not in deduped:
                deduped.append(company)
        return deduped[:limit]

    def _tracking_companies(self) -> list[Company]:
        if self.tracked_only:
            return list({id(c): c for c in self._tracking_index._payloads.values()}.values())
        return list(self._by_norm.values())


# --- helpers used by connectors ---------------------------------------------

_CIK_GROUP = re.compile(r"\(\s*CIK\s*(?P<cik>\d+)\s*\)", re.IGNORECASE)
_TICKER_GROUP = re.compile(r"\((?P<tickers>[A-Z0-9][A-Z0-9 .,\-]{0,40})\)\s*$")


def parse_edgar_display_name(display: str) -> tuple[str, str | None, str | None]:
    """'APPLE INC  (AAPL)  (CIK 0000320193)' -> ('APPLE INC', 'AAPL', '0000320193').

    Multi-class names ('SLNH, SLNHP') return the first ticker.
    """
    if not display:
        return "", None, None
    cleaned = " ".join(display.split())
    cik: str | None = None
    cik_match = _CIK_GROUP.search(cleaned)
    if cik_match:
        cik = cik_match.group("cik")
        cleaned = (cleaned[: cik_match.start()] + cleaned[cik_match.end() :]).strip()

    ticker: str | None = None
    ticker_match = _TICKER_GROUP.search(cleaned)
    if ticker_match:
        raw_tickers = ticker_match.group("tickers")
        ticker = raw_tickers.split(",")[0].strip() or None
        cleaned = cleaned[: ticker_match.start()].strip()

    name = re.sub(r"\([^)]*\)", "", cleaned).strip(" ,") or cleaned.strip()
    return name, ticker, cik
