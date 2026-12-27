"""X Space 回放：yt-dlp 提供者提取、回放映射、resolve API 面。

流式端点行为在 tests/test_twitter_space_stream.py。
"""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import urllib.error

import pytest
from loguru import logger
from yt_dlp.networking.exceptions import HTTPError as YtdlpHTTPError
from yt_dlp.utils import DownloadError

from app.api.resolve import URL_FALLBACK_PLATFORMS
from app.core.config import settings
from app.services import space_cache
from app.services.platforms.twitter_space import TwitterSpaceService
from app.services.providers.base import (
    ProviderError,
    TerminalError,
    VideoNotFoundError,
)
from app.services.providers.ytdlp import (
    SpaceNotReplayError,
    YtdlpExtractionError,
    YtdlpProvider,
    _EnqueuedSubmissionError,
)

FIXTURES = Path(__file__).parent / "fixtures" / "twitter_space"
SPACE_ID = "1AKEmvYqbrOKL"
SPACE_URL = f"https://x.com/i/spaces/{SPACE_ID}"


def _meta() -> dict:
    return json.loads((FIXTURES / "meta.json").read_text(encoding="utf-8"))


@pytest.fixture
def extract_calls(monkeypatch):
    """替换同步提取入口，记录调用并回放 fixture；返回调用记录列表。"""
    calls: list[str] = []

    def _extract(self, url: str) -> dict:
        calls.append(url)
        return _meta()

    monkeypatch.setattr(YtdlpProvider, "_extract_sync", _extract)
    return calls


def _patch_extract_error(monkeypatch, error: Exception):
    monkeypatch.setattr(
        YtdlpProvider, "_extract_sync", lambda self, url: (_ for _ in ()).throw(error)
    )


async def _fetch(provider: YtdlpProvider, **kwargs) -> dict:
    return await provider.fetch_video_info(
        platform="twitter_space",
        video_id=SPACE_ID,
        original_url=kwargs.pop("original_url", SPACE_URL),
        **kwargs,
    )


