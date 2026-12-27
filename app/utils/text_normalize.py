"""Normalize provider titles without changing the original caption."""

import unicodedata

import regex


_LINE_BREAK = regex.compile(r"\r\n?|[\u2028\u2029]")
# Keep tabs as word separators and retain joiners / emoji tags inside graphemes.
_CONTROL = regex.compile(r"[\p{Cc}\p{Cf}--[\n\t\u200c\u200d\U000e0020-\U000e007f]]", regex.V1)
_NAME = r"[\p{L}\p{N}_][\p{L}\p{M}\p{N}_]*+"
_METADATA_RUN = regex.compile(
    rf"(?:(?:(?<!\S)(?i:https?://|www\.)\S++"
    rf"|(?<!\S)@{_NAME}(?:\.{_NAME})*+"
    rf"|\#{_NAME}(?:\#(?![\p{{L}}\p{{N}}_]))?+)\s*+)++"
)
_SUBSTANTIVE = regex.compile(r"[\p{L}\p{N}](?!\ufe0f?\u20e3)")
_GRAPHEME = regex.compile(r"\X")
_EMOJI = regex.compile(r"\p{Emoji_Presentation}|\p{Emoji}\ufe0f|[0-9#*]\ufe0f?\u20e3")
_BREAK_PUNCTUATION = frozenset(",.;:!?，。；：！？、…—")


def _clean(text: str) -> str:
    return _CONTROL.sub("", _LINE_BREAK.sub("\n", text))


def _cluster_width(cluster: str) -> int:
    if _EMOJI.search(cluster):
        return 2
    visible = [ch for ch in cluster if unicodedata.category(ch)[0] not in "MC"]
    if any(unicodedata.east_asian_width(ch) in "WF" for ch in visible):
        return 2
    return int(bool(visible))


def _limit_width(title: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    width = cut = punctuation = 0
    for match in _GRAPHEME.finditer(title):
        cluster = match[0]
        width += _cluster_width(cluster)
        if width > max_width:
            return title[:punctuation or cut].rstrip().removesuffix("…") + "…"
        if width < max_width:  # Reserve one display column for the ellipsis.
            cut = match.end()
            if cluster in _BREAK_PUNCTUATION:
                punctuation = cut
    return title


def derive_short_title(caption: str, *, max_width: int = 80) -> str:
    """Use the first substantive line, excluding trailing social metadata."""
    for line in _clean(caption).split("\n"):
        # Match disjoint token runs so a long run followed by prose is scanned once.
        for run in _METADATA_RUN.finditer(line):
            if run.end() == len(line):
                line = line[:run.start()]
        if _SUBSTANTIVE.search(line):
            return _limit_width(" ".join(line.split()), max_width)
    return ""


def normalize_native_title(title: str, *, max_width: int = 80) -> str:
    """Make a native title single-line and bounded without removing its tags."""
    return _limit_width(" ".join(_clean(title).split()), max_width)
