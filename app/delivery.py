"""Automated delivery: Slack Incoming Webhook, generic HMAC webhook, file export.

Channels can live in the database (DeliveryChannel) or come from env vars
(SIGNALPIPE_SLACK_WEBHOOK_URL / SIGNALPIPE_GENERIC_WEBHOOK_URL), so a customer
can go live with zero code.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .connectors.base import HttpClient, ConnectorError
from .models import DeliveryChannel, DeliveryLog, Signal
from .scoring import signal_label

log = logging.getLogger("signalpipe.delivery")

SLACK_MAX_TEXT = 2900


def _fmt_money(value: float | None) -> str:
    if not value:
        return ""
    if value >= 1e9:
        return f"${value / 1e9:.1f}B"
    if value >= 1e6:
        return f"${value / 1e6:.1f}M"
    return f"${value:,.0f}"


def signal_payload(signal: Signal) -> dict[str, Any]:
    """Compact JSON representation used by webhooks and exports."""
    return {
        "id": signal.id,
        "source": signal.source,
        "signal_type": signal.signal_type,
        "signal_label": signal_label(signal.signal_type),
        "company": signal.company_name_raw,
        "ticker": signal.company.ticker if signal.company else None,
        "industry": signal.industry,
        "title": signal.title,
        "summary": signal.summary,
        "url": signal.url,
        "published_at": signal.published_at.isoformat() if signal.published_at else None,
        "score": signal.score,
        "grade": signal.grade,
        "value_usd": signal.value_usd,
        "why_now": signal.why_now,
        "facts": signal.facts or {},
    }


def slack_message(signals: Sequence[Signal], *, title: str | None = None) -> dict[str, Any]:
    """Build a Slack 'blocks' payload for a digest of signals."""
    count = len(signals)
    header = title or f"SignalPipe - {count} new buying signal{'s' if count != 1 else ''}"
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": header[:150], "emoji": True}},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"<{settings.base_url}|SignalPipe> · {datetime.now(timezone.utc).strftime('%b %d, %H:%M UTC')}"}],
        },
        {"type": "divider"},
    ]
    for signal in signals[:10]:
        value = _fmt_money(signal.value_usd)
        meta = f"*{signal.grade} · {signal.score:.0f}/100* · {signal_label(signal.signal_type)}"
        if value:
            meta += f" · {value}"
        name = signal.company_name_raw or "Untracked account"
        linked_title = f"<{signal.url}|{signal.title}>" if signal.url else signal.title
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*{name}* - {linked_title}"[:SLACK_MAX_TEXT]},
            }
        )
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": meta}]})
        if signal.why_now:
            angle = _brief_snippet(signal.why_now)
            if angle:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"> {angle}"}})
        blocks.append({"type": "divider"})

    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"<{settings.base_url}/dashboard|Open dashboard> · <{settings.base_url}/pricing|Manage plan>",
                }
            ],
        }
    )
    fallback = header + " | " + "; ".join(f"{s.company_name_raw}: {s.title[:60]}" for s in signals[:3])
    return {"text": fallback[:300], "blocks": blocks}


def _brief_snippet(brief: str) -> str:
    """Pull the suggested angle line out of the why-now brief."""
    lines = brief.splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith("**Suggested angle**"):
            for candidate in lines[index + 1 : index + 4]:
                if candidate.startswith("- "):
                    return candidate[2:].strip()[:500]
    return ""


def sign_payload(body: bytes, secret: str, timestamp: int | None = None) -> tuple[str, str]:
    ts = str(timestamp or int(time.time()))
    signature = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return ts, f"sha256={signature}"


def build_webhook_payload(signals: Sequence[Signal]) -> dict[str, Any]:
    return {
        "event": "signal.digest",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(signals),
        "signals": [signal_payload(s) for s in signals],
    }


def send_slack(
    webhook_url: str,
    signals: Sequence[Signal],
    *,
    client: HttpClient | None = None,
    digest_title: str | None = None,
) -> tuple[bool, int, str | None]:
    client = client or HttpClient(user_agent="SignalPipe/1.0")
    payload = slack_message(signals, title=digest_title)
    try:
        response = client.request("POST", webhook_url, json_body=payload, source="slack")
    except ConnectorError as exc:
        return False, exc.status or 0, str(exc)
    text = (response.text or "").strip()
    ok = response.status_code == 200 and text.lower() in {"", "ok"}
    return ok, response.status_code, None if ok else text[:300]


def send_webhook(
    webhook_url: str,
    signals: Sequence[Signal],
    *,
    secret: str | None = None,
    client: HttpClient | None = None,
) -> tuple[bool, int, str | None]:
    client = client or HttpClient(user_agent="SignalPipe/1.0")
    payload = build_webhook_payload(signals)
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if secret:
        ts, signature = sign_payload(body, secret)
        headers["X-SignalPipe-Signature"] = signature
        headers["X-SignalPipe-Timestamp"] = ts
    try:
        response = client.request(
            "POST", webhook_url, content=body, headers=headers, source="webhook"
        )
    except ConnectorError as exc:
        return False, exc.status or 0, str(exc)
    ok = 200 <= response.status_code < 300
    return ok, response.status_code, None if ok else (response.text or "")[:300]


def load_channels(session: Session) -> list[DeliveryChannel]:
    channels = list(session.scalars(select(DeliveryChannel).where(DeliveryChannel.enabled.is_(True))).all())
    if channels:
        return channels
    # Fall back to environment configuration.
    if settings.slack_webhook_url:
        channels.append(
            DeliveryChannel(
                name="env-slack",
                kind="slack",
                url=settings.slack_webhook_url,
                min_score=settings.delivery_min_score,
                signal_types=[],
                enabled=True,
            )
        )
    if settings.generic_webhook_url:
        channels.append(
            DeliveryChannel(
                name="env-webhook",
                kind="webhook",
                url=settings.generic_webhook_url,
                secret=settings.webhook_secret,
                min_score=settings.delivery_min_score,
                signal_types=[],
                enabled=True,
            )
        )
    return channels


def deliver_signals(
    session: Session,
    signals: Iterable[Signal],
    *,
    min_score: float | None = None,
    channels: Sequence[DeliveryChannel] | None = None,
    client: HttpClient | None = None,
) -> int:
    """Deliver eligible signals; returns the number of successful sends."""
    threshold = settings.delivery_min_score if min_score is None else min_score
    eligible = [s for s in signals if (s.score or 0) >= threshold]
    if not eligible:
        return 0
    channels = list(channels) if channels is not None else load_channels(session)
    if not channels:
        log.info("no delivery channels configured; %d signals kept in the dashboard", len(eligible))
        return 0

    successful = 0
    for channel in channels:
        batch = [
            s
            for s in eligible
            if (s.score or 0) >= (channel.min_score or 0)
            and (not channel.signal_types or s.signal_type in channel.signal_types)
        ]
        batch = sorted(batch, key=lambda s: -(s.score or 0))[: settings.digest_max_signals]
        if not batch:
            continue
        if channel.kind == "slack":
            ok, status, error = send_slack(channel.url, batch, client=client)
        else:
            ok, status, error = send_webhook(channel.url, batch, secret=channel.secret, client=client)
        for signal in batch:
            session.add(
                DeliveryLog(
                    signal_id=signal.id,
                    channel_id=channel.id if channel.id else None,
                    channel_name=channel.name,
                    status="sent" if ok else "failed",
                    http_status=status,
                    error=error,
                )
            )
            if ok:
                signal.delivered = True
        if ok:
            successful += len(batch)
        else:
            log.warning("delivery failed for %s: %s", channel.name, error)
    session.flush()
    return successful
