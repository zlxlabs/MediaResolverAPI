"""
数据验证工具模块
"""

import re
import unicodedata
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
    检测文本是否主要包含中文字符

    Args:
        text: 待检测的文本

    Returns:
        bool: 如果文本主要是中文返回True，否则返回False
    """
    if not text:
        return False

    # 中文字符的Unicode范围
    chinese_pattern = re.compile(r'[\u4e00-\u9fff]')
    chinese_chars = len(chinese_pattern.findall(text))
    total_chars = len(text.strip())

    if total_chars == 0:
        return False

    # 如果中文字符占比超过30%，认为是中文文本
    return (chinese_chars / total_chars) > 0.3


# ---------------------------------------------------------------------------
# 对外契约：title 单行短标题 + description 完整文案（#104）
# ---------------------------------------------------------------------------

_LINE_BREAKS_RE = re.compile(r"\r\n|\r|\u2028|\u2029")
# 控制字符（含零宽/BOM/方向控制）：不进标题派生与宽度计算。\t 由空白折叠处理。
# 显式列出 \u200b\u200c\u200e\u200f 以保留 \u200d (ZWJ)，组合 emoji 簇不可拆。
_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200c\u200e\u200f\u202a-\u202e\u2060-\u2064\ufeff]"
)
# 行尾连续的 #话题 / #话题# / @某人 / 裸 URL（须为词首 token，句中实体不剥）。
_TRAILING_ENTITY_RE = re.compile(
    r"(?:^|\s)(?:#[^\s#]+#?|@[^\s@]+|https?://\S+|www\.\S+"
    r"|(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(?:/\S*)?)\s*$"
)
# 无空白黏连的行尾 #话题（如中文文案后直接跟 #话题#）。仅限 #，避免误伤邮箱的 @。
_TRAILING_ATTACHED_HASHTAG_RE = re.compile(r"#[^\s#]+#?\s*$")
_BOUNDARY_PUNCT = "，。！？、；：,.!?;:|｜/—-·"
_ELLIPSIS = "\u2026"
# 旧缓存签名：标题 == description[:50] + "..."（三平台旧粗截断产物）。
_OLD_CACHE_PREFIX_LEN = 50

_ZWJ = "\u200d"
_VARIATION_SELECTORS = frozenset(chr(c) for c in range(0xFE00, 0xFE10))
_SKIN_TONES = frozenset(chr(c) for c in range(0x1F3FB, 0x1F400))
_REGIONAL_INDICATORS = frozenset(chr(c) for c in range(0x1F1E6, 0x1F200))
_KEYCAP = "\u20e3"


def _normalize_line_breaks(text: str) -> str:
    return _LINE_BREAKS_RE.sub("\n", text)


def _strip_controls(text: str) -> str:
    return _CONTROL_RE.sub("", text)


def _char_display_width(ch: str) -> int:
    # Mn/Me 为零宽组合/包围标记；Mc 间距标记的宽度由字形簇取最大值决定，不单独计宽。
    if unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    cp = ord(ch)
    # 部分 emoji 的 EAW 为 N（如 ❤ U+2764、⭐ U+2B50），按常用 emoji 区间计 2。
    if (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or cp in (0x2764, 0x2B50, 0x2B55)
    ):
        return 2
    return 1


def _grapheme_clusters(text: str) -> list[str]:
    """按字形簇切分（组合记号/VS/肤色/国旗/ZWJ 序列不拆开）。"""
    clusters: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        start = i
        i += 1
        if text[start] in _REGIONAL_INDICATORS and i < n and text[i] in _REGIONAL_INDICATORS:
            i += 1
        while i < n:
            ch = text[i]
            # 按 Unicode 类别 Mn/Mc/Me 判断组合字符：覆盖 combining class == 0
            # 的间距元音符号（如印地语 ा U+093E，category=Mc），
            # unicodedata.combining() 对其返回 0 会把 का 拆开。
            if (
                unicodedata.category(ch) in ("Mn", "Mc", "Me")
                or ch in _VARIATION_SELECTORS
                or ch in _SKIN_TONES
                or ch == _KEYCAP
            ):
                i += 1
                continue
            if ch == _ZWJ and i + 1 < n:
                i += 2  # ZWJ + 下一基字（其组合修饰由后续循环吸收）
                continue
            break
        clusters.append(text[start:i])
    return clusters


def _cluster_width(cluster: str) -> int:
    # 按键帽 emoji（如 1️⃣ = '1' + VS16 + U+20E3）按单个宽字符计 2。
    if _KEYCAP in cluster:
        return 2
    # ZWJ 序列按单字形簇计宽取最宽基字，如 👨‍👩‍👧‍👦 / 👩‍💻 均为 2。
    return max((_char_display_width(ch) for ch in cluster if ch != _ZWJ), default=0)


def _display_width(text: str) -> int:
    return sum(_cluster_width(c) for c in _grapheme_clusters(_strip_controls(text)))


def _truncate_display(text: str, max_width: int) -> str:
    """超宽时在词/标点边界按字形簇截断并加 …；预算为 max_width-1（给 … 留位）。"""
    if _display_width(text) <= max_width:
        return text
    budget = max_width - 1
    if budget < 1:
        return _ELLIPSIS if max_width >= 1 else ""
    taken: list[str] = []
    width = 0
    clusters = _grapheme_clusters(text)
    cut_at = len(clusters)
    for idx, cluster in enumerate(clusters):
        w = _cluster_width(cluster)
        if width + w > budget:
            cut_at = idx
            break
        taken.append(cluster)
        width += w
    candidate = "".join(taken).rstrip()
    # 词中截断（两侧均为词字符）时优先回退到最近的空白/标点边界，避免半个词收尾。
    next_cluster = clusters[cut_at] if cut_at < len(clusters) else ""
    if candidate[-1:].isalnum() and next_cluster[:1].isalnum():
        boundary = max(
            candidate.rfind(" "),
            max((candidate.rfind(p) for p in _BOUNDARY_PUNCT), default=-1),
        )
        if boundary > 0 and boundary >= len(candidate) // 2:
            candidate = candidate[:boundary].rstrip()
    return candidate.rstrip() + _ELLIPSIS


def _strip_trailing_entities(line: str) -> str:
    """逐 token 剥离行尾连续 #话题/#话题#/@某人/裸 URL，保留句中实体。"""
    prev = None
    while prev != line:
        prev = line
        line = _TRAILING_ENTITY_RE.sub("", line).rstrip()
        # 黏连的行尾 #话题：仅当前缀非空且非空白结尾时剥离（中文黏连如「正文#话题#」）。
        m = _TRAILING_ATTACHED_HASHTAG_RE.search(line)
        if m and m.start() > 0 and not line[m.start() - 1].isspace():
            line = line[:m.start()].rstrip()
    return line


