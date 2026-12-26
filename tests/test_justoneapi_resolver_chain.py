"""
JustOneApi 责任链 + 信封对齐 + resolve 端到端测试

覆盖（对应卡面约束 2/4/5/9）：
- token 非空时默认链顺序：抖音/快手/小红书/视频号 = tikhub,justoneapi；
  TikTok/IG/YouTube/Twitter = tikhub,cobalt,justoneapi；PROVIDER_PRIORITY 可覆盖；
- 适配器信封对齐：快手只改写 photos[0].streamManifest → manifest，平台 service
  不改一行；七平台都能选出可播放直链；
- E2E（只打桩 provider 最外层 HTTP，经 POST /api/resolve）：TikHub 全败 + Cobalt
  全败 + JOA code==0 → success 且 provider=justoneapi，七平台 video_url 为第三方
  CDN，视频号 video_url 仍为本服务流端点。

TikHub 桩打在 TikHubProvider._call_endpoint（仓内既有 E2E 惯例，如
test_resolve_wechat_channels_url），Cobalt 桩打在 fetch_video_info，JOA 桩打在
JustOneApiProvider._get（其内部才是 httpx transport）。
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

import app.api.resolve as resolve_mod
from app.core.config import settings
from app.models.video_cache import VideoCache
from app.services.adapters.justoneapi_adapter import JustOneApiAdapter
from app.services.platforms.kuaishou import KuaishouService
from app.services.providers.base import ProviderError
from app.services.providers.cobalt import CobaltProvider
from app.services.providers.justoneapi import JustOneApiProvider
from app.services.providers.tikhub import TikHubProvider
from app.services.video_resolver import VideoResolver

FIXTURES = Path(__file__).parent / "fixtures" / "justoneapi"

JOA_PATH_FIXTURES = {
    "/api/douyin/get-video-detail/v2": "douyin_video",
    "/api/kuaishou/get-video-detail/v2": "kuaishou_video",
    "/api/xiaohongshu/get-note-detail/v6": "xiaohongshu_note",
    "/api/tiktok/get-post-detail/v1": "tiktok_post",
    "/api/youtube/get-video-detail/v1": "youtube_video",
    "/api/instagram/get-post-detail/v1": "instagram_post",
    "/api/twitter/get-post-detail/v1": "twitter_post",
    "/api/weixin-channels/get-video-basic-info/v1": "wechat_basic_info",
    "/api/weixin-channels/get-video-download-url/v1": "wechat_download_url",
}


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


# ----------------------------- 默认链顺序（约束 2） -----------------------------

@pytest.fixture()
def joa_enabled_resolver(justoneapi_token):
    """token 非空时新建 resolver（链在 __init__ 一次性构建）。"""
    return VideoResolver()


def test_default_chain_four_platforms_tikhub_then_justoneapi(joa_enabled_resolver):
    for platform in ("douyin", "kuaishou", "xiaohongshu", "wechat_channels"):
        assert joa_enabled_resolver.get_providers_for_platform(platform) == [
            "tikhub",
            "justoneapi",
        ]


def test_default_chain_cobalt_platforms_three_sources(joa_enabled_resolver):
    for platform in ("tiktok", "instagram", "youtube", "twitter"):
        assert joa_enabled_resolver.get_providers_for_platform(platform) == [
            "tikhub",
            "cobalt",
            "justoneapi",
        ]


def test_other_platforms_unchanged(joa_enabled_resolver):
    assert joa_enabled_resolver.get_providers_for_platform("pinterest") == ["cobalt"]
    assert joa_enabled_resolver.get_providers_for_platform("facebook") == ["cobalt"]
    assert joa_enabled_resolver.get_providers_for_platform("twitter_space") == ["ytdlp"]


def test_priority_override_still_wins(justoneapi_token, monkeypatch):
    """PROVIDER_PRIORITY_TIKTOK=cobalt,tikhub：覆盖仍生效，justoneapi 不被强插。"""
    monkeypatch.setattr(settings, "PROVIDER_PRIORITY_TIKTOK", "cobalt,tikhub")
    try:
        resolver = VideoResolver()
        assert resolver.get_providers_for_platform("tiktok") == ["cobalt", "tikhub"]
    finally:
        monkeypatch.setattr(settings, "PROVIDER_PRIORITY_TIKTOK", "")


# ----------------------------- 信封对齐（约束 9） -----------------------------

# (fixture, video_id, 入站 URL, JOA 路径, 可播放直链)；视频号 video_url 为 None（本服务流端点）。
PLATFORM_CASES = {
    "douyin": ("douyin_video", "7477059950577978636", "https://www.douyin.com/video/7477059950577978636", "/api/douyin/get-video-detail/v2", "https://cdn.example.test/douyin/video.mp4"),
    "kuaishou": ("kuaishou_video", "3xfdpkqyzabcdef", "https://www.kuaishou.com/short-video/3xfdpkqyzabcdef", "/api/kuaishou/get-video-detail/v2", "https://cdn.example.test/kuaishou/video.mp4"),
    "xiaohongshu": ("xiaohongshu_note", "65f2d1a3000000002201cb3b", "https://www.xiaohongshu.com/explore/65f2d1a3000000002201cb3b", "/api/xiaohongshu/get-note-detail/v6", "https://sns-video.example.test/xhs/note.mp4"),
    "tiktok": ("tiktok_post", "7267439653153003782", "https://www.tiktok.com/@someone/video/7267439653153003782", "/api/tiktok/get-post-detail/v1", "https://cdn.example.test/tiktok/video.mp4"),
    "youtube": ("youtube_video", "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "/api/youtube/get-video-detail/v1", "https://cdn.example.test/youtube/videoplayback_720.mp4"),
    "instagram": ("instagram_post", "C0abcdefghIj", "https://www.instagram.com/reel/C0abcdefghIj/", "/api/instagram/get-post-detail/v1", "https://cdn.example.test/instagram/video.mp4"),
    "twitter": ("twitter_post", "1700000000000000000", "https://x.com/twauthor/status/1700000000000000000", "/api/twitter/get-post-detail/v1", "https://cdn.example.test/twitter/720x1280.mp4"),
    "wechat_channels": ("wechat_basic_info", "", "https://weixin.qq.com/sph/AOzokRxWHz", "/api/weixin-channels/get-video-basic-info/v1", None),
}


@pytest.mark.parametrize("platform", sorted(PLATFORM_CASES))
def test_adapter_aligns_and_picks_playable_url(platform):
    fixture, video_id, resolve_url, _joa_path, expected_url = PLATFORM_CASES[platform]
    # original_url 喂入站 URL：视频号对齐依赖其中的 sph 短码。
    info = JustOneApiAdapter().adapt(
        load(fixture), platform, video_id, original_url=resolve_url
    )
    assert info is not None
    assert info.provider == "justoneapi"
    assert info.platform == platform
    if platform == "wechat_channels":
        assert info.video_url == "/api/stream/wechat_channels/AOzokRxWHz"
    else:
        assert info.video_url == expected_url
    assert info.video_id


def test_adapter_kuaishou_rewrites_only_stream_manifest():
    """快手 JOA 信封：photos[0].streamManifest → data.photo.manifest，其余键保留。"""
    adapter = JustOneApiAdapter()
    data = load("kuaishou_video")["data"]
    aligned = adapter._align_kuaishou(data)
    photo = aligned["data"]["photo"]
    assert "manifest" in photo and "streamManifest" not in photo
    assert photo["manifest"] == data["photos"][0]["streamManifest"]


def test_adapter_wechat_channels_builds_stream_url():
    """视频号：adapter 按原始分享链接拼 params.share_url，video_url 仍为本服务流端点，
    JOA download_url 不回传客户端。"""
    info = JustOneApiAdapter().adapt(
        load("wechat_basic_info"),
        "wechat_channels",
        "",
        original_url="https://weixin.qq.com/sph/AOzokRxWHz",
    )
    assert info is not None
    assert info.provider == "justoneapi"
    assert info.video_url == "/api/stream/wechat_channels/AOzokRxWHz"
    assert info.video_id == "14998022876670594427"
    raw = json.dumps(info.raw_data)
    assert "media.example.test" not in raw  # download_url 不进 VideoInfo


def test_adapter_audio_mode_not_supported():
    assert (
        JustOneApiAdapter().adapt(
            load("youtube_video"), "youtube", "dQw4w9WgXcQ", download_mode="audio"
        )
        is None
    )


def test_adapter_unsupported_platform_returns_none():
    assert JustOneApiAdapter().adapt({"code": 0, "data": {}}, "pinterest", "1") is None


def test_adapter_missing_data_returns_none():
    assert JustOneApiAdapter().adapt({"code": 0}, "douyin", "1") is None


def test_adapter_xiaohongshu_list_data_and_guards():
    """#124：仅 xiaohongshu 兼容 data 为非空 list[dict]；空/非法或其他平台 list 仍返回 None。"""
    adapter = JustOneApiAdapter()
    xhs_note = load("xiaohongshu_note")["data"]
    info = adapter.adapt(
        {"code": 0, "data": [xhs_note]},
        "xiaohongshu",
        "65f2d1a3000000002201cb3b",
    )
    assert info is not None
    assert info.provider == "justoneapi"
    assert info.platform == "xiaohongshu"
    assert info.video_url == "https://sns-video.example.test/xhs/note.mp4"

    assert adapter.adapt({"code": 0, "data": []}, "xiaohongshu", "n1") is None
    assert adapter.adapt({"code": 0, "data": [{}]}, "xiaohongshu", "n1") is None
    assert adapter.adapt({"code": 0, "data": ["bad"]}, "xiaohongshu", "n1") is None
    assert adapter.adapt({"code": 0, "data": None}, "xiaohongshu", "n1") is None
    assert adapter.adapt({"code": 0, "data": {}}, "xiaohongshu", "n1") is None
    assert (
        adapter.adapt({"code": 0, "data": [load("douyin_video")["data"]]}, "douyin", "1")
        is None
    )


