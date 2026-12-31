"""Microsoft OAuth device-code flow and Minecraft Services authentication."""

from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .constants import OAUTH_SCOPE
from .secure_store import SecureStoreError, TokenStore

MS_DEVICE_CODE_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
MS_TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
XBOX_AUTH_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTH_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
MC_LOGIN_URL = "https://api.minecraftservices.com/authentication/login_with_xbox"
MC_ENTITLEMENTS_URL = "https://api.minecraftservices.com/entitlements/mcstore"
MC_PROFILE_URL = "https://api.minecraftservices.com/minecraft/profile"
SESSION_JOIN_URL = "https://sessionserver.mojang.com/session/minecraft/join"

USER_AGENT = "MCSessionRelay/1.0 (personal Minecraft Java relay)"
_EXPIRY_SKEW_SECONDS = 300


class ApiError(Exception):
    def __init__(self, status: int, payload: dict[str, Any] | None = None, *, url: str = ""):
        self.status = status
        self.payload = payload or {}
        self.url = url
        self.code = str(self.payload.get("error") or self.payload.get("errorCode") or "")
        message = (
            self.payload.get("error_description")
            or self.payload.get("errorMessage")
            or self.payload.get("message")
            or self.payload.get("Message")
            or ""
        )
        self.description = str(message)
        super().__init__(f"HTTP {status} {self.code or ''} {self.description}".strip())


class NetworkError(Exception):
    pass


