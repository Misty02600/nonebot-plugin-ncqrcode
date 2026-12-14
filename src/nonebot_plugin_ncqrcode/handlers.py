from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import Literal

from nonebot import get_driver, get_plugin_config, logger
from nonebot.adapters import Bot, Event
from nonebot.message import event_preprocessor
from nonebot.permission import SUPERUSER
from nonebot_plugin_alconna import (
    Alconna,
    Args,
    Image,
    Match,
    Text,
    UniMessage,
    on_alconna,
)
from nonebot_plugin_localstore import get_plugin_data_file
from nonebot_plugin_uninfo import Uninfo
from nonebot_plugin_uninfo.target import to_target

from .client import LoginStatus, NapCatClient, NapCatError, NapCatTransportError
from .config import Config
from .liveness import probe_liveness
from .qr import encode_qr_png
from .store import TargetStore

CHECK_INTERVAL = 30.0
FAILURE_THRESHOLD = 2
QR_REFRESH_INTERVAL = 110.0
AUTO_REFRESH_ATTEMPTS = 3
RESTART_GRACE = 15.0
RECOVERY_TIMEOUT = 60.0
QR_WAIT_TIMEOUT = 15.0
POLL_INTERVAL = 2.0
QR_POLL_INTERVAL = 1.0
LIVENESS_CHECK_INTERVAL = 300.0

USAGE_TEXT = "用法：/nc subscribe | unsubscribe | qrcode | restart"
RecoveryOutcome = Literal["online", "qrcode", "pending", "failed"]


class _QRCodeNotReadyError(NapCatError):
    pass


class _StaleQRCodeError(_QRCodeNotReadyError):
    pass


@dataclass(slots=True)
class _Incident:
    active: bool = False
    failures: int = 0
    failure_kind: Literal["webui", "offline"] | None = None
    probe_failures: int = 0
    zombie: bool = False
    restart_attempted: bool = False
    last_qr_attempt: float | None = None
    last_qr: str | None = None
    qr_count: int = 0

    def record_failure(self, kind: Literal["webui", "offline"]) -> int:
        """按故障类型累加连续失败次数，类型切换时重新计数。"""
        if self.failure_kind != kind:
            self.failure_kind = kind
            self.failures = 0
        self.failures += 1
        return self.failures

    def reset(self) -> None:
        self.active = False
        self.failures = 0
        self.failure_kind = None
        self.probe_failures = 0
        self.zombie = False
        self.restart_attempted = False
        self.last_qr_attempt = None
        self.last_qr = None
        self.qr_count = 0


@dataclass(frozen=True, slots=True)
class _RecoveryResult:
    outcome: RecoveryOutcome
    status: LoginStatus | None = None
    restarted: bool = False
    observed_transition: bool = False
    qrcode: str | None = None
    message: str | None = None


config = get_plugin_config(Config)
target_store = TargetStore(get_plugin_data_file("target.json"))
incident = _Incident()
operation_lock = asyncio.Lock()
monitor_task: asyncio.Task[None] | None = None
monitor_started_at = monotonic()
last_activity_at: float | None = None
last_probe_at: float | None = None
account_verified = False
account_mismatch_notified = False

if config.configured:
    assert config.ncqrcode_base_url is not None
    assert config.ncqrcode_token is not None
    assert config.ncqrcode_account_id is not None
    client: NapCatClient | None = NapCatClient(
        str(config.ncqrcode_base_url),
        config.ncqrcode_token.get_secret_value(),
    )
    account_id = config.ncqrcode_account_id
else:
    client = None
    account_id = None


nc_command = on_alconna(
    Alconna("nc", Args["action?", str]),
    permission=SUPERUSER,
    use_cmd_start=True,
    block=True,
)


@event_preprocessor
async def track_bot_activity(bot: Bot, event: Event) -> None:
    """记录被监控 QQ 最近一次收到非心跳事件的时间，用于跳过空闲探活。"""
    global last_activity_at
    if account_id is None or bot.self_id != account_id or bot.type != "OneBot V11":
        return
    if event.get_type() in {"message", "notice", "request"}:
        last_activity_at = monotonic()


