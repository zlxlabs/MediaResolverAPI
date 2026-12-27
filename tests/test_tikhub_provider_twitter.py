"""TikHub X/Twitter adapter, chain, and API wiring tests."""

import json
from pathlib import Path

import pytest

from app.services.platforms.twitter import TwitterService
from app.services.providers.base import ProviderError, TerminalError, VideoNotFoundError
from app.services.providers.tikhub import TikHubProvider
from app.services.video_resolver import VideoResolver


FIXTURES = Path(__file__).parent / "fixtures" / "twitter"
TWEET_ID = "2098782845183410287"
TWEET_URL = f"https://x.com/0xCodez/status/{TWEET_ID}?s=20"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("text_source", ["both", "text", "display_text"])
def test_parser_uses_display_title_and_preserves_full_tweet(text_source):
    raw = load("tweet_video")
    full = "A" * 81 + " #full\n全文第二行"
    display = "B" * 81 + " @handle\u2028显示文案第二行"
    raw["data"].update(
        text=full if text_source != "display_text" else "",
        display_text=display if text_source != "text" else "",
    )
    info = TwitterService("k", "b")._parse_response(raw)
    assert info is not None
    assert info.title == ("A" if text_source == "text" else "B") * 79 + "…"
    assert info.description == (display if text_source == "display_text" else full)


def test_parser_falls_back_to_text_when_display_text_derives_empty_title():
    raw = load("tweet_video")
    full = "正文里的有效标题与详情\n第二行 #话题"
    display = "#纯话题 @someone https://t.co/abc"
    raw["data"].update(text=full, display_text=display)

    info = TwitterService("k", "b")._parse_response(raw)

    assert info is not None
    assert info.title == "正文里的有效标题与详情"
    assert info.description == full


def test_parser_picks_highest_mp4():
    info = TwitterService("k", "b")._parse_response(load("tweet_video"))
    assert info is not None
    assert info.video_url.endswith("twitter_1080.mp4")
    assert info.video_url.endswith(".mp4")
    assert info.quality == "1080p"
    assert info.width == 1920
    assert info.height == 1080


def test_parser_exposes_all_mp4_variants_sorted_by_bitrate():
    info = TwitterService("k", "b")._parse_response(load("tweet_video"))

    assert info is not None
    assert info.variants == [
        {
            "url": "https://video.twimg.com/amplify_video/fake/avc1/480x270/twitter_270.mp4",
            "bitrate": 256000,
            "width": 480,
            "height": 270,
            "quality": "270p",
        },
        {
            "url": "https://video.twimg.com/amplify_video/fake/avc1/640x360/twitter_360.mp4",
            "bitrate": 832000,
            "width": 640,
            "height": 360,
            "quality": "360p",
        },
        {
            "url": "https://video.twimg.com/amplify_video/fake/avc1/1280x720/twitter_720.mp4",
            "bitrate": 2176000,
            "width": 1280,
            "height": 720,
            "quality": "720p",
        },
        {
            "url": "https://video.twimg.com/amplify_video/fake/avc1/1920x1080/twitter_1080.mp4",
            "bitrate": 10368000,
            "width": 1920,
            "height": 1080,
            "quality": "1080p",
        },
    ]


def test_parser_sorts_invalid_bitrates_last_and_ties_by_short_side():
    payload = load("tweet_video")
    payload["data"]["media"]["video"][0]["variants"] = [
        {
            "content_type": "video/mp4",
            "bitrate": 0,
            "url": "https://video.twimg.com/fake/1920x1080/zero.mp4",
        },
        {
            "content_type": "video/mp4",
            "bitrate": 1000,
            "url": "https://video.twimg.com/fake/1280x720/high.mp4",
        },
        {
            "content_type": "video/mp4",
            "bitrate": 1000,
            "url": "https://video.twimg.com/fake/640x360/low.mp4",
        },
        {
            "content_type": "video/mp4",
            "bitrate": "unknown",
            "url": "https://video.twimg.com/fake/480x270/unknown.mp4",
        },
    ]

    info = TwitterService("k", "b")._parse_response(payload)

    assert info is not None
    assert [
        (variant["bitrate"], variant["width"], variant["height"])
        for variant in info.variants
    ] == [
        (1000, 640, 360),
        (1000, 1280, 720),
        (None, 480, 270),
        (None, 1920, 1080),
    ]


