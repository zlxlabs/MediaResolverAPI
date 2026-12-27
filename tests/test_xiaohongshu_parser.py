"""
小红书 schema 自适应解析器测试

覆盖三种响应结构（app_v2 / web_v3 camelCase / 旧端点）解析到统一 VideoInfo，
以及双名字段兼容（masterUrl/master_url、width/weight）与计数文本解析。
"""

import json
from pathlib import Path

import pytest

from app.services.platforms.xiaohongshu import XiaohongshuService

FIXTURES = Path(__file__).parent / "fixtures" / "xiaohongshu"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture()
def svc():
    return XiaohongshuService("k", "https://api.tikhub.io")


def test_parse_app_v2(svc):
    info = svc._parse_response(load("app_v2_video"))
    assert info is not None
    assert info.platform == "xiaohongshu"
    assert info.video_id == "68a54752000000001d002090"
    assert info.video_url == "http://sns-v10.rednotecdn.com/stream/79/110/258/app_v2_258.mp4"
    assert info.author_name == "fancyfix凡菲"
    assert info.author_id == "645ce2f60000000012035cb1"
    assert info.like_count == 47
    assert info.collect_count == 10
    assert info.comment_count == 5
    assert info.share_count == 3
    assert info.height == 2560


def test_parse_web_v3_camelcase(svc):
    info = svc._parse_response(load("web_v3_video"))
    assert info is not None
    assert info.video_url == "http://sns-v11.rednotecdn.com/stream/79/110/259/web_v3_259.mp4"
    assert info.author_name == "fancyfix凡菲"
    assert info.author_id == "645ce2f60000000012035cb1"
    # camelCase interactInfo（字符串计数）须被解析为数字
    assert info.like_count == 47
    assert info.collect_count == 10
    assert info.width == 1920
    assert info.height == 2560


def test_parse_old_schema_regression(svc):
    """旧端点结构保留兜底解析（含中文计数文本 1.2万）。"""
    info = svc._parse_response(load("old_schema_video"))
    assert info is not None
    assert info.video_url == "http://sns-v11.rednotecdn.com/stream/old_schema.mp4"
    assert info.like_count == 12000  # "1.2万"
    assert info.width == 1080  # 旧结构只有 weight


@pytest.mark.parametrize("has_native", [True, False])
def test_title_prefers_native_when_available_and_keeps_xhs_caption(svc, has_native):
    raw = load("app_v2_video")
    caption = "长" * 41 + " #完整话题\n完整第二行"
    raw["data"]["data"][0].update(
        desc=caption, title="原生\n#标题 @作者" if has_native else ""
    )
    info = svc._parse_response(raw)
    assert info is not None
    assert info.title == ("原生 #标题 @作者" if has_native else "长" * 39 + "…")
    assert info.description == caption


def test_parse_image_note_returns_none(svc):
    """图文笔记无视频流 → 解析返回 None。"""
    assert svc._parse_response(load("image_note")) is None


def test_parse_ok_no_video_returns_none(svc):
    """video 类型但 h264 为空 → 无可播放直链 → None。"""
    assert svc._parse_response(load("ok_no_video")) is None


def test_parse_garbage_returns_none(svc):
    assert svc._parse_response({"detail": {"code": 400}}) is None
    assert svc._parse_response({}) is None


