"""provider-health 基于 ProviderAttempt 表的真实统计（#100 B6b-narrow）。"""

from datetime import datetime, timedelta
from io import StringIO

import pytest
from loguru import logger

import app.api.resolve as resolve_mod
from app.core import database
from app.core.database import ProviderAttempt
from app.models.usage_log import UsageLog
from app.services.cache import CacheService
from app.services.platforms.base import VideoInfo
from app.services.providers.base import DouyinTerminalError, ProviderError
from app.services.video_resolver import (
    VideoResolver,
    VideoResolverError,
    get_unpersisted_attempt_counts,
    record_provider_attempt,
    reset_unpersisted_attempts,
)


@pytest.fixture(autouse=True)
def _clean_unpersisted_buffer():
    """每个用例前后清空写失败缓冲，防止用例间串扰。"""
    reset_unpersisted_attempts()
    yield
    reset_unpersisted_attempts()

TIKTOK_URL = "https://www.tiktok.com/@user/video/1234567890"


class FakeProvider:
    def __init__(self, name, exc=None):
        self.provider_name = name
        self.exc = exc
        self.called = False

    async def fetch_video_info(self, platform, video_id, original_url, **kwargs):
        self.called = True
        if self.exc:
            raise self.exc
        return {"ok": True}


def _video_info(provider="cobalt"):
    return VideoInfo(
        video_id="1234567890", platform="tiktok", title="t", description="d",
        author_name="a", author_id="a", video_url="http://x.mp4",
        width=1, height=1, provider=provider,
    )


def _fresh(db):
    db.expire_all()
    return db


def _resolver_with_chain(monkeypatch, chain):
    resolver = VideoResolver()
    resolver.provider_chains["tiktok"] = chain
    monkeypatch.setattr(
        resolver, "_adapt_data", lambda **kw: _video_info(kw.get("provider_name"))
    )
    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: resolver)
    return resolver


async def test_all_failed_and_terminal_errors_carry_last_provider(db):
    resolver = VideoResolver()
    resolver.provider_chains["tiktok"] = [
        FakeProvider("tikhub", ProviderError("boom")),
        FakeProvider("cobalt", ProviderError("boom2")),
    ]
    with pytest.raises(VideoResolverError) as exc_info:
        await resolver.resolve("tiktok", "id", "https://u")
    assert exc_info.value.last_provider == "cobalt"

    _fresh(db)
    attempts = sorted(
        (a.provider, a.success) for a in db.query(ProviderAttempt).all()
    )
    assert attempts == [("cobalt", False), ("tikhub", False)]

    resolver2 = VideoResolver()
    resolver2.provider_chains["douyin"] = [
        FakeProvider("tikhub", DouyinTerminalError("private")),
        FakeProvider("cobalt"),
    ]
    with pytest.raises(VideoResolverError) as exc_info2:
        await resolver2.resolve("douyin", "id", "https://u")
    assert exc_info2.value.last_provider == "tikhub"


