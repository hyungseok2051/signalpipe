"""Central configuration for SignalPipe.

Everything is driven by environment variables so the same code runs locally,
in Docker, on Render, or in a cron worker. No secrets are stored in the repo.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent


def _env(name: str, default: str | None = None) -> str | None:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def _json(name: str, default: dict[str, Any]) -> dict[str, Any]:
    raw = _env(name)
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else default
    except json.JSONDecodeError:
        return default


# --- Default Ideal Customer Profile -----------------------------------------
# The persona SignalPipe sells to is configurable: a customer replaces this
# profile with their own industries/sizes and signal weights.
DEFAULT_ICP: dict[str, Any] = {
    "name": "US Mid-Market B2B (Tech & Industrial)",
    "industries": [
        "Software",
        "Information Technology",
        "Manufacturing",
        "Professional Services",
        "Healthcare",
        "Financial Services",
        "Logistics",
    ],
    "employee_bands": ["51-200", "201-1000", "1001-5000"],
    "geographies": ["US", "CA"],
    "signal_weights": {
        "ma_acquisition": 1.0,
        "ipo_filing": 0.95,
        "funding_round": 0.92,
        "federal_award": 0.85,
        "material_agreement": 0.78,
        "exec_change": 0.72,
        "expansion": 0.70,
        "partnership": 0.62,
        "federal_regulation": 0.60,
        "product_launch": 0.55,
        "dev_momentum": 0.50,
        "earnings": 0.42,
        "layoffs": 0.40,
        "other_event": 0.30,
    },
    "watch_keywords": [
        "artificial intelligence",
        "cloud migration",
        "acquisition",
        "expansion",
        "data platform",
    ],
}


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings resolved from the environment."""

    app_name: str = field(default_factory=lambda: _env("SIGNALPIPE_APP_NAME", "SignalPipe") or "SignalPipe")
    base_url: str = field(default_factory=lambda: (_env("SIGNALPIPE_BASE_URL", "http://localhost:8000") or "").rstrip("/"))
    environment: str = field(default_factory=lambda: _env("SIGNALPIPE_ENV", "development") or "development")
    database_url: str = field(
        default_factory=lambda: _env("SIGNALPIPE_DATABASE_URL", f"sqlite:///{BASE_DIR / 'signalpipe.db'}") or ""
    )

    # Polite, identifiable user agents are mandatory for SEC EDGAR and good
    # practice everywhere else.
    sec_user_agent: str = field(
        default_factory=lambda: _env("SIGNALPIPE_SEC_USER_AGENT", "SignalPipe Research signalpipe@example.com") or ""
    )
    github_token: str | None = field(default_factory=lambda: _env("SIGNALPIPE_GITHUB_TOKEN"))
    http_timeout: float = field(default_factory=lambda: _float("SIGNALPIPE_HTTP_TIMEOUT", 10.0))
    http_retries: int = field(default_factory=lambda: _int("SIGNALPIPE_HTTP_RETRIES", 3))
    http_backoff: float = field(default_factory=lambda: _float("SIGNALPIPE_HTTP_BACKOFF", 1.5))
    gdelt_min_interval: float = field(default_factory=lambda: _float("SIGNALPIPE_GDELT_MIN_INTERVAL", 6.0))
    cache_ttl_seconds: int = field(default_factory=lambda: _int("SIGNALPIPE_CACHE_TTL", 300))

    # Delivery
    slack_webhook_url: str | None = field(default_factory=lambda: _env("SIGNALPIPE_SLACK_WEBHOOK_URL"))
    generic_webhook_url: str | None = field(default_factory=lambda: _env("SIGNALPIPE_GENERIC_WEBHOOK_URL"))
    webhook_secret: str | None = field(default_factory=lambda: _env("SIGNALPIPE_WEBHOOK_SECRET"))
    delivery_min_score: float = field(default_factory=lambda: _float("SIGNALPIPE_DELIVERY_MIN_SCORE", 60.0))
    digest_max_signals: int = field(default_factory=lambda: _int("SIGNALPIPE_DIGEST_MAX_SIGNALS", 10))

    # Polar.sh checkout placeholders (replace with live links before launch)
    polar_launch_url: str = field(
        default_factory=lambda: _env("SIGNALPIPE_POLAR_LAUNCH_URL", "https://polar.sh/signalpipe/checkout?plan=launch") or ""
    )
    polar_growth_url: str = field(
        default_factory=lambda: _env("SIGNALPIPE_POLAR_GROWTH_URL", "https://polar.sh/signalpipe/checkout?plan=growth") or ""
    )
    polar_scale_url: str = field(
        default_factory=lambda: _env("SIGNALPIPE_POLAR_SCALE_URL", "https://polar.sh/signalpipe/checkout?plan=scale") or ""
    )

    icp: dict[str, Any] = field(default_factory=lambda: _json("SIGNALPIPE_ICP", DEFAULT_ICP))
    api_key: str | None = field(default_factory=lambda: _env("SIGNALPIPE_API_KEY"))
    dashboard_token: str | None = field(default_factory=lambda: _env("SIGNALPIPE_DASHBOARD_TOKEN"))
    export_dir: Path = field(default_factory=lambda: Path(_env("SIGNALPIPE_EXPORT_DIR", str(BASE_DIR / "exports")) or "exports"))

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}


settings = Settings()
