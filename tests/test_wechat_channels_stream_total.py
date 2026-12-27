"""Pin the first CDN total across suffix probes and URL refreshes."""

import json

import pytest
from loguru import logger

import app.api.stream as stream_mod
from app.core.config import settings
from app.main import app
from tests.test_stream_wechat_channels import FakeCdn


WINDOW = 131072
TOTAL = WINDOW + 8


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("suffix", "refresh", "new_total"),
    [
        (False, True, TOTAL + 1),
        (False, False, TOTAL - 1),
        (True, True, TOTAL + 1),
        (True, True, WINDOW),
    ],
    ids=["midstream-refresh", "midstream-same-url", "suffix-refresh", "suffix-shrank-past-start"],
)
async def test_total_mismatch_never_sends_conflicting_window(
    monkeypatch, suffix, refresh, new_total
):
    monkeypatch.setattr(settings, "API_KEY", "test-key-123")
    monkeypatch.setattr(settings, "STREAM_WINDOW_BYTES", WINDOW)
    fetches = []
    opens = []
    old_url, new_url = "https://cdn.test/old", "https://cdn.test/new"
    first_range = "bytes=0-0" if suffix else f"bytes=0-{WINDOW - 1}"
    next_range = f"bytes={WINDOW}-{TOTAL - 1}"
    good_body = b"a" * (1 if suffix else WINDOW)
    first = FakeCdn(
        good_body, status_code=206, content_range=f"bytes 0-{len(good_body) - 1}/{TOTAL}"
    )
    expired = FakeCdn(b"", status_code=403)
    if new_total == WINDOW:
        conflicting = FakeCdn(b"", status_code=416, content_range=f"bytes */{new_total}")
    else:
        end = min(TOTAL, new_total) - 1
        conflicting = FakeCdn(
            b"b" * (end - WINDOW + 1),
            status_code=206,
            content_range=f"bytes {WINDOW}-{end}/{new_total}",
        )
    windows = {
        (old_url, first_range): first,
        (old_url, next_range): expired if refresh else conflicting,
    }
    if refresh:
        windows[new_url, next_range] = conflicting

    async def fetch(sph_code):
        fetches.append(sph_code)
        return {"full_url": old_url if len(fetches) == 1 else new_url, "decrypt": False}

    async def open_cdn(url, range_header):
        opens.append((url, range_header))
        return windows[url, range_header]

    monkeypatch.setattr(stream_mod, "_fetch_media", fetch)
    monkeypatch.setattr(stream_mod, "open_cdn_stream", open_cdn)
    stream_mod.stream_limiter.reset()
    path = "/api/stream/wechat_channels/Test123"
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "method": "GET",
        "path": path,
        "headers": [(b"x-api-key", b"test-key-123")],
        "query_string": b"",
    }
    if suffix:
        scope["headers"].append((b"range", b"bytes=-8"))
    messages, warnings = [], []

    async def receive():
        raise AssertionError("unexpected ASGI receive")

    async def send(message):
        messages.append(message)

    sink = logger.add(lambda message: warnings.append(message.record["message"]), level="WARNING")
    try:
        if suffix:
            await app(scope, receive, send)
        else:
            with pytest.raises(stream_mod.UpstreamDisconnected, match="CDN complete length changed"):
                await app(scope, receive, send)
    finally:
        logger.remove(sink)
        stream_mod.stream_limiter.reset()

    assert opens == list(windows)
    assert fetches == ["Test123"] * (2 if refresh else 1)
    assert all(window.aclose_called for window in windows.values())
    assert (
        f"STREAM-TOTAL-MISMATCH sph_code=Test123 offset={WINDOW} expected={TOTAL} actual={new_total}"
        in warnings
    )
    start, *body = messages
    assert start["type"] == "http.response.start"
    if suffix:
        assert start["status"] == 502
        assert b"content-range" not in dict(start["headers"])
        assert len(body) == 1
        assert json.loads(body[0]["body"]) == {
            "detail": "CDN complete length changed during stream"
        }
    else:
        assert start["status"] == 200
        assert dict(start["headers"])[b"content-length"] == str(TOTAL).encode()
        assert b"".join(message["body"] for message in body) == good_body
        assert all(message["more_body"] for message in body)
