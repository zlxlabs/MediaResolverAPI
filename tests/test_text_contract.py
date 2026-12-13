"""#104 对外文本契约：title 单行短标题 + description 完整文案（零丢失、幂等）。

覆盖：视频号多行含话题（空 description 保底）、ZWJ 组合 emoji 不拆簇且宽度 2、
原生单行短标题原样保留（含 title == description 含 #tag）、无原生标题剥离尾部实体、
纯话题/URL 返回 ""、旧缓存粗截断重新派生、全场景幂等、三平台解析器不再粗截断。
"""

import unicodedata

import pytest

from app.api.resolve import VideoInfoResponse, _build_response
from app.services.platforms.base import VideoInfo
from app.services.platforms.instagram import InstagramService
from app.services.platforms.kuaishou import KuaishouService
from app.services.platforms.xiaohongshu import XiaohongshuService
from app.utils.validators import normalize_title_and_description

FAMILY = "👨\u200d👩\u200d👧\u200d👦"  # 👨‍👩‍👧‍👦
WOMAN_TECH = "👩\u200d💻"  # 👩‍💻


def _width(text: str) -> int:
    """独立于实现的字形簇宽度：ZWJ 序列计 2，组合记号/VS/肤色计 0，CJK/emoji 计 2。"""
    width = 0
    prev_zwj = False
    for ch in text:
        if ch == "\u200d":
            prev_zwj = True
            continue
        if (
            unicodedata.combining(ch)
            or "\ufe00" <= ch <= "\ufe0f"
            or "\U0001f3fb" <= ch <= "\U0001f3ff"
        ):
            continue
        if prev_zwj:
            prev_zwj = False
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x1F000 else 1
    return width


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


FULL_WX = "第一行真正的标题\n第二段正文内容\n#话题一 #话题二"
# (label, title, description, expected_title, expected_description)
CASES = [
    # 视频号：整段文案在 title、description 为空 → 保底落 description，标题取首行剥尾部话题
    (
        "wechat_multiline_title_only_preserves_all",
        FULL_WX,
        "",
        "第一行真正的标题",
        FULL_WX,
    ),
    (
        "wechat_first_line_has_trailing_hashtags",
        "这是标题 #话题一 #话题二\n第二段正文",
        "",
        "这是标题",
        "这是标题 #话题一 #话题二\n第二段正文",
    ),
    # 原生单行短标题原样保留：title==description 且含 #tag 也不误伤
    (
        "native_title_eq_description_with_tag_preserved",
        "我的短标题 #日常",
        "我的短标题 #日常",
        "我的短标题 #日常",
        "我的短标题 #日常",
    ),
    (
        "native_short_title_preserved_over_long_description",
        "Short Native Title",
        FULL_WX,
        "Short Native Title",
        FULL_WX,
    ),
    # 无原生标题（title=""）：从 description 派生，剥尾部 #话题/@某人/裸 URL，保句中实体
    (
        "empty_title_derives_and_strips_tail_entities",
        "",
        "hello world @user keep https://x.com/page #fyp @someone https://t.co/abc",
        "hello world @user keep",
        "hello world @user keep https://x.com/page #fyp @someone https://t.co/abc",
    ),
    (
        "empty_title_strips_attached_chinese_hashtag",
        "",
        "中文正文内容#话题标签#",
        "中文正文内容",
        "中文正文内容#话题标签#",
    ),
    (
        "empty_title_first_substantive_line",
        "",
        "\n   \n#只有话题\n真正的首行 @某人",
        "真正的首行",
        "\n   \n#只有话题\n真正的首行 @某人",
    ),
    # 纯话题/纯 URL/纯 emoji：不编造标题
    ("only_hashtags_returns_empty", "", "#话题一 #话题二", "", "#话题一 #话题二"),
    ("only_url_returns_empty", "", "https://example.com/video", "", "https://example.com/video"),
    ("only_emoji_returns_empty", "", "😀😀", "", "😀😀"),
    # 旧缓存三平台粗截断签名（description > 50）：重新派生，不再保留 [:50]+"..."
    (
        "old_cache_truncation_rederived",
        ("描述文本" * 20)[:50] + "...",
        "描述文本" * 20,
        "描述文本" * 9 + "描述文\u2026",
        "描述文本" * 20,
    ),
    # ZWJ 组合 emoji：簇完整、宽度按单簇 2；title="" 派生时不被控制字符清洗误删 ZWJ
    (
        "zwj_family_title_derived_clust_intact",
        "",
        f"{FAMILY} 全家福出游啦",
        f"{FAMILY} 全家福出游啦",
        f"{FAMILY} 全家福出游啦",
    ),
    (
        "zwj_woman_technologist_native_preserved",
        f"{WOMAN_TECH} 程序员日常",
        f"{WOMAN_TECH} 程序员日常记录工作与生活点滴",
        f"{WOMAN_TECH} 程序员日常",
        f"{WOMAN_TECH} 程序员日常记录工作与生活点滴",
    ),
    # 折叠连续空白、统一换行符
    (
        "multiline_title_collapses_whitespace",
        "word1    word2\nsecond line",
        "word1    word2\nsecond line",
        "word1 word2",
        "word1    word2\nsecond line",
    ),
    (
        "crlf_and_ls_normalized_in_derivation",
        "",
        "首行标题\r\n次行内容\u2028第三行",
        "首行标题",
        "首行标题\r\n次行内容\u2028第三行",
    ),
    # description 为空且 title 单行不超宽：不保底错位（无换行、无超宽），原生保留
    ("short_title_only_empty_description", "短标题", "", "短标题", ""),
    # 超宽单行：按词/标点边界截断加 …
    (
        "long_multiline_truncated_with_ellipsis",
        "word " * 30,
        "word " * 30,
        "word " * 15 + "word…",
        "word " * 30,
    ),
]