def test_parser_picks_highest_mp4_across_videos():
    info = TwitterService("k", "b")._parse_response(load("tweet_multi_video"))
    assert info is not None
    assert info.video_url.endswith("multi_high.mp4")
    assert info.quality == "1080p"


def test_parser_skips_hls_only_first_video():
    payload = load("tweet_multi_video")
    payload["data"]["media"]["video"][0]["variants"] = [{
        "content_type": "application/x-mpegURL",
        "url": "https://video.twimg.com/amplify_video/fake/multi_first.m3u8",
    }]
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("multi_high.mp4")


def test_parser_duration_is_seconds():
    info = TwitterService("k", "b")._parse_response(load("tweet_video"))
    assert info is not None
    assert info.duration == 1595


def test_parser_maps_twitter_metadata():
    info = TwitterService("k", "b")._parse_response(load("tweet_video"))
    assert info is not None
    assert info.platform == "twitter"
    assert info.video_id == TWEET_ID
    assert info.title == "workshop about agent swarms"
    assert info.description == "workshop about agent swarms"
    assert info.view_count == 504166
    assert info.like_count == 1847
    assert info.comment_count == 63
    assert info.share_count == 299
    assert info.collect_count == 4450
    assert info.author_name == "Codez"
    assert info.author_id == "0xCodez"
    assert info.create_time is not None


@pytest.mark.parametrize("fixture", ["empty", "tweet_photo", "tweet_hls_only", "tweet_quoted_only"])
def test_parser_rejects_non_video_posts(fixture):
    assert TwitterService("k", "b")._parse_response(load(fixture)) is None


def test_parser_uses_entities_video_when_primary_media_is_missing():
    payload = load("tweet_video")
    payload["data"].pop("media")
    payload["data"]["entities"] = {
        "media": [{
            "type": "video",
            "video_info": payload["data"]["quoted"]["media"]["video"][0],
        }],
    }
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("quoted_must_not_win.mp4")


@pytest.mark.parametrize("fixture", ["empty", "tweet_photo", "tweet_video"])
def test_classify_never_terminal(fixture):
    assert TikHubProvider._classify_twitter(load(fixture)) != "terminal"


def test_has_playable_uses_twitter_parser(monkeypatch):
    calls = []
    original = TwitterService._parse_response

    def wrapped(self, data):
        calls.append(data)
        return original(self, data)

    monkeypatch.setattr(TwitterService, "_parse_response", wrapped)
    provider = TikHubProvider()
    assert provider._twitter_has_playable(load("tweet_video")) is True
    assert provider._twitter_has_playable(load("tweet_photo")) is False
    assert len(calls) == 2


def _provider_with(monkeypatch, response):
    provider = TikHubProvider()
    calls = []

    async def fake_call(self, name, path, params, per_timeout):
        calls.append({"name": name, "path": path, "params": params})
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(TikHubProvider, "_call_endpoint", fake_call)
    return provider, calls


async def test_twitter_chain_hits_single_endpoint(monkeypatch):
    provider, calls = _provider_with(monkeypatch, load("tweet_video"))
    data = await provider.fetch_video_info("twitter", TWEET_ID, TWEET_URL)
    assert data == load("tweet_video")
    assert calls == [{
        "name": "web_detail",
        "path": "/api/v1/twitter/web/fetch_tweet_detail",
        "params": {"tweet_id": TWEET_ID},
    }]


@pytest.mark.parametrize("fixture", ["empty", "tweet_photo", "tweet_hls_only", "tweet_quoted_only"])
async def test_twitter_chain_failures_are_not_terminal(monkeypatch, fixture):
    provider, calls = _provider_with(monkeypatch, load(fixture))
    with pytest.raises(VideoNotFoundError) as exc_info:
        await provider.fetch_video_info("twitter", TWEET_ID, TWEET_URL)
    assert not isinstance(exc_info.value, TerminalError)
    assert len(calls) == 1


