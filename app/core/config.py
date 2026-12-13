"""
Application configuration module.

Loads settings from environment variables using Pydantic.
"""

import importlib.metadata
import ipaddress
import os
import re
from pathlib import Path
from typing import ClassVar, List, Optional
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


def _dist_version() -> str:
    """从已安装发行包元数据取版本，唯一字面量在 pyproject.toml。"""
    return importlib.metadata.version("media-resolver-api")


class Settings(BaseSettings):
    """Application configuration."""

    # Application settings
    APP_NAME: str = "MediaResolverAPI"
    APP_VERSION: ClassVar[str] = _dist_version()
    # 镜像构建时由 build-arg 注入，用于 /health 可观测与故障对账
    GIT_SHA: str = "unknown"
    DEBUG: bool = False
    # 对外公开基址（#85）：生产必填合法 http(s)://host[:port]；本地开发按请求
    # Host 推导须显式填哨兵 "auto"；留空只在 Settings() 纯构造时合法，lifespan
    # 启动校验会拒绝（见 app/main.py PUBLIC-BASE-URL-MISSING）。
    PUBLIC_BASE_URL: str = ""

    @field_validator("PUBLIC_BASE_URL", mode="before")
    @classmethod
    def _validate_public_base_url(cls, value):
        """非空非 auto 时须为合法 http(s)://host[:port]，返回规范化基址。"""
        err = "PUBLIC_BASE_URL must be 'auto' or a valid http(s)://host[:port]"
        if value is None:
            return ""
        raw = str(value)
        text = raw.strip()
        if not text:
            return ""
        if text.lower() == "auto":
            return "auto"
        # 空白/控制字符（strip 后内部仍有）一律拒收。
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
            raise ValueError(err)
        if "?" in text or "#" in text:
            raise ValueError(err)
        parsed = urlparse(text)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(err)
        if "@" in parsed.netloc or parsed.username or parsed.password:
            raise ValueError(err)
        if parsed.params or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
            raise ValueError(err)
        try:
            port = parsed.port  # 畸形/越界端口触发 ValueError
        except ValueError as exc:
            raise ValueError(err) from exc
        # netloc 必须与规范 host[:port] 一致（拒绝 example.com: 等畸形 authority）。
        hostname = parsed.hostname
        is_ipv6 = ":" in hostname
        if is_ipv6:
            try:
                ipaddress.ip_address(hostname)
            except ValueError as exc:
                raise ValueError(err) from exc
            host_part = f"[{hostname.lower()}]"
        else:
            try:
                ipaddress.ip_address(hostname)
                host_part = hostname
            except ValueError:
                if len(hostname) > 253 or not re.fullmatch(r"[A-Za-z0-9.-]+", hostname):
                    raise ValueError(err)
                labels = hostname.split(".")
                for label in labels:
                    if not label or len(label) > 63 or label.startswith("-") or label.endswith("-"):
                        raise ValueError(err)
                host_part = hostname.lower()
        port_part = f":{port}" if port is not None else ""
        if parsed.netloc.lower() != f"{host_part}{port_part}":
            raise ValueError(err)
        return f"{scheme}://{host_part}{port_part}"

    # Database
    DATABASE_URL: str = "sqlite:///./data/media_resolver.db"

    def __init__(self, **kwargs):
        """Initialize config, resolve relative database path."""
        super().__init__(**kwargs)

        if self.DATABASE_URL.startswith("sqlite:///./"):
            current_file = Path(__file__)
            project_root = current_file

            while project_root.parent != project_root:
                if (project_root / "pyproject.toml").exists():
                    break
                project_root = project_root.parent

            if not (project_root / "pyproject.toml").exists():
                project_root = Path.cwd()

            db_relative_path = self.DATABASE_URL.replace("sqlite:///./", "")
            db_absolute_path = project_root / db_relative_path
            db_absolute_path.parent.mkdir(parents=True, exist_ok=True)
            self.DATABASE_URL = f"sqlite:///{db_absolute_path}"

    # API Authentication
    API_KEY: str = ""

    # TikHub API
    TIKHUB_API_BASE: str = "https://api.tikhub.io"
    TIKHUB_API_KEY: str = ""

    # Cobalt API
    COBALT_API_BASE: str = ""

    # Just One API（按次计费备源，TikHub/Cobalt 失败后才触发）。
    # token 留空 = 整源不存在：默认链与 PROVIDER_PRIORITY 覆盖链上都不出现，不发请求。
    JUSTONEAPI_API_BASE: str = "https://api.justoneapi.com"
    JUSTONEAPI_TOKEN: str = ""
    # 单次请求超时（秒）。JOA 每平台一次成功只打一枪，超时独立预算，不套用 HTTPClient 重试。
    JUSTONEAPI_TIMEOUT_SECONDS: int = 25

    # OpenAI (translation)
    OPENAI_API_KEY: str = ""
    OPENAI_API_BASE: str = "https://api.openai.com/v1"
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_MODEL_FALLBACKS: str = ""
    TRANSLATION_ENABLED: bool = True
    TRANSLATION_CIRCUIT_COOLDOWN_SECONDS: float = 900
    TRANSLATION_STARTUP_PROBE: bool = True

    # Cache
    CACHE_ENABLED: bool = True
    CACHE_TTL_HOURS: int = Field(default=12, ge=1)

    # Usage log
    USAGE_LOG_RETENTION_DAYS: int = Field(default=30, ge=1)

    # HTTP client
    HTTP_TIMEOUT_SECONDS: int = 30

    # WeChat Channels streaming proxy
    MAX_CONCURRENT_STREAMS: int = Field(default=4, ge=1)
    STREAM_CHUNK_SIZE: int = 65536
    STREAM_WINDOW_BYTES: int = 4194304

    # yt-dlp extraction (X Space replays; consumed by resolve and stream)
    YTDLP_EXTRACT_TIMEOUT_SECONDS: int = 30
    # X 链路出口代理（提取 + 分段抓取共用）。空 = 直连，行为与未配置完全一致。
    YTDLP_PROXY: str = ""

    # X Space 物化缓存（两阶段交付：后台获取 + 文件下载，交付形态 v2）。
    # 容器内默认路径需可写：Dockerfile 不预建 /data，部署必须挂卷或改指已挂载目录
    # （docker/docker-compose.deploy.yml 有注释示例）。
    SPACE_CACHE_DIR: str = "/data/space-cache"
    # final 保留时长（按 mtime）；由「断点续传窗口」承诺推导（72h，codex 咨询定稿）
    SPACE_CACHE_TTL_HOURS: int = Field(default=72, ge=1)
    # 磁盘可用空间低于该值（MB）时按 mtime 淘汰最旧 final 直至回升（水位熔断）
    SPACE_CACHE_MIN_FREE_MB: int = 2048

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_FILE_PATH: str = "./logs"
    LOG_RETENTION_DAYS: int = 30

    # Provider priority per platform (optional override)
    # Format: "provider1,provider2" e.g. "cobalt" or "tikhub,cobalt"
    # Supported providers: tikhub, cobalt, justoneapi
    # justoneapi 仅在 JUSTONEAPI_TOKEN 非空时生效，否则该源被忽略。
    PROVIDER_PRIORITY_TIKTOK: str = ""
    PROVIDER_PRIORITY_INSTAGRAM: str = ""
    PROVIDER_PRIORITY_XIAOHONGSHU: str = ""
    PROVIDER_PRIORITY_YOUTUBE: str = ""
    PROVIDER_PRIORITY_PINTEREST: str = ""
    PROVIDER_PRIORITY_FACEBOOK: str = ""
    PROVIDER_PRIORITY_DOUYIN: str = ""
    PROVIDER_PRIORITY_KUAISHOU: str = ""
    PROVIDER_PRIORITY_WECHAT_CHANNELS: str = ""
    PROVIDER_PRIORITY_TWITTER: str = ""
    PROVIDER_PRIORITY_TWITTER_SPACE: str = ""

    model_config = {
        "env_file": ".env",
        "case_sensitive": True,
        "extra": "ignore",
    }


# Global settings instance
settings = Settings()
