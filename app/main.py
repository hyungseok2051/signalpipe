"""SignalPipe FastAPI application."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from .api.routes_api import router as api_router
from .api.routes_web import router as web_router, templates
from .bootstrap import bootstrap
from .config import settings
from .db import init_db

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Seed the demo watchlist and (on an empty production database) kick off
    # one ingest pass in the background. Never blocks startup or health checks.
    bootstrap()
    yield


app = FastAPI(
    title=f"{settings.app_name} API",
    description="Buying-intent signals from official public data. 100% API-based, zero scraping.",
    version="0.1.0",
    docs_url="/api/docs",
    redoc_url=None,
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(api_router)
app.include_router(web_router)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok", "app": settings.app_name}


@app.exception_handler(404)
async def not_found(request: Request, exc):  # pragma: no cover - visual only
    if request.url.path.startswith("/api/"):
        return HTMLResponse('{"detail":"not found"}', status_code=404, media_type="application/json")
    return templates.TemplateResponse(
        request=request,
        name="404.html",
        context={"request": request, "settings": settings, "page": "404", "plans": [], "stats": {}, "year": 2026},
        status_code=404,
    )
