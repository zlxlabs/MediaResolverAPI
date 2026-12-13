"""#100：provider-health 真实 attempt 统计（进程内 1h 窗口，不污染 UsageLog 口径）。

端到端：/api/resolve mock TikHub 失败 →（无兜底 / Cobalt 兜底成功）→
provider-health 两条尝试均反映，且 stats/overview 的 total_requests 仍为 1。
"""

import pytest

import app.api.resolve as resolve_mod
from app.models.usage_log import UsageLog
from app.services.providers.base import ProviderError
from app.services.providers.cobalt import CobaltProvider
from app.services.providers.tikhub import TikHubProvider
from app.services.video_resolver import (
    get_provider_attempt_stats,
    record_provider_attempt,
)

TWITTER_URL = "https://x.com/i/status/1234567890"
DOUYIN_URL = "https://www.douyin.com/video/7477059950577978636"


@pytest.fixture()
def reset_resolver_singleton(monkeypatch):
    monkeypatch.setattr(resolve_mod, "_video_resolver", None)
    yield
    resolve_mod._video_resolver = None


def _health(authed_client):
    resp = authed_client.get("/api/dashboard/stats/provider-health")
    assert resp.status_code == 200
    return {p["provider"]: p for p in resp.json()}


def test_attempt_window_over_10000_in_one_hour_no_eviction():
    """秒桶聚合：单小时 >10000 次尝试不淘汰窗口内有效计数。"""
    for _ in range(10001):
        record_provider_attempt("tikhub", False)
    for _ in range(5000):
        record_provider_attempt("cobalt", True)
    stats = get_provider_attempt_stats(window_seconds=3600)
    assert stats["tikhub"] == {"total": 10001, "successful": 0, "failed": 10001}
    assert stats["cobalt"] == {"total": 5000, "successful": 5000, "failed": 0}


def test_provider_health_merges_pre_restart_history_without_double_count(
    authed_client, db, monkeypatch
):
    """重启合并：窗口有新 attempt 时叠加 [cutoff, started) 历史，不丢不双计。"""
    import app.api.dashboard as dash_mod
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    started = now - timedelta(minutes=10)  # 模拟 10 分钟前重启
    monkeypatch.setattr(dash_mod, "_PROCESS_STARTED_AT", started)
    # 重启前：2 条成功 + 1 条失败（tikhub），另有 1 条 cache_hit 不计入历史段。
    for i, ok in enumerate([True, True, False]):
        db.add(
            UsageLog(
                platform="tiktok",
                video_id=f"pre_{i}",
                provider="tikhub",
                cache_hit=False,
                success=ok,
                duration_ms=100,
                created_at=started - timedelta(minutes=5),
            )
        )
    db.add(
        UsageLog(
            platform="tiktok",
            video_id="pre_cache",
            provider="tikhub",
            cache_hit=True,
            success=True,
            duration_ms=100,
            created_at=started - timedelta(minutes=5),
        )
    )
    # 重启后 1 条落库成功不应与窗口双计（窗口只认 attempt，历史段截止 started）。
    db.add(
        UsageLog(
            platform="tiktok",
            video_id="post_0",
            provider="tikhub",
            cache_hit=False,
            success=True,
            duration_ms=100,
            created_at=started + timedelta(minutes=1),
        )
    )
    db.commit()
    record_provider_attempt("tikhub", True)  # 重启后新窗口 attempt

    health = _health(authed_client)
    # 历史 3（2成功1失败）+ 窗口 1 成功 = total 4, successful 3, failed 1。
    assert health["tikhub"]["total_calls"] == 4
    assert health["tikhub"]["successful_calls"] == 3
    assert health["tikhub"]["failed_calls"] == 1


def test_attempt_window_records_and_expires():
    record_provider_attempt("tikhub", False)
    record_provider_attempt("cobalt", True)
    stats = get_provider_attempt_stats(window_seconds=3600)
    assert stats["tikhub"] == {"total": 1, "successful": 0, "failed": 1}
    assert stats["cobalt"] == {"total": 1, "successful": 1, "failed": 0}
    # 极小窗口（已过期）不计入。
    assert get_provider_attempt_stats(window_seconds=0).get("tikhub", {}).get("total", 0) == 0