@pytest.mark.parametrize(
    "label,title,description,expected_title,expected_description",
    CASES,
    ids=[c[0] for c in CASES],
)
def test_normalize_table(label, title, description, expected_title, expected_description):
    out_title, out_description = normalize_title_and_description(title, description)
    assert out_title == expected_title, label
    assert out_description == expected_description, label
    assert "\n" not in out_title
    assert "\r" not in out_title
    assert _width(out_title) <= 80, label
    # 幂等：全场景（含助手构造的 80 宽截断签名）二次调用不变。
    assert normalize_title_and_description(out_title, out_description) == (
        out_title,
        out_description,
    ), label


def test_long_cjk_single_line_truncated_and_idempotent():
    title = "这是一个很长的中文标题内容" * 10
    out_title, out_description = normalize_title_and_description(title, title)
    assert out_description == title
    assert "\n" not in out_title
    assert _width(out_title) <= 80
    assert out_title.endswith("…")
    assert normalize_title_and_description(out_title, out_description) == (
        out_title,
        out_description,
    )


def test_zwj_cluster_not_split_at_truncation_boundary():
    # 截断预算恰好落在 👩‍💻 之后：簇不得被拆成 👩 + …。
    text = "测" * 38 + WOMAN_TECH + "之后的正文继续延伸填充宽度测" * 3
    out_title, out_description = normalize_title_and_description("", text)
    assert out_description == text
    assert _width(out_title) <= 80
    assert WOMAN_TECH in out_title or "…正文" not in out_title
    assert WOMAN_TECH not in out_title or out_title.count("\u200d") == 1
    assert normalize_title_and_description(out_title, out_description) == (
        out_title,
        out_description,
    )


def test_zwj_width_counts_as_single_cluster_width_two():
    assert _width(FAMILY) == 2
    assert _width(WOMAN_TECH) == 2
    # 39 个 CJK（宽 78）+ ZWJ 簇（宽 2）= 80 上限内，单行原生标题一字不改保留；
    # 若按码点逐个计宽（1+1+1+1+3×ZWJ）将超限误伤。
    title = "测" * 39 + FAMILY
    out_title, out_description = normalize_title_and_description(title, "任意描述正文")
    assert out_title == title
    assert out_description == "任意描述正文"