async def test_twitter_http_error_is_not_terminal(monkeypatch):
    provider, calls = _provider_with(monkeypatch, ProviderError("boom"))
    with pytest.raises(VideoNotFoundError) as exc_info:
        await provider.fetch_video_info("twitter", TWEET_ID, TWEET_URL)
    assert not isinstance(exc_info.value, TerminalError)
    assert len(calls) == 1


async def test_resolver_falls_back_to_cobalt(monkeypatch):
    resolver = VideoResolver()

    async def tikhub_failure(*args, **kwargs):
        raise VideoNotFoundError("no playable tweet")

    async def cobalt_success(*args, **kwargs):
        return {
            "status": "redirect",
            "url": "https://cdn.example/twitter_fallback.mp4",
            "filename": "twitter_fallback.mp4",
        }

    monkeypatch.setattr(resolver.tikhub_provider, "fetch_video_info", tikhub_failure)
    monkeypatch.setattr(resolver.cobalt_provider, "fetch_video_info", cobalt_success)
    info, provider = await resolver.resolve("twitter", TWEET_ID, TWEET_URL)

    assert provider == "cobalt"
    assert info.platform == "twitter"
    assert info.video_url.endswith("twitter_fallback.mp4")


def test_resolve_and_platforms_are_wired(authed_client, monkeypatch):
    import app.services.providers.tikhub as tikhub_module

    async def fake_call(self, name, path, params, per_timeout):
        assert path == "/api/v1/twitter/web/fetch_tweet_detail"
        assert params == {"tweet_id": TWEET_ID}
        return load("tweet_video")

    monkeypatch.setattr(tikhub_module.TikHubProvider, "_call_endpoint", fake_call)

    platforms = authed_client.get("/api/platforms")
    assert platforms.status_code == 200
    assert platforms.json()["platforms"]["twitter"] == ["tikhub", "cobalt"]

    response = authed_client.post(
        "/api/resolve",
        json={"url": TWEET_URL, "translate": False},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["platform"] == "twitter"
    assert payload["data"]["video_id"] == TWEET_ID
    assert payload["data"]["video_url"].endswith("twitter_1080.mp4")
    assert payload["data"]["provider"] == "tikhub"


def test_parser_malformed_bitrate_falls_soft_and_prefers_valid():
    payload = load("tweet_video")
    payload["data"]["media"]["video"][0]["variants"] = [{
        "content_type": "video/mp4",
        "url": "https://video.twimg.com/fake_unknown_bitrate.mp4",
        "bitrate": "unknown",
    }]
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url == "https://video.twimg.com/fake_unknown_bitrate.mp4"
    assert info.variants == [{
        "url": "https://video.twimg.com/fake_unknown_bitrate.mp4",
        "bitrate": None,
        "width": 1920,
        "height": 1080,
        "quality": "1080p",
    }]

    payload["data"]["media"]["video"][0]["variants"].append({
        "content_type": "video/mp4",
        "url": "https://video.twimg.com/fake_valid_bitrate.mp4",
        "bitrate": 832000,
    })
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url == "https://video.twimg.com/fake_valid_bitrate.mp4"
    assert TwitterService._variant_bitrate({"bitrate": "unknown"}) == 0


def test_parser_malformed_duration_falls_soft():
    payload = load("tweet_video")
    payload["data"]["media"]["video"][0]["duration"] = "unknown"
    payload["data"]["media"]["video"][0].pop("duration_millis", None)
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.duration is None
    assert info.video_url.endswith("twitter_1080.mp4")


def test_parser_malformed_created_at_falls_soft():
    payload = load("tweet_video")
    payload["data"]["created_at"] = "unknown"
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.create_time is None
    assert info.publish_time == "unknown"
    assert info.video_url.endswith("twitter_1080.mp4")


def test_parser_malformed_metadata_interop_with_tikhub_provider():
    payload = load("tweet_video")
    payload["data"]["created_at"] = "unknown"
    payload["data"]["media"]["video"][0]["duration"] = "unknown"
    payload["data"]["media"]["video"][0].pop("duration_millis", None)
    payload["data"]["media"]["video"][0]["variants"] = [{
        "content_type": "video/mp4",
        "url": "https://video.twimg.com/only_variant.mp4",
        "bitrate": "unknown",
    }]
    provider = TikHubProvider()
    assert provider._twitter_has_playable(payload) is True

    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url == "https://video.twimg.com/only_variant.mp4"
    assert info.duration is None
    assert info.create_time is None


def test_parser_caps_at_1080p():
    payload = load("tweet_video")
    payload["data"]["media"]["video"][0]["variants"] = [
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/1280x720/twitter_720.mp4",
            "bitrate": 2176000,
        },
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/1920x1080/twitter_1080.mp4",
            "bitrate": 10368000,
        },
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/3840x2160/twitter_2160.mp4",
            "bitrate": 25000000,
        },
    ]
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("twitter_1080.mp4")
    assert info.width == 1920
    assert info.height == 1080
    assert info.quality == "1080p"