class HttpClient:
    """Small JSON/form HTTP client around urllib; injectable for tests."""

    def __init__(self, *, timeout: float = 25.0):
        self.timeout = timeout

    def _request(
        self,
        method: str,
        url: str,
        *,
        form: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        request_headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        data: bytes | None = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            url, data=data, headers=request_headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            raw = exc.read(128 * 1024)
            payload: dict[str, Any] = {}
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                payload = {"errorMessage": raw.decode("utf-8", errors="replace")[:500]}
            raise ApiError(exc.code, payload, url=url) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, OSError) as exc:
            raise NetworkError(f"{url}：{getattr(exc, 'reason', exc)}") from exc
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise NetworkError(f"{url} 返回了无法解析的响应") from exc
        if not isinstance(parsed, dict):
            raise NetworkError(f"{url} 返回了非对象 JSON")
        return parsed

    def post_form(self, url: str, form: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return self._request("POST", url, form=form, timeout=timeout)

    def post_json(
        self,
        url: str,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._request("POST", url, json_body=body, headers=headers, timeout=timeout)

    def get_json(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        return self._request("GET", url, headers=headers, timeout=timeout)


class AuthError(Exception):
    def __init__(
        self,
        message: str,
        *,
        requires_login: bool = False,
        clear_credentials: bool = False,
    ):
        super().__init__(message)
        self.requires_login = requires_login
        self.clear_credentials = clear_credentials


class AuthCancelled(AuthError):
    def __init__(self, message: str = "已取消 Microsoft 登录"):
        super().__init__(message, requires_login=False)


@dataclass(frozen=True)
class MinecraftProfile:
    id: str
    name: str


@dataclass
class AuthSession:
    profile: MinecraftProfile
    access_token: str = field(repr=False)
    expires_at: float
    client_id: str


@dataclass
class DeviceCode:
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    expires_in: int
    interval: float
    message: str


def _valid_client_id(client_id: str) -> str:
    normalized = str(client_id or "").strip().lower()
    try:
        if str(uuid.UUID(normalized)) != normalized:
            raise ValueError
    except ValueError as exc:
        raise AuthError("OAuth Client ID 格式无效，必须是标准 UUID") from exc
    return normalized


class AuthManager:
    """Owns the saved refresh token and short-lived Minecraft access tokens."""

    def __init__(
        self,
        store: TokenStore,
        http: HttpClient | None = None,
        *,
        logger: logging.Logger | None = None,
        sleep_func: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.store = store
        self.http = http or HttpClient()
        self.log = logger or logging.getLogger("mc_relay.auth")
        self._sleep = sleep_func
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._refresh_lock = threading.RLock()
        self._session: AuthSession | None = None
        self._force_refresh = False

    # ------------------------------------------------------------------
    # Saved-account helpers (never perform network I/O)
    # ------------------------------------------------------------------
    def _load_record_locked(self) -> dict[str, Any] | None:
        try:
            record = self.store.load()
        except SecureStoreError as exc:
            self.log.error("读取令牌存储失败：%s", exc)
            raise AuthError(
                f"令牌存储无法读取或解密，请重新登录 Microsoft 账号（{exc}）",
                requires_login=True,
            ) from exc
        if record is None:
            return None
        required = ("refresh_token", "mc_access_token", "mc_expires_at", "profile_id", "profile_name", "client_id")
        if any(not record.get(key) for key in required):
            raise AuthError("令牌存储内容不完整，请重新登录 Microsoft 账号", requires_login=True)
        return record

    def saved_account(self, client_id: str | None = None) -> MinecraftProfile | None:
        try:
            with self._lock:
                record = self.store.load()
                if record is None:
                    return None
                if client_id and record.get("client_id") != _valid_client_id(client_id):
                    return None
                profile_id = record.get("profile_id")
                profile_name = record.get("profile_name")
                if not isinstance(profile_id, str) or not isinstance(profile_name, str):
                    return None
                return MinecraftProfile(profile_id, profile_name)
        except (SecureStoreError, AuthError) as exc:
            self.log.warning("读取已保存账号失败：%s", exc)
            return None

    def has_saved_login(self) -> bool:
        try:
            return self.store.load() is not None
        except SecureStoreError as exc:
            self.log.warning("读取令牌存储失败：%s", exc)
            return False

    # ------------------------------------------------------------------
    # Device-code flow
    # ------------------------------------------------------------------
    def start_device_flow(self, client_id: str) -> DeviceCode:
        client_id = _valid_client_id(client_id)
        try:
            response = self.http.post_form(
                MS_DEVICE_CODE_URL,
                {"client_id": client_id, "scope": OAUTH_SCOPE},
            )
        except ApiError as exc:
            raise self._oauth_failure(exc, action="申请设备代码") from exc
        except NetworkError as exc:
            raise AuthError(f"无法连接 Microsoft 登录服务：{exc}") from exc
        try:
            device_code = str(response["device_code"])
            user_code = str(response["user_code"])
            verification_uri = str(response.get("verification_uri") or response.get("verification_url"))
            interval = float(response.get("interval") or 5)
            expires_in = int(response.get("expires_in") or 900)
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthError("Microsoft 设备代码响应缺少必要字段") from exc
        if not device_code or not user_code or not verification_uri:
            raise AuthError("Microsoft 设备代码响应内容为空")
        self.log.info("已获取 Microsoft 设备代码；等待用户在浏览器中完成授权")
        return DeviceCode(
            device_code=device_code,
            user_code=user_code,
            verification_uri=verification_uri,
            expires_in=max(30, expires_in),
            interval=max(0.0, interval),
            message=str(response.get("message") or ""),
        )

    def complete_device_login(
        self,
        device: DeviceCode,
        client_id: str,
        cancel_event: threading.Event | None = None,
    ) -> AuthSession:
        client_id = _valid_client_id(client_id)
        interval = max(0.0, float(device.interval))
        deadline = self._monotonic() + max(1, device.expires_in)
        while self._monotonic() < deadline:
            if cancel_event is not None:
                if cancel_event.wait(interval):
                    raise AuthCancelled()
            else:
                self._sleep(interval)
            try:
                tokens = self.http.post_form(
                    MS_TOKEN_URL,
                    {
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "client_id": client_id,
                        "device_code": device.device_code,
                    },
                )
            except ApiError as exc:
                if exc.code == "authorization_pending":
                    continue
                if exc.code == "slow_down":
                    interval += 5
                    continue
                raise self._oauth_failure(exc, action="轮询设备授权") from exc
            except NetworkError as exc:
                self.log.warning("轮询 Microsoft 授权状态时网络异常，将重试：%s", exc)
                continue
            access_token = str(tokens.get("access_token") or "")
            refresh_token = str(tokens.get("refresh_token") or "")
            if not access_token or not refresh_token:
                raise AuthError("Microsoft 令牌响应缺少 access_token 或 refresh_token")
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled()
            self.log.info("Microsoft 授权完成，正在验证 Xbox 与 Minecraft 账号所有权")
            return self._finish_login(
                access_token, refresh_token, client_id, cancel_event=cancel_event
            )
        raise AuthError("设备代码已过期，请重新开始 Microsoft 登录", requires_login=True)

    # ------------------------------------------------------------------
    # Token exchange chain
    # ------------------------------------------------------------------
    def _finish_login(
        self,
        ms_access_token: str,
        refresh_token: str,
        client_id: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> AuthSession:
        session = self._exchange_ms(ms_access_token, client_id)
        if cancel_event is not None and cancel_event.is_set():
            raise AuthCancelled()
        record = {
            "version": 1,
            "client_id": client_id,
            "refresh_token": refresh_token,
            "mc_access_token": session.access_token,
            "mc_expires_at": session.expires_at,
            "profile_id": session.profile.id,
            "profile_name": session.profile.name,
            "updated_at": self._clock(),
        }
        with self._refresh_lock:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled()
            try:
                self.store.save(record)
            except SecureStoreError as exc:
                self.log.error("无法安全保存令牌：%s", exc)
                raise AuthError(f"无法将令牌安全保存到本机（Windows DPAPI）：{exc}") from exc
            with self._lock:
                self._session = session
                self._force_refresh = False
        self.log.info(
            "Microsoft 正版认证成功：%s（%s），Minecraft 令牌有效期约 %d 秒",
            session.profile.name,
            session.profile.id,
            max(0, int(session.expires_at - self._clock())),
        )
        return session

    def _exchange_ms(self, ms_access_token: str, client_id: str) -> AuthSession:
        # 1. Xbox Live user authentication.
        try:
            xbl = self.http.post_json(
                XBOX_AUTH_URL,
                {
                    "Properties": {
                        "AuthMethod": "RPS",
                        "SiteName": "user.auth.xboxlive.com",
                        "RpsTicket": "d=" + ms_access_token,
                    },
                    "RelyingParty": "http://auth.xboxlive.com",
                    "TokenType": "JWT",
                },
            )
        except ApiError as exc:
            raise AuthError(
                f"Xbox Live 认证失败（HTTP {exc.status}）：{exc.description or '请稍后重试'}"
            ) from exc
        except NetworkError as exc:
            raise AuthError(f"无法连接 Xbox Live：{exc}") from exc
        xbl_token = str(xbl.get("Token") or "")
        try:
            uhs = str(xbl["DisplayClaims"]["xui"][0]["uhs"])
        except (KeyError, IndexError, TypeError):
            uhs = ""
        if not xbl_token or not uhs:
            raise AuthError("Xbox Live 响应缺少令牌或用户哈希")

        # 2. XSTS token for Minecraft services.
        try:
            xsts = self.http.post_json(
                XSTS_AUTH_URL,
                {
                    "Properties": {"SandboxId": "RETAIL", "UserTokens": [xbl_token]},
                    "RelyingParty": "rp://api.minecraftservices.com/",
                    "TokenType": "JWT",
                },
            )
        except ApiError as exc:
            xerr = exc.payload.get("XErr")
            if xerr is not None:
                raise AuthError(self._xsts_error_message(xerr)) from exc
            raise AuthError(
                f"Xbox 安全令牌（XSTS）认证失败（HTTP {exc.status}）：{exc.description or '请稍后重试'}"
            ) from exc
        except NetworkError as exc:
            raise AuthError(f"无法连接 Xbox 安全令牌服务：{exc}") from exc
        xsts_token = str(xsts.get("Token") or "")
        if not xsts_token:
            raise AuthError("XSTS 响应缺少令牌")

        # 3. Minecraft Services login.
        try:
            minecraft = self.http.post_json(
                MC_LOGIN_URL,
                {"identityToken": f"XBL3.0 x={uhs};{xsts_token}"},
            )
        except ApiError as exc:
            text = (exc.description or "").lower()
            if exc.status == 403 and "invalid app registration" in text:
                raise AuthError(
                    "Minecraft Services 拒绝了当前 OAuth Client ID（Invalid app registration）。"
                    "请在设置中改用已获 Mojang 批准的 Client ID（参见 README）。",
                    requires_login=True,
                ) from exc
            raise AuthError(
                f"Minecraft Services 登录失败（HTTP {exc.status}）：{exc.description or '请稍后重试'}"
            ) from exc
        except NetworkError as exc:
            raise AuthError(f"无法连接 Minecraft Services：{exc}") from exc
        mc_access_token = str(minecraft.get("access_token") or "")
        if not mc_access_token:
            raise AuthError("Minecraft Services 响应缺少 access_token")
        try:
            expires_in = max(60, int(minecraft.get("expires_in") or 86400))
        except (TypeError, ValueError):
            expires_in = 86400

        # 4. Ownership is informational: Xbox Game Pass accounts may have a
        # profile while the mcstore entitlement list is empty.
        try:
            entitlements = self.http.get_json(
                MC_ENTITLEMENTS_URL,
                headers={"Authorization": "Bearer " + mc_access_token},
            )
            items = entitlements.get("items")
            self.log.debug("Minecraft 游戏所有权条目：%s", len(items) if isinstance(items, list) else "未知")
        except (ApiError, NetworkError) as exc:
            self.log.debug("读取游戏所有权信息失败（不影响档案验证）：%s", exc)

        # 5. Profile (also confirms the account can actually join a server).
        try:
            profile = self.http.get_json(
                MC_PROFILE_URL,
                headers={"Authorization": "Bearer " + mc_access_token},
            )
        except ApiError as exc:
            if exc.status == 404:
                raise AuthError(
                    "该 Microsoft 账号没有 Minecraft Java Edition 档案。"
                    "请确认已购买游戏并创建过角色（Xbox Game Pass 用户需先登录一次官方启动器）。",
                    requires_login=True,
                ) from exc
            raise AuthError(
                f"读取 Minecraft 档案失败（HTTP {exc.status}）：{exc.description or '请稍后重试'}"
            ) from exc
        except NetworkError as exc:
            raise AuthError(f"无法读取 Minecraft 档案：{exc}") from exc
        profile_id = str(profile.get("id") or "").replace("-", "").lower()
        profile_name = str(profile.get("name") or "")
        try:
            normalized_id = uuid.UUID(hex=profile_id).hex
        except ValueError as exc:
            raise AuthError("Minecraft 档案 ID 格式无效") from exc
        if not profile_name:
            raise AuthError("Minecraft 档案缺少角色名")
        return AuthSession(
            profile=MinecraftProfile(normalized_id, profile_name),
            access_token=mc_access_token,
            expires_at=self._clock() + expires_in,
            client_id=client_id,
        )

    def _refresh_ms(self, refresh_token: str, client_id: str) -> tuple[str, str]:
        try:
            tokens = self.http.post_form(
                MS_TOKEN_URL,
                {
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "scope": OAUTH_SCOPE,
                },
            )
        except ApiError as exc:
            if exc.code in {
                "invalid_grant",
                "interaction_required",
                "consent_required",
                "login_required",
            }:
                raise AuthError(
                    "Microsoft 登录已过期或刷新令牌已失效，请重新登录正版账号",
                    requires_login=True,
                    clear_credentials=True,
                ) from exc
            raise self._oauth_failure(exc, action="刷新 Microsoft 令牌") from exc
        except NetworkError as exc:
            raise AuthError(f"刷新 Microsoft 登录时网络错误：{exc}") from exc
        access_token = str(tokens.get("access_token") or "")
        new_refresh = str(tokens.get("refresh_token") or refresh_token)
        if not access_token:
            raise AuthError("刷新 Microsoft 令牌的响应缺少 access_token")
        if not new_refresh:
            raise AuthError("刷新 Microsoft 令牌的响应缺少 refresh_token")
        return access_token, new_refresh

    # ------------------------------------------------------------------
    # Session acquisition / invalidation / logout
    # ------------------------------------------------------------------
    def ensure_session(
        self,
        client_id: str,
        cancel_event: threading.Event | None = None,
    ) -> AuthSession:
        client_id = _valid_client_id(client_id)
        with self._refresh_lock:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled()
            now = self._clock()
            with self._lock:
                if (
                    self._session is not None
                    and not self._force_refresh
                    and self._session.client_id == client_id
                    and self._session.expires_at > now + _EXPIRY_SKEW_SECONDS
                ):
                    return self._session
                try:
                    record = self._load_record_locked()
                except AuthError:
                    raise
                if record is None:
                    raise AuthError("尚未登录 Microsoft 正版账号，请先完成登录", requires_login=True)
                if record.get("client_id") != client_id:
                    raise AuthError(
                        "OAuth Client ID 已更改，已保存的令牌不再适用，请重新登录 Microsoft 账号",
                        requires_login=True,
                    )
                try:
                    profile = MinecraftProfile(
                        uuid.UUID(hex=str(record["profile_id"])).hex,
                        str(record["profile_name"]),
                    )
                    mc_expires_at = float(record["mc_expires_at"])
                except (ValueError, TypeError, KeyError) as exc:
                    raise AuthError("令牌存储内容无效，请重新登录 Microsoft 账号", requires_login=True) from exc
                if (
                    not self._force_refresh
                    and str(record["mc_access_token"])
                    and mc_expires_at > now + _EXPIRY_SKEW_SECONDS
                ):
                    session = AuthSession(
                        profile=profile,
                        access_token=str(record["mc_access_token"]),
                        expires_at=mc_expires_at,
                        client_id=client_id,
                    )
                    self._session = session
                    return session
                refresh_token = str(record["refresh_token"])

            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled()
            self.log.info("Minecraft 访问令牌即将过期或已失效，正在使用刷新令牌续期")
            try:
                ms_access_token, rotated_refresh = self._refresh_ms(refresh_token, client_id)
            except AuthError as exc:
                if exc.clear_credentials:
                    try:
                        with self._lock:
                            self.store.clear()
                            self._session = None
                            self._force_refresh = False
                    except SecureStoreError as clear_exc:
                        self.log.warning("清除失效令牌存储失败：%s", clear_exc)
                raise
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled()
            session = self._exchange_ms(ms_access_token, client_id)
            new_record = {
                "version": 1,
                "client_id": client_id,
                "refresh_token": rotated_refresh,
                "mc_access_token": session.access_token,
                "mc_expires_at": session.expires_at,
                "profile_id": session.profile.id,
                "profile_name": session.profile.name,
                "updated_at": self._clock(),
            }
            try:
                self.store.save(new_record)
            except SecureStoreError as exc:
                self.log.error("无法安全保存刷新后的令牌：%s", exc)
                raise AuthError(f"无法安全保存刷新后的令牌：{exc}") from exc
            with self._lock:
                self._session = session
                self._force_refresh = False
            self.log.info("正版访问令牌已刷新：%s（%s）", session.profile.name, session.profile.id)
            return session

    def invalidate_minecraft_token(self) -> None:
        with self._lock:
            self._force_refresh = True
            self._session = None
        self.log.debug("已标记 Minecraft 访问令牌需要刷新")

    def logout(self) -> None:
        try:
            with self._refresh_lock:
                with self._lock:
                    self.store.clear()
                    self._session = None
                    self._force_refresh = False
        except SecureStoreError as exc:
            with self._lock:
                self._session = None
                self._force_refresh = False
            raise AuthError(f"清除令牌存储失败：{exc}") from exc
        self.log.info("已退出正版账号并清除本机加密令牌")

    def join_server(self, session: AuthSession, server_hash: str) -> None:
        """Tell Mojang's session server that this account is joining a server."""

        try:
            self.http.post_json(
                SESSION_JOIN_URL,
                {
                    "accessToken": session.access_token,
                    "selectedProfile": session.profile.id,
                    "serverId": server_hash,
                },
            )
        except ApiError as exc:
            if exc.status in (401, 403):
                self.invalidate_minecraft_token()
                raise AuthError(
                    f"Minecraft 会话加入请求被拒绝（HTTP {exc.status}）。"
                    "访问令牌可能已失效，将尝试刷新后重连。",
                    requires_login=False,
                ) from exc
            raise AuthError(
                f"Minecraft 会话加入请求失败（HTTP {exc.status}）：{exc.description or '请稍后重试'}",
                requires_login=False,
            ) from exc
        except NetworkError as exc:
            raise AuthError(
                f"无法连接 Mojang 会话服务器：{exc}",
                requires_login=False,
            ) from exc
        self.log.info(
            "已向 Mojang 会话服务器登记加入请求：%s / %s",
            session.profile.name,
            server_hash[:8] + "…",
        )

    # ------------------------------------------------------------------
    # Error formatting
    # ------------------------------------------------------------------
    def _oauth_failure(self, exc: ApiError, *, action: str) -> AuthError:
        code = exc.code
        description = (exc.description or "").strip().replace("\n", " ")[:300]
        if code == "authorization_declined":
            return AuthError("已取消 Microsoft 授权（authorization_declined）")
        if code == "expired_token":
            return AuthError("设备代码已过期，请重新开始 Microsoft 登录", requires_login=True)
        if code == "bad_verification_code":
            return AuthError("设备代码无效，请重新开始 Microsoft 登录")
        if code == "invalid_client" or code == "unauthorized_client":
            return AuthError(
                "Microsoft OAuth 客户端配置无效：请在设置中检查 Client ID，"
                "并在 Azure 应用注册中启用“允许公共客户端流”。"
                + (f"（{description}）" if description else "")
            )
        if code == "invalid_grant":
            return AuthError(
                "Microsoft 登录已过期或刷新令牌无效，请重新登录",
                requires_login=True,
                clear_credentials=True,
            )
        if code == "slow_down":
            return AuthError("Microsoft 要求降低轮询频率，请稍后重试")
        if code == "authorization_pending":
            return AuthError("Microsoft 授权尚未完成，请稍后重试")
        return AuthError(
            f"{action}失败" + (f"（{code}）" if code else f"（HTTP {exc.status}）")
            + (f"：{description}" if description else "")
        )

    @staticmethod
    def _xsts_error_message(xerr: Any) -> str:
        try:
            code = int(xerr)
        except (TypeError, ValueError):
            return f"Xbox 安全令牌认证失败（XErr {xerr}）"
        messages = {
            2148916227: "该 Xbox 账号已被封禁，无法登录 Minecraft。",
            2148916233: "该 Microsoft 账号尚未创建 Xbox 档案。请先登录一次 Minecraft 官方启动器或 xbox.com 完成创建。",
            2148916235: "该账号所在地区不支持 Xbox Live，无法登录。",
            2148916236: "该账号需要在 Xbox 页面完成成人验证（韩国地区要求）。",
            2148916237: "该账号需要在 Xbox 页面完成成人验证（韩国地区要求）。",
            2148916238: "该账号是未成年人账号，需要由成人将其加入 Microsoft 家庭后才能使用第三方启动工具。",
            2148916262: "Xbox 安全令牌服务返回异常，请稍后重试。",
        }
        return messages.get(code, f"Xbox 安全令牌认证失败（XErr {code}）")
