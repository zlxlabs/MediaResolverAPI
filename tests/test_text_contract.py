"""#104 对外文本契约：title 单行短标题 + description 完整文案（零丢失、幂等）。"""

import unicodedata

import pytest

from app.api.resolve import VideoInfoResponse, _build_response
from app.services.platforms.base import VideoInfo
from app.utils.validators import normalize_title_and_description


def _width(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text
    )


def _info(title: str, description: str) -> VideoInfo:
    return VideoInfo(
        video_id="v1",
        platform="wechat_channels",
        title=title,
        description=description,
        author_name="a",
        author_id="a",
        video_url="http://x.mp4",
        width=1080,
        height=1920,
        provider="tikhub",
    )


# (label, title, description, expected_title)
CASES = [
    (
        "wechat_multiline_title_only",
        "上集｜陈婧霏x小鹿x王越：人生只属于自己\n第二段内容\n#话题1",
        "",
        "上集｜陈婧霏x小鹿x王越：人生只属于自己",
    ),
    (
        "wechat_title_equals_description_multiline",
        "上集｜陈婧霏x小鹿x王越：人生只属于自己\n...\n#话题1",
        "上集｜陈婧霏x小鹿x王越：人生只属于自己\n...\n#话题1",
        "上集｜陈婧霏x小鹿x王越：人生只属于自己",
    ),
    (
        "tiktok_title_equals_description_trailing_entities",
        "hello world this is a tweet #fyp @someone https://x.com/a",
        "hello world this is a tweet #fyp @someone https://x.com/a",
        "hello world this is a tweet",
    ),
    (
        "only_hashtags_no_substance",
        "#话题1 #话题2",
        "#话题1 #话题2",
        "",
    ),
    (
        "only_url_no_substance",
        "https://example.com/video",
        "https://example.com/video",
        "",
    ),
    (
        "only_emoji_no_substance",
        "😀😀😀",
        "😀😀😀",
        "",
    ),
    (
        "native_youtube_short_title_preserved",
        "Noise After: Why IP Theory Matters",
        "完整描述\n第二行保留",
        "Noise After: Why IP Theory Matters",
    ),
    (
        "native_xhs_short_title_preserved",
        "我的短标题",
        "长描述正文" * 10,
        "我的短标题",
    ),
    (
        "empty_title_derives_from_description",
        "",
        "第一行正文\n第二行 #tag",
        "第一行正文",
    ),
    (
        "attached_trailing_hashtag_stripped_on_derive",
        "这是正文内容#话题标签#",
        "这是正文内容#话题标签#",
        "这是正文内容",
    ),
    (
        "mid_sentence_mention_kept",
        "hello @user world this is fine today",
        "hello @user world this is fine today",
        "hello @user world this is fine today",
    ),
]


@pytest.mark.parametrize(
    "label,title,description,expected_title",
    CASES,
    ids=[c[0] for c in CASES],
)
def test_normalize_table(label, title, description, expected_title):
    out_title, out_description = normalize_title_and_description(title, description)
    assert out_title == expected_title, label
    assert "\n" not in out_title
    assert _width(out_title) <= 80
    # description 保留完整原文（title-only 多行场景保底落盘除外，见单独用例断言）。
    if description:
        assert out_description == description
    # 幂等。
    assert normalize_title_and_description(out_title, out_description) == (
        out_title,
        out_description,
    )


def test_wechat_title_only_multiline_falls_back_to_description():
    title = "上集｜陈婧霏x小鹿x王越：人生只属于自己\n...\n#话题1"
    out_title, out_description = normalize_title_and_description(title, "")
    assert out_description == title  # 完整原文保底，不丢文本
    assert out_title == "上集｜陈婧霏x小鹿x王越：人生只属于自己"
    assert "#话题1" not in out_title


def test_long_title_truncated_at_boundary_with_ellipsis():
    long_title = "word " * 30
    out_title, out_description = normalize_title_and_description(long_title, long_title)
    assert out_description == long_title
    assert "\n" not in out_title
    assert _width(out_title) <= 80
    assert out_title.endswith("…")
    assert normalize_title_and_description(out_title, out_description) == (
        out_title,
        out_description,
    )


def test_old_cache_prefix_truncation_rederived():
    description = "描述文本" * 10
    old_title = description[:50] + "..."
    out_title, out_description = normalize_title_and_description(old_title, description)
    assert out_description == description
    assert out_title != old_title
    assert _width(out_title) <= 80
    assert out_title.startswith(description[:10])


def test_emoji_not_split_on_truncate():
    text = "开始😀" * 30
    out_title, _ = normalize_title_and_description(text, text)
    assert _width(out_title) <= 80
    assert out_title.endswith("…")
    # 截断点不切开 emoji：结尾省略号前不应有半个代理对/残片（正常 str 即可）。
    out_title.encode("utf-8")  # 可编码即无孤代理
    assert normalize_title_and_description(out_title, text)[0] == out_title


def test_build_response_applies_contract():
    resp = _build_response(
        _info(
            "上集｜陈婧霏x小鹿x王越：人生只属于自己\n...\n#话题1",
            "上集｜陈婧霏x小鹿x王越：人生只属于自己\n...\n#话题1",
        )
    )
    assert isinstance(resp, VideoInfoResponse)
    assert "\n" not in resp.title
    assert _width(resp.title) <= 80
    assert not resp.title.rstrip().endswith("#话题1")
    assert "\n#话题1" in resp.description  # 完整文案保留


def test_build_response_preserves_native_short_title():
    resp = _build_response(_info("A Real YouTube Title", "full description here"))
    assert resp.title == "A Real YouTube Title"
    assert resp.description == "full description here"


def test_platforms_no_longer_coarse_truncate():
    """三平台解析器交出完整文案（title 不再是 [:50]+... 粗截断）。"""
    import json
    from pathlib import Path

    from app.services.platforms.instagram import InstagramService
    from app.services.platforms.kuaishou import KuaishouService

    fixtures = Path(__file__).parent / "fixtures"
    ks = KuaishouService("k", "b")._parse_response(
        json.loads((fixtures / "kuaishou/web_v2_video.json").read_text(encoding="utf-8"))
    )
    assert ks is not None
    assert ks.title == ks.description

    ig = InstagramService("k", "b")._parse_response(
        json.loads((fixtures / "instagram/v2_post_info.json").read_text(encoding="utf-8"))
    )
    assert ig is not None
    assert ig.title == ig.description
    assert not ig.title.endswith("...")
