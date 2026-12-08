"""Connector base: HTTP client with timeouts, retries, throttling and cache.

All connectors speak to official, public, documented APIs only. No scraping,
no headless browsers, no HTML parsing of private data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

from ..config import settings

log = logging.getLogger("signalpipe.connectors")


class ConnectorError(RuntimeError):
    """Raised when a connector cannot produce data after retries."""

    def __init__(self, source: str, message: str, status: int | None = None) -> None:
        super().__init__(f"[{source}] {message}")
        self.source = source
        self.status = status


@dataclass
class RawSignal:
    """Normalized envelope every connector returns."""

    source: str
    source_id: str
    signal_type: str
    title: str
    published_at: datetime
    url: str | None = None
    summary: str | None = None
    company_name: str | None = None
    cik: str | None = None
    ticker: str | None = None
    industry: str | None = None
    value_usd: float | None = None
    facts: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        base = f"{self.source}|{self.source_id}"
        return hashlib.sha256(base.encode("utf-8")).hexdigest()


class TTLCache:
    """Tiny thread-safe TTL cache (protects free tools from API rate limits)."""

    def __init__(self, ttl_seconds: int = 300, max_items: int = 256) -> None:
        self.ttl = ttl_seconds
        self.max_items = max_items
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            hit = self._store.get(key)
            if not hit:
                return None
            expires, value = hit
            if expires < time.time():
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if len(self._store) >= self.max_items:
                oldest = min(self._store.items(), key=lambda kv: kv[1][0])[0]
                self._store.pop(oldest, None)
            self._store[key] = (time.time() + self.ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


class HttpClient:
    """httpx wrapper: bounded timeout, retries with backoff, per-host throttle."""

    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(
        self,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        backoff: float | None = None,
        user_agent: str | None = None,
        min_interval: float = 0.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.timeout = timeout if timeout is not None else settings.http_timeout
        self.retries = retries if retries is not None else settings.http_retries
        self.backoff = backoff if backoff is not None else settings.http_backoff
        self.user_agent = user_agent or f"SignalPipe/1.0 ({settings.sec_user_agent})"
        self.min_interval = min_interval
        self._last_call = 0.0
        self._lock = threading.Lock()
        self.sleep = sleep
        self._transport = transport

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            elapsed = time.time() - self._last_call
            wait = self.min_interval - elapsed
            if wait > 0:
                self.sleep(wait)
            self._last_call = time.time()

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        source: str = "http",
    ) -> httpx.Response:
        merged = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/plain, */*",
        }
        if headers:
            merged.update(headers)

        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                with httpx.Client(timeout=self.timeout, follow_redirects=True, transport=self._transport) as client:
                    response = client.request(method, url, params=params, json=json_body, content=content, headers=merged)
                if response.status_code in self.RETRY_STATUS and attempt < self.retries:
                    retry_after = response.headers.get("Retry-After")
                    delay = self.backoff ** (attempt + 1)
                    if retry_after:
                        try:
                            delay = max(delay, float(retry_after))
                        except ValueError:
                            pass
                    log.warning("%s %s -> HTTP %s, retrying in %.1fs", source, url, response.status_code, delay)
                    self.sleep(min(delay, 20))
                    last_error = ConnectorError(source, f"HTTP {response.status_code}", response.status_code)
                    continue
                if response.status_code >= 400:
                    snippet = (response.text or "").strip()[:160]
                    detail = f"{response.status_code} for {url}" + (f": {snippet}" if snippet else "")
                    raise ConnectorError(source, f"HTTP {detail}", response.status_code)
                return response
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self.retries:
                    delay = self.backoff ** (attempt + 1)
                    log.warning("%s %s -> %s, retrying in %.1fs", source, url, exc.__class__.__name__, delay)
                    self.sleep(min(delay, 20))
                    continue
                raise ConnectorError(source, f"network error: {exc}") from exc
        raise ConnectorError(source, f"request failed: {last_error}")

    def get_json(self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, source: str = "http") -> Any:
        response = self.request("GET", url, params=params, headers=headers, source=source)
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise ConnectorError(source, f"invalid JSON from {url}") from exc

    def post_json(self, url: str, *, json_body: dict[str, Any], headers: dict[str, str] | None = None, source: str = "http") -> Any:
        response = self.request("POST", url, json_body=json_body, headers=headers, source=source)
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise ConnectorError(source, f"invalid JSON from {url}") from exc


class BaseConnector:
    """Common contract for every signal source."""

    name = "base"
    label = "Base"
    official_url = ""

    def __init__(self, client: HttpClient | None = None) -> None:
        self.client = client or HttpClient()

    def fetch(self) -> list[RawSignal]:  # pragma: no cover - interface
        raise NotImplementedError

    @staticmethod
    def to_datetime(value: str | None) -> datetime:
        """Parse the common ISO-ish date formats the public APIs return."""
        if not value:
            return datetime.now(timezone.utc)
        text = value.strip()
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        if text.endswith("Z"):
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                pass
        return datetime.now(timezone.utc)

    def health(self) -> dict[str, Any]:
        return {"source": self.name, "label": self.label, "official_url": self.official_url}
