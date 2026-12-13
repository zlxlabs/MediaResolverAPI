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


def test_failed_resolve_writes_usage_log_with_last_provider(authed_client, db, monkeypatch):
    # #116 finding1：mock TikHub 失败无兜底 → UsageLog 新行 provider=tikhub, success=False
    import app.api.resolve as resolve_mod

    r = _resolver_with_chain(monkeypatch, [FakeProvider("tikhub", ProviderError("down"))])
    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: r)
    resp = authed_client.post(
        "/api/resolve",
        json={"url": "https://www.tiktok.com/@author/video/7592102779420115355", "translate": False},
    )
    assert resp.status_code == 200 and resp.json()["success"] is False
    logs = db.query(UsageLog).all()
    assert len(logs) == 1
    assert logs[0].provider == "tikhub"
    assert logs[0].success is False
    # ProviderAttempt 亦有 tikhub 失败行
    assert db.query(ProviderAttempt).filter_by(provider="tikhub", success=False).count() >= 1


def test_provider_health_merges_preupgrade_usage_history_no_double_count(authed_client, db):
    # #116 finding2：升级前 1h 内 UsageLog 历史 + 升级后首条新尝试合并，不丢不双计
    now = datetime.utcnow()
    # 历史：40min 前 1 成功、20min 前 1 失败（均早于首条尝试）
    db.add_all([
        UsageLog(platform="tiktok", video_id="old1", provider="tikhub", cache_hit=False,
                 success=True, duration_ms=100, created_at=now - timedelta(minutes=40)),
        UsageLog(platform="tiktok", video_id="old2", provider="tikhub", cache_hit=False,
                 success=False, duration_ms=100, created_at=now - timedelta(minutes=20)),
        # 早于窗口（61min 前）不应计入
        UsageLog(platform="tiktok", video_id="old3", provider="tikhub", cache_hit=False,
                 success=True, duration_ms=100, created_at=now - timedelta(minutes=61)),
    ])
    # 升级后首条尝试：10min 前 tikhub 成功；其后 5min 前一条 UsageLog 不在历史上区间（防双计）
    db.add(ProviderAttempt(provider="tikhub", success=True, created_at=now - timedelta(minutes=10)))
    db.add(UsageLog(platform="tiktok", video_id="late", provider="tikhub", cache_hit=False,
                     success=True, duration_ms=100, created_at=now - timedelta(minutes=5)))
    db.commit()
    health = _health(authed_client)
    assert health["tikhub"]["total_calls"] == 3  # 2 历史 + 1 尝试（晚于首条的 UsageLog 不叠加）
    assert health["tikhub"]["successful_calls"] == 2
    assert health["tikhub"]["failed_calls"] == 1


def test_clear_expired_commits_when_only_stale_attempts(db):
    # #116 finding3：无过期缓存、仅过期 ProviderAttempt 时也 commit 生效
    from app.core import database

    db.add(ProviderAttempt(provider="cobalt", success=False,
             created_at=datetime.utcnow() - timedelta(hours=25)))
    db.commit()
    assert CacheService(db).clear_expired_cache() == 0  # 返回仍只计缓存条数
    db.rollback()  # 未提交的删除会被回滚撤销；已提交则不回滚（锁死 commit）
    fresh = database.SessionLocal()
    try:
        assert fresh.query(ProviderAttempt).filter_by(provider="cobalt").count() == 0
    finally:
        fresh.close()


def test_record_attempt_cleanup_errors_do_not_escape(monkeypatch):
    # #116 finding4：rollback/close 抛错绝不逃逸 fail-open
    import app.services.video_resolver as vr

    class BadSession:
        def add(self, obj):
            pass

        def commit(self):
            raise RuntimeError("commit boom")

        def rollback(self):
            raise RuntimeError("rollback boom")

        def close(self):
            raise RuntimeError("close boom")

    monkeypatch.setattr(vr.database, "SessionLocal", lambda: BadSession())
    record_provider_attempt("tikhub", False)  # 不抛即通过


def test_provider_health_fallback_to_usage_log_without_attempts(authed_client, db):
    # ProviderAttempt 无记录时回退 UsageLog（兼容历史落库）
    db.add(UsageLog(platform="tiktok", video_id="v1", provider="tikhub",
                    cache_hit=False, success=False, duration_ms=120,
                    created_at=datetime.utcnow()))
    db.commit()
    health = _health(authed_client)
    assert health["tikhub"]["failed_calls"] == 1
    assert health["tikhub"]["avg_duration_ms"] == 120.0