def test_build_response_applies_contract():
    resp = _build_response(_info(FULL_WX, FULL_WX))
    assert isinstance(resp, VideoInfoResponse)
    assert resp.title == "第一行真正的标题"
    assert resp.description == FULL_WX


def test_build_response_preserves_native_short_title():
    resp = _build_response(_info("A Real YouTube Title", "full description here"))
    assert resp.title == "A Real YouTube Title"
    assert resp.description == "full description here"


def test_build_response_old_cache_rederived():
    description = "描述文本" * 20
    resp = _build_response(_info(description[:50] + "...", description))
    assert resp.title == "描述文本" * 9 + "描述文\u2026"
    assert resp.title != description[:50] + "..."
    assert resp.description == description


def _ks_photo(caption: str) -> dict:
    return {
        "data": {
            "photo": {
                "photoId": "ks1",
                "caption": caption,
                "userName": "u",
                "userEid": "e1",
                "manifest": {
                    "adaptationSet": [
                        {
                            "representation": [
                                {
                                    "url": "http://x.mp4",
                                    "width": 720,
                                    "height": 1280,
                                    "qualityType": "hd",
                                }
                            ]
                        }
                    ]
                },
            }
        }
    }


def test_kuaishou_parser_no_coarse_truncation():
    caption = "快手标题行\n第二行 #话题" + "填充内容" * 20
    info = KuaishouService("k", "https://b")._parse_response(_ks_photo(caption))
    assert info is not None
    assert info.title == ""
    assert info.description == caption
    assert not info.title.endswith("...")


def test_instagram_v1_no_coarse_truncation_and_fallback_title():
    svc = InstagramService("k", "https://b")
    base = {
        "data": {
            "is_video": True,
            "video_url": "https://x.mp4",
            "id": "1",
            "shortcode": "ABC123",
            "owner": {"id": "u1", "username": "tester"},
            "dimensions": {"width": 720, "height": 1280},
            "video_view_count": 10,
            "edge_media_to_caption": {
                "edges": [{"node": {"text": "IG 首行文案\n第二行 #tag" + "填充" * 30}}]
            },
        }
    }
    info = svc._parse_response(base)
    assert info is not None
    assert info.title == ""
    assert info.description.startswith("IG 首行文案")

    empty = {"data": {**base["data"], "edge_media_to_caption": {"edges": []}}}
    info2 = svc._parse_response(empty)
    assert info2 is not None
    assert info2.title == "Instagram Video - ABC123"
    assert info2.description == ""


def test_instagram_v2_no_coarse_truncation():
    svc = InstagramService("k", "https://b")
    payload = {
        "data": {
            "data": {
                "is_video": True,
                "video_url": "https://x.mp4",
                "id": "v2id",
                "code": "XYZ789",
                "user": {"id": "u1", "username": "tester"},
                "caption": {"text": "V2 首行文案\n第二行" + "填充" * 30},
                "original_width": 1080,
                "original_height": 1920,
            }
        }
    }
    info = svc._parse_response(payload)
    assert info is not None
    assert info.title == ""
    assert info.description.startswith("V2 首行文案")


def test_xiaohongshu_parser_no_coarse_truncation():
    svc = XiaohongshuService("k", "https://b")
    node = {
        "note_id": "xhs1",
        "desc": "小红书正文第一行\n第二行内容" + "填充" * 30,
        "video": {
            "media": {
                "stream": {
                    "h264": [
                        {
                            "master_url": "http://x.mp4",
                            "width": 1080,
                            "height": 1920,
                        }
                    ]
                }
            }
        },
        "user": {"nickname": "n", "userid": "u1"},
    }
    payload = {"data": node}
    info = svc._parse_response(payload)
    assert info is not None
    assert info.title == ""
    assert info.description == node["desc"]
    assert not info.title.endswith("...")

    with_title = {"data": {**node, "title": "原生小红书短标题"}}
    info2 = svc._parse_response(with_title)
    assert info2 is not None
    assert info2.title == "原生小红书短标题"
