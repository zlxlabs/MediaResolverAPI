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
    import app.services.translation.openai as translation_mod

    now = [1000.0]
    monkeypatch.setattr(translation_mod.time, "monotonic", lambda: now[0])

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
    upstream = iter([("length", "截断的译"), ("stop", translated)])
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

    # 第一次：上游因 length 截断，不写 SQLite 译文且写入负缓存
    first = authed_client.post("/api/resolve", json=request_body)
    assert first.status_code == 200
    assert first.json()["success"] is True
    assert first.json()["data"]["translation_status"] == "failed"
    assert first.json()["data"]["translated_description"] is None
    db.expire_all()
    assert (
        db.query(VideoCache)
        .filter_by(platform="tiktok", video_id=info.video_id)
        .one()
        .translated_desc
        is None
    )
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url == "https://translation.example/v1/chat/completions"
    sent_json = json.loads(requests[0].content)
    assert sent_json["max_tokens"] >= 1024
    assert info.description in sent_json["messages"][1]["content"].splitlines()

    # 第二次（负缓存 TTL 内）：命中负缓存，不再向上游发请求
    second = authed_client.post("/api/resolve", json=request_body)
    assert second.status_code == 200
    assert second.json()["success"] is True
    assert second.json()["data"]["translation_status"] == "failed"
    assert second.json()["data"]["translated_description"] is None
    db.expire_all()
    assert (
        db.query(VideoCache)
        .filter_by(platform="tiktok", video_id=info.video_id)
        .one()
        .translated_desc
        is None
    )
    assert len(requests) == 1

    # 负缓存 TTL 过期后：可重新向翻译上游请求并回填完整译文
    now[0] += settings.CACHE_TTL_HOURS * 3600.0 + 1.0
    third = authed_client.post("/api/resolve", json=request_body)
    assert third.status_code == 200
    assert third.json()["success"] is True
    assert third.json()["data"]["translation_status"] == "ok"
    assert third.json()["data"]["translated_description"] == translated
    db.expire_all()
    assert (
        db.query(VideoCache)
        .filter_by(platform="tiktok", video_id=info.video_id)
        .one()
        .translated_desc
        == translated
    )
    assert len(requests) == 2
    assert requests[-1].content == requests[0].content

    resolve.assert_awaited_once()


def test_resolve_truncated_primary_skips_fallback_and_suppresses_repeat_call(
    authed_client, db, monkeypatch
):
    """#95：首模型 length 截断不调用备用模型、不落半截缓存、重复请求不打上游，正常短文本照常缓存。"""
    import app.api.resolve as resolve_mod

    info_truncated = _video_info("7592102779420115355")
    info_truncated.description = "Truncated English description"
    info_ok = _video_info("7592102779420115356")
    info_ok.description = "Short normal English description"

    class _ByIdResolver:
        async def resolve(self, **kwargs):
            vid = kwargs["video_id"]
            return (info_truncated if vid == info_truncated.video_id else info_ok), "tikhub"

    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: _ByIdResolver())
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_API_BASE", "https://translation.example/v1")
    monkeypatch.setattr(settings, "OPENAI_MODEL", "model-a")
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", "model-b")

    models_called = []

    def handle(request):
        body = json.loads(request.content)
        model = body["model"]
        models_called.append(model)
        prompt = body["messages"][1]["content"]
        if info_truncated.description in prompt and model == "model-a":
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "length", "message": {"content": "半截"}}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "正常中文译文"}}]},
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )

    trunc_url = f"https://www.tiktok.com/@author/video/{info_truncated.video_id}"
    r1 = authed_client.post("/api/resolve", json={"url": trunc_url})
    r2 = authed_client.post("/api/resolve", json={"url": trunc_url})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["data"]["translation_status"] == "failed"
    assert r1.json()["data"]["translated_description"] is None
    assert r2.json()["data"]["translation_status"] == "failed"
    assert r2.json()["data"]["translated_description"] is None
    assert models_called == ["model-a"]
    db.expire_all()
    assert (
        db.query(VideoCache)
        .filter_by(video_id=info_truncated.video_id)
        .one()
        .translated_desc
        is None
    )

    ok_url = f"https://www.tiktok.com/@author/video/{info_ok.video_id}"
    r3 = authed_client.post("/api/resolve", json={"url": ok_url})
    assert r3.status_code == 200
    assert r3.json()["data"]["translation_status"] == "ok"
    assert r3.json()["data"]["translated_description"] == "正常中文译文"
    db.expire_all()
    assert (
        db.query(VideoCache).filter_by(video_id=info_ok.video_id).one().translated_desc
        == "正常中文译文"
    )