def test_adapter_tiktok_maps_pascal_case_bitrate():
    info = JustOneApiAdapter().adapt(
        load("tiktok_post"), "tiktok", "7267439653153003782", original_url=""
    )
    assert info.video_url == "https://cdn.example.test/tiktok/video.mp4"  # play_addr_h264 优先
    assert info.width == 1080 and info.height == 1920


def test_adapter_tiktok_uses_bitrate_when_play_addr_struct_missing():
    fixture = load("tiktok_post")
    video = fixture["data"]["video"]
    expected_url = video["bitrateInfo"][0]["PlayAddr"]["UrlList"][0]
    assert expected_url == "https://cdn.example.test/tiktok/h264_720.mp4"
    video.pop("PlayAddrStruct")

    adapter = JustOneApiAdapter()
    aligned = adapter._align_tiktok(fixture["data"])
    assert "play_addr_h264" not in aligned["data"]["aweme_detail"]["video"]
    info = adapter.adapt(fixture, "tiktok", "7267439653153003782")
    assert info is not None
    assert info.video_url
    assert info.video_url == expected_url


def test_adapter_kuaishou_fails_without_stream_manifest():
    fixture = load("kuaishou_video")
    fixture["data"]["photos"][0].pop("streamManifest")
    assert JustOneApiAdapter().adapt(fixture, "kuaishou", "3x") is None