@nc_command.handle()
async def handle_nc_command(bot: Bot, session: Uninfo, action: Match[str]) -> None:
    command = action.result.casefold() if action.available else "help"
    try:
        if command == "subscribe":
            message = await _subscribe(bot, session)
        elif command == "unsubscribe":
            removed = await target_store.clear()
            message = UniMessage("已取消订阅" if removed else "当前没有订阅")
        elif command in {"qrcode", "qr"}:
            message = await _manual_qrcode(bot, session)
        elif command == "restart":
            message = await _manual_restart(bot, session)
        else:
            message = UniMessage(USAGE_TEXT)
    except (NapCatError, OSError, TypeError, ValueError) as exc:
        message = UniMessage(str(exc))
    await message.finish()


async def _subscribe(bot: Bot, session: Uninfo) -> UniMessage:
    _require_client()
    target = to_target(session)
    if bot.self_id == account_id or target.self_id == account_id:
        return UniMessage("不能使用被监控的 QQ 账号接收离线通知")
    await target_store.save(target)
    return UniMessage("订阅成功；后续通知将发送到当前会话")


async def _manual_qrcode(bot: Bot, session: Uninfo) -> UniMessage:
    global last_probe_at
    current_client = _require_client()
    assert account_id is not None
    if operation_lock.locked():
        return UniMessage("当前正在执行 NapCat 恢复或重启操作，请稍候")
    async with operation_lock:
        status = await current_client.status()
        if status.online:
            mismatched = await _mismatched_uin(current_client)
            if mismatched is not None:
                return UniMessage(
                    f"NapCat 当前登录账号为 {mismatched}，与配置的 {account_id} 不一致"
                )
            probe_started_at = monotonic()
            last_probe_at = probe_started_at
            probe = await probe_liveness(current_client, account_id)
            if (
                last_activity_at is not None and last_activity_at > probe_started_at
            ) or probe.verdict == "healthy":
                incident.probe_failures = 0
                if incident.active:
                    incident.reset()
                return UniMessage(f"QQ {account_id} 当前在线，无需扫码")
            if probe.verdict == "inconclusive":
                return UniMessage(
                    f"QQ {account_id} WebUI 显示在线，但暂无法验活（{probe.reason}）；"
                    "如确认失联可执行 /nc restart"
                )

            incident.probe_failures += 1
            if incident.probe_failures < FAILURE_THRESHOLD:
                return UniMessage(
                    f"QQ {account_id} WebUI 显示在线，但会话验活异常（{probe.reason}），"
                    "疑似假在线；可再次执行 /nc qrcode 复核重启，或直接执行 /nc restart 强制重启"
                )
            if bot.self_id == account_id or to_target(session).self_id == account_id:
                return UniMessage(
                    "不能通过被监控的 QQ 账号执行重启，请使用其他监控 Bot"
                )
            incident.active = True
            incident.zombie = True
            incident.failures = max(incident.failures, FAILURE_THRESHOLD)
            result = await _restart_and_recover(status.qrcode)
            return _format_manual_result(result, failure_prefix="重启 NapCat 失败")

        incident.active = True
        incident.zombie = False
        incident.failures = max(incident.failures, FAILURE_THRESHOLD)
        result = await _recover(status, explicit=True)
        return _format_manual_result(result, failure_prefix="获取二维码失败")


async def _manual_restart(bot: Bot, session: Uninfo) -> UniMessage:
    """无视在线状态强制重启 NapCat，并返回恢复在线结果或新的登录二维码。"""
    current_client = _require_client()
    if bot.self_id == account_id or to_target(session).self_id == account_id:
        return UniMessage("不能通过被监控的 QQ 账号执行重启，请使用其他监控 Bot")
    if operation_lock.locked():
        return UniMessage("当前正在执行 NapCat 恢复或重启操作，请稍候")

    async with operation_lock:
        previous_qr: str | None = None
        try:
            current_status = await current_client.status()
            previous_qr = current_status.qrcode
            if current_status.online:
                mismatched = await _mismatched_uin(current_client)
                if mismatched is not None:
                    return UniMessage(
                        f"NapCat 当前登录账号为 {mismatched}，"
                        f"与配置的 {account_id} 不一致，已中止重启"
                    )
        except NapCatError as exc:
            logger.warning(f"重启前读取 NapCat 状态失败，继续执行强制重启: {exc!r}")

        incident.active = True
        incident.failures = max(incident.failures, FAILURE_THRESHOLD)
        result = await _restart_and_recover(previous_qr)
        return _format_manual_result(result, failure_prefix="重启 NapCat 失败")


