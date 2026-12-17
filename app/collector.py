"""In-process collector: keeps the internal ingest pipeline running on a schedule.

Render's free plan has no cron job and an ephemeral disk, so there is exactly one
process that can keep SignalPipe's own database fresh: the web process itself.
This module owns that job.

* ``run_pass()`` runs one ingest cycle and always leaves a ``RunLog`` row behind —
  including when the pass raises. A failed pass used to disappear with the
  rolled-back transaction, which made ``/api/health`` report ``last_run_at: null``
  forever and hid the reason.
* ``start_collector()`` starts one daemon thread that runs a pass at startup when
  the database has no fresh signals, then repeats every
  ``SIGNALPIPE_COLLECTOR_INTERVAL_MINUTES`` (default 60) while the process lives.
  A free instance that sleeps simply re-runs the pass when it wakes up.

Every observable detail is mirrored in ``collector_state()`` so ``/api/health``
can answer "is the internal collector alive, and what did it last say?".
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from .config import settings
from .db import session_scope
from .models import RunLog, Signal

log = logging.getLogger("signalpipe.collector")

_LOCK = threading.Lock()
_STATE: dict[str, object] = {
    "enabled": False,
    "thread": False,
    "passes": 0,
    "interval_minutes": None,
    "last_started_at": None,
    "last_finished_at": None,
    "last_status": None,
    "last_new_signals": None,
    "last_fetched": None,
    "last_duration_ms": None,
    "last_errors": [],
    "next_run_at": None,
}
_THREAD: threading.Thread | None = None
_STOP = threading.Event()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def enabled() -> bool:
    """Collector on by default in production, off in tests and local dev.

    ``SIGNALPIPE_AUTO_INGEST`` is the older one-shot flag and still opts in.
    """
    if _flag("SIGNALPIPE_COLLECTOR", settings.is_production):
        return True
    return _flag("SIGNALPIPE_AUTO_INGEST", False)


def interval_minutes() -> int:
    try:
        value = int(os.getenv("SIGNALPIPE_COLLECTOR_INTERVAL_MINUTES", "60"))
    except ValueError:
        value = 60
    return max(5, value)


def collector_state() -> dict[str, object]:
    with _LOCK:
        state = dict(_STATE)
    state["enabled"] = enabled()
    state["thread"] = bool(_THREAD and _THREAD.is_alive())
    return state


def _set(**kwargs: object) -> None:
    with _LOCK:
        _STATE.update(kwargs)


def signal_count() -> int:
    with session_scope() as session:
        return int(session.scalar(select(func.count(Signal.id))) or 0)


def last_success_at() -> datetime | None:
    """Finish time of the newest run that actually produced an ok/partial result."""
    with session_scope() as session:
        run = session.scalars(
            select(RunLog)
            .where(RunLog.status.in_(("ok", "partial")))
            .order_by(RunLog.started_at.desc())
            .limit(1)
        ).first()
        if run is None:
            return None
        return run.finished_at or run.started_at


def _record_failure(exc: BaseException, started_at: datetime) -> None:
    """Persist the failure in its own transaction so /api/health can show it."""
    message = f"{type(exc).__name__}: {exc}"[:2000]
    try:
        with session_scope() as session:
            session.add(
                RunLog(
                    mode="ingest",
                    status="error",
                    started_at=started_at,
                    finished_at=_now(),
                    per_source={},
                    errors=[message],
                )
            )
        log.warning("collector pass failed and was recorded: %s", message)
    except Exception as record_exc:  # noqa: BLE001 - health must survive a broken log
        log.warning("could not record collector failure: %s", record_exc)


def run_pass(*, days: int | None = None, deliver: bool | None = None) -> dict[str, object]:
    """One ingest cycle. Never raises: failures are logged and persisted."""
    from .connectors import build_default_connectors
    from .pipeline import Pipeline

    if days is None:
        try:
            days = int(os.getenv("SIGNALPIPE_AUTO_INGEST_DAYS", "7"))
        except ValueError:
            days = 7
    days = max(1, days)
    if deliver is None:
        deliver = bool(settings.slack_webhook_url or settings.generic_webhook_url)

    started = _now()
    clock = time.perf_counter()
    _set(last_started_at=_iso(started), next_run_at=None)

    try:
        connectors = build_default_connectors(days=days)
        with session_scope() as session:
            report = Pipeline(session, connectors=connectors).run(deliver=deliver)
        summary: dict[str, object] = {
            "status": "ok" if not report.errors else ("partial" if report.new_signals else "failed"),
            "fetched": report.fetched,
            "new_signals": report.new_signals,
            "errors": list(report.errors),
            "per_source": dict(report.per_source),
            "duration_ms": report.duration_ms,
        }
        log.info(
            "collector pass: fetched=%d new=%d errors=%d in %dms",
            report.fetched,
            report.new_signals,
            len(report.errors),
            report.duration_ms,
        )
    except Exception as exc:  # noqa: BLE001 - the collector must survive anything
        log.exception("collector pass raised")
        _record_failure(exc, started)
        summary = {
            "status": "error",
            "fetched": 0,
            "new_signals": 0,
            "errors": [f"{type(exc).__name__}: {exc}"],
            "per_source": {},
            "duration_ms": int((time.perf_counter() - clock) * 1000),
        }

    try:
        total = signal_count()
    except Exception:  # noqa: BLE001
        total = None

    finished = _now()
    passes = int(_STATE.get("passes") or 0) + 1
    _set(
        passes=passes,
        last_finished_at=_iso(finished),
        last_status=summary["status"],
        last_new_signals=summary["new_signals"],
        last_fetched=summary["fetched"],
        last_duration_ms=summary["duration_ms"],
        last_errors=list(summary["errors"])[:5],
        next_run_at=_iso(finished + timedelta(minutes=interval_minutes())),
    )
    summary["signals_total"] = total
    return summary


def _needs_pass() -> bool:
    """Run at startup unless the database already holds a recent successful pass."""
    try:
        if signal_count() == 0:
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning("collector could not count signals: %s", exc)
        return True
    try:
        last = last_success_at()
    except Exception:  # noqa: BLE001
        return True
    if last is None:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return _now() - last > timedelta(minutes=interval_minutes())


def _loop(seconds: int) -> None:
    delay = 0.0
    try:
        delay = float(os.getenv("SIGNALPIPE_COLLECTOR_START_DELAY", "2") or 0)
    except ValueError:
        delay = 2.0
    if _STOP.wait(max(0.0, min(delay, 30.0))):
        return
    try:
        if _needs_pass():
            run_pass()
        while not _STOP.is_set():
            _set(next_run_at=_iso(_now() + timedelta(seconds=seconds)))
            if _STOP.wait(seconds):
                return
            run_pass()
    except Exception:  # noqa: BLE001 - a dead collector thread must at least be logged
        log.exception("collector thread stopped unexpectedly")
        _set(thread=False, last_status="error", last_errors=["collector thread crashed"])


def start_collector() -> bool:
    """Start the single collector thread. Safe to call more than once."""
    global _THREAD
    if not enabled():
        _set(enabled=False)
        return False
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        seconds = interval_minutes() * 60
        _STOP.clear()
        _STATE["enabled"] = True
        _STATE["interval_minutes"] = interval_minutes()
        _THREAD = threading.Thread(target=_loop, args=(seconds,), name="signalpipe-collector", daemon=True)
        _THREAD.start()
    log.info("collector started (interval=%d min)", interval_minutes())
    return True


def stop_collector() -> None:  # pragma: no cover - used by tests and shut-down hooks
    _STOP.set()
