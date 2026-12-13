"""TestClient lifespan 数据库隔离测试（#98）。"""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
from loguru import logger
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
import app.main as main_mod
from app.models.usage_log import UsageLog
from app.models.video_cache import VideoCache


def test_testclient_lifespan_isolates_from_default_file_db(tmp_path):
    repo_root = Path(__file__).resolve().parent.parent
    dev_db = tmp_path / "dev.db"

    now = datetime.now(timezone.utc)
    dev_engine = create_engine(f"sqlite:///{dev_db}")
    Base.metadata.create_all(dev_engine)
    with Session(dev_engine) as session:
        session.add(
            VideoCache(
                platform="tiktok",
                video_id="dev-expired-cache",
                video_data={"title": "expired"},
                provider="tikhub",
                cached_at=now - timedelta(days=2),
                expires_at=now - timedelta(hours=2),
            )
        )
        session.add(
            UsageLog(
                platform="tiktok",
                video_id="dev-old-log",
                provider="tikhub",
                cache_hit=False,
                success=True,
                created_at=now - timedelta(days=60),
            )
        )
        session.commit()
    dev_engine.dispose()

    old_ts = time.time() - 10
    os.utime(dev_db, (old_ts, old_ts))
    mtime_before = dev_db.stat().st_mtime_ns

    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "conftest.py").write_text(
        "from tests.conftest import *  # noqa: F401, F403\n",
        encoding="utf-8",
    )
    (case_dir / "test_case.py").write_text(
        """from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

from app.main import app
from app.models.usage_log import UsageLog
from app.models.video_cache import VideoCache


def test_lifespan_cleans_only_memory_test_db(db):
    now = datetime.now(timezone.utc)
    db.add_all(
        [
            VideoCache(
                platform="tiktok",
                video_id="expired-cache",
                video_data={"title": "expired"},
                provider="tikhub",
                cached_at=now - timedelta(days=2),
                expires_at=now - timedelta(hours=2),
            ),
            VideoCache(
                platform="tiktok",
                video_id="fresh-cache",
                video_data={"title": "fresh"},
                provider="tikhub",
                cached_at=now,
                expires_at=now + timedelta(hours=6),
            ),
            UsageLog(
                platform="tiktok",
                video_id="old-log",
                provider="tikhub",
                cache_hit=False,
                success=True,
                created_at=now - timedelta(days=60),
            ),
            UsageLog(
                platform="tiktok",
                video_id="fresh-log",
                provider="tikhub",
                cache_hit=False,
                success=True,
                created_at=now,
            ),
        ]
    )
    db.commit()

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/health")
        assert resp.status_code == 200

    db.expire_all()
    assert [row.video_id for row in db.query(VideoCache).all()] == ["fresh-cache"]
    assert [row.video_id for row in db.query(UsageLog).all()] == ["fresh-log"]
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)
    env["DATABASE_URL"] = f"sqlite:///{dev_db}"
    env["LOG_FILE_PATH"] = str(tmp_path / "logs")

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(case_dir / "test_case.py")],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    assert dev_db.stat().st_mtime_ns == mtime_before

    verify_engine = create_engine(f"sqlite:///{dev_db}")
    try:
        with Session(verify_engine) as session:
            assert [r.video_id for r in session.query(VideoCache).all()] == [
                "dev-expired-cache"
            ]
            assert [r.video_id for r in session.query(UsageLog).all()] == [
                "dev-old-log"
            ]
    finally:
        verify_engine.dispose()


def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


def test_periodic_cleanup_deletes_expired_data_without_restart(db, monkeypatch):
    monkeypatch.setattr(main_mod, "_CLEANUP_INTERVAL_SECONDS", 0.02)

    info_logs = []
    with TestClient(main_mod.app, raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        # setup_logging() 在 lifespan 启动时会 reset handlers，故在启动后挂接捕获 sink
        sink_id = logger.add(info_logs.append, level="INFO", format="{message}")
        try:
            now = datetime.now(timezone.utc)
            db.add_all(
                [
                    VideoCache(
                        platform="tiktok",
                        video_id="periodic-expired",
                        video_data={"title": "expired"},
                        provider="tikhub",
                        cached_at=now - timedelta(days=2),
                        expires_at=now - timedelta(minutes=5),
                    ),
                    VideoCache(
                        platform="tiktok",
                        video_id="periodic-fresh",
                        video_data={"title": "fresh"},
                        provider="tikhub",
                        cached_at=now,
                        expires_at=now + timedelta(hours=4),
                    ),
                    UsageLog(
                        platform="tiktok",
                        video_id="periodic-old-log",
                        provider="tikhub",
                        cache_hit=False,
                        success=True,
                        created_at=now - timedelta(days=60),
                    ),
                    UsageLog(
                        platform="tiktok",
                        video_id="periodic-fresh-log",
                        provider="tikhub",
                        cache_hit=False,
                        success=True,
                        created_at=now,
                    ),
                ]
            )
            db.commit()

            def _cleaned():
                db.expire_all()
                caches = [r.video_id for r in db.query(VideoCache).all()]
                logs = [r.video_id for r in db.query(UsageLog).all()]
                return caches == ["periodic-fresh"] and logs == ["periodic-fresh-log"]

            _wait_until(_cleaned, timeout=3.0)
        finally:
            logger.remove(sink_id)

    assert any("Cleaned up 1 expired cache entries" in msg for msg in info_logs)
    assert any("Cleaned up 1 old usage log entries" in msg for msg in info_logs)


def test_periodic_cleanup_logs_warning_and_survives_errors(db, monkeypatch):
    monkeypatch.setattr(main_mod, "_CLEANUP_INTERVAL_SECONDS", 0.02)

    original_cleanup = main_mod._cleanup_expired_data
    calls = 0
    ready = threading.Event()

    def flaky_cleanup():
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_cleanup()
        ready.wait(timeout=2.0)
        # 第 1 次为启动清理，第 2 次（首个周期 tick）抛错，第 3 次恢复正常清理
        if calls == 2:
            raise RuntimeError("simulated periodic cleanup error")
        return original_cleanup()

    monkeypatch.setattr(main_mod, "_cleanup_expired_data", flaky_cleanup)

    warnings = []
    with TestClient(main_mod.app, raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        sink_id = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            now = datetime.now(timezone.utc)
            db.add(
                VideoCache(
                    platform="tiktok",
                    video_id="recover-after-error",
                    video_data={"title": "expired"},
                    provider="tikhub",
                    cached_at=now - timedelta(days=2),
                    expires_at=now - timedelta(minutes=5),
                )
            )
            db.commit()
            ready.set()

            def _recovered():
                db.expire_all()
                return calls >= 3 and db.query(VideoCache).count() == 0

            _wait_until(_recovered, timeout=3.0)
        finally:
            ready.set()
            logger.remove(sink_id)

    assert any(
        "PERIODIC-CLEANUP-FAILED" in msg and "RuntimeError" in msg
        for msg in warnings
    )


def test_lifespan_cancels_periodic_cleanup_task_on_shutdown(monkeypatch):
    monkeypatch.setattr(main_mod, "_CLEANUP_INTERVAL_SECONDS", 3600.0)

    async def exercise():
        before_tasks = set(asyncio.all_tasks())
        async with main_mod.lifespan(main_mod.app):
            during_tasks = set(asyncio.all_tasks()) - before_tasks
            assert len(during_tasks) >= 1
            cleanup_tasks = [
                t
                for t in during_tasks
                if "_periodic_cleanup_loop" in repr(t.get_coro())
            ]
            assert len(cleanup_tasks) == 1
            cleanup_task = cleanup_tasks[0]
            assert not cleanup_task.done()

        assert cleanup_task.done()
        assert cleanup_task.cancelled()

    asyncio.run(exercise())