def _format_manual_result(
    result: _RecoveryResult, *, failure_prefix: str
) -> UniMessage:
    """按互斥恢复结果组装手动命令回复，并同步更新故障状态。"""
    if result.outcome == "online":
        incident.reset()
        if result.restarted and not result.observed_transition:
            return UniMessage(f"已发送 NapCat 重启请求，QQ {account_id} 当前在线")
        if result.restarted:
            return UniMessage(f"QQ {account_id} 已重启 NapCat，当前已恢复在线")
        return UniMessage(f"QQ {account_id} 已恢复在线")

    if result.outcome == "pending":
        detail = result.message or "正在等待登录完成，请稍候"
        return UniMessage(f"QQ {account_id} {detail}")

    if result.outcome == "failed":
        detail = result.message or "未知错误"
        return UniMessage(f"QQ {account_id} {failure_prefix}：{detail}")

    if not result.qrcode:
        return UniMessage(f"QQ {account_id} 尚未生成二维码")

    incident.zombie = False
    incident.last_qr = result.qrcode
    incident.last_qr_attempt = monotonic()
    action = "已重启 NapCat，并生成" if result.restarted else "已生成"
    return UniMessage(
        [
            Text(f"QQ {account_id} {action}新的登录二维码："),
            Image(raw=encode_qr_png(result.qrcode), name="napcat-login.png"),
        ]
    )


async def _monitor() -> None:
    while True:
        try:
            await check_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Napcat QRCode 监控失败")
        await asyncio.sleep(CHECK_INTERVAL)


async def check_once() -> None:
    global account_verified
    current_client = _require_client()
    async with operation_lock:
        try:
            status = await current_client.status()
        except NapCatError as exc:
            failures = incident.record_failure("webui")
            if not incident.active and failures >= FAILURE_THRESHOLD:
                incident.active = True
                await _notify_text(f"{_prefix()} WebUI 无法访问：{exc}")
            return

        if status.online:
            await _handle_online_status(current_client, status)
            return

        account_verified = False
        incident.probe_failures = 0
        incident.zombie = False

        # 用户已扫码待确认或 NapCat 自行重启中，避免后台刷新/二次重启打断流程
        if _is_qr_scanned(status) or _is_reconnecting(status):
            return

        failures = incident.record_failure("offline")
        if not incident.active:
            if failures < FAILURE_THRESHOLD:
                return
            incident.active = True
            await _notify_text(f"{_prefix()} 已离线，正在获取登录二维码")

        now = monotonic()
        if incident.qr_count >= config.ncqrcode_max_qr_notifications:
            return
        if (
            incident.last_qr_attempt is not None
            and now - incident.last_qr_attempt < QR_REFRESH_INTERVAL
        ):
            return

        incident.last_qr_attempt = now
        result = await _recover(status, explicit=False)
        if result.outcome == "online":
            await _notify_text(f"{_prefix()} 已恢复在线")
            incident.reset()
        elif result.outcome == "pending":
            return
        elif result.outcome == "failed":
            detail = result.message or "未知错误"
            await _notify_text(f"{_prefix()} 获取二维码失败：{detail}")
        elif result.qrcode and result.qrcode != incident.last_qr:
            if await _notify_qrcode(result.qrcode):
                incident.last_qr = result.qrcode
                incident.qr_count += 1


