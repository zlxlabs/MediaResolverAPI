"""Resolve producer, on-disk usage logs, and dashboard consumer regressions."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.api import resolve as resolve_api
from app.core import database
from app.core.config import settings
from app.main import app
from app.models.usage_log import UsageLog
from app.services.providers.base import TerminalError, VideoNotFoundError
from app.services.video_resolver import VideoResolver


@pytest.fixture
def log_engine(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'usage.db'}")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    yield engine
    engine.dispose()


def _health(client):
    response = client.get("/api/dashboard/stats/provider-health")
    assert response.status_code == 200
    return {row["provider"]: row for row in response.json()}


@pytest.mark.parametrize("scenario", ["failed", "fallback", "terminal", "no-provider"])
def test_resolve_attempts_round_trip(log_engine, monkeypatch, scenario):
    resolver = VideoResolver()
    tikhub, cobalt = resolver.tikhub_provider, resolver.cobalt_provider
    tikhub_fetch = AsyncMock(side_effect=(
        TerminalError("private video") if scenario == "terminal"
        else VideoNotFoundError("not found")
    ))
    cobalt_fetch = AsyncMock(return_value={
        "status": "redirect", "url": "https://cdn.example.test/video.mp4",
    })
    monkeypatch.setattr(tikhub, "fetch_video_info", tikhub_fetch)
    monkeypatch.setattr(cobalt, "fetch_video_info", cobalt_fetch)
    monkeypatch.setattr(resolve_api, "get_video_resolver", lambda: resolver)
    chain = [] if scenario == "no-provider" else [tikhub]
    if scenario in {"fallback", "terminal"}:
        chain.append(cobalt)
    resolver.provider_chains["tiktok"] = chain

    monkeypatch.setattr(settings, "API_KEY", "test-key-123")
    request = {"url": "https://www.tiktok.com/@test/video/1234567890", "translate": False}
    ok = scenario == "fallback"
    terminal = scenario == "terminal"
    tried = scenario != "no-provider"
    with TestClient(app, headers={"X-API-Key": settings.API_KEY}) as client:
        response = client.post("/api/resolve", json=request)
        assert response.status_code == 200
        assert response.json()["success"] is ok
        assert tikhub_fetch.await_count == int(tried)
        assert cobalt_fetch.await_count == int(ok)

        with log_engine.connect() as connection:
            row = connection.exec_driver_sql(
                "SELECT attempts, provider, success, duration_ms FROM api_usage_log"
            ).one()
            if tried:
                expected = [["tikhub", terminal]]
                if ok:
                    expected.append(["cobalt", True])
                assert json.loads(row.attempts) == expected
            else:
                assert row.attempts is None
            assert row.provider == ("cobalt" if ok else None)
            assert row.success == int(ok)
            if ok:
                cached = connection.exec_driver_sql("SELECT video_data FROM video_cache").scalar_one()
                assert "provider_attempts" not in json.loads(cached)

        if ok:
            cached_response = client.post("/api/resolve", json=request)
            assert cached_response.status_code == 200
            assert cached_response.json()["success"] is True
            assert cobalt_fetch.await_count == tikhub_fetch.await_count == 1
            with log_engine.connect() as connection:
                hit = connection.exec_driver_sql(
                    "SELECT cache_hit, attempts FROM api_usage_log WHERE cache_hit = 1"
                ).one()
                assert tuple(hit) == (1, None)

        health = _health(client)
        assert health["tikhub"]["status"] == (
            "healthy" if terminal else "down" if tried else "unknown"
        )
        assert health["tikhub"]["total_calls"] == int(tried)
        assert health["tikhub"]["failed_calls"] == int(tried and not terminal)
        assert health["tikhub"]["avg_duration_ms"] is None
        assert health["cobalt"]["total_calls"] == health["cobalt"]["successful_calls"] == int(ok)
        assert health["cobalt"]["avg_duration_ms"] == (float(row.duration_ms) if ok and row.duration_ms else None)
        overview_response = client.get("/api/dashboard/stats/overview")
        assert overview_response.status_code == 200
        overview = overview_response.json()
        assert overview["total_requests"] == (2 if ok else 1)
        assert overview["failed_requests"] == int(not ok)
        assert overview["provider_distribution"] == ({"cobalt": 1} if ok else {})


def test_health_aggregates_mixed_rows_with_one_query(log_engine, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "test-key-123")
    with TestClient(app, headers={"X-API-Key": settings.API_KEY}) as client:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with database.session_scope() as db:
            db.add_all([
                UsageLog(provider="justoneapi", success=False, duration_ms=10, created_at=now),
                UsageLog(provider="justoneapi", success=True, duration_ms=30, created_at=now,
                         attempts='[["ytdlp", false], ["justoneapi", true], ["new_source", true]]'),
                UsageLog(provider="cache_only", cache_hit=True, duration_ms=99, created_at=now),
                UsageLog(provider="justoneapi", cache_hit=True, duration_ms=999, created_at=now),
                UsageLog(provider="too_old", created_at=now - timedelta(minutes=61)),
            ])

        selects = []

        @event.listens_for(log_engine, "before_cursor_execute")
        def count_selects(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        health = _health(client)
        assert len(selects) == 1
    assert list(health) == ["cache_only", "cobalt", "justoneapi", "new_source", "tikhub", "ytdlp"]
    assert health["justoneapi"] == {
        "provider": "justoneapi", "total_calls": 2, "successful_calls": 1,
        "failed_calls": 1, "success_rate": 50.0, "avg_duration_ms": 20.0,
        "status": "degraded",
    }
    assert health["ytdlp"]["failed_calls"] == 1
    assert health["new_source"]["successful_calls"] == 1
    assert health["cache_only"]["total_calls"] == 0
    assert health["cache_only"]["status"] == "unknown"
    assert health["cache_only"]["avg_duration_ms"] is None


@pytest.mark.parametrize("bad_attempts", ["{", '[["phantom", true], ["cobalt", 1]]'])
def test_invalid_attempts_warn_and_use_legacy_fields(authed_client, db, bad_attempts):
    row = UsageLog(provider="cobalt", success=False, attempts=bad_attempts)
    db.add(row)
    db.commit()
    messages = []
    sink = logger.add(messages.append, level="WARNING")
    try:
        health = _health(authed_client)
    finally:
        logger.remove(sink)
    assert "phantom" not in health
    assert health["cobalt"]["failed_calls"] == 1
    assert any(f"Invalid provider attempts in api_usage_log id={row.id}:" in m for m in messages)


def test_init_db_upgrades_old_usage_table_idempotently(log_engine):
    with log_engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE api_usage_log (
                id INTEGER PRIMARY KEY, platform VARCHAR(20), video_id VARCHAR(100),
                provider VARCHAR(20), cache_hit BOOLEAN, success BOOLEAN,
                error_msg VARCHAR(500), duration_ms INTEGER,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.exec_driver_sql("INSERT INTO api_usage_log (provider) VALUES ('legacy')")
        assert "attempts" not in {
            row.name for row in connection.exec_driver_sql("PRAGMA table_info(api_usage_log)")
        }

    database.init_db()
    database.init_db()
    with log_engine.begin() as connection:
        # A rolled-back app still inserts only the columns it knows about.
        connection.exec_driver_sql("INSERT INTO api_usage_log (provider) VALUES ('old_writer')")
    with database.session_scope() as db:
        db.add(UsageLog(provider="cobalt", attempts='[["cobalt", true]]'))
    with database.session_scope() as db:
        rows = db.query(UsageLog).order_by(UsageLog.id).all()
        assert [(row.provider, row.attempts) for row in rows] == [
            ("legacy", None), ("old_writer", None), ("cobalt", '[["cobalt", true]]'),
        ]
