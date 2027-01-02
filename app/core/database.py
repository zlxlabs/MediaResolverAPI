"""
数据库配置和连接管理模块
"""

from contextlib import contextmanager
import sqlite3

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from .base import Base
from .config import settings


def configure_sqlite_engine(target_engine) -> None:
    """为指定 SQLite 文件库引擎挂载 connect PRAGMA 监听器（内存库跳过）。"""
    if target_engine.dialect.name != "sqlite":
        return

    @event.listens_for(target_engine, "connect")
    def _configure_sqlite_connection(dbapi_connection, _connection_record):
        if not isinstance(dbapi_connection, sqlite3.Connection):
            return
        cursor = dbapi_connection.cursor()
        try:
            db_list = cursor.execute("PRAGMA database_list").fetchall()
            is_file_db = any(row[1] == "main" and bool(row[2]) for row in db_list)
            if not is_file_db:
                return
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


# SQLite数据库引擎
engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False},  # SQLite需要这个参数
    echo=settings.DEBUG  # 调试模式下打印SQL语句
)
configure_sqlite_engine(engine)

# 会话工厂
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Re-exported from app.core.base for backwards compatibility.
__all__ = [
    "Base",
    "SessionLocal",
    "configure_sqlite_engine",
    "engine",
    "get_db",
    "init_db",
    "session_scope",
]


def get_db():
    """
    获取数据库会话的依赖注入函数
    用于FastAPI路由中获取数据库连接
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope():
    """提供短事务上下文管理器；动态读取 SessionLocal 以兼容测试替换。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db():
    """
    初始化数据库，创建所有表
    """
    from ..models.usage_log import UsageLog
    from ..models.video_cache import ensure_video_cache_schema

    Base.metadata.create_all(bind=engine)
    ensure_video_cache_schema(engine)
    if engine.dialect.name == "sqlite":
        table = UsageLog.__tablename__
        with engine.begin() as connection:
            columns = connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
            if not any(column[1] == "attempts" for column in columns):
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN attempts TEXT")
