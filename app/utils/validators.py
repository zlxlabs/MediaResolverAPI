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


_CHINESE_CHAR_PATTERN = re.compile(r"[\u4e00-\u9fff]")
# 平假名(\u3040-\u3096，U+3040 为未分配码位，排除 U+3097-U+309F)、全角片假名与长音符(\u30a1-\u30fa\u30fc，排除中点 U+30FB 与 U+30A0 等标点)、半角片假名(\uff66-\uff9f)、韩文谚文(\uac00-\ud7af)
_NON_CHINESE_CJK_PATTERN = re.compile(
    r"[\u3040-\u3096\u30a1-\u30fa\u30fc\uff66-\uff9f\uac00-\ud7af]"
)


def is_chinese_text(text: str) -> bool:
    """
    检测文本是否主要包含中文字符

    Args:
        text: 待检测的文本

    Returns:
        bool: 如果文本主要是中文返回True，否则返回False
    """
    if not text:
        return False

    total_chars = len(text.strip())
    if total_chars == 0:
        return False

    # 含明显日语平假名/片假名或韩文谚文时直接判非中文，避免带汉字的日韩简介漏翻
    non_chinese_cjk_chars = len(_NON_CHINESE_CJK_PATTERN.findall(text))
    if non_chinese_cjk_chars >= 2 or (non_chinese_cjk_chars / total_chars) >= 0.1:
        return False

    chinese_chars = len(_CHINESE_CHAR_PATTERN.findall(text))

    # 如果中文字符占比超过30%，认为是中文文本
    return (chinese_chars / total_chars) > 0.3
