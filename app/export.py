"""JSON / CSV export of scored signals."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .delivery import signal_payload
from .models import Signal
from .scoring import signal_label

CSV_COLUMNS = [
    "id",
    "published_at",
    "company",
    "ticker",
    "signal_type",
    "signal_label",
    "score",
    "grade",
    "title",
    "value_usd",
    "industry",
    "source",
    "url",
]


def recent_signals(session: Session, days: int = 30, min_score: float = 0.0, limit: int = 500) -> list[Signal]:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    stmt = (
        select(Signal)
        .where(Signal.published_at >= since, Signal.score >= min_score)
        .order_by(Signal.score.desc(), Signal.published_at.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt).all())


def export_json(session: Session, path: str | Path, *, days: int = 30, min_score: float = 0.0, limit: int = 500) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    signals = recent_signals(session, days=days, min_score=min_score, limit=limit)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(signals),
        "signals": [signal_payload(s) for s in signals],
    }
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return target


def _csv_row(signal: Signal) -> dict[str, object]:
    return {
        "id": signal.id,
        "published_at": signal.published_at.isoformat() if signal.published_at else "",
        "company": signal.company_name_raw or "",
        "ticker": signal.company.ticker if signal.company else "",
        "signal_type": signal.signal_type,
        "signal_label": signal_label(signal.signal_type),
        "score": signal.score,
        "grade": signal.grade,
        "title": signal.title,
        "value_usd": signal.value_usd or "",
        "industry": signal.industry or "",
        "source": signal.source,
        "url": signal.url or "",
    }


def export_csv(session: Session, path: str | Path, *, days: int = 30, min_score: float = 0.0, limit: int = 500) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    signals = recent_signals(session, days=days, min_score=min_score, limit=limit)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for signal in signals:
            writer.writerow(_csv_row(signal))
    return target


def export_signals(session: Session, path: str | Path, fmt: str = "json", **kwargs) -> Path:
    if fmt.lower() == "csv":
        return export_csv(session, path, **kwargs)
    return export_json(session, path, **kwargs)
