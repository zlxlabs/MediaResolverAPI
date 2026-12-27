"""Cobalt tunnel results must not become long-lived cache hits."""

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.video_cache import VideoCache
from app.services.adapters.cobalt_adapter import CobaltAdapter
from app.services.cache import CacheService


def _adapt(status, url="https://cdn.example/media.mp4"):
    info = CobaltAdapter().adapt(
        {"status": status, "url": url}, "twitter", "id", "https://x.com/u/status/id"
    )
    assert info is not None
    return info


@pytest.mark.parametrize(
    ("status", "provider_override", "cached"),
    [
        ("tunnel", None, False),
        ("local-processing", None, False),
        ("redirect", None, True),
        ("stream", None, True),
        ("tunnel", "tikhub", True),
    ],
)
def test_cobalt_cache_respects_response_status(db, monkeypatch, status, provider_override, cached):
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    url = "https://cdn.example/media.mp4"
    info = _adapt(status, url)
    if provider_override is not None:
        info.provider = provider_override

    cache = CacheService(db)
    assert cache.cache_video("twitter", "id", info) is cached
    assert db.query(VideoCache).count() == int(cached)
    hit, _ = cache.get_cached_video("twitter", "id")
    if cached:
        assert hit is not None
        assert hit.video_url == url
    else:
        assert hit is None


@pytest.mark.parametrize("status", ["tunnel", "local-processing"])
def test_short_lived_refresh_evicts_only_its_exact_cache_key(db, monkeypatch, status):
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    cache = CacheService(db)
    old = _adapt("redirect")
    siblings = {
        ("twitter", "id", "video", "720p"),
        ("twitter", "id", "audio", ""),
        ("twitter", "other-id", "video", ""),
        ("youtube", "id", "video", ""),
    }
    for platform, video_id, mode, quality in siblings | {("twitter", "id", "video", "")}:
        assert cache.cache_video(platform, video_id, old, "旧译文", mode, quality)
    assert cache.get_cached_video("twitter", "id")[1] == "旧译文"

    assert not cache.cache_video("twitter", "id", _adapt(status))

    keys = db.query(VideoCache.platform, VideoCache.video_id, VideoCache.download_mode, VideoCache.quality)
    assert set(keys) == siblings
    assert cache.get_cached_video("twitter", "id") == (None, None)


@pytest.mark.parametrize(
    ("provider", "status", "url", "evicted"),
    [
        ("cobalt", "tunnel", "https://cdn.example/media.mp4", True),
        ("cobalt", "local-processing", "https://cdn.example/media.mp4", True),
        ("cobalt", None, "https://cdn.example/cobalt/tunnel?token=example", True),
        ("cobalt", None, "https://cdn.example/download?ref=/tunnel?token=example", False),
        ("cobalt", "redirect", "https://cdn.example/tunnel?token=example", False),
        ("tikhub", None, "https://cdn.example/tunnel?token=example", False),
    ],
)
def test_read_evicts_old_short_lived_cobalt_rows(db, monkeypatch, provider, status, url, evicted):
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    data = _adapt(status or "redirect", url).to_dict()
    # 旧库可以仅在 provider 列保留来源，且 JSON 不含 raw_data 键。
    del data["provider"]
    if status is None:
        del data["raw_data"]
    db.add(VideoCache(
        platform="twitter", video_id="id", provider=provider,
        video_data=data, translated_desc="旧译文",
    ))
    db.commit()
    assert db.query(VideoCache).count() == 1

    hit, translation = CacheService(db).get_cached_video("twitter", "id")
    if evicted:
        assert (hit, translation) == (None, None)
        assert db.query(VideoCache).count() == 0
    else:
        assert hit is not None
        assert hit.video_url == url
        assert translation == "旧译文"
        assert db.query(VideoCache).count() == 1


def test_read_eviction_keeps_concurrent_redirect_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    engine = create_engine(f"sqlite:///{tmp_path / 'cache.db'}")
    VideoCache.__table__.create(engine)
    refreshed = []

    @event.listens_for(engine, "before_cursor_execute")
    def refresh_before_delete(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM video_cache") and not refreshed:
            with Session(engine) as writer:
                assert CacheService(writer).cache_video(
                    "twitter", "id", _adapt("redirect"), "新译文"
                )
                refreshed.append(True)

    with Session(engine) as reader:
        reader.add(VideoCache(
            platform="twitter", video_id="id", provider="cobalt",
            video_data=_adapt("tunnel").to_dict(),
        ))
        reader.commit()
        assert CacheService(reader).get_cached_video("twitter", "id") == (None, None)
    assert refreshed == [True]
    with Session(engine) as verifier:
        hit, translation = CacheService(verifier).get_cached_video("twitter", "id")
        assert hit is not None
        assert hit.raw_data["status"] == "redirect"
        assert translation == "新译文"
    engine.dispose()