class TestYtdlpProvider:

    async def test_extracts_via_library_and_passes_original_url(
        self, extract_calls
    ):
        info = await _fetch(YtdlpProvider())
        assert extract_calls == [SPACE_URL]
        assert info["id"] == SPACE_ID
        assert info["url"].startswith("https://")

    async def test_successful_fetch_releases_gate(self, extract_calls):
        import app.services.providers.ytdlp as ytdlp_mod

        await _fetch(YtdlpProvider())
        # 许可在线程侧释放：提取成功后门闩应恢复满额
        assert ytdlp_mod._EXTRACT_GATE.acquire(blocking=False) is True
        ytdlp_mod._EXTRACT_GATE.release()

    async def test_backlog_full_fails_fast(self):
        """提交门闩满 → 立即 502 fail fast，不无限堆队列
        （gate primary round-7 major：executor 队列无界）。"""
        import app.services.providers.ytdlp as ytdlp_mod

        for _ in range(8):
            assert ytdlp_mod._EXTRACT_GATE.acquire(blocking=False)
        try:
            with pytest.raises(ProviderError, match="backlog full"):
                await _fetch(YtdlpProvider())
        finally:
            ytdlp_mod._EXTRACT_GATE.release(8)

    async def test_rejects_unsupported_platform(self):
        with pytest.raises(ProviderError, match="does not support platform"):
            await YtdlpProvider().fetch_video_info(
                platform="twitter", video_id="1", original_url="https://x.com/x/status/1"
            )

    async def test_live_space_is_terminal_not_replay(self, monkeypatch):
        payload = _meta() | {"live_status": "is_live"}
        monkeypatch.setattr(YtdlpProvider, "_extract_sync", lambda self, url: payload)
        with pytest.raises(SpaceNotReplayError, match="is_live"):
            await _fetch(YtdlpProvider())

    async def test_post_live_space_is_replayable_per_ruling(self, monkeypatch):
        """post_live（timedout）即已结束可回放：放行（design 非目标段 2026-10-14 修正）。"""
        payload = _meta() | {"live_status": "post_live"}
        monkeypatch.setattr(YtdlpProvider, "_extract_sync", lambda self, url: payload)
        info = await _fetch(YtdlpProvider())
        assert info["live_status"] == "post_live"

    async def test_missing_live_status_is_rejected(self, monkeypatch):
        payload = _meta()
        payload.pop("live_status")
        monkeypatch.setattr(YtdlpProvider, "_extract_sync", lambda self, url: payload)
        with pytest.raises(SpaceNotReplayError, match="missing"):
            await _fetch(YtdlpProvider())

    async def test_space_not_found_maps_video_not_found(self, monkeypatch):
        _patch_extract_error(
            monkeypatch,
            DownloadError("ERROR: [TwitterSpaces] 1AKEmvYqbrOKL: Twitter Space not found"),
        )
        with pytest.raises(VideoNotFoundError):
            await _fetch(YtdlpProvider())

    @pytest.mark.parametrize(
        "message",
        [
            "Twitter Space ended and replay is disabled",
            "Twitter Space not started yet",
            "Twitter Space ended but not downloadable yet",
            "Twitter Space is no longer available",
            "Twitter Space does not exist",
        ],
    )
    async def test_unavailable_family_maps_video_not_found(
        self, monkeypatch, message
    ):
        _patch_extract_error(
            monkeypatch,
            DownloadError(f"ERROR: [TwitterSpaces] {SPACE_ID}: {message}"),
        )
        with pytest.raises(VideoNotFoundError) as exc_info:
            await _fetch(YtdlpProvider())
        space_cache._record_failure(SPACE_ID, exc_info.value)
        assert space_cache.consume_failure(SPACE_ID)[0] == 404

    @pytest.mark.parametrize(
        "message",
        [
            "ERROR: Unable to download JSON metadata: HTTP Error 503: Service Unavailable",
            "ERROR: Unable to download JSON metadata: HTTP Error 404: Not Found",
            "ERROR: upstream service temporarily unavailable",
            "ERROR: unexpected field not found",
        ],
    )
    async def test_http_errors_and_generic_unavailable_map_to_extraction_error_502(
        self, monkeypatch, message
    ):
        _patch_extract_error(monkeypatch, DownloadError(message))
        with pytest.raises(YtdlpExtractionError) as exc_info:
            await _fetch(YtdlpProvider())
        space_cache._record_failure(SPACE_ID, exc_info.value)
        assert space_cache.consume_failure(SPACE_ID)[0] == 502

    @pytest.mark.parametrize(
        "http_err_factory",
        [
            lambda: YtdlpHTTPError(
                SimpleNamespace(status=503, reason="Service Unavailable")
            ),
            lambda: urllib.error.HTTPError(
                "https://x.com/i/spaces/1", 503, "Service Unavailable", {}, None
            ),
        ],
    )
    async def test_download_error_with_http_exc_info_maps_to_extraction_error(
        self, monkeypatch, http_err_factory
    ):
        http_err = http_err_factory()
        _patch_extract_error(
            monkeypatch,
            DownloadError(
                "ERROR: replay is disabled",
                exc_info=(type(http_err), http_err, None),
            ),
        )
        with pytest.raises(YtdlpExtractionError):
            await _fetch(YtdlpProvider())

    async def test_login_error_keeps_login_required_semantics(self, monkeypatch):
        _patch_extract_error(
            monkeypatch,
            DownloadError("ERROR: not authorized to access this Space, login required"),
        )
        with pytest.raises(ProviderError, match="login_required"):
            await _fetch(YtdlpProvider())

    async def test_generic_error_is_provider_error_with_playlist_redacted(
        self, monkeypatch
    ):
        _patch_extract_error(
            monkeypatch,
            DownloadError(
                "boom: https://prod-fastly-us-west-1.video.pscp.tv/x/y/playlist.m3u8?type=replay failed"
            ),
        )
        with pytest.raises(ProviderError) as exc_info:
            await _fetch(YtdlpProvider())
        assert "pscp.tv" not in str(exc_info.value)
        assert "redacted-playlist-url" in str(exc_info.value)

    @pytest.mark.parametrize("queued_exit", ["timeout", "cancel"])
    def test_abandoned_queue_entry_recovers_capacity(self, monkeypatch, queued_exit):
        asyncio.run(self._assert_abandoned_queue_entry(monkeypatch, queued_exit))

    async def _assert_abandoned_queue_entry(self, monkeypatch, queued_exit):
        import app.services.providers.ytdlp as ytdlp_mod

        gate = threading.BoundedSemaphore(2)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        unblock = threading.Event()
        running_url = f"{SPACE_URL}?running"
        calls = []

        def extract(self, url):
            calls.append(url)
            if url == running_url:
                loop.call_soon_threadsafe(started.set)
                unblock.wait()
                raise DownloadError("extraction failed after request cancelled")
            return _meta()

        monkeypatch.setattr(ytdlp_mod, "_EXTRACT_GATE", gate)
        monkeypatch.setattr(YtdlpProvider, "_extract_sync", extract)
        monkeypatch.setattr(settings, "YTDLP_EXTRACT_TIMEOUT_SECONDS", 10)
        with ThreadPoolExecutor(max_workers=1) as executor:
            monkeypatch.setattr(ytdlp_mod, "_EXTRACT_EXECUTOR", executor)
            provider = YtdlpProvider()
            running = asyncio.create_task(_fetch(provider, original_url=running_url))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                queued_url = f"{SPACE_URL}?queued"
                if queued_exit == "timeout":
                    with monkeypatch.context() as patch:
                        patch.setattr(settings, "YTDLP_EXTRACT_TIMEOUT_SECONDS", 0)
                        with pytest.raises(ProviderError, match="timed out"):
                            await _fetch(provider, original_url=queued_url)
                else:
                    queued = asyncio.create_task(
                        _fetch(provider, original_url=queued_url)
                    )
                    await asyncio.sleep(0)  # 首轮提交已完成，唯一线程仍被占住。
                    queued.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await queued

                # 已取消的条目尚未出队，仍占用一个实际排队名额。
                assert not gate.acquire(blocking=False)
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running
                assert not gate.acquire(blocking=False)
            finally:
                unblock.set()
                await asyncio.gather(running, return_exceptions=True)

            # 单 worker 的队尾哨兵确认两条任务都已离开线程池。
            await asyncio.wrap_future(executor.submit(lambda: None))
            assert calls == [running_url]
            # 占住一个名额再发请求，验证不是仅恢复了两个许可中的一个。
            assert gate.acquire(blocking=False)
            try:
                assert (await _fetch(provider))["id"] == SPACE_ID
            finally:
                gate.release()

    def test_rejected_submission_releases_gate(self, monkeypatch):
        import app.services.providers.ytdlp as ytdlp_mod

        gate = threading.BoundedSemaphore(1)
        executor = type(ytdlp_mod._EXTRACT_EXECUTOR)(max_workers=1)
        executor.shutdown()
        monkeypatch.setattr(ytdlp_mod, "_EXTRACT_GATE", gate)
        monkeypatch.setattr(ytdlp_mod, "_EXTRACT_EXECUTOR", executor)

        with pytest.raises(RuntimeError, match="cannot schedule new futures"):
            asyncio.run(_fetch(YtdlpProvider()))
        assert gate.acquire(blocking=False)
        gate.release()

    def test_thread_start_failure_after_enqueue_releases_gate_once(
        self, monkeypatch, extract_calls
    ):
        import app.services.providers.ytdlp as ytdlp_mod

        gate = threading.Semaphore(8)
        error = RuntimeError("can't start new thread")
        provider = YtdlpProvider()

        def fail_start(thread):
            raise error

        monkeypatch.setattr(ytdlp_mod, "_EXTRACT_GATE", gate)
        with type(ytdlp_mod._EXTRACT_EXECUTOR)(max_workers=1) as executor:
            monkeypatch.setattr(ytdlp_mod, "_EXTRACT_EXECUTOR", executor)
            with monkeypatch.context() as patch:
                patch.setattr(threading.Thread, "start", fail_start)
                for attempt in range(1, 11):
                    stale_url = f"{SPACE_URL}?failed={attempt}"
                    if attempt <= 8:
                        with pytest.raises(RuntimeError) as exc_info:
                            asyncio.run(_fetch(provider, original_url=stale_url))
                        assert exc_info.value is error
                    else:
                        with pytest.raises(ProviderError, match="backlog full"):
                            asyncio.run(_fetch(provider, original_url=stale_url))
                    assert not executor._threads  # 运行中为零，物理队列即总在途数。
                    assert executor._work_queue.qsize() == min(attempt, 8)
                    assert gate._value == 8 - min(attempt, 8)

            # 满载时第一个请求只启动 worker，不占第九个名额。
            with pytest.raises(ProviderError, match="backlog full"):
                asyncio.run(_fetch(provider))
            assert len(executor._threads) == 1
            # 单 worker 的哨兵确认所有旧条目已出队并归还许可。
            executor.submit(lambda: None).result(timeout=5)
            assert asyncio.run(_fetch(provider))["id"] == SPACE_ID
            assert executor._work_queue.empty()
            assert extract_calls == [SPACE_URL]
            assert gate._value == 8

    @pytest.mark.parametrize("wakeup_error", [_EnqueuedSubmissionError, RuntimeError, OSError])
    def test_stranded_queue_wakeup_failure_returns_backlog_full(
        self, monkeypatch, client, authed_client, tmp_path, extract_calls, wakeup_error
    ):
        import app.services.providers.ytdlp as ytdlp_mod

        monkeypatch.setattr(settings, "SPACE_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "SPACE_CACHE_MIN_FREE_MB", 0)
        monkeypatch.setattr(space_cache, "_started", False)
        monkeypatch.setattr(space_cache, "_sweeper_task", None)
        monkeypatch.setattr(space_cache, "_lock", None)
        monkeypatch.setattr(space_cache, "_tasks", {})
        monkeypatch.setattr(space_cache, "_failures", {})
        gate = threading.BoundedSemaphore(1)
        monkeypatch.setattr(ytdlp_mod, "_EXTRACT_GATE", gate)

        prefix = "stranded-test"
        start_thread = threading.Thread.start
        errors = iter([RuntimeError("cold start failed"), wakeup_error("wakeup failed")])

        def fail_extract_thread(thread):
            if thread.name.startswith(prefix):
                raise next(errors)
            return start_thread(thread)

        async def wait_for_materialization():
            _, pending = await asyncio.wait({space_cache._tasks[SPACE_ID]}, timeout=5)
            assert not pending

        monkeypatch.setattr(threading.Thread, "start", fail_extract_thread)
        with type(ytdlp_mod._EXTRACT_EXECUTOR)(
            max_workers=1, thread_name_prefix=prefix
        ) as executor:
            monkeypatch.setattr(ytdlp_mod, "_EXTRACT_EXECUTOR", executor)
            with pytest.raises(RuntimeError, match="cold start failed"):
                asyncio.run(_fetch(YtdlpProvider()))
            assert executor._work_queue.qsize() == 1
            assert not gate.acquire(blocking=False)

            messages = []
            sink = logger.add(messages.append, level="WARNING", format="{message}")
            try:
                path = f"/api/stream/twitter_space/{SPACE_ID}"
                assert authed_client.get(path).status_code == 202
                client.portal.call(wait_for_materialization)
                response = authed_client.get(path)
            finally:
                logger.remove(sink)

            assert response.status_code == 502
            assert "backlog full" in response.json()["detail"]
            assert f"ytdlp stranded queue wakeup failed err={wakeup_error.__name__}\n" in messages
            assert executor._work_queue.qsize() == 1
            assert not executor._threads
            assert not extract_calls

    async def test_extract_timeout_maps_provider_error(self, monkeypatch):
        import time

        from app.core.config import settings

        monkeypatch.setattr(settings, "YTDLP_EXTRACT_TIMEOUT_SECONDS", 0.05)

        def _slow(self, url: str) -> dict:
            time.sleep(0.5)
            return _meta()

        monkeypatch.setattr(YtdlpProvider, "_extract_sync", _slow)
        with pytest.raises(ProviderError, match="timed out"):
            await _fetch(YtdlpProvider())

    def test_space_not_replay_is_terminal(self):
        """终态：单 provider 链上命中即短路，不再重试。"""
        assert issubclass(SpaceNotReplayError, TerminalError)


class TestProxyOption:
    """YTDLP_PROXY 接线（x-space-egress-proxy）：设置时 opts 带 proxy，空时不得出现该键。

    测试用假占位代理 URL，禁止真实凭据入仓。
    """

    @pytest.fixture
    def ydl_opts(self, monkeypatch):
        """替换 YoutubeDL 记录构造 opts；extract_info 回放 fixture。"""
        recorded = {}
        import app.services.providers.ytdlp as ytdlp_mod

        class FakeYDL:
            def __init__(self, options):
                recorded.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=False):
                return _meta()

        monkeypatch.setattr(ytdlp_mod, "YoutubeDL", FakeYDL)
        return recorded

    async def test_proxy_passed_when_set(self, monkeypatch, ydl_opts):
        monkeypatch.setattr(
            settings, "YTDLP_PROXY", "http://user:pass@proxy.example:7890"
        )
        YtdlpProvider()._extract_sync(SPACE_URL)
        assert ydl_opts["proxy"] == "http://user:pass@proxy.example:7890"

    async def test_no_proxy_key_when_unset(self, monkeypatch, ydl_opts):
        """空值路径零行为变化：opts 里不得出现 proxy 键。"""
        monkeypatch.setattr(settings, "YTDLP_PROXY", "")
        YtdlpProvider()._extract_sync(SPACE_URL)
        assert "proxy" not in ydl_opts


