import pytest

from app.utils.text_normalize import derive_short_title, normalize_native_title


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", "\u2028", "\u2029"])
def test_derive_uses_first_substantive_line_and_strips_only_suffix(separator):
    caption = separator.join((
        "#只有话题# @someone https://t.co/abc",
        "  这\x00是\t#句中话题   @提及  与正文#行尾话题# @尾部 www.example.test",
        "不取这一行",
    ))
    assert derive_short_title(caption) == "这是 #句中话题 @提及 与正文"


@pytest.mark.parametrize("caption", [
    "#纯话题", "#纯话题# #第二个", "#纯话题 @someone https://t.co/abc",
    "👩🏽‍💻 🇨🇳 1️⃣", "https://example.test/?id=123#part", "…\u200b\x7f ",
])
def test_derive_returns_empty_without_substantive_text(caption):
    assert derive_short_title(caption) == ""


@pytest.mark.parametrize(("cluster", "width"), [("👩🏽‍💻", 2), ("🇨🇳", 2), ("e\u0301", 1), ("1️⃣", 2)])
@pytest.mark.parametrize("normalize", [derive_short_title, normalize_native_title])
def test_truncation_never_splits_a_grapheme(normalize, cluster, width):
    text = f"ab{cluster}cd"
    assert normalize(text, max_width=2 + width) == "ab…"
    assert normalize(text, max_width=3 + width) == f"ab{cluster}…"
    assert normalize(text, max_width=4 + width) == text


def test_truncation_prefers_punctuation_and_counts_fullwidth_characters():
    assert derive_short_title("甲乙，丙丁戊己庚辛", max_width=10) == "甲乙，…"
    assert derive_short_title("ＡＢＣＤＥ", max_width=8) == "ＡＢＣ…"
    assert derive_short_title("汉" * 40) == "汉" * 40
    assert derive_short_title("汉" * 41) == "汉" * 39 + "…"


def test_native_title_folds_lines_and_keeps_tags_and_mentions():
    title = " \x7fA\u2028 #原生\r\n@someone\t"
    assert normalize_native_title(title) == "A #原生 @someone"
    assert normalize_native_title(title, max_width=10) == "A #原生 @…"
    assert normalize_native_title("\u200b\n\x00") == ""
