"""Regression tests for the in-process collector and the health/diagnostic routes.

These never touch the network: a failing connector stack and a stubbed pipeline
prove that a failed pass is recorded, which is what made the production
``/api/health`` sit at ``last_run_at: null`` with no explanation.
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("SIGNALPIPE_ENV", "development")
os.environ.setdefault("SIGNALPIPE_DATABASE_URL", f"sqlite:///{tempfile.mkdtemp(prefix='signalpipe-test-')}/test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import collector  # noqa: E402
from app.db import init_db, session_scope  # noqa: E402
from app.main import app  # noqa: E402
from app.models import RunLog  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _database() -> None:
    init_db()


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


def test_health_reports_collector_block(client: TestClient) -> None:
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert "collector" in body
    assert "last_run_errors" in body
    assert isinstance(body["collector"], dict)


def test_ads_txt_is_served(client: TestClient) -> None:
    response = client.get("/ads.txt")
    assert response.status_code == 200
    assert "ads.txt" in response.text
    assert "google.com" not in response.text  # no publisher id set


def test_failed_pass_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.connectors as connectors

    def boom(**_kwargs):
        raise RuntimeError("connector stack unavailable")

    monkeypatch.setattr(connectors, "build_default_connectors", boom)

    summary = collector.run_pass(days=1, deliver=False)
    assert summary["status"] == "error"
    assert summary["errors"]

    with session_scope() as session:
        run = session.query(RunLog).order_by(RunLog.started_at.desc()).first()
        assert run is not None
        assert run.status == "error"
        assert "connector stack unavailable" in " ".join(run.errors)


def test_collector_state_survives_a_failed_pass() -> None:
    state = collector.collector_state()
    assert state["last_status"] == "error"
    assert state["last_errors"]
    assert state["passes"] >= 1


def test_ingest_signal_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """One broken record must not throw away the rest of the pass."""
    from datetime import datetime, timezone

    from app.connectors.base import BaseConnector, RawSignal
    from app.pipeline import Pipeline

    class Stub(BaseConnector):
        name = "stub"

        def fetch(self):
            return [
                RawSignal(
                    source="stub",
                    source_id="ok-1",
                    signal_type="funding_round",
                    title="Acme raises a Series B",
                    published_at=datetime.now(timezone.utc),
                    company_name="Acme Robotics",
                ),
                RawSignal(
                    source="stub",
                    source_id="bad-1",
                    signal_type="funding_round",
                    title="Broken record",
                    published_at=datetime.now(timezone.utc),
                ),
            ]

    original = Pipeline.ingest_signal

    def flaky(self, raw):
        if raw.source_id == "bad-1":
            raise ValueError("unparseable company")
        return original(self, raw)

    monkeypatch.setattr(Pipeline, "ingest_signal", flaky)

    with session_scope() as session:
        report = Pipeline(session, connectors=[Stub()], use_ticker_index=False).run()
        assert report.new_signals == 1
        assert any("bad-1" in error for error in report.errors)
