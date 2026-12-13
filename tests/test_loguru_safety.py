"""loguru 异常日志安全性测试：含花括号不崩溃且保留完整 traceback。"""

from io import StringIO

import pytest
from loguru import logger

import app.main as main_mod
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
