"""验证 X Space 段泵退出时先关分段响应，再关共享 HTTP 连接池。"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.api import stream
from app.core.config import settings


@pytest.mark.parametrize("exit_path", ["write-error", "cancel-drain"])
async def test_segment_pump_closes_response_before_client(monkeypatch, exit_path):
    first, second = (f"https://8.8.8.8/{n}.aac" for n in (1, 2))
    closed = []
    requests = []
    draining = asyncio.Event()
    writes = []
    broken_pipe = BrokenPipeError("ffmpeg stdin failed")

    class SegmentBody(httpx.AsyncByteStream):
        def __init__(self, url):
            self.url = url

        async def __aiter__(self):
            yield b"aac"

        async def aclose(self):
            await asyncio.sleep(0)
            closed.append(self.url)

    def serve(request):
        url = str(request.url)
        requests.append(url)
        return httpx.Response(200, stream=SegmentBody(url))

    class Transport(httpx.MockTransport):
        async def aclose(self):
            closed.append("client")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=Transport(serve), **kw)
    )
    monkeypatch.setattr(settings, "YTDLP_PROXY", "")
    monkeypatch.setattr(settings, "STREAM_CHUNK_SIZE", 3)

    def write(chunk):
        writes.append(chunk)
        if len(writes) == 2 and exit_path == "write-error":
            raise broken_pipe

    async def drain():
        if len(writes) == 2:
            draining.set()
            await asyncio.Future()

    process = SimpleNamespace(returncode=0, stdin=SimpleNamespace(write=write, drain=drain))
    pump = stream._pump_segments([first, second], {}, process)
    if exit_path == "write-error":
        with pytest.raises(stream.SegmentFetchError, match="ffmpeg stdin failed") as error:
            await pump
        assert error.value.__cause__ is broken_pipe
    else:
        task = asyncio.create_task(pump)
        try:
            await asyncio.wait_for(draining.wait(), timeout=1)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert requests == [first, second]
    assert writes == [b"aac", b"aac"]
    assert closed == [first, second, "client"]
