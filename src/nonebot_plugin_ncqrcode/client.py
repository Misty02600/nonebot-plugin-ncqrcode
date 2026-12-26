from __future__ import annotations

import hashlib
from dataclasses import dataclass
from time import monotonic
from typing import Any

import httpx


class NapCatError(RuntimeError):
    pass


class NapCatTransportError(NapCatError):
    """NapCat WebUI 通信或重启过渡期内的临时错误。"""


class NapCatTimeoutError(NapCatTransportError):
    """NapCat WebUI 请求超时。"""


class NapCatUnsupportedError(NapCatError):
    """当前 NapCat 版本不支持目标 WebUI 或 Debug 接口。"""


class NapCatActionError(NapCatError):
    """NapCat Debug 接口返回的内层 OneBot 业务失败。"""


class _Unauthorized(NapCatError):
    pass


class _InvalidResponse(NapCatTransportError):
    pass


@dataclass(frozen=True, slots=True)
class LoginStatus:
    online: bool
    offline: bool
    qrcode: str | None = None
    login_phase: str | None = None
    login_error: str | None = None
    qr_login_accepted: bool = False


@dataclass(frozen=True, slots=True)
class RefreshResult:
    qrcode: str | None = None
    restarting: bool = False


class NapCatClient:
    def __init__(self, base_url: str, token: str) -> None:
        self._token = token
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=10)
        self._credential: str | None = None
        self._credential_expires_at = 0.0

    async def close(self) -> None:
        await self._client.aclose()

    async def status(self) -> LoginStatus:
        data = await self._post("/api/QQLogin/CheckLoginStatus")
        if not isinstance(data, dict):
            raise NapCatError("CheckLoginStatus 返回了无效数据")
        is_login = bool(data.get("isLogin"))
        is_offline = bool(data.get("isOffline"))
        return LoginStatus(
            online=is_login and not is_offline,
            offline=is_offline,
            qrcode=_optional_text(data.get("qrcodeurl")),
            login_phase=_optional_text(data.get("loginPhase")),
            login_error=_optional_text(data.get("loginError")),
            qr_login_accepted=bool(data.get("qrLoginAccepted")),
        )

    async def refresh_qrcode(self) -> RefreshResult:
        # NapCat 内部刷新最多等待 10 秒，放宽超时且避免非幂等重放
        data = await self._post(
            "/api/QQLogin/RefreshQRcode",
            retry_transport=False,
            request_timeout=15.0,
        )
        if not isinstance(data, dict):
            return RefreshResult()
        return RefreshResult(
            qrcode=_optional_text(data.get("qrcodeurl")),
            restarting=bool(data.get("restarting")),
        )

    async def qrcode(self) -> str:
        data = await self._post("/api/QQLogin/GetQQLoginQrcode")
        if not isinstance(data, dict) or not data.get("qrcode"):
            raise NapCatError("NapCat 未返回二维码")
        return str(data["qrcode"])

    async def restart(self) -> None:
        await self._post(
            "/api/QQLogin/RestartNapCat",
            allow_disconnect=True,
            retry_transport=False,
        )

    async def login_uin(self) -> str | None:
        """读取 NapCat WebUI 当前登录的 QQ 号，未登录或无数据时返回 None。"""
        data = await self._post("/api/QQLogin/GetQQLoginInfo")
        if not isinstance(data, dict) or data.get("online") is False:
            return None
        uin = str(data.get("uin", "")).strip()
        return uin if uin.isdecimal() and uin != "0" else None

    async def debug_call(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        request_timeout: float = 15.0,
    ) -> Any:
        """通过 NapCat WebUI Debug 接口执行 OneBot 动作并解包内层响应。"""
        data = await self._post(
            "/api/Debug/call",
            payload={"action": action, "params": params or {}},
            retry_transport=False,
            request_timeout=request_timeout,
        )
        if not isinstance(data, dict):
            raise _InvalidResponse("NapCat Debug API 返回格式无效")
        if data.get("status") == "ok" and data.get("retcode") == 0:
            return data.get("data")
        message = str(data.get("message") or data.get("wording") or "")
        if "不支持" in message:
            raise NapCatUnsupportedError(message)
        raise NapCatActionError(
            message or f"NapCat OneBot API 错误: {data.get('retcode')}"
        )

    async def _post(
        self,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        allow_disconnect: bool = False,
        retry_transport: bool = True,
        request_timeout: float | None = None,
    ) -> Any:
        request_attempts = 1 if (allow_disconnect or not retry_transport) else 2
        effective_timeout = (
            httpx.USE_CLIENT_DEFAULT if request_timeout is None else request_timeout
        )
        for auth_attempt in range(2):
            credential = await self._login(force=auth_attempt > 0)
            for request_attempt in range(request_attempts):
                headers = {"Authorization": f"Bearer {credential}"}
                if request_attempt:
                    headers["Connection"] = "close"
                try:
                    response = await self._client.post(
                        path,
                        json=payload,
                        headers=headers,
                        timeout=effective_timeout,
                    )
                except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
                    if allow_disconnect:
                        return None
                    if request_attempt + 1 < request_attempts:
                        continue
                    raise NapCatTransportError(f"NapCat WebUI 请求失败: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise NapCatTimeoutError(f"NapCat WebUI 请求超时: {exc}") from exc
                except httpx.HTTPError as exc:
                    raise NapCatTransportError(f"NapCat WebUI 请求失败: {exc}") from exc

                try:
                    return _decode(response)
                except _Unauthorized:
                    self._credential = None
                    if auth_attempt:
                        raise
                    break
                except _InvalidResponse:
                    if request_attempt + 1 >= request_attempts:
                        raise
        raise _Unauthorized("NapCat WebUI 鉴权失败")

    async def _login(self, *, force: bool = False) -> str:
        if not force and self._credential and monotonic() < self._credential_expires_at:
            return self._credential

        digest = hashlib.sha256(f"{self._token}.napcat".encode()).hexdigest()
        for attempt in range(2):
            try:
                response = await self._client.post(
                    "/api/auth/login",
                    json={"hash": digest},
                    headers={"Connection": "close"},
                )
            except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
                if attempt:
                    raise NapCatTransportError(f"无法连接 NapCat WebUI: {exc}") from exc
                continue
            except httpx.HTTPError as exc:
                raise NapCatTransportError(f"无法连接 NapCat WebUI: {exc}") from exc
            try:
                data = _decode(response)
            except _InvalidResponse:
                if attempt:
                    raise
                continue
            break
        else:
            raise NapCatTransportError("无法连接 NapCat WebUI")
        if not isinstance(data, dict) or not data.get("Credential"):
            raise _Unauthorized("NapCat WebUI 未返回 Credential")
        self._credential = str(data["Credential"])
        self._credential_expires_at = monotonic() + 3300
        return self._credential


def _decode(response: httpx.Response) -> Any:
    if response.status_code == 401:
        raise _Unauthorized("Unauthorized")
    if response.status_code == 404:
        raise NapCatUnsupportedError(
            f"NapCat WebUI 不支持该接口（{_response_summary(response)}）"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise _InvalidResponse(
            f"NapCat WebUI 返回非 JSON 数据（{_response_summary(response)}）"
        ) from exc
    if not isinstance(payload, dict):
        raise _InvalidResponse(
            f"NapCat WebUI 返回格式无效（{_response_summary(response)}）"
        )
    message = str(payload.get("message") or payload.get("wording") or "")
    if response.is_error or payload.get("code") != 0:
        if message.casefold() == "unauthorized":
            raise _Unauthorized(message)
        error_text = message or f"NapCat WebUI API 错误: {payload.get('code')}"
        if response.status_code in {502, 503, 504}:
            raise NapCatTransportError(error_text)
        raise NapCatError(error_text)
    return payload.get("data")


def _response_summary(response: httpx.Response) -> str:
    content_type = response.headers.get("Content-Type", "未知 Content-Type")
    return f"HTTP {response.status_code}, {content_type}"


def _optional_text(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)