def test_parse_web_v3_snake_case_note_card(svc):
    """#124：web_v3 现网返回 snake_case 的 items[0].note_card，须完整解析。"""
    payload = {
        "code": 200,
        "data": {
            "data": {
                "items": [
                    {
                        "id": "6b2a27ff000000000f029d86",
                        "model_type": "note",
                        "note_card": {
                            "type": "video",
                            "note_id": "6b2a27ff000000000f029d86",
                            "title": "snake_case 测试标题",
                            "desc": "snake_case 描述",
                            "user": {
                                "nickname": "测试作者",
                                "userid": "5ff0e6410000000001008400",
                            },
                            "interact_info": {
                                "liked_count": "12",
                                "collected_count": "4",
                                "comment_count": "3",
                                "share_count": "1",
                            },
                            "time": 1755652946000,
                            "video": {
                                "media": {
                                    "stream": {
                                        "h264": [
                                            {
                                                "master_url": "https://sns-video.example.test/v_low.mp4",
                                                "width": 720,
                                                "height": 720,
                                                "avg_bitrate": 800000,
                                                "video_bitrate": 700000,
                                            }
                                        ]
                                    }
                                }
                            },
                        },
                    }
                ]
            }
        },
    }
    info = svc._parse_response(payload)
    assert info is not None
    assert info.video_id == "6b2a27ff000000000f029d86"
    assert info.video_url == "https://sns-video.example.test/v_low.mp4"
    assert info.author_name == "测试作者"
    assert info.author_id == "5ff0e6410000000001008400"
    assert info.like_count == 12
    assert info.collect_count == 4
    assert info.comment_count == 3
    assert info.share_count == 1
    assert info.width == 720
    assert info.height == 720


@pytest.mark.parametrize("bitrate_key", ["avg_bitrate", "video_bitrate"])
def test_parse_quality_uses_avg_and_video_bitrate(svc, bitrate_key):
    """#124：选流同分辨率下须识别 avg_bitrate 与 video_bitrate。"""
    payload = {
        "code": 200,
        "data": {
            "data": {
                "items": [
                    {
                        "note_card": {
                            "type": "video",
                            "note_id": "n1",
                            "video": {
                                "media": {
                                    "stream": {
                                        "h264": [
                                            {
                                                "master_url": "https://sns-video.example.test/720_low.mp4",
                                                "width": 720,
                                                "height": 1280,
                                                bitrate_key: 500000,
                                            },
                                            {
                                                "master_url": "https://sns-video.example.test/720_high.mp4",
                                                "width": 720,
                                                "height": 1280,
                                                bitrate_key: 1500000,
                                            },
                                            {
                                                "master_url": "https://sns-video.example.test/1080_low.mp4",
                                                "width": 1080,
                                                "height": 1920,
                                                bitrate_key: 2000000,
                                            },
                                            {
                                                "master_url": "https://sns-video.example.test/1080_high.mp4",
                                                "width": 1080,
                                                "height": 1920,
                                                bitrate_key: 3000000,
                                            },
                                        ]
                                    }
                                }
                            },
                        }
                    }
                ]
            }
        },
    }
    assert (
        svc._parse_response(payload, quality="720p").video_url
        == "https://sns-video.example.test/720_high.mp4"
    )
    assert (
        svc._parse_response(payload, quality="480p").video_url
        == "https://sns-video.example.test/720_high.mp4"
    )


@pytest.mark.parametrize(
    ("masked_key", "masked_val", "alias_key"),
    [
        ("bitrate", 0, "avg_bitrate"),
        ("bit_rate", 0, "video_bitrate"),
        ("bitrate", -1, "video_bitrate"),
    ],
)
def test_parse_quality_zero_or_negative_bitrate_does_not_mask_alias(
    svc, masked_key, masked_val, alias_key
):
    """#124：bitrate/bit_rate 为 0 或负值时不得遮蔽后续有效 avg_bitrate/video_bitrate。"""
    payload = {
        "code": 200,
        "data": {
            "data": {
                "items": [
                    {
                        "note_card": {
                            "type": "video",
                            "note_id": "n1",
                            "video": {
                                "media": {
                                    "stream": {
                                        "h264": [
                                            {
                                                "master_url": "https://sns-video.example.test/720_low.mp4",
                                                "width": 720,
                                                "height": 1280,
                                                masked_key: masked_val,
                                                alias_key: 500000,
                                            },
                                            {
                                                "master_url": "https://sns-video.example.test/720_high.mp4",
                                                "width": 720,
                                                "height": 1280,
                                                masked_key: masked_val,
                                                alias_key: 1500000,
                                            },
                                        ]
                                    }
                                }
                            },
                        }
                    }
                ]
            }
        },
    }
    assert (
        svc._parse_response(payload, quality="720p").video_url
        == "https://sns-video.example.test/720_high.mp4"
    )
    assert (
        svc._parse_response(payload, quality="480p").video_url
        == "https://sns-video.example.test/720_high.mp4"
    )
