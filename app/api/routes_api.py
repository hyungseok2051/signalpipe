"""JSON API: signals, stats, watchlist, ingest trigger, exports."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from ..config import settings
from ..db import get_session
from ..delivery import signal_payload
from ..models import RunLog, Signal, WatchlistItem
from ..scoring import SIGNAL_LABELS

router = APIRouter(prefix="/api", tags=["api"])


def serialize(signal: Signal) -> dict[str, Any]:
    data = signal_payload(signal)
    data["company_id"] = signal.company_id
    data["grade"] = signal.grade
    data["first_seen_at"] = signal.first_seen_at.isoformat() if signal.first_seen_at else None
    return data


def _since(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=max(1, days))


@router.get("/signals")
def list_signals(
    session: Session = Depends(get_session),
    signal_type: str | None = Query(default=None, alias="type"),
    min_score: float = 0,
    days: int = 30,
    q: str | None = None,
    company: str | None = None,
    grade: str | None = None,
    limit: int = Query(default=50, le=200),
    offset: int = 0,
    sort: str = "score",
) -> dict[str, Any]:
    stmt = select(Signal).options(joinedload(Signal.company)).where(Signal.published_at >= _since(days))
    if signal_type:
        stmt = stmt.where(Signal.signal_type == signal_type)
    if min_score:
        stmt = stmt.where(Signal.score >= min_score)
    if grade:
        stmt = stmt.where(Signal.grade == grade)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Signal.title.ilike(like), Signal.summary.ilike(like), Signal.company_name_raw.ilike(like)))
    if company:
        stmt = stmt.where(Signal.company_name_raw.ilike(f"%{company}%"))
    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    order = Signal.published_at.desc() if sort == "date" else Signal.score.desc()
    stmt = stmt.order_by(order, Signal.published_at.desc()).limit(min(limit, 200)).offset(max(0, offset))
    signals = session.scalars(stmt).unique().all()
    return {
        "total": total,
        "count": len(signals),
        "limit": limit,
        "offset": offset,
        "items": [serialize(s) for s in signals],
        "signal_types": SIGNAL_LABELS,
    }


@router.get("/signals/{signal_id}")
def get_signal(signal_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    signal = session.get(Signal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="signal not found")
    data = serialize(signal)
    data["score_breakdown"] = signal.score_breakdown
    data["deliveries"] = [
        {"channel": d.channel_name, "status": d.status, "sent_at": d.sent_at.isoformat() if d.sent_at else None}
        for d in signal.deliveries
    ]
    return data


@router.get("/stats")
def stats(session: Session = Depends(get_session), days: int = 30) -> dict[str, Any]:
    since = _since(days)
    total = session.scalar(select(func.count(Signal.id)).where(Signal.published_at >= since)) or 0
    last_24h = session.scalar(
        select(func.count(Signal.id)).where(Signal.published_at >= datetime.now(timezone.utc) - timedelta(hours=24))
    ) or 0
    high_intent = session.scalar(select(func.count(Signal.id)).where(Signal.score >= 70, Signal.published_at >= since)) or 0
    companies = session.scalar(select(func.count(func.distinct(Signal.company_id))).where(Signal.published_at >= since)) or 0
    avg_score = session.scalar(select(func.avg(Signal.score)).where(Signal.published_at >= since)) or 0
    by_source = dict(
        session.execute(
            select(Signal.source, func.count(Signal.id)).where(Signal.published_at >= since).group_by(Signal.source)
        ).all()
    )
    by_type = dict(
        session.execute(
            select(Signal.signal_type, func.count(Signal.id)).where(Signal.published_at >= since).group_by(Signal.signal_type)
        ).all()
    )
    by_grade = dict(
        session.execute(
            select(Signal.grade, func.count(Signal.id)).where(Signal.published_at >= since).group_by(Signal.grade)
        ).all()
    )
    top = session.scalars(
        select(Signal).where(Signal.published_at >= since).order_by(Signal.score.desc()).limit(5)
    ).all()
    last_run = session.scalars(select(RunLog).order_by(RunLog.started_at.desc()).limit(1)).first()
    return {
        "window_days": days,
        "total_signals": total,
        "last_24h": last_24h,
        "high_intent": high_intent,
        "companies": companies,
        "avg_score": round(float(avg_score), 1),
        "by_source": by_source,
        "by_type": by_type,
        "by_grade": by_grade,
        "top": [{"id": s.id, "company": s.company_name_raw, "score": s.score, "title": s.title} for s in top],
        "last_run": {
            "started_at": last_run.started_at.isoformat() if last_run else None,
            "status": last_run.status if last_run else None,
            "new_signals": last_run.new_signals if last_run else 0,
            "per_source": last_run.per_source if last_run else {},
            "errors": last_run.errors if last_run else [],
        },
    }


@router.get("/watchlist")
def get_watchlist(session: Session = Depends(get_session)) -> dict[str, Any]:
    items = session.scalars(select(WatchlistItem).options(joinedload(WatchlistItem.company))).all()
    result = []
    for item in items:
        signal_count = session.scalar(
            select(func.count(Signal.id)).where(
                Signal.company_id == item.company_id,
                Signal.published_at >= _since(30),
            )
        ) or 0
        top_score = session.scalar(
            select(func.max(Signal.score)).where(Signal.company_id == item.company_id, Signal.published_at >= _since(30))
        )
        result.append(
            {
                "id": item.id,
                "company_id": item.company_id,
                "company": item.company.name if item.company else None,
                "ticker": item.company.ticker if item.company else None,
                "label": item.label,
                "note": item.note,
                "min_score": item.min_score,
                "signal_types": item.signal_types,
                "active": item.active,
                "signals_30d": signal_count,
                "top_score": top_score,
            }
        )
    return {"count": len(result), "items": result}


@router.post("/watchlist")
def add_watchlist(payload: dict[str, Any], session: Session = Depends(get_session)) -> dict[str, Any]:
    name = (payload.get("company") or payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="company name is required")
    from ..entity import Resolver

    resolver = Resolver(session)
    company, _created = resolver.resolve(name, ticker=payload.get("ticker"), cik=payload.get("cik"))
    existing = session.scalar(select(WatchlistItem).where(WatchlistItem.company_id == company.id))
    if existing:
        return {"id": existing.id, "company_id": company.id, "company": company.name, "created": False}
    item = WatchlistItem(
        company_id=company.id,
        label=payload.get("label"),
        note=payload.get("note"),
        min_score=float(payload.get("min_score") or 0),
        signal_types=payload.get("signal_types") or [],
        active=True,
    )
    session.add(item)
    session.commit()
    return {"id": item.id, "company_id": company.id, "company": company.name, "created": True}


@router.delete("/watchlist/{item_id}")
def delete_watchlist(item_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    item = session.get(WatchlistItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="watchlist item not found")
    session.delete(item)
    session.commit()
    return {"deleted": item_id}


@router.post("/ingest")
def trigger_ingest(request: Request, session: Session = Depends(get_session)) -> dict[str, Any]:
    """Run one ingest cycle. Protected by SIGNALPIPE_API_KEY when configured."""
    if settings.api_key:
        provided = request.headers.get("x-api-key")
        if provided != settings.api_key:
            raise HTTPException(status_code=403, detail="invalid api key")
    from ..connectors import build_default_connectors
    from ..pipeline import Pipeline

    pipeline = Pipeline(session, connectors=build_default_connectors())
    report = pipeline.run(deliver=False)
    session.commit()
    return report.as_dict()


def _export_rows(session: Session, days: int, min_score: float, limit: int) -> list[Signal]:
    stmt = (
        select(Signal)
        .where(Signal.published_at >= _since(days), Signal.score >= min_score)
        .order_by(Signal.score.desc(), Signal.published_at.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt).all())


@router.get("/export")
def export(
    session: Session = Depends(get_session),
    format: str = "json",
    days: int = 30,
    min_score: float = 0,
    limit: int = 1000,
) -> Response:
    rows = _export_rows(session, days, min_score, limit)
    if format.lower() == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["id", "published_at", "company", "type", "score", "grade", "title", "value_usd", "url", "source"])
        for s in rows:
            writer.writerow(
                [
                    s.id,
                    s.published_at.isoformat() if s.published_at else "",
                    s.company_name_raw or "",
                    s.signal_type,
                    s.score,
                    s.grade,
                    s.title,
                    s.value_usd or "",
                    s.url or "",
                    s.source,
                ]
            )
        headers = {"Content-Disposition": 'attachment; filename="signalpipe-signals.csv"'}
        return Response(buffer.getvalue(), media_type="text/csv", headers=headers)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(rows),
        "signals": [serialize(s) for s in rows],
    }
    headers = {"Content-Disposition": 'attachment; filename="signalpipe-signals.json"'}
    return JSONResponse(payload, headers=headers)


@router.get("/health")
def health(session: Session = Depends(get_session)) -> dict[str, Any]:
    total = session.scalar(select(func.count(Signal.id))) or 0
    last_run = session.scalars(select(RunLog).order_by(RunLog.started_at.desc()).limit(1)).first()
    try:
        from ..collector import collector_state

        collector = collector_state()
    except Exception as exc:  # noqa: BLE001 - health must answer even if the collector broke
        collector = {"enabled": False, "error": str(exc)}
    return {
        "status": "ok",
        "app": settings.app_name,
        "environment": settings.environment,
        "signals_total": total,
        "last_run_at": last_run.started_at.isoformat() if last_run else None,
        "last_run_status": last_run.status if last_run else None,
        "last_run_errors": (last_run.errors or [])[:5] if last_run else [],
        "collector": collector,
        "delivery_channels": {
            "slack": bool(settings.slack_webhook_url),
            "webhook": bool(settings.generic_webhook_url),
        },

    }


@router.get("/sources")
def sources() -> dict[str, Any]:
    from ..connectors import CONNECTOR_CLASSES

    return {
        "policy": "Official, documented public APIs only. No scraping, no auth bypass, no personal data.",
        "connectors": [
            {"id": name, "label": cls.label, "docs": cls.official_url} for name, cls in CONNECTOR_CLASSES.items()
        ],
    }
