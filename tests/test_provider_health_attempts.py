"""provider-health 基于同事务原子落盘的 ProviderAttempt（#100 B6b-atomic）。"""

from datetime import datetime, timedelta

import pytest

import app.api.resolve as resolve_mod
from app.core.database import ProviderAttempt
from app.models.usage_log import UsageLog
from app.services.cache import CacheService
from app.services.platforms.base import VideoInfo
from app.services.providers.base import ProviderError
from app.services.video_resolver import VideoResolver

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


def attempt_rows(db):
    _fresh(db)
    return sorted((a.provider, a.success) for a in db.query(ProviderAttempt).all())


def _resolver_with_chain(monkeypatch, chain):
    resolver = VideoResolver()
    resolver.provider_chains["tiktok"] = chain
    monkeypatch.setattr(
        resolver, "_adapt_data", lambda **kw: _video_info(kw.get("provider_name"))
    )
    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: resolver)
    return resolver


def test_tikhub_failure_no_fallback_records_usage_and_health_down(
    authed_client, db, monkeypatch
):
    """① TikHub 失败无兜底：UsageLog.provider == tikhub 且 health 非 healthy。"""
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
    assert tikhub["status"] != "healthy"
    assert tikhub["status"] == "down"


def test_tikhub_fail_cobalt_success_two_sources_one_usage_log(
    authed_client, db, monkeypatch
):
    """② TikHub 失败→Cobalt 成功：两源各 1 次且 stats/overview total_requests == 1。"""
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

    health = authed_client.get("/api/dashboard/stats/provider-health").json()
    by_name = {p["provider"]: p for p in health}
    assert by_name["tikhub"]["total_calls"] == 1
    assert by_name["tikhub"]["failed_calls"] == 1
    assert by_name["cobalt"]["total_calls"] == 1
    assert by_name["cobalt"]["successful_calls"] == 1


def test_24h_cleanup_commits_without_expired_cache_and_keeps_recent(db):
    """③ 25h 过期清理在无过期缓存时也 commit，且不误删 30min 内记录。"""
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
    assert remaining == ["cobalt"]  # 25h 前已删、30min 内未误删


def test_provider_health_includes_justoneapi_and_ytdlp(authed_client):
    """④ 四源名单含 justoneapi / ytdlp。"""
    resp = authed_client.get("/api/dashboard/stats/provider-health")
    assert resp.status_code == 200
    names = {p["provider"] for p in resp.json()}
    assert {"tikhub", "cobalt", "justoneapi", "ytdlp"} <= names


def test_provider_health_falls_back_to_usage_log_when_attempts_empty(
    authed_client, db
):
    """⑤ provider_attempts 整表为空时整体回退 UsageLog 聚合。"""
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
    """attempts 非空时以 attempts 为准，不与 UsageLog 双计。"""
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
