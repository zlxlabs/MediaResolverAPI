"""
数据验证工具模块
"""

import re
from typing import Optional
from urllib.parse import urlparse


def is_valid_url(url: str) -> bool:
    """
    验证URL是否有效

    Args:
        url: URL字符串

    Returns:
        bool: 是否为有效URL
    """
    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except Exception:
        return False


def extract_domain(url: str) -> Optional[str]:
    """
    从URL中提取域名

    Args:
        url: URL字符串

    Returns:
        Optional[str]: 域名，如果提取失败返回None
    """
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            return None
        return hostname.rstrip(".").lower() or None
    except Exception:
        return None


def is_chinese_text(text: str) -> bool:
    """
    判断文本是否以中文为主，允许中文中夹少量日文专名。

    Args:
        text: 待检测的文本

    Returns:
        bool: 如果文本主要是中文返回True，否则返回False
    """
    if not text:
        return False

    total_chars = len(text.strip())
    chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    if not total_chars or chinese_chars / total_chars <= 0.3:
        return False

    if re.search(r"[\u1100-\u11ff\u3131-\u318e\uac00-\ud7a3]", text):
        return False

    # 长音符只在紧随片假名时计入，不把独立的 ー 或中点 ・ 当作日语证据。
    kana = re.findall(
        r"[\u3041-\u3096]|[\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d][\u30fc\uff70]?",
        text,
    )
    if kana == ["の"]:
        return True  # 单个 の 也常见于中文文案装饰。

    # 只在汉字和假名间比较，避免标点/数字稀释证据，保留中文译文中的少量专名。
    kana_chars = sum(map(len, kana))
    return kana_chars / (chinese_chars + kana_chars) < 0.2
