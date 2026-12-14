from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from nonebot import logger

from .client import (
    NapCatActionError,
    NapCatClient,
    NapCatError,
    NapCatTimeoutError,
    NapCatUnsupportedError,
)

PROFILE_PROBE_TIMEOUT = 15.0
CLIENTKEY_PROBE_TIMEOUT = 10.0

ProbeVerdict = Literal["healthy", "suspect", "inconclusive"]


@dataclass(frozen=True, slots=True)
class ProbeResult:
    verdict: ProbeVerdict
    reason: str = ""


async def probe_liveness(client: NapCatClient, account_id: str) -> ProbeResult:
    """对显示在线的 NapCat 会话执行双探针三态验活。

    先通过 ``get_stranger_info(no_cache=True)`` 探测 NTQQ 服务端资料链路；
    仅在主探针超时或返回业务错误时，才补调 ``get_clientkey`` 做交叉确认，
    正常在线状态下不会调用票据接口，也不会在日志中记录票据内容。
    """
    primary_reason: str
    try:
        profile = await client.debug_call(
            "get_stranger_info",
            {"user_id": account_id, "no_cache": True},
            request_timeout=PROFILE_PROBE_TIMEOUT,
        )
    except NapCatActionError:
        primary_reason = "资料查询失败"
    except NapCatTimeoutError:
        primary_reason = "资料查询超时"
    except NapCatUnsupportedError as exc:
        logger.debug(f"NapCat 不支持会话探活接口，跳过假在线判定: {exc!r}")
        return ProbeResult("inconclusive", "当前 NapCat 版本不支持探活接口")
    except NapCatError as exc:
        logger.debug(f"主探针通信异常，暂不判定假在线: {exc!r}")
        return ProbeResult("inconclusive", "WebUI 通信异常")
    else:
        if isinstance(profile, dict) and str(profile.get("user_id")) == account_id:
            return ProbeResult("healthy")
        logger.warning("主探针返回资料结构与监控账号不匹配，暂不判定假在线")
        return ProbeResult("inconclusive", "资料返回格式异常")

    # 仅主探针报 NTQQ 失败或超时后，再调用 get_clientkey 交叉验证
    try:
        ticket = await client.debug_call(
            "get_clientkey",
            {},
            request_timeout=CLIENTKEY_PROBE_TIMEOUT,
        )
    except NapCatActionError:
        return ProbeResult("suspect", f"{primary_reason}且登录票据获取失败")
    except NapCatUnsupportedError as exc:
        logger.debug(f"NapCat 不支持 ClientKey 探针，无法确认假在线: {exc!r}")
        return ProbeResult("inconclusive", "当前 NapCat 版本不支持票据探针")
    except NapCatError as exc:
        # 共享链路同时超时或断开时归入 inconclusive，避免把 WebUI/网络卡顿误判为假在线
        logger.debug(f"ClientKey 探针通信异常，归入无法判定: {exc!r}")
        return ProbeResult("inconclusive", "探活链路超时或异常")

    if not isinstance(ticket, dict) or "clientkey" not in ticket:
        return ProbeResult("inconclusive", "登录票据返回格式异常")

    raw_key = ticket.get("clientkey")
    if isinstance(raw_key, str) and raw_key.strip():
        logger.warning(f"QQ {account_id} {primary_reason}，但登录票据有效，暂判定在线")
        return ProbeResult("healthy", "登录票据有效")
    if raw_key is None or (isinstance(raw_key, str) and not raw_key.strip()):
        return ProbeResult("suspect", f"{primary_reason}且登录票据为空")
    return ProbeResult("inconclusive", "登录票据字段类型异常")