def test_parser_falls_back_above_1080_when_no_1080():
    payload = load("tweet_video")
    payload["data"]["media"]["video"][0]["variants"] = [
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/3840x2160/twitter_2160.mp4",
            "bitrate": 25000000,
        },
    ]
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("twitter_2160.mp4")
    assert info.width == 3840
    assert info.height == 2160

    # 超过 1080 的多档中，退而求其次选短边最小的那档（1440p 优于 2160p）
    payload["data"]["media"]["video"][0]["variants"].append({
        "content_type": "video/mp4",
        "url": "https://video.twimg.com/amplify_video/fake/avc1/2560x1440/twitter_1440.mp4",
        "bitrate": 15000000,
    })
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("twitter_1440.mp4")
    assert info.width == 2560
    assert info.height == 1440


def test_parser_unknown_resolution_pool_order():
    # <=1080p 优于 unknown；unknown 优于 >1080p
    payload = load("tweet_video")
    payload["data"]["media"]["video"][0].pop("original_info", None)

    # 1. unknown vs >1080p -> unknown wins
    payload["data"]["media"]["video"][0]["variants"] = [
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/no_dim_unknown.mp4",
            "bitrate": 5000000,
        },
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/3840x2160/twitter_2160.mp4",
            "bitrate": 25000000,
        },
    ]
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("no_dim_unknown.mp4")

    # 2. 720p vs unknown -> 720p wins (<=1080p priority)
    payload["data"]["media"]["video"][0]["variants"].append({
        "content_type": "video/mp4",
        "url": "https://video.twimg.com/amplify_video/fake/avc1/1280x720/twitter_720.mp4",
        "bitrate": 2000000,
    })
    info = TwitterService("k", "b")._parse_response(payload)
    assert info is not None
    assert info.video_url.endswith("twitter_720.mp4")


def test_parser_portrait_quality_uses_short_side_and_unknown_is_none():
    """#101：竖屏 quality 标签按短边计算；宽高未知时为 None（非 "0p"）。"""
    portrait = load("tweet_video")
    portrait["data"]["media"]["video"][0]["original_info"] = {
        "width": 720,
        "height": 1280,
    }
    portrait["data"]["media"]["video"][0]["variants"] = [
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/360x640/portrait_360.mp4",
            "bitrate": 832000,
        },
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/avc1/720x1280/portrait_720.mp4",
            "bitrate": 2176000,
        },
    ]
    info = TwitterService("k", "b")._parse_response(portrait)
    assert info is not None
    assert info.width == 720 and info.height == 1280
    assert info.quality == "720p"
    assert [v["quality"] for v in info.variants] == ["360p", "720p"]

    unknown = load("tweet_video")
    unknown["data"]["media"]["video"][0].pop("original_info", None)
    unknown["data"]["media"]["video"][0]["variants"] = [
        {
            "content_type": "video/mp4",
            "url": "https://video.twimg.com/amplify_video/fake/no_dim.mp4",
            "bitrate": 1000000,
        }
    ]
    unknown_info = TwitterService("k", "b")._parse_response(unknown)
    assert unknown_info is not None
    assert unknown_info.quality is None
    assert unknown_info.variants[0]["quality"] is None

    # 单边为 0 时短边也为 0，同样返回 None
    unknown["data"]["media"]["video"][0]["original_info"] = {"width": 0, "height": 1280}
    partial_info = TwitterService("k", "b")._parse_response(unknown)
    assert partial_info is not None
    assert partial_info.quality is None
    assert partial_info.variants[0]["quality"] is None
