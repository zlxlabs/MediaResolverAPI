"""Exercise real HTTPX requests against an in-process transport, never the network."""

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx
import pytest

from app.api import stream
from app.core.config import settings
from app.services import space_cache
from app.services.url_parser import URLParser
from app.utils.http_client import HTTPClient, OutboundTargetError, send_outbound


@pytest.fixture
def outbound(monkeypatch):
    pages, sent, dns = {}, [], {}

    def lookup(host, port, *args):
        addresses = dns[host]
        if addresses is None:
            raise socket.gaierror(socket.EAI_NONAME, "Unknown host")
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM,
             socket.IPPROTO_TCP, "", (ip, port, 0, 0) if ":" in ip else (ip, port))
            for ip in addresses
        ]

    def handle(request):
        url = str(request.url)
        sent.append(url)
        return httpx.Response(**pages[url])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs
    ))
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(settings, "YTDLP_PROXY", "")

    def serve(url, status=200, *, location=None, addresses=("8.8.8.8",), **kwargs):
        dns[urlsplit(url).hostname] = addresses
        if location is not None:
            kwargs["headers"] = {"Location": location}
        pages[url] = {"status_code": status, **kwargs}

    return serve, sent


def test_cdn_rejects_link_local_redirect(authed_client, monkeypatch, outbound):
    serve, sent = outbound
    start = "https://cdn.example/video"
    target = "http://169.254.169.254/blocked"
    serve(start, 302, location=target)
    serve(target, addresses=("169.254.169.254",), content=b"video")

    async def media(_code):
        return {"full_url": start, "decrypt": False}

    monkeypatch.setattr(stream, "_fetch_media", media)
    response = authed_client.get("/api/stream/wechat_channels/AOzokRxWHz")
    assert sent == [start]
    assert response.status_code == 502
    assert "not global" in response.json()["detail"]


def test_space_rejects_cgnat_redirect(authed_client, client, monkeypatch, tmp_path, outbound):
    serve, sent = outbound
    start = "https://playlist.example/input.m3u8"
    # RFC 6598 合成地址，仅供 MockTransport/DNS 替身消费
    shared_address = str(ipaddress.IPv4Address(0x64400001))
    target = f"http://{shared_address}/blocked.m3u8"
    serve(start, 302, location=target)
    serve(target, addresses=(shared_address,), text="#EXTM3U\n")
    monkeypatch.setattr(settings, "SPACE_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "SPACE_CACHE_MIN_FREE_MB", 0)
    monkeypatch.setattr(space_cache, "_started", False)
    monkeypatch.setattr(space_cache, "_sweeper_task", None)
    monkeypatch.setattr(space_cache, "_tasks", {})
    monkeypatch.setattr(space_cache, "_failures", {})

    async def extract(self, **kwargs):
        return {"url": start}

    monkeypatch.setattr(stream.YtdlpProvider, "fetch_video_info", extract)
    space_id = "1AKEmvYqbrOKL"
    path = f"/api/stream/twitter_space/{space_id}"
    assert authed_client.get(path).status_code == 202

    async def wait_for_materialization():
        await asyncio.wait({space_cache._tasks[space_id]})

    client.portal.call(wait_for_materialization)
    response = authed_client.get(path)
    assert sent == [start]
    assert response.status_code == 502
    assert "not global" in response.json()["detail"]


def test_short_link_rejects_mapped_loopback_redirect(authed_client, outbound):
    serve, sent = outbound
    start = "https://vm.tiktok.com/short"
    target = "http://[::ffff:127.0.0.1]/blocked"
    serve(start, 302, location=target)
    serve(target, addresses=("::ffff:127.0.0.1",), text="blocked")
    response = authed_client.post("/api/resolve", json={"url": start})
    assert sent == [start]
    assert response.status_code == 400
    assert response.json()["detail"] == "Failed to resolve short URL"


@pytest.mark.parametrize("addresses", [
    ("8.8.8.8", "fd00::1"), (), None, ("224.0.0.1",), ("4000::1",), ("fec0::1",),
])
async def test_short_link_rejects_nonpublic_first_hop(outbound, addresses):
    serve, sent = outbound
    start = "https://vm.tiktok.com/short"
    serve(start, addresses=addresses)
    assert await URLParser().resolve_short_url(start) is None
    assert sent == []


async def test_public_playlist_redirects_use_both_final_bases(outbound):
    serve, sent = outbound
    start = "https://playlist.example/old/start.m3u8"
    master = "https://cdn.example/master/index.m3u8"
    variant = "https://cdn.example/master/variant.m3u8"
    media = "https://media.example/audio/final.m3u8"
    serve(start, 302, location=master)
    serve(master, text=(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2\nother.m3u8\n"
    ))
    serve("https://playlist.example/old/variant.m3u8", text="#EXTM3U\nwrong.aac\n#EXT-X-ENDLIST\n")
    serve(variant, 302, location=media)
    serve(media, text="#EXTM3U\nseg.aac\n#EXT-X-ENDLIST\n")
    text, segments = await stream._fetch_media_playlist(start, {})
    assert "#EXT-X-ENDLIST" in text
    assert segments == ["https://media.example/audio/seg.aac"]
    assert sent == [start, master, variant, media]


@pytest.mark.parametrize("reuse_client", [False, True])
async def test_segment_fetch_rejects_nonpublic_redirect(outbound, reuse_client):
    serve, sent = outbound
    start = "https://cdn.example/segment.aac"
    target = "http://127.0.0.1/segment.aac"
    serve(start, 302, location=target)
    serve(target, addresses=("127.0.0.1",), content=b"adtsdata")
    async with httpx.AsyncClient(follow_redirects=True) as client:
        with pytest.raises(httpx.RequestError, match="not global"):
            async for _ in stream._stream_url_chunks(start, {}, 65536, client if reuse_client else None):
                pytest.fail("yielded bytes from a blocked segment")
    assert sent == [start]


async def test_generic_client_stops_at_redirect_limit_without_retry(outbound):
    serve, sent = outbound
    start = "https://start.example/one"
    second = "https://next.example/two"
    serve(start, 302, location=second)
    serve(second, 302, location=start)
    async with HTTPClient(max_retries=1) as client:
        client.client.max_redirects = 1
        with pytest.raises(httpx.TooManyRedirects):
            await client.get(start)
    assert sent == [start, second]


async def test_generic_client_default_single_shot_without_retry(outbound):
    serve, sent = outbound
    start = "https://start.example/upstream-error"
    serve(start, 502)
    async with HTTPClient() as client:
        assert client.max_retries == 0
        with pytest.raises(httpx.HTTPStatusError):
            await client.get(start)
    assert sent == [start]


async def test_send_outbound_dns_failure_raises_connect_error(outbound):
    serve, sent = outbound
    url = "https://missing.example/video"
    serve(url, addresses=None)
    async with httpx.AsyncClient() as client:
        req = client.build_request("GET", url)
        with pytest.raises(httpx.ConnectError, match="DNS lookup failed") as exc_info:
            await send_outbound(client, req)
        assert not isinstance(exc_info.value, OutboundTargetError)
    assert sent == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/stream/wechat_channels/AOzokRxWHz",
        "/api/stream/wechat_channels/AOzokRxWHz/direct",
    ],
)
def test_cdn_dns_failure_retries_window_and_returns_502(
    authed_client, monkeypatch, outbound, path
):
    serve, sent = outbound
    start = "https://cdn.example/video"
    serve(start, addresses=None)
    attempts = 0
    real_open = stream._open_cdn_stream_httpx

    async def counting_open(url, range_header):
        nonlocal attempts
        attempts += 1
        return await real_open(url, range_header)

    async def media(_code):
        return {"full_url": start, "decode_key": 55516695, "decrypt": False}

    monkeypatch.setattr(stream, "_fetch_media", media)
    monkeypatch.setattr(stream, "open_cdn_stream", counting_open)
    response = authed_client.get(path)
    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/json")
    assert attempts == stream._WINDOW_MAX_ATTEMPTS
    assert sent == []


