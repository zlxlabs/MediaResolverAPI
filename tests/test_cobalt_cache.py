"""Cobalt tunnel results must not become long-lived cache hits."""

import pytest

from app.core.config import settings
from app.models.video_cache import VideoCache
from app.services.adapters.cobalt_adapter import CobaltAdapter
from app.services.cache import CacheService


@pytest.mark.parametrize(
    ("status", "provider_override", "cached"),
    [
        ("tunnel", None, False),
        ("redirect", None, True),
        ("stream", None, True),
        ("tunnel", "tikhub", True),
    ],
)
def test_cobalt_cache_respects_response_status(db, monkeypatch, status, provider_override, cached):
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    raw = {"status": status, "url": "https://cdn.example/media.mp4"}
    info = CobaltAdapter().adapt(raw, "twitter", "id", "https://x.com/u/status/id")
    assert info is not None
    if provider_override is not None:
        info.provider = provider_override

    cache = CacheService(db)
    assert cache.cache_video("twitter", "id", info) is cached
    assert db.query(VideoCache).count() == int(cached)
    hit, _ = cache.get_cached_video("twitter", "id")
    if cached:
        assert hit is not None
        assert hit.video_url == raw["url"]
    else:
        assert hit is None
