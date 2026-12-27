"""
数据验证工具模块
"""

import re
from typing import Optional
from unicodedata import normalize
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
    判断文本是否以中文为主，允许中文中夹少量假名或韩文。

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

    # 长音符只在紧随假名时计入；NFC 将分解的韩文音节合成后再计数，另计 Jamo。
    non_zh = re.findall(
        r"[\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d][\u30fc\uff70]?"
        r"|[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]",
        normalize("NFC", text),
    )
    # 标点、数字和孤立的长音符不稀释假名与韩文的合计占比。
    non_zh_chars = sum(map(len, non_zh))
    return non_zh_chars < 2 and non_zh_chars / (non_zh_chars + chinese_chars) < 0.1
