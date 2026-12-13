"""TestClient lifespan 数据库隔离测试（#98）。"""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import time

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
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
