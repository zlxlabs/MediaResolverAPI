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
    """独立于实现的字形簇宽度：ZWJ 序列/按键帽簇计 2，组合记号/VS/肤色计 0，CJK/emoji 计 2。"""
    width = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\u20e3":  # 按键帽簇整体计 2，前序基字已在上一轮计过则需回补
            width += 1
            i += 1
            continue
        i += 1
        # 吸收 ZWJ 序列后续基字与组合修饰（VS/肤色/Mn/Mc/Me/键帽帽）。
        while i < n:
            nxt = text[i]
            if nxt == "\u200d" and i + 1 < n:
                i += 2
                continue
            if (
                unicodedata.category(nxt) in ("Mn", "Mc", "Me")
                or "\ufe00" <= nxt <= "\ufe0f"
                or "\U0001f3fb" <= nxt <= "\U0001f3ff"
            ):
                if nxt == "\u20e3":
                    width += 1  # 基字按窄字符计 1，键帽簇补足到 2
                i += 1
                continue
            break
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x1F000 else 1
    return width


def _info(
    title: str, description: str, platform: str = "wechat_channels", provider: str = "tikhub"
) -> VideoInfo:
    return VideoInfo(
        video_id="v1",
        platform=platform,
        title=title,
        description=description,
        author_name="a",
        author_id="a",
        video_url="http://x.mp4",
        width=1080,
        height=1920,
        provider=provider,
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


def test_zwj_cluster_included_whole_at_truncation_boundary():
    # 38 CJK（宽 76）+ 👨‍👩‍👧‍👦（簇宽 2）= 78 ≤ 预算 79：整簇保留，绝无孤立 ZWJ/拆开子码点。
    text = "测" * 38 + FAMILY + "测" * 10
    out_title, out_description = normalize_title_and_description("", text)
    assert out_description == text
    assert out_title == "测" * 38 + FAMILY + "\u2026"
    assert out_title.count(FAMILY) == 1
    assert normalize_title_and_description(out_title, out_description) == (
        out_title,
        out_description,
    )


def test_zwj_cluster_excluded_whole_at_truncation_boundary():
    # 39 CJK（宽 78）+ 👩‍💻（簇宽 2）= 80 > 预算 79：整簇排除（不得只剩 👩 或孤立 ZWJ）。
    text = "测" * 39 + WOMAN_TECH + "之后的正文继续延伸填充宽度"
    out_title, out_description = normalize_title_and_description("", text)
    assert out_description == text
    assert out_title == "测" * 39 + "\u2026"
    assert "\u200d" not in out_title
    assert "👩" not in out_title
    assert "💻" not in out_title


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
    resp = _build_response(
        _info("A Real YouTube Title", "full description here", platform="youtube")
    )
    assert resp.title == "A Real YouTube Title"
    assert resp.description == "full description here"


@pytest.mark.parametrize(
    "platform,title,description,expected_title",
    [
        # 无原生标题平台的文案副本（title==description 单行短文案）：统一派生，剥尾部实体
        ("tiktok", "hello world #fyp @someone", "hello world #fyp @someone", "hello world"),
        ("twitter", "hello world https://t.co/abc", "hello world https://t.co/abc", "hello world"),
        ("wechat_channels", "短文案 #话题", "短文案 #话题", "短文案"),
        ("douyin", "抖音短文案 @张三", "抖音短文案 @张三", "抖音短文案"),
        # 无原生标题平台但 title 与 description 不同（独立标题）：原样保留不派生覆盖
        ("wechat_channels", "视频号独立标题", "另一段详细文案 #话题", "视频号独立标题"),
        ("instagram", "Instagram Video - abc", "", "Instagram Video - abc"),
        # 纯话题/纯链接文案副本：无实质内容返回 ""
        ("tiktok", "#只有话题", "#只有话题", ""),
        ("twitter", "https://example.com/video", "https://example.com/video", ""),
        # 原生标题平台：title==description 含 #tag 也绝不误伤
        ("youtube", "Real Title #tag", "Real Title #tag", "Real Title #tag"),
        ("xiaohongshu", "我的短标题 #日常", "我的短标题 #日常", "我的短标题 #日常"),
        ("twitter_space", "Space Title #tag", "Space Title #tag", "Space Title #tag"),
    ],
)
def test_build_response_platform_native_flag(platform, title, description, expected_title):
    resp = _build_response(_info(title, description, platform=platform))
    assert resp.title == expected_title, platform
    assert resp.description == description


def test_no_native_title_empty_description_falls_back_then_derives():
    # description 为空且 title 多行：先保底完整 title 落 description，再派生（零文本丢失）。
    multiline = "短文案首行 #话题\n第二行正文"
    out_title, out_description = normalize_title_and_description(
        multiline, "", has_native_title=False
    )
    assert out_description == multiline
    assert out_title == "短文案首行"
    # 对照：原生平台单行短标题 + 空 description 不保底、原样保留。
    out_title2, out_description2 = normalize_title_and_description("短文案 #话题", "")
    assert out_title2 == "短文案 #话题"
    assert out_description2 == ""


def test_instagram_fallback_title_does_not_pollute_empty_description():
    # IG 空文案兜底单行短标题：不因 has_native_title=False 被塞进空 description。
    out_title, out_description = normalize_title_and_description(
        "Instagram Video - abc", "", has_native_title=False
    )
    assert (out_title, out_description) == ("Instagram Video - abc", "")
    # 经 _build_response（instagram 非原生标题平台）同样不污染。
    resp = _build_response(_info("Instagram Video - abc", "", platform="instagram"))
    assert resp.title == "Instagram Video - abc"
    assert resp.description == ""


def test_wechat_distinct_title_not_discarded_when_no_native_title():
    # 视频号独立标题 != description（文案副本不成立）：绝不丢弃、不用 description 覆盖。
    out_title, out_description = normalize_title_and_description(
        "视频号独立标题", "另一段详细文案 #话题", has_native_title=False
    )
    assert out_title == "视频号独立标题"
    assert out_description == "另一段详细文案 #话题"
    # 多行/超宽独立标题：从 title 自身派生（而非 description）。
    long_title = "独立标题首行 #话题\n独立标题次行内容"
    out_title2, out_description2 = normalize_title_and_description(
        long_title, "另一段详细文案 #话题", has_native_title=False
    )
    assert out_title2 == "独立标题首行"
    assert out_description2 == "另一段详细文案 #话题"


def test_cobalt_filename_title_not_replaced_by_placeholder_description():
    # Cobalt：title 为文件名派生标题，description 为通用占位语——保留文件名标题。
    placeholder = (
        "This video was downloaded via Cobalt downloader.\n"
        "Original URL: https://www.tiktok.com/@author/video/123\n\n"
        "Note: Detailed information is not available from Cobalt API."
    )
    resp = _build_response(
        _info("my_favorite_clip", placeholder, platform="tiktok", provider="cobalt")
    )
    assert resp.title == "my_favorite_clip"
    assert resp.description == placeholder


def test_keycap_width_two_and_pure_keycap_no_substance():
    keycap = "1\ufe0f\u20e3"  # 1️⃣
    assert _width(keycap) == 2
    # 39 CJK（宽 78）+ 按键帽簇（宽 2）= 80 上限内：原生单行标题一字不改保留；
    # 若按键帽按窄字符计 1 也会保留，故再用 40 CJK 判别：宽 80+2 超限须截断整簇排除。
    title = "测" * 39 + keycap
    out_title, _ = normalize_title_and_description(title, "任意描述正文")
    assert out_title == title
    over = "测" * 40 + keycap
    out_title2, _ = normalize_title_and_description(over, over)
    assert out_title2 == "测" * 39 + "\u2026"
    assert "\u20e3" not in out_title2
    # 纯按键帽 + 行尾话题：无实质内容（按键帽簇不算正文），派生返回 ""
    assert normalize_title_and_description("", f"{keycap}2\ufe0f\u20e3 #fyp")[0] == ""
    assert normalize_title_and_description("", f"{keycap} #fyp")[0] == ""


def test_zero_combining_class_cluster_not_split():
    ka = "\u0915\u093e"  # का：क (Lo) + ा (Mc, combining class == 0)
    assert unicodedata.combining("\u093e") == 0
    assert unicodedata.category("\u093e") == "Mc"
    assert _width(ka) == 1
    # 39 ka 簇宽 39 + 第 40 簇恰落截断预算外时整簇处理：
    # 41 个 ka（宽 41）用小 max_width 精确断言截断不断在 क|ा 之间。
    text = ka * 50
    out_title, out_description = normalize_title_and_description(
        "", text, max_width=10
    )
    assert out_description == text
    assert out_title == ka * 9 + "\u2026"
    assert out_title.count("\u0915") == 9
    assert out_title.count("\u093e") == 9
    # 正常派生时整簇保留出现
    out_title2, _ = normalize_title_and_description("", f"{ka} शुरू हुआ")
    assert out_title2 == f"{ka} शुरू हुआ"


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
