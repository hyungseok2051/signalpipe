"""Server-rendered web app: landing, pricing, dashboard, free SEO tools."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from ..config import settings
from ..connectors import (
    SOURCE_LABELS,
    ConnectorError,
    SecEdgarConnector,
    TTLCache,
    UsaSpendingConnector,
)
from ..db import get_session
from ..delivery import signal_payload
from ..entity import Resolver
from ..models import RunLog, Signal, WatchlistItem
from ..rendering import register_filters
from ..scoring import SIGNAL_LABELS, signal_label

router = APIRouter(tags=["web"])

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
register_filters(templates)

free_tool_cache = TTLCache(ttl_seconds=settings.cache_ttl_seconds, max_items=128)

PLANS = [
    {
        "id": "launch",
        "name": "Launch",
        "price": 59,
        "tagline": "For solo founders who live in Slack.",
        "features": [
            "5 ICP watchlists",
            "Daily signal digest to Slack",
            "All 5 official data sources",
            "Why-Now briefs for every signal",
            "JSON / CSV export",
        ],
        "url": settings.polar_launch_url,
        "cta": "Start with Launch",
    },
    {
        "id": "growth",
        "name": "Growth",
        "price": 149,
        "tagline": "For small sales teams that need coverage.",
        "features": [
            "50 ICP watchlists",
            "Real-time webhook delivery (HMAC signed)",
            "Score threshold routing per channel",
            "Custom ICP weights",
            "Priority refresh every 15 minutes",
        ],
        "url": settings.polar_growth_url,
        "cta": "Start with Growth",
        "highlight": True,
    },
    {
        "id": "scale",
        "name": "Scale",
        "price": 399,
        "tagline": "For agencies and RevOps teams selling signal data.",
        "features": [
            "Unlimited watchlists + seats",
            "API access (signals, watchlist, exports)",
            "White-label digest + custom domains",
            "Dedicated source onboarding",
            "Slack Connect support",
        ],
        "url": settings.polar_scale_url,
        "cta": "Talk to us about Scale",
    },
]


def _stats_context(session: Session) -> dict[str, Any]:
    since = datetime.now(timezone.utc) - timedelta(days=30)
    total = session.scalar(select(func.count(Signal.id)).where(Signal.published_at >= since)) or 0
    companies = session.scalar(select(func.count(func.distinct(Signal.company_id))).where(Signal.published_at >= since)) or 0
    high = session.scalar(select(func.count(Signal.id)).where(Signal.score >= 70, Signal.published_at >= since)) or 0
    last_run = session.scalars(select(RunLog).order_by(RunLog.started_at.desc()).limit(1)).first()
    return {
        "total_30d": total,
        "companies_30d": companies,
        "high_intent": high,
        "last_run": last_run,
        "sources": len(SOURCE_LABELS),
    }


def _base_context(request: Request, session: Session) -> dict[str, Any]:
    return {
        "request": request,
        "settings": settings,
        "plans": PLANS,
        "stats": _stats_context(session),
        "year": datetime.now(timezone.utc).year,
        "signal_labels": SIGNAL_LABELS,
        "source_labels": SOURCE_LABELS,
    }


@router.get("/", response_class=HTMLResponse)
def landing(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    latest = session.scalars(
        select(Signal).options(joinedload(Signal.company)).order_by(Signal.score.desc(), Signal.published_at.desc()).limit(3)
    ).unique().all()
    ctx = _base_context(request, session)
    ctx.update(
        {
            "page": "home",
            "latest": latest,
            "top_signal": latest[0] if latest else None,
            "free_tools": [
                {
                    "href": "/free/sec-8k-tracker",
                    "title": "SEC 8-K Tracker",
                    "desc": "Search every 8-K, S-1 and material-event filing by keyword - live from EDGAR full-text search.",
                    "tag": "Free tool",
                },
                {
                    "href": "/free/federal-award-alerts",
                    "title": "Federal Award Alerts",
                    "desc": "New federal contracts over $1M, filterable by agency and keyword, straight from USAspending.gov.",
                    "tag": "Free tool",
                },
            ],
        }
    
    )
    return templates.TemplateResponse(request=request, name="index.html", context=ctx)


@router.get("/pricing", response_class=HTMLResponse)
def pricing(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    ctx = _base_context(request, session)
    ctx["page"] = "pricing"
    return templates.TemplateResponse(request=request, name="pricing.html", context=ctx)


@router.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    from ..connectors import CONNECTOR_CLASSES

    ctx = _base_context(request, session)
    ctx["page"] = "sources"
    ctx["connectors"] = [
        {
            "id": name,
            "label": cls.label,
            "docs": cls.official_url,
            "what": {
                "sec_edgar": "8-K, S-1 and material-event filings, searched full-text with the SEC's own API.",
                "usaspending": "New federal contract awards above $1M, with recipient, agency and value.",
                "github": "Public org events - releases and engineering velocity, from the official REST API.",
                "gdelt": "Global news coverage classified into funding, M&A, expansion and layoff signals.",
                "federal_register": "Final rules and proposed rules that create compliance deadlines by industry.",
            }.get(name, ""),
        }
        for name, cls in CONNECTOR_CLASSES.items()
    ]
    return templates.TemplateResponse(request=request, name="sources.html", context=ctx)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    session: Session = Depends(get_session),
    signal_type: str | None = Query(default=None, alias="type"),
    grade: str | None = None,
    min_score: float = 0,
    days: int = 30,
    q: str | None = None,
    company: str | None = None,
    sort: str = "score",
    page: int = 1,
) -> HTMLResponse:
    per_page = 25
    page = max(1, page)
    since = datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 365)))

    stmt = select(Signal).options(joinedload(Signal.company)).where(Signal.published_at >= since)
    if signal_type:
        stmt = stmt.where(Signal.signal_type == signal_type)
    if grade:
        stmt = stmt.where(Signal.grade == grade)
    if min_score:
        stmt = stmt.where(Signal.score >= min_score)
    if company:
        stmt = stmt.where(Signal.company_name_raw.ilike(f"%{company}%"))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Signal.title.ilike(like), Signal.summary.ilike(like), Signal.company_name_raw.ilike(like)))

    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    order = Signal.published_at.desc() if sort == "date" else Signal.score.desc()
    rows = session.scalars(
        stmt.order_by(order, Signal.published_at.desc()).limit(per_page).offset((page - 1) * per_page)
    ).unique().all()

    watchlist = session.scalars(select(WatchlistItem).options(joinedload(WatchlistItem.company))).all()
    watch_rows = []
    for item in watchlist:
        agg = session.execute(
            select(func.count(Signal.id), func.max(Signal.score)).where(
                Signal.company_id == item.company_id, Signal.published_at >= since
            )
        ).one()
        watch_rows.append({"item": item, "count": int(agg[0] or 0), "top": agg[1]})

    type_counts = dict(
        session.execute(
            select(Signal.signal_type, func.count(Signal.id)).where(Signal.published_at >= since).group_by(Signal.signal_type)
        ).all()
    )

    ctx = _base_context(request, session)
    ctx.update(
        {
            "page": "dashboard",
            "signals": rows,
            "total": total,
            "page_num": page,
            "pages": pages,
            "per_page": per_page,
            "filters": {
                "type": signal_type or "",
                "grade": grade or "",
                "min_score": min_score,
                "days": days,
                "q": q or "",
                "company": company or "",
                "sort": sort,
            },
            "watchlist": watch_rows,
            "type_counts": type_counts,
            "type_options": [(t, signal_label(t), c) for t, c in sorted(type_counts.items(), key=lambda kv: -kv[1])],
        }
    )
    return templates.TemplateResponse(request=request, name="dashboard.html", context=ctx)


@router.get("/signals/{signal_id}", response_class=HTMLResponse)
def signal_detail(request: Request, signal_id: int, session: Session = Depends(get_session)) -> HTMLResponse:
    signal = session.get(Signal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found")
    related = session.scalars(
        select(Signal)
        .where(Signal.company_id == signal.company_id, Signal.id != signal.id)
        .order_by(Signal.published_at.desc())
        .limit(5)
    ).all() if signal.company_id else []
    ctx = _base_context(request, session)
    ctx.update({"page": "dashboard", "signal": signal, "related": related, "payload": signal_payload(signal)})
    return templates.TemplateResponse(request=request, name="signal_detail.html", context=ctx)


@router.get("/watchlist", response_class=HTMLResponse)
def watchlist_page(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
    items = session.scalars(select(WatchlistItem).options(joinedload(WatchlistItem.company))).all()
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = []
    for item in items:
        signals = session.scalars(
            select(Signal)
            .where(Signal.company_id == item.company_id, Signal.published_at >= since)
            .order_by(Signal.score.desc())
            .limit(3)
        ).all()
        rows.append({"item": item, "signals": signals})
    ctx = _base_context(request, session)
    ctx.update({"page": "watchlist", "rows": rows})
    return templates.TemplateResponse(request=request, name="watchlist.html", context=ctx)


@router.post("/watchlist/add")
def watchlist_add(
    session: Session = Depends(get_session),
    company: str = Form(...),
    ticker: str = Form(default=""),
    note: str = Form(default=""),
    min_score: float = Form(default=0),
) -> RedirectResponse:
    resolver = Resolver(session)
    resolved, _created = resolver.resolve(company.strip(), ticker=ticker.strip() or None)
    existing = session.scalar(select(WatchlistItem).where(WatchlistItem.company_id == resolved.id))
    if not existing:
        session.add(
            WatchlistItem(
                company_id=resolved.id,
                label=None,
                note=note.strip() or None,
                min_score=min_score,
                signal_types=[],
            )
        )
        session.commit()
    return RedirectResponse(url="/watchlist", status_code=303)


@router.post("/watchlist/{item_id}/delete")
def watchlist_delete(item_id: int, session: Session = Depends(get_session)) -> RedirectResponse:
    item = session.get(WatchlistItem, item_id)
    if item:
        session.delete(item)
        session.commit()
    return RedirectResponse(url="/watchlist", status_code=303)


@router.get("/checkout/{plan}")
def checkout(plan: str) -> RedirectResponse:
    mapping = {
        "launch": settings.polar_launch_url,
        "growth": settings.polar_growth_url,
        "scale": settings.polar_scale_url,
    }
    target = mapping.get(plan.lower())
    if not target:
        raise HTTPException(status_code=404, detail="Unknown plan")
    return RedirectResponse(url=target, status_code=302)


# --- Free programmatic SEO tools -------------------------------------------

SEC_FORMS = {
    "8-K": ["8-K", "8-K/A"],
    "S-1": ["S-1", "S-1/A"],
    "10-K": ["10-K", "10-K/A"],
    "10-Q": ["10-Q", "10-Q/A"],
    "all": ["8-K", "8-K/A", "S-1", "S-1/A", "10-K", "10-Q", "424B4"],
}

AGENCIES = [
    "",
    "Department of Defense",
    "Department of Homeland Security",
    "Department of Health and Human Services",
    "Department of Energy",
    "Department of Veterans Affairs",
    "Department of Transportation",
    "General Services Administration",
    "National Aeronautics and Space Administration",
]


@router.get("/free/sec-8k-tracker", response_class=HTMLResponse)
def free_sec_tracker(
    request: Request,
    session: Session = Depends(get_session),
    keyword: str = "artificial intelligence",
    form: str = "8-K",
    days: int = 30,
) -> HTMLResponse:
    keyword = (keyword or "").strip()[:80] or "artificial intelligence"
    form = form if form in SEC_FORMS else "8-K"
    days = days if days in (7, 30, 90) else 30

    cache_key = f"sec|{keyword.lower()}|{form}|{days}"
    cached = free_tool_cache.get(cache_key)
    rows: list[dict[str, Any]] = []
    error: str | None = None
    elapsed_ms = 0

    if cached is not None:
        rows, elapsed_ms = cached
    else:
        started = time.perf_counter()
        connector = SecEdgarConnector(keywords=[keyword], forms=SEC_FORMS[form], days=days, max_results_per_query=25)
        try:
            raw = connector.fetch()
            rows = [
                {
                    "company": s.company_name,
                    "ticker": s.ticker,
                    "date": s.published_at,
                    "form": s.facts.get("form"),
                    "items": s.facts.get("item_descriptions") or s.facts.get("items") or [],
                    "title": s.title,
                    "summary": s.summary,
                    "url": s.url,
                    "type": s.signal_type,
                }
                for s in sorted(raw, key=lambda x: x.published_at, reverse=True)
            ]
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            free_tool_cache.set(cache_key, (rows, elapsed_ms))
        except ConnectorError as exc:
            error = f"SEC EDGAR did not answer in time ({exc.status or 'network'}). Try again in a moment."
            elapsed_ms = int((time.perf_counter() - started) * 1000)

    ctx = _base_context(request, session)
    ctx.update(
        {
            "page": "free-sec",
            "keyword": keyword,
            "form": form,
            "days": days,
            "rows": rows,
            "error": error,
            "elapsed_ms": elapsed_ms,
            "forms": list(SEC_FORMS.keys()),
            "cached": cached is not None,
            "seo": {
                "title": f"SEC 8-K Tracker - search every material event filing by keyword | {settings.app_name}",
                "description": f"Free live tracker for SEC 8-K, S-1 and 10-K filings mentioning \"{keyword}\". Official EDGAR full-text search, no signup.",
                "canonical": f"{settings.base_url}/free/sec-8k-tracker",
            },
        }
    )
    return templates.TemplateResponse(request=request, name="free_sec.html", context=ctx)


@router.get("/free/federal-award-alerts", response_class=HTMLResponse)
def free_award_alerts(
    request: Request,
    session: Session = Depends(get_session),
    keyword: str = "",
    agency: str = "",
    days: int = 30,
    min_amount: float = 1_000_000,
) -> HTMLResponse:
    keyword = (keyword or "").strip()[:80]
    agency = agency if agency in AGENCIES else ""
    days = days if days in (7, 30, 90) else 30
    min_amount = max(0.0, min(float(min_amount or 0), 1_000_000_000.0))

    cache_key = f"usa|{keyword.lower()}|{agency}|{days}|{int(min_amount)}"
    cached = free_tool_cache.get(cache_key)
    rows: list[dict[str, Any]] = []
    error: str | None = None
    elapsed_ms = 0
    window: dict[str, str] = {}

    if cached is not None:
        rows, window, elapsed_ms = cached
    else:
        started = time.perf_counter()
        connector = UsaSpendingConnector()
        try:
            data = connector.search_awards(
                keyword=keyword or None,
                agency=agency or None,
                days=days,
                min_amount=min_amount,
                limit=25,
            )
            window = data.get("window", {})
            rows = [
                {
                    "recipient": r.get("Recipient Name"),
                    "award_id": r.get("Award ID"),
                    "amount": r.get("Award Amount"),
                    "agency": r.get("Awarding Agency"),
                    "sub_agency": r.get("Awarding Sub Agency"),
                    "start": r.get("Start Date"),
                    "end": r.get("End Date"),
                    "description": r.get("Description"),
                    "url": f"https://www.usaspending.gov/award/{r.get('generated_internal_id') or r.get('Award ID')}",
                }
                for r in data.get("results", [])
            ]
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            free_tool_cache.set(cache_key, (rows, window, elapsed_ms))
        except ConnectorError as exc:
            error = f"USAspending.gov did not answer in time ({exc.status or 'network'}). Try again in a moment."
            elapsed_ms = int((time.perf_counter() - started) * 1000)

    total_value = sum(float(r["amount"] or 0) for r in rows)
    ctx = _base_context(request, session)
    ctx.update(
        {
            "page": "free-awards",
            "keyword": keyword,
            "agency": agency,
            "days": days,
            "min_amount": min_amount,
            "rows": rows,
            "error": error,
            "elapsed_ms": elapsed_ms,
            "agencies": AGENCIES,
            "cached": cached is not None,
            "window": window,
            "total_value": total_value,
            "seo": {
                "title": "Federal Award Alerts - new federal contracts over $1M, live | SignalPipe",
                "description": "Free live feed of new federal contract awards from USAspending.gov. Filter by agency, keyword and value. Updated on request, no signup.",
                "canonical": f"{settings.base_url}/free/federal-award-alerts",
            },
        }
    )
    return templates.TemplateResponse(request=request, name="free_awards.html", context=ctx)


@router.get("/robots.txt", response_class=HTMLResponse)
def robots() -> HTMLResponse:
    body = "User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: " + settings.base_url + "/sitemap.xml\n"
    return HTMLResponse(body, media_type="text/plain")


@router.get("/ads.txt", response_class=HTMLResponse)
def ads_txt() -> HTMLResponse:
    """Serve ads.txt so crawlers get a 200 instead of a 404.

    SignalPipe sells no advertising, so the file lists no authorised seller.
    Set SIGNALPIPE_ADSENSE_PUB_ID (pub-...) if an AdSense account is approved
    later and the Google line is added automatically.
    """
    publisher = (os.getenv("SIGNALPIPE_ADSENSE_PUB_ID") or "").strip()
    lines = [
        "# ads.txt - SignalPipe",
        "# No advertising system or reseller is authorised to sell SignalPipe inventory.",
    ]
    if publisher:
        lines.append(f"google.com, {publisher}, DIRECT, f08c47fec0942fa0")
    return HTMLResponse("\n".join(lines) + "\n", media_type="text/plain")


@router.get("/sitemap.xml", response_class=HTMLResponse)
def sitemap(session: Session = Depends(get_session)) -> HTMLResponse:
    base = settings.base_url
    urls = [f"{base}/", f"{base}/pricing", f"{base}/sources", f"{base}/free/sec-8k-tracker", f"{base}/free/federal-award-alerts"]
    type_counts = session.execute(
        select(Signal.signal_type, func.count(Signal.id)).group_by(Signal.signal_type)
    ).all()
    entries = "".join(f"<url><loc>{u}</loc><changefreq>daily</changefreq></url>" for u in urls)
    entries += "".join(
        f"<url><loc>{base}/dashboard?type={t}</loc><changefreq>hourly</changefreq></url>" for t, _c in type_counts
    )
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'
    return HTMLResponse(xml, media_type="application/xml")
