"""按事件循环缓存的 httpx.AsyncClient 工厂。

TestClient(ASGI) 每次请求都在临时事件循环中执行，预先创建的 AsyncClient
会绑定到另一个循环而挂死；这里按当前运行循环缓存客户端，保证同循环复用、
跨循环自动重建。测试可按 base_url 注入 ASGITransport，生产环境走真实 URL。
"""

from __future__ import annotations

import asyncio

import httpx

_caches: dict[int, dict[str, httpx.AsyncClient]] = {}
_test_transports: dict[str, httpx.ASGITransport] = {}


def set_test_transports(transports: dict[str, httpx.ASGITransport] | None) -> None:
    _test_transports.clear()
    if transports:
        _test_transports.update(transports)
    _caches.clear()


def get_client(base_url: str) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    bucket = _caches.setdefault(id(loop), {})
    if base_url not in bucket:
        transport = _test_transports.get(base_url)
        if transport is not None:
            bucket[base_url] = httpx.AsyncClient(
                transport=transport, base_url=base_url
            )
        else:
            bucket[base_url] = httpx.AsyncClient(base_url=base_url)
    return bucket[base_url]


async def aclose_all() -> None:
    for bucket in _caches.values():
        for client in bucket.values():
            await client.aclose()
    _caches.clear()
