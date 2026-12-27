"""
Instagram 解析修复测试

背景：TikHub 下线了旧端点 /api/v1/instagram/web_app/fetch_post_media_by_url（404），
provider 仍指着它 → Instagram 解析全挂。改用 v2 /fetch_post_info（code_or_url）。
现有 InstagramService._parse_v2_response 已匹配 v2 结构，无需改解析器。
"""

import json
from pathlib import Path

import pytest

from app.services.platforms.instagram import InstagramService
from app.services.providers.tikhub import TikHubProvider

FIXTURES = Path(__file__).parent / "fixtures" / "instagram"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture()
def service():
    return InstagramService(api_key="test", api_base="https://api.tikhub.io")


def test_parse_v2_real_response(service):
    """现有解析器应能解析真实 v2 响应，产出无水印直链与元数据。"""
    info = service._parse_response(load("v2_post_info"))
    assert info is not None
    assert info.platform == "instagram"
    assert info.video_url.startswith("http")
    assert info.video_id == "3782201593618504233"
    assert info.width == 1080 and info.height == 1920
    assert info.author_name  # 非空
    assert info.like_count == 972


@pytest.mark.parametrize("fixture", ["v1_by_url_video", "v2_post_info"])
@pytest.mark.parametrize("has_caption", [True, False])
def test_parser_derives_title_without_inventing_one(service, fixture, has_caption):
    raw = load(fixture)
    caption = "长" * 41 + " #完整话题\n完整第二行" if has_caption else ""
    node = raw["data"]
    if fixture == "v1_by_url_video":
        edges = [{"node": {"text": caption}}] if has_caption else []
        node["edge_media_to_caption"] = {"edges": edges}
    else:
        node["data"]["caption"] = {"text": caption} if has_caption else None
    info = service._parse_response(raw)
    assert info is not None
    assert info.title == ("长" * 39 + "…" if has_caption else "")
    assert info.description == caption


def test_instagram_chain_uses_v2_not_dead_endpoint():
    """
    回归防护：instagram 多级链首端必须是 v2/fetch_post_info（code_or_url），
    绝不能再指向已下线的 web_app 端点。原 _validate_response/PLATFORM_ENDPOINTS
    校验已随通用 GET 路径删除，有效性现由 classify + has_playable 判定（评审 Issue 3）。
    """
    chain = TikHubProvider.INSTAGRAM_CHAIN
    names = {n for n, _p, _param in chain}
    paths = {p for _n, p, _param in chain}
    assert ("v2", "/api/v1/instagram/v2/fetch_post_info", "code_or_url") in chain
    assert not any("web_app/fetch_post_media_by_url" in p for p in paths)
    assert "v1_by_url" in names  # 多级降级：v2 之外还有 v1 兜底


def test_parse_v1_missing_view_counts_returns_none_and_picks_max(service):
    """#101：v1 解析在播放量字段均缺失时返回 None；任一存在时取较大值。"""
    missing = load("v1_by_url_video")
    missing["data"].pop("video_view_count")
    missing["data"].pop("video_play_count")
    missing_info = service._parse_response(missing)
    assert missing_info is not None
    assert missing_info.view_count is None

    only_view = load("v1_by_url_video")
    only_view["data"].pop("video_play_count")
    assert service._parse_response(only_view).view_count == 1000

    only_play = load("v1_by_url_video")
    only_play["data"].pop("video_view_count")
    assert service._parse_response(only_play).view_count == 1200

    assert service._parse_response(load("v1_by_url_video")).view_count == 1200

    zero_view = load("v1_by_url_video")
    zero_view["data"]["video_view_count"] = 0
    zero_view["data"].pop("video_play_count")
    assert service._parse_response(zero_view).view_count == 0
