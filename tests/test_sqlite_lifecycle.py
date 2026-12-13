"""SQLite WAL、session_scope、并发短事务与同步路由非阻塞行为测试。"""

import asyncio
import time

import httpx
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

import app.api.resolve as resolve_mod
from app.core import database
from app.core.config import settings
from app.core.database import Base, configure_sqlite_engine, session_scope
from app.main import app
from app.models.usage_log import UsageLog
from app.models.video_cache import VideoCache
from app.services.platforms.base import VideoInfo


def test_sqlite_file_engine_enables_wal_and_busy_timeout(tmp_path):
    db_path = tmp_path / "wal_check.db"
    file_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    configure_sqlite_engine(file_engine)
    try:
        with file_engine.connect() as conn:
            journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar()
            busy_timeout = conn.execute(text("PRAGMA busy_timeout")).scalar()
            synchronous = conn.execute(text("PRAGMA synchronous")).scalar()

        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        # PRAGMA synchronous=NORMAL 在 SQLite 中返回整数 1
        assert int(synchronous) == 1
    finally:
        file_engine.dispose()

    mem_engine = create_engine("sqlite://")
    configure_sqlite_engine(mem_engine)
    try:
        with mem_engine.connect() as conn:
            mem_mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        assert str(mem_mode).lower() == "memory"
    finally:
        mem_engine.dispose()


def test_session_scope_commits_rolls_back_and_respects_sessionlocal_override(tmp_path):
    db_path = tmp_path / "scope_check.db"
    file_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    configure_sqlite_engine(file_engine)
    Base.metadata.create_all(bind=file_engine)
    CustomSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

    original_session_local = database.SessionLocal
    database.SessionLocal = CustomSessionLocal
    try:
        with session_scope() as db:
            db.add(
                UsageLog(
                    platform="tiktok",
                    video_id="scope-ok",
                    provider="tikhub",
                    cache_hit=False,
                    success=True,
                )
            )

        try:
            with session_scope() as db:
                db.add(
                    UsageLog(
                        platform="tiktok",
                        video_id="scope-rolled-back",
                        provider="tikhub",
                        cache_hit=False,
                        success=True,
                    )
                )
                raise RuntimeError("abort transaction")
        except RuntimeError:
            pass

        with Session(file_engine) as verify:
            ids = [row.video_id for row in verify.query(UsageLog).all()]
            assert ids == ["scope-ok"]
    finally:
        database.SessionLocal = original_session_local
        file_engine.dispose()


def test_concurrent_resolve_on_file_sqlite_does_not_exhaust_pool_or_block_health(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "concurrent_resolve.db"
    file_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    configure_sqlite_engine(file_engine)
    Base.metadata.create_all(bind=file_engine)
    FileSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

    monkeypatch.setattr(database, "engine", file_engine)
    monkeypatch.setattr(database, "SessionLocal", FileSessionLocal)
    monkeypatch.setattr(settings, "API_KEY", "test-key")
    monkeypatch.setattr(settings, "CACHE_ENABLED", True)
    app.dependency_overrides.clear()

    concurrency = 20
    in_flight = 0
    all_entered = asyncio.Event()
    checked_out_during_await = []

    class _SlowConcurrentResolver:
        async def resolve(self, platform: str, video_id: str, **_kwargs):
            nonlocal in_flight
            in_flight += 1
            if in_flight == concurrency:
                all_entered.set()
            # 必须 20 个并发请求全部同时进入上游 await（证明未在 Depends(get_db) 处被 15 连接池上限卡住）
            await asyncio.wait_for(all_entered.wait(), timeout=2.0)
            # 全部 20 个请求均在慢上游 await 中时，连接池应无任何被占用的数据库连接
            checked_out_during_await.append(file_engine.pool.checkedout())
            await asyncio.sleep(0.5)
            return (
                VideoInfo(
                    video_id=video_id,
                    platform=platform,
                    title=f"Title {video_id}",
                    description="这是一段中文描述",
                    author_name="author",
                    author_id="author-id",
                    video_url=f"https://cdn.example/{video_id}.mp4",
                    width=1080,
                    height=1920,
                    provider="tikhub",
                ),
                "tikhub",
            )

    monkeypatch.setattr(resolve_mod, "get_video_resolver", _SlowConcurrentResolver)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-API-Key": "test-key"},
        ) as client:
            health_latencies = []

            async def probe_health():
                await asyncio.wait_for(all_entered.wait(), timeout=2.0)
                for _ in range(3):
                    t0 = time.monotonic()
                    resp = await client.get("/health")
                    health_latencies.append(time.monotonic() - t0)
                    assert resp.status_code == 200
                    await asyncio.sleep(0.05)

            t_start = time.monotonic()
            resolve_tasks = [
                client.post(
                    "/api/resolve",
                    json={
                        "url": f"https://www.tiktok.com/@author/video/75921027794201153{i:02d}",
                        "translate": False,
                    },
                )
                for i in range(concurrency)
            ]
            health_task = asyncio.create_task(probe_health())
            responses = await asyncio.gather(*resolve_tasks)
            await health_task
            total_elapsed = time.monotonic() - t_start

        return responses, health_latencies, total_elapsed

    try:
        responses, health_latencies, total_elapsed = asyncio.run(exercise())
        assert len(responses) == concurrency
        for resp in responses:
            assert resp.status_code == 200
            assert resp.json()["success"] is True

        assert total_elapsed < 2.0, f"expected concurrent ~0.5-1s, got {total_elapsed:.2f}s"
        assert checked_out_during_await == [0] * concurrency
        assert max(health_latencies) < 0.1, f"health latency too high: {health_latencies}"

        with Session(file_engine) as verify:
            assert verify.query(VideoCache).count() == concurrency
            assert verify.query(UsageLog).count() == concurrency
    finally:
        file_engine.dispose()


def test_dashboard_sync_routes_do_not_block_health_event_loop(tmp_path, monkeypatch):
    db_path = tmp_path / "dashboard_threadpool.db"
    file_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    configure_sqlite_engine(file_engine)
    Base.metadata.create_all(bind=file_engine)
    FileSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

    monkeypatch.setattr(database, "engine", file_engine)
    monkeypatch.setattr(database, "SessionLocal", FileSessionLocal)
    monkeypatch.setattr(settings, "API_KEY", "test-key")
    app.dependency_overrides.clear()

    query_started = asyncio.Event()
    loop_ref = None

    def slow_select(conn, cursor, statement, parameters, context, executemany):
        if "api_usage_log" in statement:
            if loop_ref is not None:
                loop_ref.call_soon_threadsafe(query_started.set)
            time.sleep(0.4)

    event.listen(file_engine, "before_cursor_execute", slow_select)

    async def exercise():
        nonlocal loop_ref
        loop_ref = asyncio.get_running_loop()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-API-Key": "test-key"},
        ) as client:
            dash_task = asyncio.create_task(
                client.get("/api/dashboard/stats/overview?period=7d")
            )
            await asyncio.wait_for(query_started.wait(), timeout=2.0)
            t0 = time.monotonic()
            health_resp = await client.get("/health")
            health_elapsed = time.monotonic() - t0
            dash_resp = await dash_task
        return health_resp, health_elapsed, dash_resp

    try:
        health_resp, health_elapsed, dash_resp = asyncio.run(exercise())
        assert health_resp.status_code == 200
        assert dash_resp.status_code == 200
        assert health_elapsed < 0.1, f"/health blocked by dashboard DB query: {health_elapsed:.3f}s"
    finally:
        event.remove(file_engine, "before_cursor_execute", slow_select)
        file_engine.dispose()
