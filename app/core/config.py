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


def _validate_public_base_url(value) -> str:
    """PUBLIC_BASE_URL 严格校验：空/auto 放行，其余须为合法 http(s)://host[:port]。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("PUBLIC_BASE_URL must be a string")
    if not value.strip():
        return ""
    if value.lower() == "auto":
        return "auto"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("PUBLIC_BASE_URL must not contain whitespace or control characters")
    if "?" in value or "#" in value:
        raise ValueError("PUBLIC_BASE_URL must not contain query or fragment")
    parsed = urlparse(value)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("PUBLIC_BASE_URL scheme must be http or https")
    if parsed.params or parsed.path not in ("", "/"):
        raise ValueError("PUBLIC_BASE_URL must not contain a path")
    if "@" in parsed.netloc or not parsed.netloc:
        raise ValueError("PUBLIC_BASE_URL must not contain userinfo")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("PUBLIC_BASE_URL must contain a host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"PUBLIC_BASE_URL has an invalid port: {exc}") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("PUBLIC_BASE_URL port must be in 1..65535")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    trailing_dot = False
    if ip is not None:
        host_part = f"[{hostname}]" if ip.version == 6 else hostname
    else:
        dns_host = hostname
        if len(dns_host) > 1 and dns_host.endswith(".") and not dns_host.endswith(".."):
            dns_host = dns_host[:-1]
            trailing_dot = True
        if len(dns_host) > 253:
            raise ValueError("PUBLIC_BASE_URL host is too long")
        labels = dns_host.split(".")
        for label in labels:
            if not 1 <= len(label) <= 63 or not re.fullmatch(r"[A-Za-z0-9-]+", label):
                raise ValueError("PUBLIC_BASE_URL host is not a valid DNS name")
            if label.startswith("-") or label.endswith("-"):
                raise ValueError("PUBLIC_BASE_URL host label must not start or end with '-'")
        if labels[-1].isdigit():
            raise ValueError("PUBLIC_BASE_URL host must not be all-numeric / have a numeric TLD")
        host_part = dns_host + ("." if trailing_dot else "")
    # 从原始 netloc 拆出 host 与可选 raw_port（IPv6 取 ']' 之后），不直接比对规范化端口字符串，
    # 以免误拒带前导零的有效端口（如 :08080）；空端口在此拒绝。
    netloc = parsed.netloc
    if netloc.startswith("["):
        closing = netloc.find("]")
        if closing == -1:
            raise ValueError("PUBLIC_BASE_URL authority is malformed")
        raw_host = netloc[: closing + 1]
        rest = netloc[closing + 1 :]
        if rest == "":
            raw_port = None
        elif rest.startswith(":"):
            raw_port = rest[1:]
        else:
            raise ValueError("PUBLIC_BASE_URL authority is malformed")
    elif ":" in netloc:
        raw_host, raw_port = netloc.split(":", 1)
    else:
        raw_host, raw_port = netloc, None
    if raw_port is not None:
        if (
            not raw_port
            or not raw_port.isascii()
            or not raw_port.isdigit()
            or not 1 <= int(raw_port) <= 65535
        ):
            raise ValueError("PUBLIC_BASE_URL port must be non-empty digits in 1..65535")
    raw_host_norm = raw_host.lower()
    if (
        len(raw_host_norm) > 1
        and raw_host_norm.endswith(".")
        and not raw_host_norm.endswith("..")
    ):
        raw_host_norm = raw_host_norm[:-1]
    compare_host = host_part[:-1] if trailing_dot else host_part
    if raw_host_norm != compare_host.lower():
        raise ValueError("PUBLIC_BASE_URL authority is malformed")
    port_part = f":{port}" if port is not None else ""
    return f"{scheme}://{host_part}{port_part}"


class Settings(BaseSettings):
    """Application configuration."""

    # Application settings
    APP_NAME: str = "MediaResolverAPI"
    APP_VERSION: ClassVar[str] = _dist_version()
    # 镜像构建时由 build-arg 注入，用于 /health 可观测与故障对账
    GIT_SHA: str = "unknown"
    DEBUG: bool = False
    # 对外公开基址（生产必填）：合法 http(s)://host[:port]；本地开发显式填 "auto" 按请求 Host 推导。
    # 留空仅允许纯单元测试直接构造 Settings，lifespan 启动时会拒绝启动。
    PUBLIC_BASE_URL: str = ""

    @field_validator("PUBLIC_BASE_URL", mode="before")
    @classmethod
    def _validate_public_base_url_field(cls, value):
        return _validate_public_base_url(value)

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
