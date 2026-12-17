"""Ingest pipeline: fetch -> resolve -> dedupe -> score -> brief -> persist."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .company_index import get_ticker_index
from .config import settings
from .connectors import SOURCE_LABELS, BaseConnector, RawSignal, build_default_connectors
from .entity import Resolver, normalize_name, to_ref
from .models import Company, RunLog, Signal, utcnow
from .scoring import build_why_now, score_signal, signal_label

log = logging.getLogger("signalpipe.pipeline")

_CAP_SEQ = re.compile(r"\b([A-Z][A-Za-z0-9&.\-]{1,}(?:\s+[A-Z][A-Za-z0-9&.\-]{1,}){0,3})\b")
_STOP_PHRASES = {
    "the",
    "a",
    "an",
    "new",
    "us",
    "u s",
    "ceo",
    "cfo",
    "ipo",
    "ai",
    "q1",
    "q2",
    "q3",
    "q4",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
}


@dataclass
class IngestReport:
    mode: str = "ingest"
    fetched: int = 0
    new_signals: int = 0
    duplicates: int = 0
    delivered: int = 0
    per_source: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    duration_ms: int = 0
    signal_ids: list[int] = field(default_factory=list)
    top: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "fetched": self.fetched,
            "new_signals": self.new_signals,
            "duplicates": self.duplicates,
            "delivered": self.delivered,
            "per_source": self.per_source,
            "errors": self.errors,
            "duration_ms": self.duration_ms,
            "signal_ids": self.signal_ids,
            "top": self.top,
        }


def _title_signature(title: str, words: int = 6) -> str:
    tokens = re.findall(r"[a-z0-9]+", (title or "").lower())
    return " ".join(tokens[:words])


def _jaccard(a: str, b: str) -> float:
    ta, tb = set(a.split()), set(b.split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class Pipeline:
    """Runs every connector, scores what is new, and optionally delivers."""

    def __init__(
        self,
        session: Session,
        *,
        connectors: Sequence[BaseConnector] | None = None,
        icp: dict[str, Any] | None = None,
        now: datetime | None = None,
        use_ticker_index: bool = True,
        resolver: Resolver | None = None,
    ) -> None:
        self.session = session
        self.connectors = list(connectors) if connectors is not None else build_default_connectors()
        self.icp = icp or settings.icp
        self.now = now or datetime.now(timezone.utc)
        self.resolver = resolver or Resolver(session)
        self.ticker_index = get_ticker_index() if use_ticker_index else None

    # -- public API ----------------------------------------------------
    def run(self, *, deliver: bool = False, min_score: float | None = None) -> IngestReport:
        started = time.perf_counter()
        report = IngestReport()
        run_log = RunLog(mode="ingest", status="running", started_at=self.now)
        self.session.add(run_log)
        self.session.flush()

        new_signals: list[Signal] = []
        for connector in self.connectors:
            label = SOURCE_LABELS.get(connector.name, connector.name)
            try:
                raw_signals = connector.fetch()
            except Exception as exc:  # noqa: BLE001 - one source must not kill the run
                message = f"{label}: {exc}"
                report.errors.append(message)
                report.per_source[connector.name] = 0
                log.warning("connector failed: %s", message)
                continue
            report.fetched += len(raw_signals)
            accepted = 0
            for raw in raw_signals:
                # One malformed record must not abort the whole pass: keep every
                # accepted signal and let the rest land in report.errors.
                try:
                    with self.session.begin_nested():
                        signal = self.ingest_signal(raw)
                except Exception as exc:  # noqa: BLE001 - isolate the bad record
                    message = f"{label} item {raw.source_id}: {exc}"
                    report.errors.append(message)
                    log.warning("signal failed: %s", message)
                    continue
                if signal is not None:
                    accepted += 1
                    new_signals.append(signal)
                else:
                    report.duplicates += 1
            report.per_source[connector.name] = accepted

        self.session.flush()
        report.new_signals = len(new_signals)
        report.signal_ids = [s.id for s in new_signals]

        if deliver and new_signals:
            from .delivery import deliver_signals

            threshold = settings.delivery_min_score if min_score is None else min_score
            report.delivered = deliver_signals(self.session, new_signals, min_score=threshold)

        report.duration_ms = int((time.perf_counter() - started) * 1000)
        report.top = [
            {
                "id": s.id,
                "company": s.company_name_raw,
                "type": s.signal_type,
                "score": s.score,
                "grade": s.grade,
                "title": s.title,
            }
            for s in sorted(new_signals, key=lambda x: -x.score)[:5]
        ]

        run_log.finished_at = utcnow()
        run_log.duration_ms = report.duration_ms
        run_log.fetched = report.fetched
        run_log.new_signals = report.new_signals
        run_log.duplicates = report.duplicates
        run_log.delivered = report.delivered
        run_log.per_source = report.per_source
        run_log.errors = report.errors
        run_log.status = "ok" if not report.errors else ("partial" if report.new_signals else "failed")
        self.session.flush()
        return report

    # -- single signal -------------------------------------------------
    def ingest_signal(self, raw: RawSignal) -> Signal | None:
        fingerprint = raw.fingerprint()
        exists = self.session.scalar(select(Signal.id).where(Signal.fingerprint == fingerprint))
        if exists:
            return None

        company = self._resolve_company(raw)
        company_id = company.id if company else None
        company_name = (company.name if company else raw.company_name) or None

        if self._is_near_duplicate(company_id, raw, company_name):
            return None

        source_count, type_count = self._corroboration(company_id)
        source_count += 1
        type_count += 1

        published = raw.published_at or self.now
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)

        result = score_signal(
            raw.signal_type,
            published,
            to_ref(company),
            icp=self.icp,
            source_count=source_count,
            type_count=type_count,
            value_usd=raw.value_usd,
            hint_industry=raw.industry,
            now=self.now,
        )

        facts = dict(raw.facts or {})
        facts.setdefault("industry", company.industry if company else raw.industry)
        facts.setdefault("source_label", SOURCE_LABELS.get(raw.source, raw.source))
        facts.setdefault("signal_label", signal_label(raw.signal_type))

        why_now = build_why_now(
            company_name=company_name or "Untracked account",
            signal_type=raw.signal_type,
            title=raw.title,
            published_at=published,
            source=SOURCE_LABELS.get(raw.source, raw.source),
            url=raw.url,
            facts=facts,
            score=result.score,
            breakdown=result.breakdown,
            icp=self.icp,
        )

        signal = Signal(
            source=raw.source,
            source_id=raw.source_id[:255],
            fingerprint=fingerprint,
            signal_type=raw.signal_type,
            title=raw.title[:500],
            summary=(raw.summary or "")[:4000] or None,
            url=(raw.url or "")[:1000] or None,
            published_at=published,
            first_seen_at=self.now,
            company_id=company_id,
            company_name_raw=(company_name or "")[:255] or None,
            score=result.score,
            grade=result.grade,
            score_breakdown=result.breakdown,
            why_now=why_now,
            facts=facts,
            value_usd=raw.value_usd,
            industry=(company.industry if company else raw.industry),
            tags=list(raw.tags or []),
            raw=raw.raw or {},
            delivered=False,
        )
        self.session.add(signal)
        self.session.flush()
        return signal

    # -- helpers -------------------------------------------------------
    def _resolve_company(self, raw: RawSignal) -> Company | None:
        if raw.company_name or raw.cik or raw.ticker:
            found, _method, _conf = self.resolver.find(raw.company_name, cik=raw.cik, ticker=raw.ticker)
            if found is None and self.ticker_index is not None and len(self.ticker_index.index) and raw.company_name:
                # Enrich a private-sounding recipient with SEC identity when it is public.
                entry = self.ticker_index.exact(raw.company_name) or (
                    self.ticker_index.match(raw.company_name, threshold=0.96) or None
                )
                if entry:
                    company, _created = self.resolver.resolve(
                        entry["name"],
                        cik=entry.get("cik"),
                        ticker=entry.get("ticker"),
                        industry=raw.industry,
                        name_hint=entry["name"],
                    )
                    return company
            company, _created = self.resolver.resolve(
                raw.company_name,
                cik=raw.cik,
                ticker=raw.ticker,
                industry=raw.industry,
                sic=(raw.facts or {}).get("sic"),
                hq=(raw.facts or {}).get("location"),
            )
            return company

        # News sources: try to find a public company mentioned in the headline.
        guess = self._company_from_title(raw.title)
        if guess:
            title, cik, ticker = guess
            company, _created = self.resolver.resolve(
                title,
                cik=cik,
                ticker=ticker,
                industry=raw.industry,
                name_hint=title,
            )
            return company
        return None

    def _company_from_title(self, title: str) -> tuple[str, str | None, str | None] | None:
        if not title:
            return None
        normalized_title = f" {normalize_name(title)} "
        phrases = {m.group(1).strip(" .,-") for m in _CAP_SEQ.finditer(title)}
        candidates = sorted(phrases, key=len, reverse=True)
        if self.ticker_index is not None and len(self.ticker_index.index):
            for phrase in candidates:
                norm = normalize_name(phrase)
                if len(norm) < 4 or norm in _STOP_PHRASES:
                    continue
                if f" {norm} " not in normalized_title:
                    continue
                entry = self.ticker_index.exact(phrase)
                if entry and entry.get("name"):
                    return entry["name"], entry.get("cik"), entry.get("ticker")
            # Fall back to a fuzzy match for headline casing variants.
            for phrase in candidates:
                if len(phrase) < 6:
                    continue
                hit = self.ticker_index.match(phrase, threshold=0.97)
                if hit and normalize_name(hit["name"]) in normalized_title:
                    return hit["name"], hit.get("cik"), hit.get("ticker")
        return None

    def _is_near_duplicate(self, company_id: int | None, raw: RawSignal, company_name: str | None) -> bool:
        """Same account, same signal type, same ~day, near-identical wording."""
        signature = _title_signature(raw.title)
        since = raw.published_at - timedelta(days=3) if raw.published_at else self.now - timedelta(days=3)
        until = raw.published_at + timedelta(days=3) if raw.published_at else self.now + timedelta(days=3)
        stmt = select(Signal.title, Signal.source).where(
            Signal.signal_type == raw.signal_type,
            Signal.published_at >= since,
            Signal.published_at <= until,
        )
        if company_id is not None:
            stmt = stmt.where(Signal.company_id == company_id)
        elif company_name:
            stmt = stmt.where(func.lower(Signal.company_name_raw) == company_name.lower())
        else:
            return False
        for title, source in self.session.execute(stmt).all():
            if source == raw.source:
                continue
            if _jaccard(signature, _title_signature(title)) >= 0.8:
                return True
        return False

    def _corroboration(self, company_id: int | None) -> tuple[int, int]:
        if company_id is None:
            return 0, 0
        since = self.now - timedelta(days=30)
        row = self.session.execute(
            select(
                func.count(func.distinct(Signal.source)),
                func.count(func.distinct(Signal.signal_type)),
            ).where(Signal.company_id == company_id, Signal.published_at >= since)
        ).one()
        return int(row[0] or 0), int(row[1] or 0)


# --- utilities used by CLI / API -------------------------------------------

def rescore_all(session: Session, icp: dict[str, Any] | None = None) -> int:
    """Recompute scores/briefs after an ICP change. Returns rows touched."""
    icp = icp or settings.icp
    signals: Iterable[Signal] = session.scalars(select(Signal)).all()
    count = 0
    cache: dict[int, tuple[int, int]] = {}
    for signal in signals:
        company_ref = to_ref(signal.company)
        if signal.company_id and signal.company_id not in cache:
            since = signal.published_at - timedelta(days=30)
            row = session.execute(
                select(
                    func.count(func.distinct(Signal.source)),
                    func.count(func.distinct(Signal.signal_type)),
                ).where(Signal.company_id == signal.company_id, Signal.published_at >= since)
            ).one()
            cache[signal.company_id] = (int(row[0] or 1), int(row[1] or 1))
        source_count, type_count = cache.get(signal.company_id or -1, (1, 1))
        result = score_signal(
            signal.signal_type,
            signal.published_at,
            company_ref,
            icp=icp,
            source_count=source_count,
            type_count=type_count,
            value_usd=signal.value_usd,
            hint_industry=signal.industry,
        )
        signal.score = result.score
        signal.grade = result.grade
        signal.score_breakdown = result.breakdown
        signal.why_now = build_why_now(
            company_name=signal.company_name_raw or "Untracked account",
            signal_type=signal.signal_type,
            title=signal.title,
            published_at=signal.published_at,
            source=SOURCE_LABELS.get(signal.source, signal.source),
            url=signal.url,
            facts=signal.facts or {},
            score=result.score,
            breakdown=result.breakdown,
            icp=icp,
        )
        count += 1
    session.flush()
    return count


def run_ingest(session: Session, *, deliver: bool = False, connectors: Sequence[BaseConnector] | None = None) -> IngestReport:
    return Pipeline(session, connectors=connectors).run(deliver=deliver)