async def _handle_online_status(
    current_client: NapCatClient,
    status: LoginStatus,
) -> None:
    """处理 WebUI 报告在线的分支：核对账号、空闲探活并在确认假在线后自动重启。"""
    global account_verified, account_mismatch_notified, last_probe_at
    assert account_id is not None

    incident.failures = 0
    incident.failure_kind = None

    if not account_verified:
        mismatched = await _mismatched_uin(current_client)
        if mismatched is not None:
            if not account_mismatch_notified:
                account_mismatch_notified = True
                await _notify_text(
                    f"{_prefix()} 检测到 NapCat 当前登录账号为 {mismatched}，"
                    "与配置不一致，已暂停自动恢复"
                )
            return
        account_verified = True
        account_mismatch_notified = False

    if incident.active and not incident.zombie:
        await _notify_text(f"{_prefix()} 已恢复在线")
        incident.reset()
        return

    if last_activity_at is not None and (
        last_probe_at is None or last_activity_at > last_probe_at
    ):
        incident.probe_failures = 0
        if incident.active and incident.zombie:
            await _notify_text(f"{_prefix()} 已恢复在线")
            incident.reset()
            return

    now = monotonic()
    idle_since = (
        monitor_started_at
        if last_activity_at is None
        else max(last_activity_at, monitor_started_at)
    )
    need_fast_confirm = not incident.active and incident.probe_failures > 0
    need_idle_probe = (
        not incident.active
        and now - idle_since >= LIVENESS_CHECK_INTERVAL
        and (last_probe_at is None or now - last_probe_at >= LIVENESS_CHECK_INTERVAL)
    )
    need_zombie_recheck = (
        incident.active
        and incident.zombie
        and (last_probe_at is None or now - last_probe_at >= LIVENESS_CHECK_INTERVAL)
    )
    if not (need_fast_confirm or need_idle_probe or need_zombie_recheck):
        return

    probe_started_at = monotonic()
    last_probe_at = probe_started_at
    probe = await probe_liveness(current_client, account_id)

    # 探活期间收到真实事件，丢弃可能过期的异常结果
    if last_activity_at is not None and last_activity_at > probe_started_at:
        incident.probe_failures = 0
        if incident.active and incident.zombie:
            await _notify_text(f"{_prefix()} 已恢复在线")
            incident.reset()
        return

    if probe.verdict == "healthy":
        incident.probe_failures = 0
        if incident.active:
            await _notify_text(f"{_prefix()} 已恢复在线")
            incident.reset()
        return

    if probe.verdict == "inconclusive":
        return

    incident.probe_failures += 1
    if not incident.active:
        if incident.probe_failures < FAILURE_THRESHOLD:
            return
        # 触发自动重启前再次核对当前登录 QQ 号
        mismatched = await _mismatched_uin(current_client)
        if mismatched is not None:
            account_verified = False
            if not account_mismatch_notified:
                account_mismatch_notified = True
                await _notify_text(
                    f"{_prefix()} 检测到 NapCat 当前登录账号为 {mismatched}，"
                    "与配置不一致，已暂停自动恢复"
                )
            return
        incident.active = True
        incident.zombie = True
        await _notify_text(
            f"{_prefix()} 检测到假在线（{probe.reason}），正在自动重启 NapCat"
        )

    if incident.restart_attempted:
        return

    result = await _restart_and_recover(status.qrcode)
    if result.outcome == "online":
        post_probe_started_at = monotonic()
        last_probe_at = post_probe_started_at
        post_probe = await probe_liveness(current_client, account_id)
        if (
            last_activity_at is not None and last_activity_at > post_probe_started_at
        ) or post_probe.verdict == "healthy":
            await _notify_text(f"{_prefix()} 已恢复在线")
            incident.reset()
        elif post_probe.verdict == "suspect":
            await _notify_text(
                f"{_prefix()} 自动重启后仍疑似假在线（{post_probe.reason}），"
                "请排查或手动执行 /nc restart"
            )
    elif result.outcome == "pending":
        return
    elif result.outcome == "failed":
        detail = result.message or "未知错误"
        await _notify_text(f"{_prefix()} 假在线自动重启失败：{detail}")
    elif result.outcome == "qrcode":
        incident.zombie = False
        incident.last_qr_attempt = monotonic()
        if (
            result.qrcode
            and result.qrcode != incident.last_qr
            and await _notify_qrcode(result.qrcode)
        ):
            incident.last_qr = result.qrcode
            incident.qr_count += 1


async def _mismatched_uin(current_client: NapCatClient) -> str | None:
    """核对 NapCat 当前登录 QQ 与配置是否一致，明确不一致时返回实际登录 QQ 号。"""
    try:
        actual_uin = await current_client.login_uin()
    except NapCatError as exc:
        logger.debug(f"核对 NapCat 当前登录账号跳过: {exc!r}")
        return None
    if actual_uin and actual_uin != account_id:
        return actual_uin
    return None


async def _recover(status: LoginStatus, *, explicit: bool) -> _RecoveryResult:
    """根据当前登录状态执行刷码或重启恢复，返回显式互斥结果。"""
    previous_qr = status.qrcode
    try:
        if _is_qr_scanned(status):
            return _RecoveryResult(
                "pending",
                status=status,
                message="二维码已扫描，正在等待手机端确认登录",
            )
        if _is_reconnecting(status):
            if not explicit:
                return _RecoveryResult(
                    "pending",
                    status=status,
                    message="NapCat 正在自行重连或重启中",
                )
            return await _wait_for_login_or_qrcode(
                previous_qr,
                wait_seconds=RECOVERY_TIMEOUT,
                tolerate_transport_errors=True,
                poll_interval=POLL_INTERVAL,
            )

        if status.offline and (explicit or not incident.restart_attempted):
            return await _restart_and_recover(previous_qr)

        try:
            return await _refresh_qrcode(
                previous_qr,
                attempts=1 if explicit else AUTO_REFRESH_ATTEMPTS,
            )
        except _StaleQRCodeError:
            if incident.restart_attempted and not explicit:
                raise
            return await _restart_and_recover(previous_qr)
    except (NapCatError, OSError, ValueError) as exc:
        return _RecoveryResult(
            "failed",
            status=status,
            message=str(exc),
        )


