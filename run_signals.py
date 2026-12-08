#!/usr/bin/env python3
"""SignalPipe runner - one CLI for ingest, scheduling, export and serving.

Usage:
    python run_signals.py ingest            # one pass over all five sources
    python run_signals.py ingest --deliver  # one pass, then push to Slack/webhook
    python run_signals.py loop --interval 900 --deliver   # 24/7 worker
    python run_signals.py check             # live health check per source
    python run_signals.py seed              # create the demo watchlist
    python run_signals.py rescore           # recompute scores after an ICP change
    python run_signals.py export --format csv --out exports/signals.csv
    python run_signals.py stats
    python run_signals.py serve --port 8000
"""

from __future__ import annotations

import argparse
import json
import logging
import signal as signal_module
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.db import init_db, session_scope
from app.connectors import SOURCE_LABELS, build_default_connectors
from app.pipeline import Pipeline, rescore_all

log = logging.getLogger("signalpipe.cli")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _print_report(report, as_json: bool) -> None:
    if as_json:
        print(json.dumps(report.as_dict(), indent=2, default=str))
        return
    print("")
    print(f"  SignalPipe ingest - {report.mode}")
    print(f"  fetched {report.fetched} · new {report.new_signals} · duplicates {report.duplicates} · delivered {report.delivered}")
    print(f"  took {report.duration_ms} ms")
    for source, count in report.per_source.items():
        print(f"    {SOURCE_LABELS.get(source, source):<20} {count:>4} new")
    if report.errors:
        print("  warnings:")
        for error in report.errors:
            print(f"    ! {error}")
    if report.top:
        print("  top signals:")
        for item in report.top:
            print(f"    [{item['score']:>5}] {item['grade']:<2} {str(item['company'])[:34]:<34} {item['type']}")
    print("")


def cmd_ingest(args: argparse.Namespace) -> int:
    init_db()
    if args.days:
        days = args.days
    else:
        days = 3
    include = args.sources.split(",") if args.sources else None
    connectors = build_default_connectors(days=days, include=include)
    with session_scope() as session:
        report = Pipeline(session, connectors=connectors).run(deliver=args.deliver, min_score=args.min_score)
    _print_report(report, args.json)
    return 0 if not report.errors or report.new_signals else 1


