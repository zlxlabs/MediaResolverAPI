"""loguru 异常日志安全性测试：保留 traceback，不展开生产日志中的局部变量。"""

import re
from io import StringIO

import pytest
from loguru import logger

import app.main as main_mod
from app.core.logging import settings, setup_logging
from app.services.adapters.tikhub_adapter import TikHubAdapter
from app.services.platforms.tiktok import TikTokService
from app.services.video_resolver import VideoResolver, VideoResolverError


@pytest.mark.parametrize("sink", ["stdout", "app", "error"])
def test_production_logging_keeps_traceback_without_local_token(
    sink, tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(settings, "LOG_FILE_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "LOG_LEVEL", "ERROR")
    # setup_logging() 会移除已有 handler；在独立 core 上配置以保留原 handler。
    monkeypatch.setattr(logger, "_core", type(logger._core)())
    sensitive_token = "synthetic-loguru-local-value"

    def log_failed_request(request_url):
        try:
            raise RuntimeError(f"request failed: {request_url.split('?')[0]}")
        except RuntimeError as exc:
            logger.opt(exception=exc).error("provider request failed")

    try:
        setup_logging()
        log_failed_request(f"https://example.invalid/media?token={sensitive_token}")
    finally:
        logger.remove()

    if sink == "stdout":
        logged = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    else:
        (log_file,) = tmp_path.glob(f"{sink}_*.log")
        logged = log_file.read_text(encoding="utf-8")

    assert "Traceback (most recent call last):" in logged
    assert "RuntimeError: request failed: https://example.invalid/media" in logged
    # backtrace 仍须包含捕获异常的函数之外的调用点。
    assert "log_failed_request(f" in logged
    assert sensitive_token not in logged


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