async def _restart_and_recover(previous_qr: str | None) -> _RecoveryResult:
    """触发 NapCat 重启，并在恢复窗口内等待自动上线或生成新二维码。"""
    global account_verified
    current_client = _require_client()
    incident.restart_attempted = True
    account_verified = False
    try:
        await current_client.restart()
        await asyncio.sleep(RESTART_GRACE)
        try:
            return await _wait_for_login_or_qrcode(
                previous_qr,
                wait_seconds=RECOVERY_TIMEOUT,
                tolerate_transport_errors=True,
                poll_interval=POLL_INTERVAL,
                restarted=True,
            )
        except _QRCodeNotReadyError:
            # 重启后已不再离线但尚未产出新码，补做一次显式刷码兜底
            return await _refresh_once(
                previous_qr,
                restarted=True,
                observed_transition=True,
            )
    except (NapCatError, OSError, ValueError) as exc:
        return _RecoveryResult("failed", restarted=True, message=str(exc))


async def _refresh_qrcode(previous: str | None, *, attempts: int) -> _RecoveryResult:
    last_error: _StaleQRCodeError | None = None
    for _ in range(attempts):
        try:
            return await _refresh_once(previous)
        except _StaleQRCodeError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


async def _refresh_once(
    previous: str | None,
    *,
    restarted: bool = False,
    observed_transition: bool = False,
) -> _RecoveryResult:
    """请求刷新一次二维码，并兼容刷新接口超时、自行重启及中途自动登录。"""
    current_client = _require_client()
    try:
        refreshed = await current_client.refresh_qrcode()
    except NapCatTransportError as exc:
        logger.warning(f"NapCat 刷新二维码请求超时或断连，回查登录状态: {exc!r}")
        return await _wait_for_login_or_qrcode(
            previous,
            wait_seconds=QR_WAIT_TIMEOUT,
            tolerate_transport_errors=False,
            poll_interval=QR_POLL_INTERVAL,
            restarted=restarted,
            observed_transition=observed_transition,
        )
    except NapCatError as exc:
        if "qq is logined" in str(exc).casefold():
            status = await current_client.status()
            if status.online:
                return _RecoveryResult(
                    "online",
                    status=status,
                    restarted=restarted,
                    observed_transition=observed_transition,
                )
        raise

    if refreshed.restarting:
        return await _wait_for_login_or_qrcode(
            previous,
            wait_seconds=RECOVERY_TIMEOUT,
            tolerate_transport_errors=True,
            poll_interval=POLL_INTERVAL,
            restarted=True,
            observed_transition=True,
        )
    if refreshed.qrcode and (previous is None or refreshed.qrcode != previous):
        return _RecoveryResult(
            "qrcode",
            restarted=restarted,
            observed_transition=observed_transition,
            qrcode=refreshed.qrcode,
        )
    return await _wait_for_login_or_qrcode(
        previous,
        wait_seconds=QR_WAIT_TIMEOUT,
        tolerate_transport_errors=False,
        poll_interval=QR_POLL_INTERVAL,
        restarted=restarted,
        observed_transition=observed_transition,
    )