def cmd_loop(args: argparse.Namespace) -> int:
    """Long-running worker: ingest, sleep, repeat. Ctrl-C or SIGTERM exits cleanly."""
    init_db()
    stopping = {"flag": False}

    def _stop(signum, _frame):
        log.info("received signal %s - finishing current cycle and exiting", signum)
        stopping["flag"] = True

    signal_module.signal(signal_module.SIGINT, _stop)
    signal_module.signal(signal_module.SIGTERM, _stop)

    log.info("worker started - interval %ss, deliver=%s", args.interval, args.deliver)
    cycles = 0
    while not stopping["flag"]:
        started = time.time()
        try:
            connectors = build_default_connectors(days=args.days)
            with session_scope() as session:
                report = Pipeline(session, connectors=connectors).run(deliver=args.deliver, min_score=args.min_score)
            cycles += 1
            log.info(
                "cycle %d: fetched=%d new=%d delivered=%d errors=%d",
                cycles,
                report.fetched,
                report.new_signals,
                report.delivered,
                len(report.errors),
            )
            if args.json:
                print(json.dumps(report.as_dict(), default=str), flush=True)
        except Exception as exc:  # noqa: BLE001 - a worker must never die
            log.exception("cycle failed: %s", exc)
        if args.max_cycles and cycles >= args.max_cycles:
            break
        remaining = args.interval - (time.time() - started)
        while remaining > 0 and not stopping["flag"]:
            time.sleep(min(5, remaining))
            remaining -= 5
    log.info("worker stopped after %d cycles", cycles)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Live health check: one small request per source, with latency."""
    init_db()
    print("")
    print("  SignalPipe source health check")
    print(f"  {'source':<20} {'status':<8} {'items':>6} {'ms':>7}  note")
    print("  " + "-" * 74)
    results = []
    connectors = build_default_connectors(days=2)
    for connector in connectors:
        label = SOURCE_LABELS.get(connector.name, connector.name)
        started = time.perf_counter()
        status, count, note = "ok", 0, ""
        try:
            items = connector.fetch()
            count = len(items)
            if count == 0:
                status, note = "empty", "reachable, no matching items in window"
        except Exception as exc:  # noqa: BLE001
            status, note = "fail", str(exc)[:70]
        elapsed = int((time.perf_counter() - started) * 1000)
        print(f"  {label:<20} {status:<8} {count:>6} {elapsed:>7}  {note}")
        results.append({"source": connector.name, "status": status, "items": count, "ms": elapsed, "note": note})
    print("")
    if args.json:
        print(json.dumps(results, indent=2))
    return 0 if all(r["status"] in {"ok", "empty"} for r in results) else 1


def cmd_export(args: argparse.Namespace) -> int:
    init_db()
    from app.export import export_signals

    out = Path(args.out) if args.out else settings.export_dir / f"signals-{datetime.now(timezone.utc):%Y%m%d-%H%M}.{args.format}"
    with session_scope() as session:
        path = export_signals(session, out, fmt=args.format, days=args.days, min_score=args.min_score, limit=args.limit)
    print(f"wrote {path} ({path.stat().st_size} bytes)")
    return 0


def cmd_rescore(args: argparse.Namespace) -> int:
    init_db()
    with session_scope() as session:
        count = rescore_all(session)
    print(f"rescored {count} signals against ICP '{settings.icp.get('name')}'")
    return 0


def cmd_seed(_args: argparse.Namespace) -> int:
    init_db()
    from app.seed import seed

    with session_scope() as session:
        result = seed(session)
    print(f"seed complete: {result}")
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    init_db()
    from sqlalchemy import func, select

    from app.models import DeliveryLog, RunLog, Signal, WatchlistItem

    with session_scope() as session:
        total = session.scalar(select(func.count(Signal.id))) or 0
        watch = session.scalar(select(func.count(WatchlistItem.id))) or 0
        runs = session.scalar(select(func.count(RunLog.id))) or 0
        delivered = session.scalar(select(func.count(DeliveryLog.id)).where(DeliveryLog.status == "sent")) or 0
        by_source = dict(session.execute(select(Signal.source, func.count(Signal.id)).group_by(Signal.source)).all())
        by_grade = dict(session.execute(select(Signal.grade, func.count(Signal.id)).group_by(Signal.grade)).all())
        last_run = session.scalars(select(RunLog).order_by(RunLog.started_at.desc()).limit(1)).first()
    print("")
    print(f"  signals      {total}")
    print(f"  watchlist    {watch}")
    print(f"  runs         {runs}")
    print(f"  deliveries   {delivered}")
    print(f"  by source    {by_source}")
    print(f"  by grade     {by_grade}")
    if last_run:
        print(f"  last run     {last_run.started_at:%Y-%m-%d %H:%M} UTC · {last_run.status} · {last_run.new_signals} new")
    print("")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    init_db()
    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload, log_level="info")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run_signals.py", description="SignalPipe CLI")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("-v", "--verbose", action="store_true")
    # --json / -v are accepted before or after the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)

    sub = parser.add_subparsers(dest="command", required=True)

    p_ingest = sub.add_parser("ingest", parents=[common], help="run one ingest pass")
    p_ingest.add_argument("--deliver", action="store_true", help="deliver new signals after ingest")
    p_ingest.add_argument("--days", type=int, default=3, help="lookback window in days")
    p_ingest.add_argument("--sources", default=None, help="comma separated: sec_edgar,usaspending,github,gdelt,federal_register")
    p_ingest.add_argument("--min-score", type=float, default=None, help="override delivery threshold")
    p_ingest.set_defaults(func=cmd_ingest)

    p_loop = sub.add_parser("loop", parents=[common], help="run forever on an interval (cron alternative)")
    p_loop.add_argument("--interval", type=int, default=900)
    p_loop.add_argument("--days", type=int, default=2)
    p_loop.add_argument("--deliver", action="store_true")
    p_loop.add_argument("--min-score", type=float, default=None)
    p_loop.add_argument("--max-cycles", type=int, default=0)
    p_loop.set_defaults(func=cmd_loop)

    p_check = sub.add_parser("check", parents=[common], help="live health check for every source")
    p_check.set_defaults(func=cmd_check)

    p_export = sub.add_parser("export", parents=[common], help="export signals to JSON or CSV")
    p_export.add_argument("--format", choices=["json", "csv"], default="json")
    p_export.add_argument("--out", default=None)
    p_export.add_argument("--days", type=int, default=30)
    p_export.add_argument("--min-score", type=float, default=0)
    p_export.add_argument("--limit", type=int, default=1000)
    p_export.set_defaults(func=cmd_export)

    p_rescore = sub.add_parser("rescore", parents=[common], help="recompute scores with the current ICP")
    p_rescore.set_defaults(func=cmd_rescore)

    p_seed = sub.add_parser("seed", parents=[common], help="create the demo watchlist")
    p_seed.set_defaults(func=cmd_seed)

    p_stats = sub.add_parser("stats", parents=[common], help="database summary")
    p_stats.set_defaults(func=cmd_stats)

    p_serve = sub.add_parser("serve", parents=[common], help="run the web app")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--reload", action="store_true")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
