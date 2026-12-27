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
        "カー用品販売店",
        "ｶｰ用品販売店",
        "カー用品紹介特別販売情報",  # 不计片假名后的长音符就会低于 10%。
        "ｶｰ用品紹介特別販売情報",
        "ねー東京駅周辺交通案内図",  # 平假名后的长音符也计入。
        "東京駅周辺を散歩して美味しいラーメンを食べました",
        "駅前を出発！123",
        "本日東京駅周辺を散歩！123",  # 汉字 9、假名 1；刚好 10%，标点数字不稀释。
        "本日東京駅周辺を散歩",
        "本日東京駅周辺の散歩",  # 相同的 10% 门槛适用于单个 の。
        "新品發布，한국어介紹",
        "新品發布，한",
        "新品發布，한",
        "今天出門散步順路買菜の한",  # 假名和韩文各自不足 10%，合计超过门槛。
        "我的の日常分享记录",
        "咖啡の店",
        "这是ヨルシカ的新专辑《盗作》介绍，收录了14首歌曲，非常值得一听。",  # 4 个假名 >= 2。
        "本日東京駅周辺交通案内図自動販売機設置場所の近く",  # 2 个假名、占比 <10%，凭 >=2 判非中文。
        "中文测试ᄒ",  # 未合成音节的 Conjoining Jamo。
        "中文测试ㄱ",  # Compatibility Jamo 高占比。
        "新品發布，ㄱㄴㄷ",
        "新商品限定品を",
    ],
)
def test_text_with_non_chinese_characters_at_or_above_threshold_requires_translation(text):
    assert is_chinese_text(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "今天太开心ーーー",
        "北京・上海",
        "我的の日常生活分享记录",
        "今天太開心分享日常記錄한",
        "今天太開心分享日常記錄한",
        "今天太開心分享日常記錄ㄱ",  # 单个 Jamo 占比 <10% 仍为中文。
    ],
)
def test_chinese_text_keeps_decorations_and_sparse_kana_or_hangul(text):
    assert is_chinese_text(text) is True
