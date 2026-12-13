"""
数据库配置和连接管理模块
"""

from contextlib import contextmanager
import sqlite3

from sqlalchemy import Boolean, Column, DateTime, Integer, String, create_engine, event
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from sqlalchemy.sql import func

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

# 数据库模型基类
Base = declarative_base()


class ProviderAttempt(Base):
    """每次 provider 尝试的独立计数行（#100）。

    与 UsageLog（一请求一行）分离：兜底前的失败、各 provider 的尝试次数
    只落这里，不污染 stats/overview 的 total_requests 口径。由 init_db()
    的 create_all() 幂等建表；created_at 与 UsageLog 同为 UTC naive，
    使统计窗口的时间比较在 SQLite 上一致。
    """

    __tablename__ = "provider_attempts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(50), index=True, nullable=False)
    success = Column(Boolean, nullable=False)
    created_at = Column(DateTime, index=True, nullable=False, server_default=func.now())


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
    Base.metadata.create_all(bind=engine)
    from ..models.video_cache import ensure_video_cache_schema

    ensure_video_cache_schema(engine)
