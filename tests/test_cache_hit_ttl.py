"""缓存命中重新翻译时不得触碰缓存 TTL。"""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

import app.api.resolve as resolve_mod
from app.models.video_cache import VideoCache
from app.services.cache import CacheService
from app.services.platforms.base import VideoInfo
from app.services.translation.openai import TranslationService, TranslationStatus


VIDEO_ID = "7592102779420115355"
VIDEO_URL = f"https://www.tiktok.com/@author/video/{VIDEO_ID}"


def _video_info() -> VideoInfo:
    return VideoInfo(
        video_id=VIDEO_ID,
        platform="tiktok",
        title="A video",
        description="An English description",
        author_name="author",
        author_id="author-id",
        video_url="https://cdn.example/video.mp4",
        width=1080,
        height=1920,
        provider="tikhub",
    )


def _translation_service(monkeypatch, response_mode):
    service = TranslationService()
    service.models = ["test-model"]
    service.enabled = response_mode != "disabled"
    requests = []

    async def fake_request(request_data):
        requests.append(request_data)
        if response_mode == "failed":
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "新的中文译文"}}
                ]
            },
        )

    monkeypatch.setattr(service, "_request", fake_request)
    monkeypatch.setattr(resolve_mod, "_translation_service", service)
    return requests


def _seed_cache(db, translated_desc="既有译文 old translated text"):
    now = datetime.now(timezone.utc)
    record = VideoCache(
        platform="tiktok",
        video_id=VIDEO_ID,
        video_data=_video_info().to_dict(),
        translated_desc=translated_desc,
        provider="tikhub",
        cached_at=now - timedelta(hours=3),
        expires_at=now + timedelta(hours=4),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record.cached_at, record.expires_at


@pytest.mark.parametrize(
    ("response_mode", "expected_status"),
    [
        ("failed", TranslationStatus.failed),
        ("disabled", TranslationStatus.skipped_disabled),
    ],
)
def test_repeated_cache_hits_without_translation_do_not_mutate_cache(
    authed_client, db, monkeypatch, response_mode, expected_status
):
    before_cached_at, before_expires_at = _seed_cache(db)
    requests = _translation_service(monkeypatch, response_mode)

    for _ in range(2):
        response = authed_client.post("/api/resolve", json={"url": VIDEO_URL})
        assert response.status_code == 200
        assert response.json()["data"]["translation_status"] == expected_status.value
        db.expire_all()
        cached = db.query(VideoCache).filter_by(video_id=VIDEO_ID).one()
        assert cached.cached_at == before_cached_at
        assert cached.expires_at == before_expires_at
        assert cached.translated_desc == "既有译文 old translated text"

    assert len(requests) == (2 if response_mode == "failed" else 0)


def test_successful_cache_hit_updates_translation_without_extending_ttl(
    authed_client, db, monkeypatch
):
    before_cached_at, before_expires_at = _seed_cache(db, translated_desc=None)
    requests = _translation_service(monkeypatch, "success")

    response = authed_client.post("/api/resolve", json={"url": VIDEO_URL})

    assert response.status_code == 200
    assert response.json()["data"]["translated_description"] == "新的中文译文"
    assert response.json()["data"]["translation_status"] == "ok"
    db.expire_all()
    cached = db.query(VideoCache).filter_by(video_id=VIDEO_ID).one()
    assert cached.cached_at == before_cached_at
    assert cached.expires_at == before_expires_at
    assert cached.translated_desc == "新的中文译文"
    assert len(requests) == 1


def test_expired_read_does_not_delete_concurrent_refresh(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'cache.db'}")
    VideoCache.__table__.create(engine)
    cache_rows = select(VideoCache.__table__)
    refreshed_rows = []
    delete_counts = []

    @event.listens_for(engine, "before_cursor_execute")
    def refresh_before_delete(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM video_cache") and not refreshed_rows:
            # 此时读方已认定旧行过期，但 DELETE 尚未送到 SQLite。
            fresh = _video_info()
            fresh.description = "Refreshed description"
            with Session(engine) as writer:
                assert CacheService(writer).cache_video(
                    "tiktok", VIDEO_ID, fresh, "新版译文"
                )
                refreshed_rows.append(writer.execute(cache_rows).mappings().one())

    @event.listens_for(engine, "after_cursor_execute")
    def record_delete_count(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM video_cache"):
            delete_counts.append(cursor.rowcount)

    with Session(engine) as reader:
        reader.add(
            VideoCache(
                platform="tiktok",
                video_id=VIDEO_ID,
                video_data=_video_info().to_dict(),
                expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )
        )
        reader.commit()
        assert CacheService(reader).get_cached_video("tiktok", VIDEO_ID) == (None, None)

    assert delete_counts == [0]
    with Session(engine) as verifier:
        assert verifier.execute(cache_rows).mappings().one() == refreshed_rows[0]

        # 对照：未被并发刷新的过期行仍会被正常删除。
        verifier.query(VideoCache).one().expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
        verifier.commit()
        assert CacheService(verifier).get_cached_video("tiktok", VIDEO_ID) == (None, None)
        assert verifier.execute(cache_rows).mappings().all() == []
    assert delete_counts == [0, 1]
    engine.dispose()
