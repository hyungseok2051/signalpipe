"""GitHub public events connector.

Uses the official REST API (`/orgs/{org}/events`), unauthenticated or with a
token. No scraping: public events only, 60 req/h unauthenticated / 5,000 with
a token, so we cap the number of orgs per run and aggregate one signal per org.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import settings
from .base import BaseConnector, ConnectorError, HttpClient, RawSignal

GITHUB_API = "https://api.github.com"

DEFAULT_ORGS = ["vercel", "supabase", "hashicorp", "databricks", "stripe", "cloudflare"]


class GitHubEventsConnector(BaseConnector):
    name = "github"
    label = "GitHub Public Events"
    official_url = "https://docs.github.com/en/rest/activity/events"

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        orgs: list[str] | None = None,
        repos: list[str] | None = None,
        days: int = 7,
        momentum_threshold: int = 20,
        max_orgs: int = 6,
        per_page: int = 100,
    ) -> None:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if settings.github_token:
            headers["Authorization"] = f"Bearer {settings.github_token}"
        super().__init__(client or HttpClient(user_agent="SignalPipe/1.0"))
        self.headers = headers
        self.orgs = (orgs or DEFAULT_ORGS)[:max_orgs]
        self.repos = repos or []
        self.days = days
        self.momentum_threshold = momentum_threshold
        self.per_page = per_page

    # -- fetch ---------------------------------------------------------
    def fetch(self) -> list[RawSignal]:
        signals: list[RawSignal] = []
        errors: list[str] = []
        for org in self.orgs:
            try:
                events = self.fetch_events(org=org)
            except ConnectorError as exc:
                errors.append(str(exc))
                continue
            signals.extend(self.events_to_signals(org, events))
        for repo in self.repos:
            try:
                events = self.fetch_events(repo=repo)
            except ConnectorError as exc:
                errors.append(str(exc))
                continue
            signals.extend(self.events_to_signals(repo, events, is_repo=True))
        if errors and not signals:
            raise ConnectorError(self.name, "; ".join(errors[:3]))
        return signals

    def fetch_events(self, org: str | None = None, repo: str | None = None) -> list[dict[str, Any]]:
        if repo:
            url = f"{GITHUB_API}/repos/{repo}/events"
        else:
            url = f"{GITHUB_API}/orgs/{org}/events"
        data = self.client.get_json(
            url,
            params={"per_page": self.per_page},
            headers=self.headers,
            source=self.name,
        )
        return data if isinstance(data, list) else []

    def events_to_signals(self, name: str, events: list[dict[str, Any]], is_repo: bool = False) -> list[RawSignal]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.days)
        counts: Counter[str] = Counter()
        releases: list[dict[str, Any]] = []
        latest: datetime | None = None

        for event in events:
            created = self.to_datetime(event.get("created_at"))
            if created < cutoff:
                continue
            counts[event.get("type", "Unknown")] += 1
            if latest is None or created > latest:
                latest = created
            if event.get("type") == "ReleaseEvent":
                releases.append(event)

        signals: list[RawSignal] = []
        display = name.split("/")[0] if is_repo else name
        html_url = f"https://github.com/{name}"

        for event in releases[:3]:
            payload = event.get("payload") or {}
            release = payload.get("release") or {}
            tag = release.get("tag_name") or release.get("name") or "a new release"
            created = self.to_datetime(event.get("created_at"))
            repo_name = (event.get("repo") or {}).get("name") or name
            signals.append(
                RawSignal(
                    source=self.name,
                    source_id=f"{name}:release:{release.get('id') or event.get('id')}",
                    signal_type="product_launch",
                    title=f"{repo_name} released {tag}"[:490],
                    published_at=created,
                    url=release.get("html_url") or f"{html_url}/releases",
                    summary=f"{repo_name} published release {tag}. Release events are the clearest public sign a team is shipping new surface area.",
                    company_name=display,
                    industry="Software",
                    facts={
                        "org": name,
                        "repo": repo_name,
                        "release": tag,
                        "release_url": release.get("html_url"),
                        "detail": f"release {tag}",
                    },
                    tags=["github", "release"],
                    raw={"id": event.get("id"), "type": event.get("type"), "repo": repo_name},
                )
            )

        pushes = counts.get("PushEvent", 0)
        if pushes >= self.momentum_threshold:
            day = (latest or datetime.now(timezone.utc)).date().isoformat()
            signals.append(
                RawSignal(
                    source=self.name,
                    source_id=f"{name}:momentum:{day}",
                    signal_type="dev_momentum",
                    title=f"{display} engineering activity: {pushes} pushes in {self.days} days"[:490],
                    published_at=latest or datetime.now(timezone.utc),
                    url=html_url,
                    summary=(
                        f"{name}: {pushes} pushes, {counts.get('PullRequestEvent', 0)} PR events, "
                        f"{counts.get('ReleaseEvent', 0)} releases, {counts.get('CreateEvent', 0)} repo/branch creations "
                        f"in the last {self.days} days. Accelerating engineering velocity is a tooling and platform buying signal."
                    ),
                    company_name=display,
                    industry="Software",
                    facts={
                        "org": name,
                        "pushes": pushes,
                        "pull_requests": counts.get("PullRequestEvent", 0),
                        "releases": counts.get("ReleaseEvent", 0),
                        "creates": counts.get("CreateEvent", 0),
                        "repo": name if is_repo else None,
                        "detail": f"{pushes} pushes in {self.days} days",
                    },
                    tags=["github", "momentum"],
                    raw={"counts": dict(counts), "latest": (latest.isoformat() if latest else None)},
                )
            )
        return signals

    def org_summary(self, org: str) -> dict[str, Any]:
        """Lightweight momentum read used by the dashboard."""
        events = self.fetch_events(org=org)
        counts: Counter[str] = Counter(e.get("type", "Unknown") for e in events)
        return {"org": org, "events": len(events), "counts": dict(counts)}
