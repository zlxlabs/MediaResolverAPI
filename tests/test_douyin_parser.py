"""
抖音解析器测试

验证 DouyinService._parse_response 的 schema 自适应：
- web v1 / web v2 / app v3 的根是 data.aweme_detail
- hybrid 的根是 data 本身
一个解析器需通吃这三种结构（codex #11 schema-detecting parsing）。
"""

import json
from pathlib import Path

import pytest

from app.services.platforms.douyin import DouyinService

FIXTURES = Path(__file__).parent / "fixtures" / "douyin"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture()
def service():
    return DouyinService(api_key="test", api_base="https://api.tikhub.io")


# 三种真实响应结构都应解析出无水印直链
@pytest.mark.parametrize("fixture", ["web_v1", "web_v2", "app_v3", "hybrid"])
def test_parse_real_response_yields_video_url(service, fixture):
    info = service._parse_response(load(fixture))
    assert info is not None, f"{fixture} 应能解析"
    assert info.platform == "douyin"
    assert info.video_id == "7592102779420115355"
    assert info.video_url.startswith("http"), f"{fixture} 应有无水印直链"
    assert info.width > 0 and info.height > 0
    assert info.like_count == 120  # digg_count，跨端点一致
    assert info.duration == 36


@pytest.mark.parametrize(("detail_ms", "video_ms", "expected"), [
    ("36934", 1000, 36),
    (None, 999, 0),
    (None, None, None),
    (0, None, None),
    (None, -1, None),
    (1250.5, None, 1),
    (0, 42000, 42),
    (-5000, 42000, 42),
    ("not-a-number", 42000, 42),
    ("", 42000, 42),
    (-1, 0, None),
    ("bad", "also-bad", None),
])
def test_duration_uses_detail_then_video_milliseconds(service, detail_ms, video_ms, expected):
    raw = load("web_v1")
    detail = raw["data"]["aweme_detail"]
    detail.pop("duration")
    detail["video"].pop("duration")
    if detail_ms is not None:
        detail["duration"] = detail_ms
    if video_ms is not None:
        detail["video"]["duration"] = video_ms
    info = service._parse_response(raw)
    assert info is not None and info.duration == expected


@pytest.mark.parametrize("has_native", [True, False])
def test_title_prefers_native_when_available_and_keeps_caption(service, has_native):
    raw = load("web_v1")
    detail = raw["data"]["aweme_detail"]
    caption = "长" * 41 + "#话题\r\n第二行"
    detail.update(desc=caption, item_title="原生\r\n#标题 @作者" if has_native else "")
    info = service._parse_response(raw)
    assert info is not None
    assert info.title == ("原生 #标题 @作者" if has_native else "长" * 39 + "…")
    assert info.description == caption


def test_parse_hybrid_root_is_data_itself(service):
    """hybrid 的 detail 直接铺在 data 上（无 aweme_detail 包裹），仍应解析成功。"""
    raw = load("hybrid")
    assert "aweme_detail" not in raw["data"]  # 确认结构假设
    assert "aweme_id" in raw["data"]
    info = service._parse_response(raw)
    assert info is not None and info.video_url.startswith("http")


@pytest.mark.parametrize("fixture", ["private_reason5", "partial_reason10", "empty"])
def test_parse_unusable_response_returns_none(service, fixture):
    """无 detail（私密/部分可见/空）应返回 None，由上层判定降级/终态。"""
    assert service._parse_response(load(fixture)) is None


@pytest.mark.parametrize("fixture", ["app_v3", "hybrid"])
def test_default_prefers_play_addr_h264_over_hevc_bit_rate(service, fixture):
    """#88：未指定 quality 时优先使用 play_addr_h264，避免误选 H.265 档位。"""
    raw = load(fixture)
    detail = raw["data"].get("aweme_detail") or raw["data"]
    expected_url = detail["video"]["play_addr_h264"]["url_list"][0]

    info = service._parse_response(raw)

    assert info is not None
    assert info.video_url == expected_url
    assert info.quality == "h264_original"
    assert info.quality != "adapt_lowest_720_1"
    assert info.width == 720 and info.height == 1280


def test_default_web_v1_url_and_bit_rate_h265_fallback(service):
    """#88：web_v1 仍返回 normal_720_0 URL；无 play_addr_h264 时优先非 H.265，全 H.265 时优雅回落。"""
    web_v1 = load("web_v1")
    normal_720 = web_v1["data"]["aweme_detail"]["video"]["bit_rate"][0]
    expected_normal_url = normal_720["play_addr"]["url_list"][0]

    info = service._parse_response(web_v1)
    assert info is not None
    assert info.video_url == expected_normal_url

    # 删除 play_addr_h264 且将 H.265 档位前置，应跳过 is_h265==1 或 is_bytevc1==1
    reordered = load("web_v1")
    video = reordered["data"]["aweme_detail"]["video"]
    video.pop("play_addr_h264")
    hevc_only_h265 = {**video["bit_rate"][4], "is_h265": 1, "is_bytevc1": 0}
    hevc_only_bytevc1 = {**video["bit_rate"][5], "is_h265": 0, "is_bytevc1": 1}
    video["bit_rate"] = [hevc_only_h265, hevc_only_bytevc1, *video["bit_rate"][:4]]

    info_no_h264_field = service._parse_response(reordered)
    assert info_no_h264_field is not None
    assert info_no_h264_field.video_url == expected_normal_url
    assert info_no_h264_field.quality == "normal_720_0"

    # 删除 play_addr_h264 且只剩 H.265 档位时回落第一档而不抛错
    hevc_only = load("app_v3")
    hevc_video = hevc_only["data"]["aweme_detail"]["video"]
    hevc_video.pop("play_addr_h264")
    expected_fallback_url = hevc_video["bit_rate"][0]["play_addr"]["url_list"][0]

    fallback_info = service._parse_response(hevc_only)
    assert fallback_info is not None
    assert fallback_info.video_url == expected_fallback_url
    assert fallback_info.quality == "adapt_lowest_720_1"


def test_quality_cap_prefers_non_h265_and_relaxes_when_hevc_only(service):
    """#88：指定 quality 时先在非 H.265 候选中按上限选流，无 H.264 候选时再放宽到 H.265。"""
    raw = load("web_v1")
    bit_rates = raw["data"]["aweme_detail"]["video"]["bit_rate"]
    # 故意把 H.265 档位码率抬高到高于 H.264，锁定非 H.265 优先而非纯按码率选流
    bit_rates[4]["bit_rate"] = 9_999_999  # adapt_lowest_720_1 (is_h265=1)
    bit_rates[5]["bit_rate"] = 9_999_999  # adapt_540_1 (is_h265=1)

    info_720 = service._parse_response(raw, quality="720p")
    info_540 = service._parse_response(raw, quality="540p")

    assert info_720 is not None and info_720.quality == "normal_720_0"
    assert info_540 is not None and info_540.quality == "low_540_0"

    # 全 H.265 候选时放宽到 H.265
    hevc_capped = service._parse_response(load("app_v3"), quality="540p")
    assert hevc_capped is not None
    assert hevc_capped.quality == "adapt_540_1"
    assert hevc_capped.width == 576 and hevc_capped.height == 1024
