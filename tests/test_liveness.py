from __future__ import annotations

from typing import Any

import pytest


class _StubDebugClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def debug_call(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        request_timeout: float = 15.0,
    ) -> Any:
        self.calls.append((action, params))
        result = self._responses[action]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.asyncio
async def test_probe_healthy_skips_clientkey() -> None:
    from nonebot_plugin_ncqrcode.liveness import probe_liveness

    client = _StubDebugClient(
        {
            "get_stranger_info": {"user_id": 123456789, "nickname": "Bot"},
            "get_clientkey": {"clientkey": "should-not-be-called"},
        }
    )
    result = await probe_liveness(client, "123456789")  # type: ignore[arg-type]

    assert result.verdict == "healthy"
    assert [action for action, _ in client.calls] == ["get_stranger_info"]


@pytest.mark.asyncio
async def test_probe_zombie_confirmed_by_empty_clientkey() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatTimeoutError
    from nonebot_plugin_ncqrcode.liveness import probe_liveness

    client = _StubDebugClient(
        {
            "get_stranger_info": NapCatTimeoutError("read timeout"),
            "get_clientkey": {"clientkey": ""},
        }
    )
    result = await probe_liveness(client, "123456789")  # type: ignore[arg-type]

    assert result.verdict == "suspect"
    assert [action for action, _ in client.calls] == [
        "get_stranger_info",
        "get_clientkey",
    ]


@pytest.mark.asyncio
async def test_probe_valid_clientkey_overrides_profile_failure() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatActionError
    from nonebot_plugin_ncqrcode.liveness import probe_liveness

    client = _StubDebugClient(
        {
            "get_stranger_info": NapCatActionError("transient profile error"),
            "get_clientkey": {"clientkey": "secret-ticket-value"},
        }
    )
    result = await probe_liveness(client, "123456789")  # type: ignore[arg-type]

    assert result.verdict == "healthy"
    assert "secret-ticket-value" not in result.reason


@pytest.mark.asyncio
async def test_probe_shared_transport_timeout_is_inconclusive() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatTimeoutError
    from nonebot_plugin_ncqrcode.liveness import probe_liveness

    client = _StubDebugClient(
        {
            "get_stranger_info": NapCatTimeoutError("timeout 1"),
            "get_clientkey": NapCatTimeoutError("timeout 2"),
        }
    )
    result = await probe_liveness(client, "123456789")  # type: ignore[arg-type]

    assert result.verdict == "inconclusive"


@pytest.mark.asyncio
async def test_probe_unsupported_and_transport_error_are_inconclusive() -> None:
    from nonebot_plugin_ncqrcode.client import (
        NapCatTransportError,
        NapCatUnsupportedError,
    )
    from nonebot_plugin_ncqrcode.liveness import probe_liveness

    unsupported = _StubDebugClient({"get_stranger_info": NapCatUnsupportedError("404")})
    res1 = await probe_liveness(unsupported, "123456789")  # type: ignore[arg-type]
    assert res1.verdict == "inconclusive"
    assert len(unsupported.calls) == 1

    disconnected = _StubDebugClient(
        {"get_stranger_info": NapCatTransportError("connection refused")}
    )
    res2 = await probe_liveness(disconnected, "123456789")  # type: ignore[arg-type]
    assert res2.verdict == "inconclusive"
    assert len(disconnected.calls) == 1


@pytest.mark.asyncio
async def test_probe_action_error_plus_clientkey_action_error_is_suspect() -> None:
    from nonebot_plugin_ncqrcode.client import NapCatActionError
    from nonebot_plugin_ncqrcode.liveness import probe_liveness

    client = _StubDebugClient(
        {
            "get_stranger_info": NapCatActionError("profile failed"),
            "get_clientkey": NapCatActionError("ticket failed"),
        }
    )
    result = await probe_liveness(client, "123456789")  # type: ignore[arg-type]

    assert result.verdict == "suspect"