def test_resolve_all_fail_records_attempt_and_health_not_healthy(
    authed_client, monkeypatch, reset_resolver_singleton
):
    async def tikhub_down(self, name, path, params, per_timeout):
        raise ProviderError("stub: tikhub down")

    monkeypatch.setattr(TikHubProvider, "_call_endpoint", tikhub_down)
    # douyin 链只有 tikhub(+justoneapi 无 token 不入链)：全失败、无兜底。
    resp = authed_client.post(
        "/api/resolve",
        json={"url": DOUYIN_URL, "translate": False, "force_refresh": True},
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is False

    health = _health(authed_client)
    assert health["tikhub"]["failed_calls"] == 1
    assert health["tikhub"]["successful_calls"] == 0
    assert health["tikhub"]["status"] == "down"
    assert health["tikhub"]["status"] != "healthy"
    # 名单含 justoneapi / ytdlp（无调用时 unknown）。
    assert health["justoneapi"]["status"] == "unknown"
    assert health["ytdlp"]["status"] == "unknown"

    overview = authed_client.get("/api/dashboard/stats/overview?period=7d").json()
    assert overview["total_requests"] == 1
    assert overview["failed_requests"] == 1


def test_resolve_tikhub_fail_cobalt_fallback_both_counted_and_overview_single(
    authed_client, monkeypatch, reset_resolver_singleton
):
    async def tikhub_down(self, name, path, params, per_timeout):
        raise ProviderError("stub: tikhub down")

    async def cobalt_ok(self, *args, **kwargs):
        return {
            "status": "redirect",
            "url": "https://cdn.example/twitter_fallback.mp4",
            "filename": "twitter_fallback.mp4",
        }

    monkeypatch.setattr(TikHubProvider, "_call_endpoint", tikhub_down)
    monkeypatch.setattr(CobaltProvider, "fetch_video_info", cobalt_ok)

    resp = authed_client.post(
        "/api/resolve",
        json={"url": TWITTER_URL, "translate": False, "force_refresh": True},
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is True, resp.json()
    assert resp.json()["data"]["provider"] == "cobalt"

    health = _health(authed_client)
    assert health["tikhub"]["failed_calls"] == 1
    assert health["tikhub"]["successful_calls"] == 0
    assert health["cobalt"]["successful_calls"] == 1
    assert health["cobalt"]["failed_calls"] == 0
    assert health["cobalt"]["status"] == "healthy"

    # 不污染 UsageLog 口径：整次 resolve 只写 1 条日志。
    overview = authed_client.get("/api/dashboard/stats/overview?period=7d").json()
    assert overview["total_requests"] == 1
    assert overview["successful_requests"] == 1
    assert overview["failed_requests"] == 0


def test_resolve_error_attempts_fallback_records_last_attempt_once(monkeypatch):
    """异常携带 attempts 且未经 resolver 记录时，resolve 兜底补记最后一次（不双计）。"""
    from app.services.video_resolver import VideoResolverError
    import app.services.video_resolver as vr

    vr.reset_provider_attempts()
    err = VideoResolverError(
        "all failed",
        attempts=[
            {"provider": "tikhub", "success": False, "error": "boom"},
            {"provider": "cobalt", "success": False, "error": "boom2"},
        ],
    )
    resolve_mod._record_error_attempts(err)
    stats = get_provider_attempt_stats(window_seconds=3600)
    assert stats.get("cobalt") == {"total": 1, "successful": 0, "failed": 1}
    assert "tikhub" not in stats  # 只补最后一次

    # attempts_recorded=True（真实链路）时兜底不得再记。
    err2 = VideoResolverError(
        "all failed",
        attempts=[{"provider": "tikhub", "success": False, "error": "boom"}],
        attempts_recorded=True,
    )
    vr.reset_provider_attempts()
    resolve_mod._record_error_attempts(err2)
    assert get_provider_attempt_stats(window_seconds=3600) == {}
