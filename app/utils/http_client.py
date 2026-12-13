"""
HTTP客户端工具模块
封装httpx客户端，提供统一的HTTP请求接口
"""

import asyncio
import ipaddress
import socket
from typing import Optional, Dict, Any
import httpx


class OutboundTargetError(httpx.RequestError):
    """The destination could not be verified as globally reachable."""


async def send_outbound(
    client: httpx.AsyncClient, request: httpx.Request, *, stream: bool = False
) -> tuple[httpx.Response, str]:
    """Validate every destination before sending; return the final response and URL."""
    for _ in range(client.max_redirects + 1):
        url = request.url
        if url.scheme not in {"http", "https"} or not url.raw_host:
            raise OutboundTargetError("Outbound target must be an HTTP(S) URL", request=request)
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(
                url.raw_host.decode("ascii"), url.port or (443 if url.scheme == "https" else 80),
                type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            )
        except socket.gaierror as exc:
            raise OutboundTargetError("Outbound target DNS lookup failed", request=request) from exc
        if not addresses:
            raise OutboundTargetError("Outbound target has no addresses", request=request)
        for *_, sockaddr in addresses:
            address = ipaddress.ip_address(sockaddr[0])
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            if not address.is_global or address.is_multicast or address.is_reserved or (
                isinstance(address, ipaddress.IPv6Address) and address.is_site_local
            ):
                raise OutboundTargetError("Outbound target address is not global", request=request)

        response = await client.send(request, stream=True, follow_redirects=False)
        # Let HTTPX handle Location resolution, method changes and header stripping.
        next_request = response.next_request
        if next_request is None:
            if not stream:
                try:
                    await response.aread()
                finally:
                    await response.aclose()
            return response, str(response.url)
        await response.aclose()
        request = next_request
    raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)


class HTTPClient:
    """
    异步HTTP客户端封装类
    提供单次HTTP请求发送与出站地址校验
    """

    def __init__(self, timeout: int = 30, max_retries: int = 0):
        """
        初始化HTTP客户端

        Args:
            timeout: 请求超时时间（秒）
            max_retries: 兼容保留参数（固定单次发送，不重试）
        """
        self.timeout = timeout
        self.max_retries = max_retries
        self.client = httpx.AsyncClient(
            timeout=timeout,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            }
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.client.aclose()

    async def get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        **kwargs
    ) -> httpx.Response:
        """
        发送GET请求

        Args:
            url: 请求URL
            headers: 请求头
            params: 查询参数
            **kwargs: 其他httpx参数

        Returns:
            httpx.Response: 响应对象

        Raises:
            httpx.HTTPError: HTTP请求错误
        """
        return await self._request("GET", url, headers=headers, params=params, **kwargs)

    async def post(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        json: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        **kwargs
    ) -> httpx.Response:
        """
        发送POST请求

        Args:
            url: 请求URL
            headers: 请求头
            json: JSON数据
            data: 表单数据
            **kwargs: 其他httpx参数

        Returns:
            httpx.Response: 响应对象

        Raises:
            httpx.HTTPError: HTTP请求错误
        """
        return await self._request("POST", url, headers=headers, json=json, data=data, **kwargs)

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """
        发送单次HTTP请求的内部方法

        Args:
            method: HTTP方法
            url: 请求URL
            **kwargs: 请求参数

        Returns:
            httpx.Response: 响应对象

        Raises:
            httpx.HTTPError: HTTP请求错误
        """
        request = self.client.build_request(method, url, **kwargs)
        response, _ = await send_outbound(self.client, request)
        response.raise_for_status()
        return response