"""
provider-health 基于 ProviderAttempt 的真实统计测试（#100）

覆盖：兜底前失败不再漏计、多 provider 尝试不污染 UsageLog 口径、
尝试记录跨查询不丢且过期清理不误删 1h 内记录、四源默认名单、
写库失败 fail-open 且留 PROVIDER-ATTEMPT-WRITE-FAILED warning。
"""

from datetime import datetime, timedelta

import pytest

from app.core.database import ProviderAttempt
from app.models.usage_log import UsageLog
from app.services.cache import CacheService
from app.services.video_resolver import (
    VideoResolver,
    VideoResolverError,
    record_provider_attempt,
)
from app.services.providers.base import ProviderError
from app.services.platforms.base import VideoInfo


class FakeProvider:
    def __init__(self, name, exc=None):
        self.provider_name = name
        self.exc = exc

    async def fetch_video_info(self, platform, video_id, original_url, **kwargs):
        if self.exc:
            raise self.exc
        return {"ok": True}


def _video_info():
    return VideoInfo(
        video_id="id", platform="tiktok", title="t", description="d",
        author_name="a", author_id="a", video_url="http://x.mp4",
        width=1, height=1,
    )


def _resolver_with_chain(monkeypatch, chain, platform="tiktok"):
    r = VideoResolver()
    r.provider_chains[platform] = chain
    monkeypatch.setattr(r, "_adapt_data", lambda **kw: _video_info())
    return r


def _health(authed_client):
    resp = authed_client.get("/api/dashboard/stats/provider-health")
    assert resp.status_code == 200
    return {p["provider"]: p for p in resp.json()}


async def test_tikhub_failure_without_fallback_counts_down(authed_client, monkeypatch):
    r = _resolver_with_chain(
        monkeypatch, [FakeProvider("tikhub", ProviderError("down"))]
    )
    with pytest.raises(VideoResolverError):
        await r.resolve("tiktok", "id", "https://u")
    health = _health(authed_client)
    assert health["tikhub"]["failed_calls"] >= 1
    assert health["tikhub"]["total_calls"] >= 1
    assert health["tikhub"]["status"] == "down"


async def test_tikhub_fail_then_cobalt_success_counts_both_no_extra_usage(
    authed_client, db, monkeypatch
):
    r = _resolver_with_chain(
        monkeypatch,
        [FakeProvider("tikhub", ProviderError("boom")), FakeProvider("cobalt")],
    )
    info, name = await r.resolve("tiktok", "id", "https://u")
    assert name == "cobalt"
    health = _health(authed_client)
    assert health["tikhub"]["failed_calls"] == 1
    assert health["cobalt"]["successful_calls"] == 1
    assert health["cobalt"]["failed_calls"] == 0
    # UsageLog 口径不变：resolve 成功路径才由 API 层写一行；resolver 本身不写 UsageLog
    assert db.query(UsageLog).count() == 0
    resp = authed_client.get("/api/dashboard/stats/overview?period=24h")
    assert resp.json()["total_requests"] == 0


async def test_attempts_persist_across_queries_and_cleanup_expires_only_stale(
    authed_client, db, monkeypatch
):
    r = _resolver_with_chain(
        monkeypatch,
        [FakeProvider("tikhub", ProviderError("boom")), FakeProvider("cobalt")],
    )
    await r.resolve("tiktok", "id", "https://u")
    # 跨查询（新会话）不丢
    from app.core import database

    fresh = database.SessionLocal()
    try:
        rows = [(a.provider, a.success) for a in fresh.query(ProviderAttempt).all()]
    finally:
        fresh.close()
    assert ("tikhub", False) in rows
    assert ("cobalt", True) in rows

    # 播种 25h 前的过期记录 + 30min 前的记录，cleanup 只删过期、不误删 1h 内
    db.add(ProviderAttempt(provider="ytdlp", success=False,
             created_at=datetime.utcnow() - timedelta(hours=25)))
    db.add(ProviderAttempt(provider="ytdlp", success=True,
             created_at=datetime.utcnow() - timedelta(minutes=30)))
    db.commit()
    CacheService(db).clear_expired_cache()
    remaining = {(a.provider, a.success) for a in db.query(ProviderAttempt).all()}
    assert ("ytdlp", False) not in remaining  # 过期已删
    assert ("ytdlp", True) in remaining  # 1h 内未误删
    assert ("tikhub", False) in remaining and ("cobalt", True) in remaining


def test_four_default_providers_listed(authed_client):
    health = _health(authed_client)
    assert {"tikhub", "cobalt", "justoneapi", "ytdlp"} <= set(health)
    for name in ("justoneapi", "ytdlp"):
        assert health[name]["status"] == "unknown"


def test_record_attempt_write_failure_warns_and_does_not_raise(monkeypatch):
    from loguru import logger

    import app.services.video_resolver as vr

    def boom_session():
        raise RuntimeError("db down")

    monkeypatch.setattr(vr.database, "SessionLocal", boom_session)
    messages = []
    sink_id = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        record_provider_attempt("tikhub", False)  # 不抛
    finally:
        logger.remove(sink_id)
    assert any("PROVIDER-ATTEMPT-WRITE-FAILED" in m for m in messages)


def test_provider_health_fallback_to_usage_log_without_attempts(authed_client, db):
    # ProviderAttempt 无记录时回退 UsageLog（兼容历史落库）
    db.add(UsageLog(platform="tiktok", video_id="v1", provider="tikhub",
                    cache_hit=False, success=False, duration_ms=120,
                    created_at=datetime.utcnow()))
    db.commit()
    health = _health(authed_client)
    assert health["tikhub"]["failed_calls"] == 1
    assert health["tikhub"]["avg_duration_ms"] == 120.0
