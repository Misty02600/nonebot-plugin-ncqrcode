from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

import httpx
import pytest

if TYPE_CHECKING:
    from nonebot_plugin_ncqrcode.client import NapCatClient


async def _mock_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> NapCatClient:
    from nonebot_plugin_ncqrcode.client import NapCatClient

    client = NapCatClient("http://napcat.test", "test-token")
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url="http://napcat.test",
        transport=httpx.MockTransport(handler),
    )
    return client


@pytest.mark.asyncio
async def test_status_closes_login_connection_and_retries_read_error() -> None:
    status_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal status_attempts
        if request.url.path == "/api/auth/login":
            assert request.headers["Connection"] == "close"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "success",
                    "data": {"Credential": "credential"},
                },
            )

        status_attempts += 1
        if status_attempts == 1:
            raise httpx.ReadError("connection closed", request=request)
        assert request.headers["Connection"] == "close"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "success",
                "data": {
                    "isLogin": True,
                    "isOffline": False,
                    "qrcodeurl": None,
                },
            },
        )

    client = await _mock_client(handler)
    try:
        status = await client.status()
    finally:
        await client.close()

    assert status.online is True
    assert status_attempts == 2


@pytest.mark.asyncio
async def test_status_retries_non_json_response() -> None:
    status_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal status_attempts
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )

        status_attempts += 1
        if status_attempts == 1:
            return httpx.Response(
                502,
                headers={"Content-Type": "text/html"},
                text="<html>Bad Gateway</html>",
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"isLogin": True, "isOffline": False},
            },
        )

    client = await _mock_client(handler)
    try:
        status = await client.status()
    finally:
        await client.close()

    assert status.online is True
    assert status_attempts == 2


@pytest.mark.asyncio
async def test_persistent_non_json_response_includes_http_context() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )
        return httpx.Response(
            502,
            headers={"Content-Type": "text/html"},
            text="<html>Bad Gateway</html>",
        )

    client = await _mock_client(handler)
    try:
        with pytest.raises(
            NapCatError,
            match=r"非 JSON 数据（HTTP 502, text/html）",
        ):
            await client.status()
    finally:
        await client.close()