def test_adapter_twitter_portrait_quality_uses_short_side():
    """#101：JOA 竖屏 720x1280 推文解析出的顶层与变体 quality 均为短边 720p。"""
    info = JustOneApiAdapter().adapt(
        load("twitter_post"), "twitter", "1700000000000000000"
    )
    assert info is not None
    assert info.width == 720 and info.height == 1280
    assert info.quality == "720p"
    assert [v["quality"] for v in info.variants] == ["720p", "720p"]


def test_adapter_instagram_v1_missing_view_count_is_none():
    """#101：JOA Instagram v1 夹具缺少播放量字段时 view_count 为 None 而非 0。"""
    info = JustOneApiAdapter().adapt(
        load("instagram_post"), "instagram", "C0abcdefghIj"
    )
    assert info is not None
    assert info.view_count is None


def test_adapter_kuaishou_maps_snake_case_author_without_overwriting_camel():
    """#97：_align_kuaishou 补齐蛇形作者字段且不覆盖已有驼峰键，TikHub 夹具不变。"""
    adapter = JustOneApiAdapter()
    info = adapter.adapt(load("kuaishou_video"), "kuaishou", "3xfdpkqyzabcdef")
    assert info is not None
    assert info.author_name == "快手示例作者"
    assert info.video_url == "https://cdn.example.test/kuaishou/video.mp4"

    with_uid = load("kuaishou_video")
    with_uid["data"]["photos"][0]["user_id"] = 1537860739
    info_uid = adapter.adapt(with_uid, "kuaishou", "3xfdpkqyzabcdef")
    assert info_uid is not None
    assert info_uid.author_id == "1537860739"

    both = load("kuaishou_video")
    both["data"]["photos"][0].update(
        {"userName": "已有驼峰作者", "userId": "999", "user_id": 111}
    )
    info_camel = adapter.adapt(both, "kuaishou", "3xfdpkqyzabcdef")
    assert info_camel is not None
    assert info_camel.author_name == "已有驼峰作者"
    assert info_camel.author_id == "999"

    tikhub_fixture = json.loads(
        (FIXTURES.parent / "kuaishou" / "web_v2_video.json").read_text(encoding="utf-8")
    )
    tikhub_info = KuaishouService("k", "b")._parse_response(tikhub_fixture)
    assert tikhub_info is not None
    assert tikhub_info.author_name == "测试用户"
    assert tikhub_info.author_id == "3x78tdkxcz6zkk2"