def test_resolve_after_startup_probe_bounds_timeout_and_opens_circuit_on_500(
    authed_client, db, monkeypatch
):
    """#99：启动探测成功后网关超时/500，单次 resolve 在预算内返回完整视频字段，3 次后熔断且零上游访问。"""
    import time
    import app.api.resolve as resolve_mod
    from app.services.translation.openai import probe_translation_upstream

    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: _Resolver())
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_API_BASE", "https://translation.example/v1")
    monkeypatch.setattr(settings, "OPENAI_MODEL", "model-a")
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", "model-b")

    mode = ["probe_ok"]
    models_called = []

    class _GatewayClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def post(self, *args, **kwargs):
            models_called.append(kwargs["json"]["model"])
            if mode[0] == "probe_ok":
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"content": "探测成功"}}]},
                )
            if mode[0] == "timeout":
                await asyncio.sleep(0.5)
                return httpx.Response(504, json={"error": {"message": "timeout"}})
            return httpx.Response(500, json={"error": {"message": "internal error"}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _GatewayClient())

    service = resolve_mod.get_translation_service()
    service.total_timeout_seconds = 0.08
    probe = asyncio.run(probe_translation_upstream(service))
    assert probe.status == TranslationStatus.ok
    assert service.circuit_open is False

    url = f"https://www.tiktok.com/@author/video/{_video_info().video_id}"
    mode[0] = "timeout"
    started = time.monotonic()
    r1 = authed_client.post("/api/resolve", json={"url": url})
    elapsed = time.monotonic() - started
    assert elapsed < 0.4
    assert r1.status_code == 200
    d1 = r1.json()["data"]
    assert d1["translation_status"] == "failed"
    assert d1["translated_description"] is None
    assert d1["video_url"] == "https://cdn.example/video.mp4"
    assert d1["title"] == "A video"

    mode[0] = "http_500"
    r2 = authed_client.post("/api/resolve", json={"url": url})
    r3 = authed_client.post("/api/resolve", json={"url": url})
    assert r2.json()["data"]["translation_status"] == "failed"
    assert r3.json()["data"]["translation_status"] == "failed"
    assert service.circuit_open is True
    assert models_called == ["model-a", "model-a", "model-a", "model-a"]

    # 冷却期内后续请求零上游访问，健康口反映熔断开启
    r4 = authed_client.post("/api/resolve", json={"url": url})
    assert r4.status_code == 200
    assert r4.json()["data"]["translation_status"] == "failed"
    assert r4.json()["data"]["video_url"] == "https://cdn.example/video.mp4"
    assert len(models_called) == 4
    assert authed_client.get("/health/translation").json() == {
        "status": "unavailable",
        "circuit_open": True,
    }


def test_resolve_translates_japanese_description_with_kanji(
    authed_client, db, monkeypatch
):
    """#71#2：带汉字的日语简介不被误判为中文，正常进入翻译并写入译文。"""
    import app.api.resolve as resolve_mod

    jp_info = _video_info("7592102779420115357")
    jp_info.description = "今日は東京で新しい動画を撮影しました！"

    class _JpResolver:
        async def resolve(self, **kwargs):
            return jp_info, "tikhub"

    monkeypatch.setattr(resolve_mod, "get_video_resolver", lambda: _JpResolver())
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_API_BASE", "https://translation.example/v1")
    monkeypatch.setattr(settings, "OPENAI_MODEL", "model-a")
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", "")

    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "今天在东京拍摄了新视频！"},
                    }
                ]
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )

    resp = authed_client.post(
        "/api/resolve",
        json={"url": f"https://www.tiktok.com/@author/video/{jp_info.video_id}"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["translation_status"] == "ok"
    assert data["translated_description"] == "今天在东京拍摄了新视频！"
    assert len(calls) == 1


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