def _has_substantive_content(line: str) -> bool:
    """行是否含实质内容：存在非按键帽簇且含字母/数字/CJK 的字形簇。

    按键帽簇（如 1️⃣）虽含数字码点，但只是装饰符号，不算正文实质内容。
    """
    return any(
        _KEYCAP not in cluster and any(ch.isalnum() for ch in cluster)
        for cluster in _grapheme_clusters(line)
    )


def _derive_short_title(source: str, max_width: int) -> str:
    """从文案派生单行短标题：逐行剥尾部实体、折叠空白，取首个有实质内容行。"""
    normalized = _strip_controls(_normalize_line_breaks(source))
    for raw_line in normalized.split("\n"):
        collapsed = " ".join(_strip_trailing_entities(raw_line).split())
        if not collapsed:
            continue
        if _has_substantive_content(collapsed):
            return _truncate_display(collapsed, max_width)
    return ""


def normalize_title_and_description(
    title: str,
    description: str,
    *,
    max_width: int = 80,
    has_native_title: bool = True,
) -> tuple[str, str]:
    """统一对外文本契约（#104），纯函数、幂等、零文本丢失。

    - ``description`` 原样保留（含换行/话题，不截断、不加前缀）；仅当其为空
      而 ``title`` 多行或超宽时，完整 ``title`` 保底赋给 ``description``。
    - ``title`` 为单行短标题（显示宽度 ≤ ``max_width``，CJK 算 2）：
      空标题与旧缓存粗截断签名从 ``description`` 重新派生；单行不超宽的
      原生标题原样保留；多行/超宽的全文标题则从自身派生短标题。
    - ``has_native_title=False``（TikTok / Twitter / 微信视频号 / 抖音 / IG /
      快手等无原生标题、把文案副本塞进 ``title`` 的平台）：仅当 ``title``
      与 ``description`` 完全相同时才从 ``description`` 统一派生（剥尾部
      实体）；与 ``description`` 不同的独立标题（视频号独立标题、Cobalt
      文件名标题、IG 空文案兜底标题）绝不丢弃、绝不覆盖。原生标题平台
      （YouTube / 小红书 / X Space）传 True，单行短标题绝不误伤。
    """
    title = title or ""
    description = description or ""
    max_width = max(1, int(max_width))

    # description 保底：整段文案只在 title 里时零文本丢失。仅多行/超宽才
    # 保底——单行短兜底标题（如 "Instagram Video - abc"）不污染空 description。
    if not description.strip() and title.strip():
        if (
            "\n" in _normalize_line_breaks(title).strip()
            or _display_width(title) > max_width
        ):
            description = title

    # 无原生标题：从 description 派生。
    if not title.strip():
        return _derive_short_title(description, max_width), description

    # 旧缓存三平台粗截断签名：从 description 重新派生（须在任何清洗前比对原文）。
    if (
        len(description) > _OLD_CACHE_PREFIX_LEN
        and title == description[:_OLD_CACHE_PREFIX_LEN] + "..."
    ):
        return _derive_short_title(description, max_width), description

    # 无原生标题平台的文案副本（title 与 description 完全相同）：统一从
    # description 派生，剥尾部 #话题/@某人/URL；纯话题/URL/按键帽等无
    # 实质内容时返回 ""。与 description 不同的独立标题不走此分支，落到
    # 下方原生保留/自身派生分支，绝不丢弃也不被 description 覆盖。
    if not has_native_title and title.strip() == description.strip():
        return _derive_short_title(description, max_width), description

    # 原生单行短标题：原样保留（包括与 description 相同、含句中/尾部 #tag 的情况）。
    title_core = _strip_controls(_normalize_line_breaks(title)).strip()
    if "\n" not in title_core and _display_width(title_core) <= max_width:
        return title_core, description

    # 多行/超宽：从全文派生；全文与 description 相同即从 description 派生。
    # 自身派生不出实质内容（如全是尾随实体挤在多行里）时回退 description。
    derived = _derive_short_title(title, max_width)
    if not derived and description.strip() and title.strip() != description.strip():
        derived = _derive_short_title(description, max_width)
    return derived, description
