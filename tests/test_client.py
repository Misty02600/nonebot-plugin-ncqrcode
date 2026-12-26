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


@pytest.mark.asyncio
async def test_status_parses_login_phase_and_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "isLogin": False,
                    "isOffline": False,
                    "qrcodeurl": "https://qr.test/new",
                    "loginPhase": "qrcode_scanned",
                    "loginError": "waiting confirm",
                    "qrLoginAccepted": True,
                },
            },
        )

    client = await _mock_client(handler)
    try:
        status = await client.status()
    finally:
        await client.close()

    assert status.online is False
    assert status.offline is False
    assert status.qrcode == "https://qr.test/new"
    assert status.login_phase == "qrcode_scanned"
    assert status.login_error == "waiting confirm"
    assert status.qr_login_accepted is True


@pytest.mark.asyncio
async def test_refresh_qrcode_parses_restarting_and_skips_transport_replay() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatTransportError

    refresh_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_attempts
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )
        refresh_attempts += 1
        if refresh_attempts == 1:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"qrcodeurl": "", "restarting": True}},
            )
        raise httpx.ReadError("timed out", request=request)

    client = await _mock_client(handler)
    try:
        refreshed = await client.refresh_qrcode()
        assert refreshed.restarting is True
        assert refreshed.qrcode is None

        with pytest.raises(NapCatTransportError):
            await client.refresh_qrcode()
    finally:
        await client.close()

    # 第二次刷码发生传输异常不应自动重放
    assert refresh_attempts == 2


@pytest.mark.asyncio
async def test_persistent_unauthorized_is_not_transport_error() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatError, NapCatTransportError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )
        return httpx.Response(401, json={"code": -1, "message": "Unauthorized"})

    client = await _mock_client(handler)
    try:
        with pytest.raises(NapCatError) as exc_info:
            await client.status()
    finally:
        await client.close()

    assert not isinstance(exc_info.value, NapCatTransportError)


@pytest.mark.asyncio
async def test_restart_allows_disconnect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )
        raise httpx.RemoteProtocolError("server exited", request=request)

    client = await _mock_client(handler)
    try:
        await client.restart()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_login_uin_and_debug_call_error_classification() -> None:
    import json

    from nonebot_plugin_ncqrcode.client import (
        NapCatActionError,
        NapCatTimeoutError,
        NapCatUnsupportedError,
    )

    login_info = {"uin": "3684692501", "online": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"Credential": "credential"}},
            )
        if request.url.path == "/api/QQLogin/GetQQLoginInfo":
            return httpx.Response(
                200,
                json={"code": 0, "data": login_info},
            )
        body = json.loads(request.content)
        action = body["action"]
        if action == "get_stranger_info":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": 3684692501, "nickname": "Migut"},
                    },
                },
            )
        if action == "action_fail":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "status": "failed",
                        "retcode": 200,
                        "data": None,
                        "message": "EventChecker Timeout",
                    },
                },
            )
        if action == "unsupported_action":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "status": "failed",
                        "retcode": 200,
                        "message": "不支持的 API: unsupported_action",
                    },
                },
            )
        if action == "timeout_action":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(404, text="Cannot POST /api/Debug/call")

    client = await _mock_client(handler)
    try:
        assert await client.login_uin() == "3684692501"
        login_info["online"] = False
        assert await client.login_uin() is None
        profile = await client.debug_call(
            "get_stranger_info",
            {"user_id": "3684692501", "no_cache": True},
        )
        assert profile["user_id"] == 3684692501

        with pytest.raises(NapCatActionError, match="EventChecker Timeout"):
            await client.debug_call("action_fail")

        with pytest.raises(NapCatUnsupportedError):
            await client.debug_call("unsupported_action")

        with pytest.raises(NapCatTimeoutError):
            await client.debug_call("timeout_action")

        with pytest.raises(NapCatUnsupportedError):
            await client.debug_call("missing_endpoint")
    finally:
        await client.close()