def test_adapter_wechat_channels_normalizes_and_rejects_mp_weixin():
    """#94：JOA 适配器复用统一 sph 提取规则，规范化变体并拒绝 mp.weixin.qq.com。"""
    adapter = JustOneApiAdapter()
    info = adapter.adapt(
        load("wechat_basic_info"),
        "wechat_channels",
        "",
        original_url="https://www.weixin.qq.com/sph/AOzokRxWHz/?foo=1",
    )
    assert info is not None
    assert info.video_url == "/api/stream/wechat_channels/AOzokRxWHz"
    assert (
        adapter.adapt(
            load("wechat_basic_info"),
            "wechat_channels",
            "",
            original_url="https://mp.weixin.qq.com/sph/AOzokRxWHz",
        )
        is None
    )
    assert (
        adapter.adapt(
            load("wechat_basic_info"),
            "wechat_channels",
            "",
            original_url="https://weixin.qq.com/sph/a-b",
        )
        is None
    )


# ----------------------------- E2E：POST /api/resolve（约束 4/5） -----------------------------

@pytest.fixture()
def joa_e2e(monkeypatch, justoneapi_token):
    """TikHub/Cobalt 全败、JOA 回 fixture；重置 resolve 单例让新链生效。"""
    joa_calls: list[dict] = []

    async def tikhub_down(self, name, path, params, per_timeout):
        raise ProviderError("stub: tikhub down")

    async def cobalt_down(self, *args, **kwargs):
        raise ProviderError("stub: cobalt down")

    async def joa_stub(self, path, params, *, allow_list=False):
        joa_calls.append({"path": path, "params": dict(params)})
        fixture = JOA_PATH_FIXTURES.get(path)
        assert fixture, f"unexpected JOA path {path}"
        return load(fixture)

    monkeypatch.setattr(TikHubProvider, "_call_endpoint", tikhub_down)
    monkeypatch.setattr(CobaltProvider, "fetch_video_info", cobalt_down)
    monkeypatch.setattr(JustOneApiProvider, "_get", joa_stub)
    monkeypatch.setattr(resolve_mod, "_video_resolver", None)
    yield joa_calls
    resolve_mod._video_resolver = None


