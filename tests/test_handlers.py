from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

import nonebot
import pytest
import pytest_asyncio
from nonebot.adapters.onebot.v11 import (
    Adapter as OnebotV11Adapter,
)
from nonebot.adapters.onebot.v11 import (
    Bot,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.event import Sender
from nonebug import App

if TYPE_CHECKING:
    from nonebot_plugin_ncqrcode.client import LoginStatus, RefreshResult

_message_ids = count(100)


class _FakeClient:
    """轻量假 NapCatClient，仅在客户端边界隔离外部 HTTP 请求。"""

    def __init__(
        self,
        statuses: list[LoginStatus | Exception],
        *,
        refresh_results: list[RefreshResult | Exception] | None = None,
        qrcode_results: list[str | Exception] | None = None,
        restart_error: Exception | None = None,
        uin: str | Exception | None = "123456789",
        debug_responses: dict[str, Any] | None = None,
    ) -> None:
        from nonebot_plugin_ncqrcode.client import RefreshResult

        self._statuses = list(statuses)
        self._refresh_results: list[RefreshResult | Exception] = list(
            refresh_results if refresh_results is not None else [RefreshResult()]
        )
        self._qrcode_results = list(qrcode_results or [])
        self._restart_error = restart_error
        self.uin = uin
        self.probed_accounts: list[str] = []
        self._debug_responses: dict[str, Any] = (
            dict(debug_responses)
            if debug_responses is not None
            else {"get_stranger_info": {"user_id": 123456789, "nickname": "Bot"}}
        )
        self.status_calls = 0
        self.restart_calls = 0
        self.refresh_calls = 0
        self.qrcode_calls = 0
        self.debug_calls: list[str] = []

    async def login_uin(self) -> str | None:
        if isinstance(self.uin, Exception):
            raise self.uin
        return self.uin

    async def debug_call(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        request_timeout: float = 15.0,
    ) -> Any:
        from nonebot_plugin_ncqrcode.client import NapCatUnsupportedError

        self.debug_calls.append(action)
        if action == "get_stranger_info" and params:
            self.probed_accounts.append(params["user_id"])
        if action not in self._debug_responses:
            raise NapCatUnsupportedError(f"unsupported: {action}")
        entry = self._debug_responses[action]
        item = entry.pop(0) if isinstance(entry, list) and len(entry) > 1 else entry
        if isinstance(item, list):
            item = item[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def status(self) -> LoginStatus:
        self.status_calls += 1
        item = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def restart(self) -> None:
        self.restart_calls += 1
        if self._restart_error is not None:
            raise self._restart_error

    async def refresh_qrcode(self) -> RefreshResult:
        self.refresh_calls += 1
        item = (
            self._refresh_results.pop(0)
            if len(self._refresh_results) > 1
            else self._refresh_results[0]
        )
        if isinstance(item, Exception):
            raise item
        return item

    async def qrcode(self) -> str:
        from nonebot_plugin_ncqrcode.client import NapCatError

        self.qrcode_calls += 1
        if not self._qrcode_results:
            raise NapCatError("QRCode Get Error")
        item = (
            self._qrcode_results.pop(0)
            if len(self._qrcode_results) > 1
            else self._qrcode_results[0]
        )
        if isinstance(item, Exception):
            raise item
        return item


def _make_private_event(
    text: str,
    *,
    self_id: int = 987654321,
    user_id: int = 999999,
) -> PrivateMessageEvent:
    return PrivateMessageEvent(
        time=1_700_000_000,
        self_id=self_id,
        post_type="message",
        sub_type="friend",
        user_id=user_id,
        message_type="private",
        message_id=next(_message_ids),
        message=Message(text),
        original_message=Message(text),
        raw_message=text,
        font=0,
        sender=Sender(user_id=user_id, nickname="admin"),
    )


@pytest_asyncio.fixture
async def patched_handlers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[Any]:
    from nonebot_plugin_ncqrcode import handlers
    from nonebot_plugin_ncqrcode.store import TargetStore

    if handlers.monitor_task is not None:
        handlers.monitor_task.cancel()
        await asyncio.gather(handlers.monitor_task, return_exceptions=True)
        handlers.monitor_task = None

    driver = nonebot.get_driver()
    monkeypatch.setattr(driver.config, "superusers", {"999999"})
    monkeypatch.setattr(handlers, "operation_lock", asyncio.Lock())
    monkeypatch.setattr(handlers, "target_store", TargetStore(tmp_path / "target.json"))
    monkeypatch.setattr(handlers, "RESTART_GRACE", 0.0)
    monkeypatch.setattr(handlers, "POLL_INTERVAL", 0.0)
    monkeypatch.setattr(handlers, "QR_POLL_INTERVAL", 0.0)
    monkeypatch.setattr(handlers, "RECOVERY_TIMEOUT", 1.0)
    monkeypatch.setattr(handlers, "QR_WAIT_TIMEOUT", 0.05)
    monkeypatch.setattr(
        handlers,
        "monitor_started_at",
        handlers.monotonic() - handlers.LIVENESS_CHECK_INTERVAL - 1.0,
    )
    monkeypatch.setattr(handlers, "last_activity_at", None)
    monkeypatch.setattr(handlers, "last_probe_at", None)
    monkeypatch.setattr(handlers, "tracked_uin", None)
    handlers.incident.reset()
    yield handlers
    handlers.incident.reset()


def test_plugin_loads(app: App):
    from nonebot_plugin_ncqrcode import __plugin_meta__
    from nonebot_plugin_ncqrcode.handlers import config, nc_command

    assert __plugin_meta__.name == "Napcat QRCode"
    assert __plugin_meta__.supported_adapters
    assert "restart" in __plugin_meta__.usage
    assert config.ncqrcode_max_qr_notifications == 3
    assert config.configured
    assert nc_command is not None


@pytest.mark.asyncio
async def test_nc_restart_from_online_returns_new_qrcode_after_transition(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatTransportError

    fake_client = _FakeClient(
        [
            # 重启前处于假在线，且残留旧二维码
            LoginStatus(
                online=True,
                offline=False,
                qrcode="https://qr.test/old",
                login_phase="ready",
            ),
            # 重启过渡期 WebUI 短暂不可达
            NapCatTransportError("connection refused"),
            # 新 worker 刚启动尚未出码，随后先见旧码，最后产出新码
            LoginStatus(
                online=False,
                offline=False,
                qrcode=None,
                login_phase="waiting_qrcode",
            ),
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/old",
                login_phase="waiting_qrcode",
            ),
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/fresh",
                login_phase="waiting_qrcode",
            ),
        ]
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    sent_messages: list[Message] = []
    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")

        async def _capture_send(
            _event: PrivateMessageEvent,
            message: Message,
            **_kwargs: Any,
        ) -> None:
            sent_messages.append(message)

        monkeypatch.setattr(bot, "send", _capture_send)
        ctx.receive_event(bot, _make_private_event("/nc restart", self_id=987654321))
        ctx.should_finished()

    assert fake_client.restart_calls == 1
    assert patched_handlers.incident.last_qr == "https://qr.test/fresh"
    assert len(sent_messages) == 1
    assert "123456789" not in sent_messages[0].extract_plain_text()
    assert (
        "已重启 NapCat，并生成新的登录二维码" in sent_messages[0].extract_plain_text()
    )
    assert any(seg.type == "image" for seg in sent_messages[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("observed_transition", "expected_text"),
    [
        (True, "QQ 123456789 已重启 NapCat，当前已恢复在线"),
        (False, "已发送 NapCat 重启请求，QQ 123456789 当前在线"),
    ],
)
async def test_nc_restart_online_wording_distinguishes_observed_transition(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
    observed_transition: bool,
    expected_text: str,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatTransportError

    statuses: list[LoginStatus | Exception] = [LoginStatus(online=True, offline=False)]
    if observed_transition:
        statuses.append(NapCatTransportError("restarting"))
    statuses.append(LoginStatus(online=True, offline=False, login_phase="ready"))

    fake_client = _FakeClient(statuses)
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")
        event = _make_private_event("/nc restart", self_id=987654321)
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message([MessageSegment.text(expected_text)]))
        ctx.should_finished()

    assert fake_client.restart_calls == 1
    assert patched_handlers.incident.active is False


@pytest.mark.asyncio
async def test_nc_restart_rejects_monitored_account(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus

    fake_client = _FakeClient([LoginStatus(online=True, offline=False)])
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456789")
        event = _make_private_event("/nc restart", self_id=123456789)
        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(
                [
                    MessageSegment.text(
                        "不能通过被监控的 QQ 账号执行重启，请使用其他监控 Bot"
                    )
                ]
            ),
        )
        ctx.should_finished()

    assert fake_client.restart_calls == 0


@pytest.mark.asyncio
async def test_nc_restart_rejects_concurrent_request_when_locked(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus

    fake_client = _FakeClient([LoginStatus(online=True, offline=False)])
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    async with patched_handlers.operation_lock:
        async with app.test_matcher(patched_handlers.nc_command) as ctx:
            adapter = nonebot.get_adapter(OnebotV11Adapter)
            bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")
            event = _make_private_event("/nc restart", self_id=987654321)
            ctx.receive_event(bot, event)
            ctx.should_call_send(
                event,
                Message(
                    [MessageSegment.text("当前正在执行 NapCat 恢复或重启操作，请稍候")]
                ),
            )
            ctx.should_finished()

    assert fake_client.restart_calls == 0


@pytest.mark.asyncio
async def test_nc_restart_fails_fast_on_non_transport_error(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatError

    fake_client = _FakeClient(
        [
            LoginStatus(online=True, offline=False),
            NapCatError("Unauthorized"),
        ]
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")
        event = _make_private_event("/nc restart", self_id=987654321)
        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message([MessageSegment.text("重启 NapCat 失败：Unauthorized")]),
        )
        ctx.should_finished()

    # 1 次重启前预读 + 1 次重启后即刻暴露鉴权错误，不再重试
    assert fake_client.status_calls == 2


@pytest.mark.asyncio
async def test_nc_qrcode_does_not_interrupt_qr_scanned_login(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus

    fake_client = _FakeClient(
        [
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/in-progress",
                login_phase="qrcode_scanned",
                qr_login_accepted=True,
            )
        ]
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")
        event = _make_private_event("/nc qrcode", self_id=987654321)
        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message([MessageSegment.text("二维码已扫描，正在等待手机端确认登录")]),
        )
        ctx.should_finished()

    assert fake_client.refresh_calls == 0
    assert fake_client.restart_calls == 0


@pytest.mark.asyncio
async def test_nc_qrcode_handles_refresh_restarting_into_online(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_ncqrcode.client import (
        LoginStatus,
        NapCatTransportError,
        RefreshResult,
    )

    fake_client = _FakeClient(
        [
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/old",
                login_phase="waiting_qrcode",
            ),
            NapCatTransportError("restarting"),
            LoginStatus(online=True, offline=False, login_phase="ready"),
        ],
        refresh_results=[RefreshResult(qrcode=None, restarting=True)],
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")
        event = _make_private_event("/nc qrcode", self_id=987654321)
        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(
                [MessageSegment.text("QQ 123456789 已重启 NapCat，当前已恢复在线")]
            ),
        )
        ctx.should_finished()

    assert fake_client.refresh_calls == 1
    assert fake_client.restart_calls == 0
    assert patched_handlers.incident.active is False


@pytest.mark.asyncio
async def test_check_once_separates_failure_kinds_and_tracks_qr_delivery_only_on_success(
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from nonebot_plugin_alconna import Target, UniMessage

    from nonebot_plugin_ncqrcode.client import (
        LoginStatus,
        NapCatTransportError,
        RefreshResult,
    )

    fake_client = _FakeClient(
        [
            # 第 1 次：WebUI 异常 -> webui 失败计数 = 1
            NapCatTransportError("bad gateway"),
            # 第 2 次：切换为离线 -> 重新从 1 计数，不应直接触发告警
            LoginStatus(online=False, offline=False, qrcode="https://qr.test/old"),
            # 第 3 次：连续第 2 次离线 -> 触发离线恢复并生成新码（但此时未订阅目标，发送失败）
            LoginStatus(online=False, offline=False, qrcode="https://qr.test/old"),
            LoginStatus(online=False, offline=False, qrcode="https://qr.test/new-1"),
            # 第 4 次：用户已扫码待确认 -> 跳过刷码与重启
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/new-1",
                login_phase="qrcode_scanned",
            ),
            # 第 5 次：再次等待扫码，此时已保存目标，发送成功并计入 qr_count
            LoginStatus(online=False, offline=False, qrcode="https://qr.test/old"),
            LoginStatus(online=False, offline=False, qrcode="https://qr.test/new-2"),
        ],
        refresh_results=[RefreshResult(), RefreshResult()],
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    delivered: list[UniMessage[Any]] = []

    async def _fake_send(self: UniMessage[Any], *, target: Target) -> None:
        delivered.append(self)

    monkeypatch.setattr(UniMessage, "send", _fake_send)

    await patched_handlers.check_once()
    assert patched_handlers.incident.active is False

    await patched_handlers.check_once()
    assert patched_handlers.incident.active is False
    assert patched_handlers.incident.failures == 1

    # 未保存目标：触发离线事件，但推送二维码失败不应消耗 qr_count 或记录 last_qr
    await patched_handlers.check_once()
    assert patched_handlers.incident.active is True
    assert patched_handlers.incident.qr_count == 0
    assert patched_handlers.incident.last_qr is None

    # qrcode_scanned 期间跳过刷码
    refresh_before = fake_client.refresh_calls
    await patched_handlers.check_once()
    assert fake_client.refresh_calls == refresh_before

    # 保存通知目标并越过刷码退避，再验证成功送达后正确累计
    await patched_handlers.target_store.save(Target(id="999999", private=True))
    patched_handlers.incident.last_qr_attempt = None
    await patched_handlers.check_once()
    assert patched_handlers.incident.qr_count == 1
    assert patched_handlers.incident.last_qr == "https://qr.test/new-2"
    assert len(delivered) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_during_probe", [False, True])
async def test_nc_qrcode_restarts_only_after_confirming_same_account(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
    switch_during_probe: bool,
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatTimeoutError

    fake_client = _FakeClient(
        [
            LoginStatus(online=True, offline=False, qrcode="https://qr.test/old"),
            LoginStatus(online=True, offline=False, qrcode="https://qr.test/old"),
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/fresh",
                login_phase="waiting_qrcode",
            ),
        ],
        debug_responses={
            "get_stranger_info": NapCatTimeoutError("timeout"),
            "get_clientkey": {"clientkey": ""},
        },
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    # 首次 /nc qrcode 验活异常仅提示疑似假在线，不立即重启
    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")
        event = _make_private_event("/nc qrcode", self_id=987654321)
        ctx.receive_event(bot, event)
        ctx.should_call_send(
            event,
            Message(
                [
                    MessageSegment.text(
                        "QQ 123456789 WebUI 显示在线，但会话验活异常"
                        "（资料查询超时且登录票据为空），疑似假在线；"
                        "可再次执行 /nc qrcode 复核重启，或直接执行 /nc restart 强制重启"
                    )
                ]
            ),
        )
        ctx.should_finished()

    assert fake_client.restart_calls == 0
    assert patched_handlers.incident.probe_failures == 1

    if switch_during_probe:

        async def switch_account() -> str:
            return "999888777" if len(fake_client.probed_accounts) == 2 else "123456789"

        monkeypatch.setattr(fake_client, "login_uin", switch_account)

    # 二次复核期间切换账号时，旧账号的异常不能触发重启。
    sent_messages: list[Message] = []
    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")

        async def _capture_send(
            _event: PrivateMessageEvent,
            message: Message,
            **_kwargs: Any,
        ) -> None:
            sent_messages.append(message)

        monkeypatch.setattr(bot, "send", _capture_send)
        ctx.receive_event(bot, _make_private_event("/nc qrcode", self_id=987654321))
        ctx.should_finished()

    assert len(sent_messages) == 1
    if switch_during_probe:
        assert fake_client.restart_calls == 0
        assert "未重启" in sent_messages[0].extract_plain_text()
        return
    assert fake_client.restart_calls == 1
    assert (
        "已重启 NapCat，并生成新的登录二维码" in sent_messages[0].extract_plain_text()
    )
    assert any(seg.type == "image" for seg in sent_messages[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_subscribe_checks_current_account_only_when_known(
    app: App, monkeypatch: pytest.MonkeyPatch, patched_handlers: Any, known: bool
) -> None:
    from nonebot_plugin_ncqrcode.client import NapCatTransportError

    fake_client = _FakeClient(
        [], uin="987654321" if known else NapCatTransportError("timeout")
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)
    expected = (
        "不能使用被监控的 QQ 账号接收离线通知"
        if known
        else "订阅成功；后续通知将发送到当前会话"
    )
    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        bot = ctx.create_bot(
            base=Bot, adapter=nonebot.get_adapter(OnebotV11Adapter), self_id="987654321"
        )
        event = _make_private_event("/nc subscribe")
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message(expected))
        ctx.should_finished()

    target = await patched_handlers.target_store.load()
    if known:
        assert target is None
    else:
        assert target.self_id == "987654321"


@pytest.mark.asyncio
async def test_restart_allowed_without_account(
    app: App, monkeypatch: pytest.MonkeyPatch, patched_handlers: Any
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus

    fake_client = _FakeClient([LoginStatus(online=True, offline=False)], uin=None)
    monkeypatch.setattr(patched_handlers, "client", fake_client)
    monkeypatch.setattr(patched_handlers, "tracked_uin", "987654321")
    async with app.test_matcher(patched_handlers.nc_command) as ctx:
        bot = ctx.create_bot(
            base=Bot, adapter=nonebot.get_adapter(OnebotV11Adapter), self_id="987654321"
        )
        event = _make_private_event("/nc restart")
        ctx.receive_event(bot, event)
        ctx.should_call_send(event, Message("已发送 NapCat 重启请求，当前在线"))
        ctx.should_finished()
    assert fake_client.restart_calls == 1


@pytest.mark.asyncio
async def test_check_once_zombie_auto_restarts_once_and_recovers_after_qr_login(
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from time import monotonic

    from nonebot_plugin_alconna import Target, UniMessage

    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatTimeoutError

    fake_client = _FakeClient(
        [
            # 第 0 轮：近期有活动，跳过空闲探活
            LoginStatus(online=True, offline=False, qrcode="https://qr.test/old"),
            # 第 1 轮空闲探活：第 1 次 suspect
            LoginStatus(online=True, offline=False, qrcode="https://qr.test/old"),
            # 第 2 轮快速复核：第 2 次 suspect -> 自动重启 -> 产出新码
            LoginStatus(online=True, offline=False, qrcode="https://qr.test/old"),
            LoginStatus(
                online=False,
                offline=False,
                qrcode="https://qr.test/fresh",
                login_phase="waiting_qrcode",
            ),
            # 第 3 轮：用户扫码上线，恢复在线应立刻通知并重置故障
            LoginStatus(online=True, offline=False, login_phase="ready"),
        ],
        debug_responses={
            "get_stranger_info": NapCatTimeoutError("timeout"),
            "get_clientkey": {"clientkey": ""},
        },
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)
    await patched_handlers.target_store.save(Target(id="999999", private=True))

    delivered: list[str] = []

    async def _fake_send(self: UniMessage[Any], *, target: Target) -> None:
        delivered.append(str(self))

    monkeypatch.setattr(UniMessage, "send", _fake_send)

    # 近期有活动时跳过空闲探活
    monkeypatch.setattr(patched_handlers, "last_activity_at", monotonic())
    await patched_handlers.check_once()
    assert fake_client.debug_calls == []

    # 模拟空闲超过阈值，第 1 次 suspect 仅累计计数
    monkeypatch.setattr(patched_handlers, "last_activity_at", None)
    monkeypatch.setattr(
        patched_handlers,
        "monitor_started_at",
        monotonic() - patched_handlers.LIVENESS_CHECK_INTERVAL - 1.0,
    )
    await patched_handlers.check_once()
    assert patched_handlers.incident.probe_failures == 1
    assert patched_handlers.incident.active is False
    assert fake_client.restart_calls == 0

    # 第 2 次快速复核确认假在线 -> 自动重启并推新二维码
    await patched_handlers.check_once()
    assert fake_client.restart_calls == 1
    assert patched_handlers.incident.active is True
    assert patched_handlers.incident.zombie is False
    assert patched_handlers.incident.last_qr == "https://qr.test/fresh"
    assert patched_handlers.incident.qr_count == 1
    assert any("检测到假在线" in text for text in delivered)
    assert "123456789" not in delivered[-1]
    fake_client.uin = "999888777"

    # 用户扫码恢复在线 -> 立刻通知已恢复并重置故障
    await patched_handlers.check_once()
    assert patched_handlers.incident.active is False
    assert "QQ 999888777 已恢复在线" in delivered[-1]


@pytest.mark.asyncio
async def test_check_once_does_not_loop_restart_if_still_zombie_after_auto_restart(
    monkeypatch: pytest.MonkeyPatch,
    patched_handlers: Any,
) -> None:
    from time import monotonic

    from nonebot_plugin_alconna import Target, UniMessage

    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatTimeoutError

    fake_client = _FakeClient(
        [LoginStatus(online=True, offline=False, login_phase="ready")],
        debug_responses={
            "get_stranger_info": NapCatTimeoutError("timeout"),
            "get_clientkey": {"clientkey": ""},
        },
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)
    await patched_handlers.target_store.save(Target(id="999999", private=True))

    delivered: list[str] = []

    async def _fake_send(self: UniMessage[Any], *, target: Target) -> None:
        delivered.append(str(self))

    monkeypatch.setattr(UniMessage, "send", _fake_send)

    # 两轮确认假在线 -> 自动重启 1 次，重启后仍在线但验活仍 suspect
    await patched_handlers.check_once()
    await patched_handlers.check_once()
    assert fake_client.restart_calls == 1
    assert patched_handlers.incident.active is True
    assert patched_handlers.incident.zombie is True
    assert patched_handlers.incident.restart_attempted is True
    assert any("自动重启后仍疑似假在线" in text for text in delivered)

    # 即使之后再次到达复查周期且仍然 suspect，也绝不循环重启第二次
    monkeypatch.setattr(patched_handlers, "last_probe_at", None)
    await patched_handlers.check_once()
    assert fake_client.restart_calls == 1
    assert patched_handlers.incident.active is True

    # 收到新真实消息后自动确认恢复并重置故障
    monkeypatch.setattr(patched_handlers, "last_activity_at", monotonic() + 1.0)
    await patched_handlers.check_once()
    assert patched_handlers.incident.active is False
    assert any("已恢复在线" in text for text in delivered)


@pytest.mark.asyncio
async def test_check_once_does_not_carry_probe_failures_across_accounts(
    monkeypatch: pytest.MonkeyPatch, patched_handlers: Any
) -> None:
    from nonebot_plugin_ncqrcode.client import LoginStatus, NapCatTimeoutError

    fake_client = _FakeClient(
        [LoginStatus(online=True, offline=False)],
        debug_responses={
            "get_stranger_info": NapCatTimeoutError("timeout"),
            "get_clientkey": {"clientkey": ""},
        },
    )
    monkeypatch.setattr(patched_handlers, "client", fake_client)

    await patched_handlers.check_once()
    fake_client.uin = None
    await patched_handlers.check_once()
    assert fake_client.probed_accounts == ["123456789"]

    fake_client.uin = "999888777"
    await patched_handlers.check_once()
    assert fake_client.probed_accounts == ["123456789", "999888777"]
    assert fake_client.restart_calls == 0
    assert patched_handlers.incident.probe_failures == 1


@pytest.mark.asyncio
async def test_track_bot_activity_ignores_heartbeat_and_records_real_message(
    app: App,
    patched_handlers: Any,
) -> None:
    from nonebot.adapters.onebot.v11 import HeartbeatMetaEvent
    from nonebot.adapters.onebot.v11.event import Status

    patched_handlers.tracked_uin = "123456789"

    async with app.test_api() as ctx:
        adapter = nonebot.get_adapter(OnebotV11Adapter)
        monitored_bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="123456789")
        other_bot = ctx.create_bot(base=Bot, adapter=adapter, self_id="987654321")

        heartbeat = HeartbeatMetaEvent(
            time=1_700_000_000,
            self_id=123456789,
            post_type="meta_event",
            meta_event_type="heartbeat",
            status=Status(online=True, good=True),
            interval=30000,
        )
        await patched_handlers.track_bot_activity(monitored_bot, heartbeat)
        assert patched_handlers.last_activity_at is None

        other_msg = _make_private_event("hi", self_id=987654321)
        await patched_handlers.track_bot_activity(other_bot, other_msg)
        assert patched_handlers.last_activity_at is None

        monitored_msg = _make_private_event("hi", self_id=123456789)
        await patched_handlers.track_bot_activity(monitored_bot, monitored_msg)
        assert patched_handlers.last_activity_at is not None
