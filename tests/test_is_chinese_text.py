"""中文判定回归：兼顾日文原文和含少量日文专名的中文译文。"""

import pytest

from app.utils.validators import is_chinese_text


def test_chinese_sentences_are_counted_by_character():
    assert is_chinese_text("这是一个完整的中文句子没有标点") is True
    assert is_chinese_text("今天天气很好，我们去公园散步吧。") is True


def test_english_and_empty_text_are_not_chinese():
    assert is_chinese_text("Hello world, this is English") is False
    assert is_chinese_text("") is False
    assert is_chinese_text(" \t\n") is False


@pytest.mark.parametrize(
    "text",
    [
        "カー用品紹介",
        "カー用品販売店",  # 不计片假名后的长音符就会低于 20%。
        "ｶｰ用品販売店",
        "東京駅周辺を散歩して美味しいラーメンを食べました",
        "駅前を出発！123",  # 汉字 4、假名 1；刚好 20%，标点数字不稀释假名比例。
        "新品發布，한국어介紹",
        "新品發布，한",
        "新品發布，한",
    ],
)
def test_japanese_and_korean_text_with_han_characters_require_translation(text):
    assert is_chinese_text(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "今天太开心ーーー",
        "北京・上海",
        "我的の日常分享记录",
        "咖啡の店",
        "这是ヨルシカ的新专辑《盗作》介绍，收录了14首歌曲，非常值得一听。",
        "新商品限定品を",  # 汉字占比超过 80% 时接受短日文标题误判的权衡。
    ],
)
def test_chinese_text_keeps_decorations_and_sparse_kana(text):
    assert is_chinese_text(text) is True