@pytest.mark.parametrize("platform", sorted(PLATFORM_CASES))
def test_resolve_falls_back_to_justoneapi(authed_client, joa_e2e, platform):
    fixture, _vid, url, expected_path, expected_video_url = PLATFORM_CASES[platform]
    resp = authed_client.post(
        "/api/resolve",
        json={"url": url, "translate": False, "force_refresh": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True, body
    assert body["data"]["provider"] == "justoneapi"

    paths = [c["path"] for c in joa_e2e]
    assert paths == [expected_path]  # 每平台一次成功只打一枪
    assert all("share-url-transfer" not in p for p in paths)

    video_url = body["data"]["video_url"]
    if platform == "wechat_channels":
        assert video_url.endswith("/api/stream/wechat_channels/AOzokRxWHz")
    else:
        assert video_url == expected_video_url
        assert not video_url.startswith("http://testserver/")
        assert "/api/" not in video_url


def test_wechat_resolve_never_hits_download_endpoint(authed_client, joa_e2e):
    """resolve 级视频号只要元数据：download-url 留给 stream 层，不重复付费。"""
    resp = authed_client.post(
        "/api/resolve",
        json={
            "url": "https://weixin.qq.com/sph/AOzokRxWHz",
            "translate": False,
            "force_refresh": True,
        },
    )
    assert resp.status_code == 200 and resp.json()["success"]
    assert [c["path"] for c in joa_e2e] == [
        "/api/weixin-channels/get-video-basic-info/v1"
    ]


def test_all_sources_down_returns_failure(authed_client, monkeypatch, justoneapi_token):
    """TikHub/Cobalt/JOA 全败：resolve 返回 success=false（JOA 失败当 retryable）。"""
    async def tikhub_down(self, name, path, params, per_timeout):
        raise ProviderError("stub: tikhub down")

    async def cobalt_down(self, *args, **kwargs):
        raise ProviderError("stub: cobalt down")

    async def joa_down(self, path, params):
        raise ProviderError("JustOneAPI business error code=500 (path=x)")

    monkeypatch.setattr(TikHubProvider, "_call_endpoint", tikhub_down)
    monkeypatch.setattr(CobaltProvider, "fetch_video_info", cobalt_down)
    monkeypatch.setattr(JustOneApiProvider, "_get", joa_down)
    monkeypatch.setattr(resolve_mod, "_video_resolver", None)
    try:
        resp = authed_client.post(
            "/api/resolve",
            json={
                "url": "https://www.douyin.com/video/7477059950577978636",
                "translate": False,
                "force_refresh": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is False
        assert "justoneapi" in body["error"]
    finally:
        resolve_mod._video_resolver = None


def test_youtube_audio_skips_justoneapi_http_and_video_still_falls_back(
    authed_client, db, monkeypatch, justoneapi_token
):
    """#93：YouTube audio 在前两源失败时零 JOA HTTP 调用且不写缓存；video 模式仍调用一次。"""
    joa_http_calls: list[dict] = []

    async def tikhub_down(self, name, path, params, per_timeout):
        raise ProviderError("stub: tikhub down")

    async def cobalt_down(self, *args, **kwargs):
        raise ProviderError("stub: cobalt down")

    class _FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, **kwargs):
            joa_http_calls.append({"url": url, "params": dict(params or {})})
            return httpx.Response(
                200,
                content=json.dumps(load("youtube_video")).encode("utf-8"),
                headers={"content-type": "application/json"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(TikHubProvider, "_call_endpoint", tikhub_down)
    monkeypatch.setattr(CobaltProvider, "fetch_video_info", cobalt_down)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeHttpClient)
    monkeypatch.setattr(resolve_mod, "_video_resolver", None)
    yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    try:
        audio_resp = authed_client.post(
            "/api/resolve",
            json={
                "url": yt_url,
                "translate": False,
                "force_refresh": True,
                "download_mode": "audio",
            },
        )
        assert audio_resp.status_code == 200
        audio_body = audio_resp.json()
        assert audio_body["success"] is False
        assert "Failed to adapt" not in audio_body["error"]
        assert "justoneapi" not in audio_body["error"]
        assert joa_http_calls == []
        assert (
            db.query(VideoCache).filter(VideoCache.video_id == "dQw4w9WgXcQ").all()
            == []
        )

        video_resp = authed_client.post(
            "/api/resolve",
            json={
                "url": yt_url,
                "translate": False,
                "force_refresh": True,
                "download_mode": "video",
            },
        )
        assert video_resp.status_code == 200
        video_body = video_resp.json()
        assert video_body["success"] is True, video_body
        assert video_body["data"]["provider"] == "justoneapi"
        assert len(joa_http_calls) == 1
        assert "/api/youtube/get-video-detail/v1" in joa_http_calls[0]["url"]
    finally:
        resolve_mod._video_resolver = None
