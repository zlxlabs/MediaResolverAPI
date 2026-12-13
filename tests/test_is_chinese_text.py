"""中文判定按汉字字符数量计算。"""

from app.utils.validators import is_chinese_text


def test_chinese_sentences_are_counted_by_character():
    assert is_chinese_text("这是一个完整的中文句子没有标点") is True
    assert is_chinese_text("今天天气很好，我们去公园散步吧。") is True


def test_english_and_empty_text_are_not_chinese():
    assert is_chinese_text("Hello world, this is English") is False
    assert is_chinese_text("") is False


def test_japanese_and_korean_with_kanji_are_not_chinese():
    assert is_chinese_text("今日は東京で新しい動画を撮影しました！") is False
    assert is_chinese_text("新作動画です") is False
    assert is_chinese_text("東京の夜") is False
    assert is_chinese_text("東京タワー動画ニュース") is False
    assert is_chinese_text("ラーメン東京案内") is False
    assert is_chinese_text("東京キー局特別番組情報") is False
    assert is_chinese_text("東京ﾆｭｰｽ動画") is False
    assert is_chinese_text("新作動画ﾃﾞｽ") is False
    assert is_chinese_text("서울 旅行 記録 입니다") is False
    assert is_chinese_text("列夫・托尔斯泰・战争与和平") is True
    assert is_chinese_text("阿尔伯特・爱因斯坦") is True
    assert is_chinese_text("中文゠测试゠文本") is True
    assert is_chinese_text("今天去公园拍的猫咪の日常记录分享给大家") is True
    assert is_chinese_text("今天天气很好，我们去公园散步吧。") is True