class TestTwitterSpaceServiceMapping:

    def _parse(self, payload=None):
        service = TwitterSpaceService(api_key="", api_base="")
        return service._parse_response(payload if payload is not None else _meta())

    def test_maps_core_fields(self):
        info = self._parse()
        assert info.video_id == SPACE_ID
        assert info.platform == "twitter_space"
        assert info.media_type == "audio"
        assert info.video_url == f"/api/stream/twitter_space/{SPACE_ID}"
        assert info.width == 0 and info.height == 0
        assert info.quality is None
        assert info.variants is None
        assert info.title == "噪音之后：为什么做IP一定要有自己的“理论”"
        assert info.author_name == "Adrian Punk"
        assert info.author_id == "AdrianPunk115"

    def test_normalizes_space_title_without_touching_description(self):
        description = "完整描述\r\n#标签\n" + "文" * 100
        info = self._parse(_meta() | {
            "title": "#Tag\n@me " + "A" * 81,
            "description": description,
        })
        assert info is not None
        assert info.title == "#Tag @me " + "A" * 70 + "…"
        assert info.description == description

    def test_contract_tolerates_null_duration_and_missing_like_count(self):
        """design 不变式 4：duration 缺失或为 null、like_count 键不存在时映射 None 不报错。

        实际 fixture（probe meta.json 原文）顶层无 duration/like_count 键；
        探针报告 D4 写 duration 键存在值为 null 与文件不符，两种形态都锁死。
        """
        meta = _meta()
        assert "like_count" not in meta and "duration" not in meta
        info = self._parse()
        assert info.duration is None
        assert info.like_count is None
        # 键存在但值为 null 的形态同样归 None
        info_null = self._parse(meta | {"duration": None})
        assert info_null.duration is None

    def test_present_counts_are_mapped(self):
        info = self._parse(_meta() | {"like_count": 42, "view_count": 7})
        assert info.like_count == 42
        assert info.view_count == 7

    def test_create_time_from_timestamp_utc(self):
        info = self._parse()
        assert info.create_time == datetime.fromtimestamp(1791810443, tz=timezone.utc)

    def test_video_url_never_carries_playlist(self):
        """失败可见性锚点：fixture 原始数据带 pscp.tv，映射产出绝不允许带出。"""
        raw = _meta()
        assert "pscp.tv" in raw["url"]  # fixture 有牙
        info = self._parse(raw)
        assert "pscp.tv" not in info.video_url

    def test_raw_data_playlist_redacted_for_cache(self):
        """锁定决策 4：playlist 短命凭证绝不持久化。缓存经 to_dict() 落库含 raw_data，
        必须在映射层脱敏（对齐 wechat_channels 的 _redact_raw_data 先例）。"""
        info = self._parse()
        assert "pscp.tv" not in json.dumps(info.raw_data, ensure_ascii=False)
        assert "[redacted-playlist-url]" in info.raw_data["url"]
        assert "pscp.tv" not in json.dumps(info.to_dict(), ensure_ascii=False)

    def test_quality_kwarg_is_noop(self):
        service = TwitterSpaceService(api_key="", api_base="")
        info = service._parse_response(_meta(), quality="720p")
        assert info.quality is None

    def test_non_dict_returns_none(self):
        assert self._parse("not-a-dict") is None

    def test_missing_playlist_url_returns_none(self):
        assert self._parse({"id": SPACE_ID}) is None

    def test_missing_space_id_returns_none(self):
        payload = _meta()
        payload.pop("id")
        assert self._parse(payload) is None


