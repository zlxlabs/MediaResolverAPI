"""URL redaction helpers shared across platform mappers, providers, and API routes."""

import re

_PLAYLIST_URL_RE = re.compile(r"https?://\S*pscp\.tv\S*")


def redact_playlist_url(text: str) -> str:
    """Redact short-lived X Space playlist URLs before logging or persisting."""
    return _PLAYLIST_URL_RE.sub("[redacted-playlist-url]", text)