def test_tikhub_failure_records_attempt_usage_log_and_health_down(
    authed_client, db, monkeypatch
):
    _resolver_with_chain(monkeypatch, [FakeProvider("tikhub", ProviderError("down"))])

    resp = authed_client.post(
        "/api/resolve", json={"url": TIKTOK_URL, "translate": False}
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is False

    _fresh(db)
    log = db.query(UsageLog).one()
    assert log.success is False
    assert log.provider == "tikhub"
    assert attempt_rows(db) == [("tikhub", False)]

    health = authed_client.get("/api/dashboard/stats/provider-health").json()
    tikhub = next(p for p in health if p["provider"] == "tikhub")
    assert tikhub["total_calls"] == 1
    assert tikhub["successful_calls"] == 0
    assert tikhub["status"] == "down"


def attempt_rows(db):
    _fresh(db)
    return sorted((a.provider, a.success) for a in db.query(ProviderAttempt).all())


def test_tikhub_fail_cobalt_success_two_attempts_one_usage_log(
    authed_client, db, monkeypatch
):
    _resolver_with_chain(
        monkeypatch,
        [FakeProvider("tikhub", ProviderError("down")), FakeProvider("cobalt")],
    )

    resp = authed_client.post(
        "/api/resolve", json={"url": TIKTOK_URL, "translate": False}
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    assert attempt_rows(db) == [("cobalt", True), ("tikhub", False)]

    _fresh(db)
    assert db.query(UsageLog).count() == 1
    overview = authed_client.get("/api/dashboard/stats/overview?period=7d").json()
    assert overview["total_requests"] == 1


def test_attempts_persist_and_24h_cleanup_commits_without_expired_cache(db):
    record_provider_attempt("ytdlp", True)
    verify = database.SessionLocal()
    try:
        assert [(a.provider, a.success) for a in verify.query(ProviderAttempt).all()] == [
            ("ytdlp", True)
        ]
    finally:
        verify.close()

    db.add_all(
        [
            ProviderAttempt(
                provider="tikhub", success=False,
                created_at=datetime.utcnow() - timedelta(hours=25),
            ),
            ProviderAttempt(
                provider="cobalt", success=True,
                created_at=datetime.utcnow() - timedelta(minutes=30),
            ),
        ]
    )
    db.commit()

    cleared = CacheService(db).clear_expired_cache()
    assert cleared == 0  # 无过期缓存时仅清理 attempts

    db.rollback()  # cleanup 已 commit 则 rollback 后仍不得恢复已删行
    remaining = sorted(a.provider for a in _fresh(db).query(ProviderAttempt).all())
    assert remaining == ["cobalt", "ytdlp"]  # 25h 前已删、30min 内未误删


def test_provider_health_includes_justoneapi_and_ytdlp(authed_client):
    resp = authed_client.get("/api/dashboard/stats/provider-health")
    assert resp.status_code == 200
    names = {p["provider"] for p in resp.json()}
    assert {"tikhub", "cobalt", "justoneapi", "ytdlp"} <= names


def test_provider_health_falls_back_to_usage_log_when_attempts_empty(
    authed_client, db
):
    assert db.query(ProviderAttempt).count() == 0
    db.add(
        UsageLog(
            platform="tiktok", video_id="v1", provider="tikhub",
            cache_hit=False, success=False, duration_ms=50,
        )
    )
    db.commit()

    health = authed_client.get("/api/dashboard/stats/provider-health").json()
    tikhub = next(p for p in health if p["provider"] == "tikhub")
    assert tikhub["total_calls"] == 1
    assert tikhub["successful_calls"] == 0
    assert tikhub["status"] == "down"


def test_provider_health_prefers_attempts_when_nonempty(authed_client, db):
    db.add(
        UsageLog(
            platform="tiktok", video_id="v1", provider="tikhub",
            cache_hit=False, success=True, duration_ms=50,
        )
    )
    db.add(ProviderAttempt(provider="tikhub", success=False))
    db.commit()

    health = authed_client.get("/api/dashboard/stats/provider-health").json()
    tikhub = next(p for p in health if p["provider"] == "tikhub")
    assert tikhub["total_calls"] == 1
    assert tikhub["successful_calls"] == 0
    assert tikhub["status"] == "down"


class FakeSession:
    def __init__(self, commit_exc=None, rollback_exc=None, close_exc=None):
        self.commit_exc = commit_exc
        self.rollback_exc = rollback_exc
        self.close_exc = close_exc
        self.added = []

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        if self.commit_exc:
            raise self.commit_exc

    def rollback(self):
        if self.rollback_exc:
            raise self.rollback_exc

    def close(self):
        if self.close_exc:
            raise self.close_exc


def test_record_provider_attempt_fails_open(monkeypatch):
    output = StringIO()
    sink_id = logger.add(output, level="WARNING", format="{message}")
    try:
        # 写库失败：不逃逸、留 warning
        monkeypatch.setattr(
            database, "SessionLocal",
            lambda: FakeSession(commit_exc=RuntimeError("db down")),
        )
        record_provider_attempt("tikhub", True)

        # rollback 抛错同样不逃逸
        monkeypatch.setattr(
            database, "SessionLocal",
            lambda: FakeSession(
                commit_exc=RuntimeError("db down"),
                rollback_exc=RuntimeError("rollback down"),
            ),
        )
        record_provider_attempt("tikhub", False)

        # close 抛错同样不逃逸
        monkeypatch.setattr(
            database, "SessionLocal",
            lambda: FakeSession(close_exc=RuntimeError("close down")),
        )
        record_provider_attempt("cobalt", True)

        # SessionLocal 本身抛错同样不逃逸
        def boom():
            raise RuntimeError("no session")

        monkeypatch.setattr(database, "SessionLocal", boom)
        record_provider_attempt("cobalt", False)
    finally:
        logger.remove(sink_id)

    logged = output.getvalue()
    assert logged.count("PROVIDER-ATTEMPT-WRITE-FAILED") >= 3


def test_write_failure_reflected_in_provider_health(authed_client, db, monkeypatch):
    """写库失败时该次失败仍进入 provider-health，不能把故障源误报为 healthy。"""
    monkeypatch.setattr(
        database, "SessionLocal",
        lambda: FakeSession(commit_exc=RuntimeError("db down")),
    )
    record_provider_attempt("tikhub", False)  # fail-open，不逃逸
    assert db.query(ProviderAttempt).count() == 0  # 确实未落盘（走的是缓冲）

    counts = get_unpersisted_attempt_counts(datetime.utcnow() - timedelta(hours=1))
    assert counts == {"tikhub": (1, 0)}

    health = authed_client.get("/api/dashboard/stats/provider-health").json()
    tikhub = next(p for p in health if p["provider"] == "tikhub")
    assert tikhub["total_calls"] == 1
    assert tikhub["successful_calls"] == 0
    assert tikhub["status"] == "down"


def test_buffered_attempt_persisted_on_next_success(db, monkeypatch):
    """下次写库成功时缓冲条目同事务落盘并清空缓冲。"""
    real_session_local = database.SessionLocal
    monkeypatch.setattr(
        database, "SessionLocal",
        lambda: FakeSession(commit_exc=RuntimeError("db down")),
    )
    record_provider_attempt("tikhub", False)
    assert get_unpersisted_attempt_counts(datetime.utcnow() - timedelta(hours=1)) == {"tikhub": (1, 0)}

    monkeypatch.setattr(database, "SessionLocal", real_session_local)
    record_provider_attempt("cobalt", True)

    assert attempt_rows(db) == [("cobalt", True), ("tikhub", False)]
    assert get_unpersisted_attempt_counts(datetime.utcnow() - timedelta(hours=1)) == {}