def test_direct_rejects_nonpublic_address_without_retry_returns_502(
    authed_client, monkeypatch, outbound
):
    serve, sent = outbound
    start = "https://private.example/video"
    serve(start, addresses=("127.0.0.1",), content=b"video")
    attempts = 0
    real_open = stream._open_cdn_stream_httpx

    async def counting_open(url, range_header):
        nonlocal attempts
        attempts += 1
        return await real_open(url, range_header)

    async def media(_code):
        return {"full_url": start, "decode_key": 55516695, "decrypt": False}

    monkeypatch.setattr(stream, "_fetch_media", media)
    monkeypatch.setattr(stream, "open_cdn_stream", counting_open)
    response = authed_client.get("/api/stream/wechat_channels/AOzokRxWHz/direct")
    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/json")
    assert "not global" in response.json()["detail"]
    assert attempts == 1
    assert sent == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/stream/wechat_channels/AOzokRxWHz",
        "/api/stream/wechat_channels/AOzokRxWHz/direct",
    ],
)
def test_too_many_redirects_returns_502_without_retry(
    authed_client, monkeypatch, outbound, path
):
    serve, sent = outbound
    start = "https://loop-a.example/video"
    second = "https://loop-b.example/video"
    serve(start, 302, location=second)
    serve(second, 302, location=start)
    attempts = 0
    real_open = stream._open_cdn_stream_httpx

    async def counting_open(url, range_header):
        nonlocal attempts
        attempts += 1
        return await real_open(url, range_header)

    async def media(_code):
        return {"full_url": start, "decode_key": 55516695, "decrypt": False}

    monkeypatch.setattr(stream, "_fetch_media", media)
    monkeypatch.setattr(stream, "open_cdn_stream", counting_open)
    response = authed_client.get(path)
    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/json")
    assert attempts == 1
    assert len(sent) == 21
