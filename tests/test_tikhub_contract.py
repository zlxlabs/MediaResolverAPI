"""锁定 TikHubProvider 经 HTTPX 实际发出的请求，不访问上游网络。"""

import json
import socket
from pathlib import Path

import httpx
import pytest

from app.core.config import settings
from app.services.providers.tikhub import TikHubProvider


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def tikhub_upstream(monkeypatch):
    monkeypatch.setattr(settings, "TIKHUB_API_BASE", "https://tikhub.example.test")
    monkeypatch.setattr(settings, "TIKHUB_API_KEY", "contract-fixture")

    def lookup(host, port, *args):
        # 保留生产出站检查；只有 DNS 结果和最终传输由测试提供。
        assert (host, port) == ("tikhub.example.test", 443)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    real_async_client = httpx.AsyncClient

    def serve(fixture_path):
        payload = json.loads((FIXTURES / fixture_path).read_text(encoding="utf-8"))
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json=payload)

        def async_client(**kwargs):
            return real_async_client(transport=httpx.MockTransport(handle), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", async_client)
        return requests

    return serve


@pytest.mark.parametrize(
    ("video_id", "expected_fields"),
    [
        pytest.param(
            "14998022876670594427", {"object_id": "14998022876670594427"}, id="object-id"
        ),
        pytest.param("", {"share_url": "https://weixin.qq.com/sph/AOzokRxWHz"}, id="share-url"),
    ],
)
async def test_wechat_channels_posts_detail(tikhub_upstream, video_id, expected_fields):
    requests = tikhub_upstream("wechat_channels/detail.json")

    await TikHubProvider().fetch_video_info(
        "wechat_channels", video_id, "https://weixin.qq.com/sph/AOzokRxWHz"
    )

    # 在 provider 外断言，避免断言错误被生产异常包装吞掉原始差异。
    assert len(requests) == 1
    request = requests[0]
    assert request.headers.get_list("Authorization") == ["Bearer contract-fixture"]
    assert request.method == "POST"
    assert request.url.path == "/api/v1/wechat_channels/v2/fetch_video_detail"
    assert not request.url.query
    assert request.headers["Content-Type"] == "application/json"
    body = json.loads(request.content)
    assert body.pop("raw") is False
    assert body == expected_fields


async def test_douyin_gets_first_detail_endpoint(tikhub_upstream):
    requests = tikhub_upstream("douyin/web_v1.json")

    await TikHubProvider().fetch_video_info(
        "douyin", "7592102779420115355", "https://www.douyin.com/video/7592102779420115355"
    )

    assert len(requests) == 1
    request = requests[0]
    assert request.headers.get_list("Authorization") == ["Bearer contract-fixture"]
    assert request.method == "GET"
    assert request.url.path == "/api/v1/douyin/web/fetch_one_video"
    assert list(request.url.params.multi_items()) == [("aweme_id", "7592102779420115355")]
    assert request.content == b""
