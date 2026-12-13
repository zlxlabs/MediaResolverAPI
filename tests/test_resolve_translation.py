"""翻译结果在解析响应和缓存中的诚实性测试。"""

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from functools import partial
from unittest.mock import AsyncMock

import httpx
from loguru import logger
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core import database
from app.core.config import settings
from app.core.database import Base
from app.main import app
from app.models.usage_log import UsageLog
from app.models.video_cache import VideoCache
from app.services.cache import CacheService
from app.services.platforms.base import VideoInfo
from app.services.translation.openai import TranslationResult, TranslationStatus


def _video_info(video_id="7592102779420115355"):
    return VideoInfo(
        video_id=video_id,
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


class _FailedTranslation:
    status = "failed"
    text = None


class _SuccessfulTranslation:
    status = "ok"
    text = "一段中文描述"


class _TranslationStub:
    def is_chinese(self, text):
        return False

    async def translate_to_chinese(self, text):
        return _FailedTranslation()


class _SuccessfulTranslationStub(_TranslationStub):
    async def translate_to_chinese(self, text):
        return _SuccessfulTranslation()


class _Resolver:
    async def resolve(self, **kwargs):
        return _video_info(), "tikhub"


def test_failed_translation_keeps_resolve_success_and_does_not_cache_source(
    authed_client, db, monkeypatch
):
    import app.api.resolve as resolve_mod

    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: _Resolver())
    monkeypatch.setattr(
        resolve_mod, "get_translation_service", lambda: _TranslationStub()
    )

    response = authed_client.post(
        "/api/resolve",
        json={"url": "https://www.tiktok.com/@author/video/7592102779420115355"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["translated_description"] is None
    assert payload["data"]["translation_status"] == "failed"

    cached = (
        db.query(VideoCache)
        .filter(
            VideoCache.platform == "tiktok",
            VideoCache.video_id == "7592102779420115355",
        )
        .one()
    )
    assert cached.translated_desc is None
    assert cached.translated_desc != "An English description"


def test_cache_hit_with_empty_translation_is_retranslated_and_written_back(
    authed_client, db, monkeypatch
):
    import app.api.resolve as resolve_mod

    info = _video_info()
    db.add(
        VideoCache(
            platform="tiktok",
            video_id=info.video_id,
            video_data=info.to_dict(),
            translated_desc=None,
            provider="tikhub",
            cached_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    class _CacheResolver:
        async def resolve(self, **kwargs):
            raise AssertionError("cache hit should not resolve video again")

    monkeypatch.setattr(
        resolve_mod, "get_video_resolver", lambda: _CacheResolver()
    )
    monkeypatch.setattr(
        resolve_mod,
        "get_translation_service",
        lambda: _SuccessfulTranslationStub(),
    )

    response = authed_client.post(
        "/api/resolve",
        json={"url": "https://www.tiktok.com/@author/video/7592102779420115355"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["translated_description"] == "一段中文描述"
    assert payload["data"]["translation_status"] == "ok"
    db.refresh(db.query(VideoCache).filter(VideoCache.video_id == info.video_id).one())
    cached = db.query(VideoCache).filter(VideoCache.video_id == info.video_id).one()
    assert cached.translated_desc == "一段中文描述"


def test_cache_hit_with_chinese_source_does_not_expose_stale_translation(
    authed_client, db, monkeypatch
):
    import app.api.resolve as resolve_mod

    info = _video_info()
    info.description = "这已经是一段中文简介"
    db.add(
        VideoCache(
            platform="tiktok",
            video_id=info.video_id,
            video_data=info.to_dict(),
            translated_desc="历史译文",
            provider="tikhub",
            cached_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    class _ChineseAwareTranslation:
        def is_chinese(self, text):
            return text == info.description

        async def translate_to_chinese(self, text):
            raise AssertionError("Chinese source should not be translated")

    monkeypatch.setattr(
        resolve_mod,
        "get_translation_service",
        lambda: _ChineseAwareTranslation(),
    )

    response = authed_client.post(
        "/api/resolve",
        json={"url": "https://www.tiktok.com/@author/video/7592102779420115355"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["translated_description"] is None
    assert response.json()["data"]["translation_status"] == "skipped_chinese"


def test_truncated_translation_is_not_cached_and_can_be_retried(
    authed_client, db, monkeypatch
):
    import app.api.resolve as resolve_mod

    info = _video_info()
    resolver = _Resolver()
    resolve = AsyncMock(return_value=(info, "tikhub"))
    monkeypatch.setattr(resolver, "resolve", resolve)
    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: resolver)
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_API_BASE", "https://translation.example/v1")
    monkeypatch.setattr(settings, "OPENAI_MODEL", "test-model")
    monkeypatch.setattr(settings, "OPENAI_MODEL_FALLBACKS", "")

    translated = "完整的中文译文"
    upstream = iter(
        [("length", "截断的译"), ("length", "仍然截断"), ("stop", translated)]
    )
    requests = []

    def handle(request):
        requests.append(request)
        finish_reason, content = next(upstream)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": finish_reason, "message": {"content": content}}
                ]
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    request_body = {"url": f"https://www.tiktok.com/@author/video/{info.video_id}"}
    for attempt, (status, expected_text) in enumerate(
        [("failed", None), ("failed", None), ("ok", translated)], start=1
    ):
        response = authed_client.post("/api/resolve", json=request_body)
        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["data"]["translation_status"] == status
        assert payload["data"]["translated_description"] == expected_text

        db.expire_all()
        cached = (
            db.query(VideoCache).filter_by(platform="tiktok", video_id=info.video_id).one()
        )
        assert cached.translated_desc == expected_text

        assert len(requests) == attempt
        sent = requests[-1]
        assert sent.method == "POST"
        assert sent.url == "https://translation.example/v1/chat/completions"
        assert sent.content == requests[0].content
        prompt = json.loads(sent.content)["messages"][1]["content"]
        assert info.description in prompt.splitlines()

    resolve.assert_awaited_once()


def test_late_translation_does_not_overwrite_refreshed_source(tmp_path, monkeypatch):
    import app.api.resolve as resolve_mod

    engine = create_engine(
        f"sqlite:///{tmp_path / 'cache.db'}",
        connect_args={"check_same_thread": False},
    )
    database.configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    FileSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    old, fresh = _video_info(), _video_info()
    fresh.description = "A revised description"
    fresh_translation = "新版译文"
    url = f"https://www.tiktok.com/@author/video/{old.video_id}"
    with Session(engine) as db:
        assert CacheService(db).cache_video(old.platform, old.video_id, old)

    class _FreshResolver:
        async def resolve(self, **kwargs):
            return fresh, "tikhub"

    monkeypatch.setattr(database, "SessionLocal", FileSessionLocal)
    monkeypatch.setattr(settings, "API_KEY", "test-key")
    monkeypatch.setattr(resolve_mod, "get_video_resolver", _FreshResolver)

    async def exercise_requests():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-API-Key": "test-key"},
        ) as client:
            class _InterleavedTranslation:
                def is_chinese(self, text):
                    return text in (fresh_translation, _SuccessfulTranslation.text)

                async def translate_to_chinese(self, text):
                    if text == fresh.description:
                        return TranslationResult(TranslationStatus.ok, fresh_translation)
                    assert text == old.description
                    # 旧译文返回前，另一条真实请求刷新同键并提交。
                    refreshed = await client.post(
                        "/api/resolve", json={"url": url, "force_refresh": True}
                    )
                    assert refreshed.json()["data"]["description"] == fresh.description
                    assert refreshed.json()["data"]["translated_description"] == fresh_translation
                    return _SuccessfulTranslation()

            monkeypatch.setattr(resolve_mod, "get_translation_service", _InterleavedTranslation)
            late = (await client.post("/api/resolve", json={"url": url})).json()["data"]
            assert late["description"] == old.description
            assert late["translated_description"] == _SuccessfulTranslation.text

            with Session(engine) as db:
                cached = db.query(VideoCache).one()
                assert cached.video_data["description"] == fresh.description
                assert cached.translated_desc == fresh_translation

            subsequent = (await client.post("/api/resolve", json={"url": url})).json()["data"]
            assert subsequent["description"] == fresh.description
            assert subsequent["translated_description"] == fresh_translation

    messages = []
    sink = logger.add(messages.append, format="{message}")
    try:
        asyncio.run(exercise_requests())
    finally:
        logger.remove(sink)
        engine.dispose()

    assert sum("CACHE-TRANSLATION-STALE-SKIP" in message for message in messages) == 1


def test_cache_hit_translation_backfill_commit_failure_is_fail_open(
    authed_client, db, monkeypatch
):
    import app.api.resolve as resolve_mod

    info = _video_info()
    db.add(
        VideoCache(
            platform="tiktok",
            video_id=info.video_id,
            video_data=info.to_dict(),
            translated_desc=None,
            provider="tikhub",
            cached_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    class _CacheResolver:
        async def resolve(self, **kwargs):
            raise AssertionError("cache hit should not resolve video again")

    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: _CacheResolver())
    monkeypatch.setattr(
        resolve_mod,
        "get_translation_service",
        lambda: _SuccessfulTranslationStub(),
    )

    engine = db.get_bind()

    def fail_backfill_update(conn, cursor, statement, parameters, context, executemany):
        if "UPDATE video_cache" in statement:
            raise sqlite3.OperationalError("simulated backfill commit failure")

    warnings = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    event.listen(engine, "before_cursor_execute", fail_backfill_update)
    try:
        response = authed_client.post(
            "/api/resolve",
            json={"url": f"https://www.tiktok.com/@author/video/{info.video_id}"},
        )
    finally:
        event.remove(engine, "before_cursor_execute", fail_backfill_update)
        logger.remove(sink)

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["translated_description"] == "一段中文描述"
    assert payload["data"]["translation_status"] == "ok"

    assert any(
        "CACHE-TRANSLATION-BACKFILL-FAILED" in msg and info.video_id in msg
        for msg in warnings
    )

    usage = db.query(UsageLog).filter(UsageLog.video_id == info.video_id).one()
    assert usage.cache_hit is True
    assert usage.success is True