class TestResolveApiSurface:

    def test_resolve_returns_service_stream_url(
        self, authed_client, extract_calls
    ):
        resp = authed_client.post(
            "/api/resolve", json={"url": SPACE_URL, "translate": False}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        data = body["data"]
        assert data["platform"] == "twitter_space"
        assert data["media_type"] == "audio"
        assert data["video_id"] == SPACE_ID
        assert data["video_url"].endswith(f"/api/stream/twitter_space/{SPACE_ID}")
        assert data["provider"] == "ytdlp"
        assert data["duration"] is None
        assert data["quality"] is None
        assert data["variants"] is None

    def test_resolve_response_never_leaks_playlist(self, authed_client, extract_calls):
        """提取结果里的 pscp.tv playlist URL 不得出现在任何 API 响应（design 不变式 2）。"""
        resp = authed_client.post(
            "/api/resolve", json={"url": SPACE_URL, "translate": False}
        )
        assert "pscp.tv" not in resp.text

    def test_resolve_second_call_hits_cache(self, authed_client, extract_calls):
        for _ in range(2):
            resp = authed_client.post(
                "/api/resolve", json={"url": SPACE_URL, "translate": False}
            )
            assert resp.json()["success"] is True
        assert len(extract_calls) == 1

    def test_resolve_unavailable_space_is_clear_error(self, authed_client, monkeypatch):
        _patch_extract_error(
            monkeypatch,
            DownloadError(
                f"ERROR: [TwitterSpaces] {SPACE_ID}: Twitter Space ended and replay is disabled"
            ),
        )
        resp = authed_client.post(
            "/api/resolve", json={"url": SPACE_URL, "translate": False}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is False
        assert "replay is disabled" in body["error"]
        assert "pscp.tv" not in resp.text

    def test_resolve_live_space_is_terminal_error(self, authed_client, monkeypatch):
        payload = _meta() | {"live_status": "is_live"}
        monkeypatch.setattr(YtdlpProvider, "_extract_sync", lambda self, url: payload)
        resp = authed_client.post(
            "/api/resolve", json={"url": SPACE_URL, "translate": False}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is False
        assert "is_live" in body["error"]

    def test_resolve_rejects_bad_space_id(self, authed_client):
        resp = authed_client.post(
            "/api/resolve", json={"url": "https://x.com/i/spaces/short", "translate": False}
        )
        assert resp.status_code == 400

    def test_twitter_space_not_in_url_fallback_platforms(self):
        """ID 提取确定性，resolve.py 的 by_url 兜底不纳入 twitter_space（锁定决策 8）。"""
        assert "twitter_space" not in URL_FALLBACK_PLATFORMS
