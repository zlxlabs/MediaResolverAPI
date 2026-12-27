"""loguru 异常日志回归：保留 traceback，不崩溃、不展开局部变量。"""

import re
from io import StringIO

import pytest
from loguru import logger

import app.main as main_mod
from app.core.config import settings
from app.core.logging import setup_logging
from app.services.adapters.tikhub_adapter import TikHubAdapter
from app.services.platforms.tiktok import TikTokService
from app.services.video_resolver import VideoResolver, VideoResolverError


def test_global_exception_handler_logs_traceback_with_braces_without_crashing(
    authed_client, monkeypatch
):
    def boom():
        raise RuntimeError("bad {'a': 1}")

    monkeypatch.setattr(main_mod, "get_translation_service", boom)

    output = StringIO()
    sink_id = logger.add(output, level="ERROR", format="{message}")
    try:
        response = authed_client.get("/health/translation")
    finally:
        logger.remove(sink_id)

    assert response.status_code == 500
    assert response.json() == {"success": False, "error": "Internal server error"}

    logged = output.getvalue()
    assert "Unhandled exception: bad {'a': 1}" in logged
    assert "Traceback (most recent call last):" in logged
    assert "RuntimeError: bad {'a': 1}" in logged


async def test_video_resolver_unexpected_error_logs_traceback_with_braces(monkeypatch):
    resolver = VideoResolver()

    async def fail_fetch(**_kwargs):
        raise RuntimeError("unexpected {'k': 'v'}")

    monkeypatch.setattr(resolver.cobalt_provider, "fetch_video_info", fail_fetch)

    output = StringIO()
    sink_id = logger.add(output, level="ERROR", format="{message}")
    try:
        with pytest.raises(VideoResolverError):
            await resolver.resolve(
                platform="pinterest",
                video_id="123",
                original_url="https://www.pinterest.com/pin/123/",
            )
    finally:
        logger.remove(sink_id)

    logged = output.getvalue()
    assert "Unexpected error with cobalt: unexpected {'k': 'v'}" in logged
    assert "Traceback (most recent call last):" in logged
    assert "RuntimeError: unexpected {'k': 'v'}" in logged


def test_video_resolver_adapt_data_logs_traceback_with_braces(monkeypatch):
    resolver = VideoResolver()

    def fail_adapt(*_args, **_kwargs):
        raise RuntimeError("adapt {'x': 2}")

    monkeypatch.setattr(resolver.cobalt_adapter, "adapt", fail_adapt)

    output = StringIO()
    sink_id = logger.add(output, level="ERROR", format="{message}")
    try:
        result = resolver._adapt_data(
            raw_data={},
            provider_name="cobalt",
            platform="pinterest",
            video_id="123",
            original_url="https://www.pinterest.com/pin/123/",
        )
    finally:
        logger.remove(sink_id)

    assert result is None
    logged = output.getvalue()
    assert "Failed to adapt data from cobalt: adapt {'x': 2}" in logged
    assert "Traceback (most recent call last):" in logged
    assert "RuntimeError: adapt {'x': 2}" in logged


def test_tikhub_adapter_logs_traceback_with_braces(monkeypatch):
    adapter = TikHubAdapter(api_key="k", api_base="https://example.com")

    def fail_parse(self, *_args, **_kwargs):
        raise RuntimeError("tikhub {'y': 3}")

    monkeypatch.setattr(TikTokService, "_parse_response", fail_parse)

    output = StringIO()
    sink_id = logger.add(output, level="ERROR", format="{message}")
    try:
        result = adapter.adapt(raw_data={}, platform="tiktok", video_id="123")
    finally:
        logger.remove(sink_id)

    assert result is None
    logged = output.getvalue()
    assert "Failed to adapt TikHub response: tikhub {'y': 3}" in logged
    assert "Traceback (most recent call last):" in logged
    assert "RuntimeError: tikhub {'y': 3}" in logged


def test_setup_logging_keeps_traceback_without_leaking_request_token(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(settings, "LOG_FILE_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "LOG_LEVEL", "INFO")
    # setup_logging 会移除已有 handler；临时换 core 保留原 handler 供 teardown 恢复。
    monkeypatch.setattr(logger, "_core", type(logger._core)())
    token = "synthetic-secret-request-token"

    def fail_request():
        request_url = f"https://example.test/video?token={token}"
        request_url.split("")  # ValueError 的消息不含 URL，但 diagnose 会打印变量。

    try:
        setup_logging()
        try:
            fail_request()
        except ValueError as exc:
            logger.opt(exception=exc).error("request failed")
    finally:
        logger.remove()

    app_log, = tmp_path.glob("app_*.log")
    error_log, = tmp_path.glob("error_*.log")
    for sink, output in {
        "stdout": capsys.readouterr().out,
        app_log.name: app_log.read_text(encoding="utf-8"),
        error_log.name: error_log.read_text(encoding="utf-8"),
    }.items():
        # 控制台会在异常名、冒号和消息之间插入 ANSI 颜色码。
        output = re.sub(r"\x1b\[[0-9;]*m", "", output)
        assert "Traceback (most recent call last):" in output, sink
        assert "ValueError: empty separator" in output, sink
        assert token not in output, sink