async def _wait_for_login_or_qrcode(
    previous_qr: str | None,
    *,
    wait_seconds: float,
    tolerate_transport_errors: bool,
    poll_interval: float,
    restarted: bool = False,
    observed_transition: bool = False,
) -> _RecoveryResult:
    """统一基于 CheckLoginStatus 轮询等待上线、新二维码或登录过渡阶段。"""
    current_client = _require_client()
    deadline = monotonic() + wait_seconds
    last_status: LoginStatus | None = None
    last_transport_error: NapCatTransportError | None = None
    saw_old_qr = False
    empty_status_polls = 0

    while True:
        try:
            status = await current_client.status()
        except NapCatTransportError as exc:
            if not tolerate_transport_errors:
                raise
            observed_transition = True
            last_transport_error = exc
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            await asyncio.sleep(min(poll_interval, remaining))
            continue

        last_status = status
        if status.online:
            return _RecoveryResult(
                "online",
                status=status,
                restarted=restarted,
                observed_transition=observed_transition,
            )

        observed_transition = True
        if _is_qr_scanned(status):
            return _RecoveryResult(
                "pending",
                status=status,
                restarted=restarted,
                observed_transition=observed_transition,
                message="二维码已扫描，正在等待手机端确认登录",
            )

        if status.qrcode:
            if previous_qr is None or status.qrcode != previous_qr:
                return _RecoveryResult(
                    "qrcode",
                    status=status,
                    restarted=restarted,
                    observed_transition=observed_transition,
                    qrcode=status.qrcode,
                )
            saw_old_qr = True
        elif not status.offline and status.login_phase is None:
            # 兼容旧版 NapCat CheckLoginStatus 未回填 qrcodeurl 的情况
            empty_status_polls += 1
            if empty_status_polls >= 2:
                logged_in, fallback_qr = await _try_fetch_fallback_qrcode(
                    current_client
                )
                if logged_in:
                    latest = await current_client.status()
                    if latest.online:
                        return _RecoveryResult(
                            "online",
                            status=latest,
                            restarted=restarted,
                            observed_transition=observed_transition,
                        )
                elif fallback_qr:
                    if previous_qr is None or fallback_qr != previous_qr:
                        return _RecoveryResult(
                            "qrcode",
                            status=status,
                            restarted=restarted,
                            observed_transition=observed_transition,
                            qrcode=fallback_qr,
                        )
                    saw_old_qr = True

        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(poll_interval, remaining))

    if last_status is None:
        if last_transport_error is not None:
            raise last_transport_error
        raise NapCatError("等待 NapCat 恢复超时")
    if _is_reconnecting(last_status):
        return _RecoveryResult(
            "pending",
            status=last_status,
            restarted=restarted,
            observed_transition=observed_transition,
            message="NapCat 正在自行重连或重启中，请稍候",
        )
    if last_status.offline:
        if restarted:
            raise NapCatError("NapCat 重启后 QQ 仍处于离线状态")
        raise NapCatError("QQ 当前仍处于离线状态")
    if saw_old_qr:
        raise _StaleQRCodeError("NapCat 仍返回旧二维码")
    raise _QRCodeNotReadyError(f"NapCat 未在 {int(wait_seconds)} 秒内生成二维码")


async def _try_fetch_fallback_qrcode(
    current_client: NapCatClient,
) -> tuple[bool, str | None]:
    """旧版兜底读取 GetQQLoginQrcode，返回 `(是否已登录, 二维码内容)`。"""
    try:
        return False, await current_client.qrcode()
    except NapCatTransportError:
        return False, None
    except NapCatError as exc:
        text = str(exc).casefold()
        if "qq is logined" in text:
            return True, None
        if "qrcode get error" in text or "未返回二维码" in str(exc):
            return False, None
        raise


def _is_qr_scanned(status: LoginStatus) -> bool:
    return status.qr_login_accepted or status.login_phase == "qrcode_scanned"


def _is_reconnecting(status: LoginStatus) -> bool:
    return status.login_phase == "reconnecting"


async def _notify_text(text: str) -> bool:
    return await _notify(UniMessage(text))


async def _notify_qrcode(qrcode: str) -> bool:
    return await _notify(
        UniMessage(
            [
                Text(f"{_prefix()} 需要扫码登录："),
                Image(raw=encode_qr_png(qrcode), name="napcat-login.png"),
            ]
        )
    )


async def _notify(message: UniMessage) -> bool:
    try:
        target = await target_store.load()
        if target is None:
            logger.warning("Napcat QRCode 尚未设置通知目标")
            return False
        await message.send(target=target)
        return True
    except Exception:
        logger.exception("Napcat QRCode 通知发送失败")
        return False


def _require_client() -> NapCatClient:
    if client is None:
        raise ValueError("尚未配置 NapCat 地址、密钥和 QQ 号")
    return client


def _prefix() -> str:
    return f"[NapCat] QQ {account_id}"


driver = get_driver()


@driver.on_startup
async def start_monitoring() -> None:
    global monitor_task, monitor_started_at
    if client is None:
        logger.warning("Napcat QRCode 未配置，后台监控不会启动")
        return
    monitor_started_at = monotonic()
    if monitor_task is None or monitor_task.done():
        monitor_task = asyncio.create_task(_monitor(), name="ncqrcode")


@driver.on_shutdown
async def stop_monitoring() -> None:
    global monitor_task
    if monitor_task:
        monitor_task.cancel()
        await asyncio.gather(monitor_task, return_exceptions=True)
        monitor_task = None
    if client:
        await client.close()
