"""Connection lifecycle coordinator and local transparent relay."""

from __future__ import annotations

import logging
import json
import os
import random
import select
import socket
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable

from .account_lock import AccountInUseError, AccountMutex
from .auth import AuthCancelled, AuthError, AuthManager, AuthSession, MinecraftProfile
from .bot import BotStopped, KeepAliveTimeout, MinecraftBot
from .config import AppConfig
from .constants import SUPPORTED_PROTOCOL
from .protocol import (
    ConnectionClosed,
    LoginStartInfo,
    ProtocolError,
    RelayProtocolError,
    ServerDisconnect,
    encode_frame,
    encode_string,
    encode_varint,
    parse_handshake_body,
    parse_login_start_body,
    rewrite_handshake,
)


def login_matches_profile(login: LoginStartInfo, profile: MinecraftProfile) -> bool:
    """Same-account gate for local clients across Login Start variants.

    Modern clients include their profile UUID, which must match exactly. Old
    clients (and 1.19.3-1.20.1 clients that omit the optional UUID) only send
    a username; those are checked by username and the target server still
    performs the actual online-mode authentication.
    """

    if login.username.lower() != profile.name.lower():
        return False
    return login.uuid is None or login.uuid.hex == profile.id


@dataclass
class RuntimeStatus:
    running: bool = False
    phase: str = "stopped"
    detail: str = "未连接"
    auth_name: str | None = None
    auth_uuid: str | None = None
    upstream: str = "disconnected"
    listener: str = "stopped"
    listener_address: str | None = None
    mode: str = "idle"
    target: str = ""
    protocol: int = SUPPORTED_PROTOCOL
    retry_attempt: int = 0
    retry_in: float | None = None
    last_keepalive_at: float | None = None
    keepalives_answered: int = 0
    relay_client: str | None = None
    relay_started_at: float | None = None
    bytes_client_to_server: int = 0
    bytes_server_to_client: int = 0
    error: str | None = None


@dataclass
class ActiveRelay:
    client_sock: socket.socket
    upstream_sock: socket.socket
    peer: str


@dataclass
class RunContext:
    run_id: int
    target_host: str
    target_port: int
    listen_host: str
    listen_port: int
    oauth_client_id: str
    setup_time: float = field(default_factory=time.time)
    stop_event: threading.Event = field(default_factory=threading.Event)
    relay_gate: threading.Lock = field(default_factory=threading.Lock)
    relay_pending: bool = False
    active_relay: ActiveRelay | None = None
    bot: MinecraftBot | None = None
    bot_idle: threading.Event = field(default_factory=threading.Event)
    client_threads: set[threading.Thread] = field(default_factory=set)
    client_sockets: set[socket.socket] = field(default_factory=set)
    upstream_sockets: set[socket.socket] = field(default_factory=set)
    sock_lock: threading.Lock = field(default_factory=threading.Lock)
    thread_lock: threading.Lock = field(default_factory=threading.Lock)
    listener_sock: socket.socket | None = None
    accept_thread: threading.Thread | None = None
    coordinator_thread: threading.Thread | None = None
    account_mutex: AccountMutex | None = None
    session: AuthSession | None = None
    listener_address: str | None = None

    def __post_init__(self) -> None:
        self.bot_idle.set()


class RelayEngine:
    """Owns the single authenticated upstream session and the local listener."""

    def __init__(
        self,
        config: AppConfig,
        auth: AuthManager,
        *,
        on_status: Callable[[RuntimeStatus], None] | None = None,
        join_func: Callable[[AuthSession, str], None] | None = None,
        logger: logging.Logger | None = None,
    ):
        self._config = config
        self.auth = auth
        self.on_status = on_status
        self._join_func = join_func or auth.join_server
        self.log = logger or logging.getLogger("mc_relay.engine")
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._running = False
        self._ctx: RunContext | None = None
        self._run_counter = 0
        self._random = random.Random()
        self._status = RuntimeStatus(
            target=f"{config.target_host}:{config.target_port}",
            protocol=config.protocol_version,
            detail="未连接",
        )
        self._last_target_host = config.target_host
        self._last_target_port = config.target_port
        self._last_listen_host = config.listen_host
        self._last_listen_port = config.listen_port
        self._last_client_id = config.oauth_client_id

    # ------------------------------------------------------------------
    # Public status / configuration
    # ------------------------------------------------------------------
    @property
    def status(self) -> RuntimeStatus:
        with self._lock:
            return replace(self._status)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def apply_config(self, config: AppConfig) -> None:
        """Apply settings to future operations without disturbing a live session.

        Reconnect/keep-alive/log fields take effect immediately. Listener,
        target, and OAuth client ID changes are captured by the next start.
        """

        with self._lock:
            was_running = self._running and self._ctx is not None
            old_ctx = self._ctx
            self._config = config
            pending_parts: list[str] = []
            if was_running and old_ctx is not None:
                if (config.target_host, config.target_port) != (
                    self._last_target_host,
                    self._last_target_port,
                ):
                    pending_parts.append("目标服务器")
                if (config.listen_host, config.listen_port) != (
                    self._last_listen_host,
                    self._last_listen_port,
                ):
                    pending_parts.append("本地监听地址")
                if config.oauth_client_id != self._last_client_id:
                    pending_parts.append("OAuth Client ID")
            else:
                self._status.target = f"{config.target_host}:{config.target_port}"
                self._status.protocol = config.protocol_version
            self._last_target_host = config.target_host
            self._last_target_port = config.target_port
            self._last_listen_host = config.listen_host
            self._last_listen_port = config.listen_port
            self._last_client_id = config.oauth_client_id
        if pending_parts:
            self.log.info(
                "配置已更新；%s 的修改将在下次“开始连接”时生效，当前会话保持不变",
                "、".join(pending_parts),
            )
        else:
            self.log.info("运行配置已更新（重连、保活超时与日志参数即时生效）")

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------
    def _update_status_locked(self, ctx: RunContext | None, **changes: object) -> RuntimeStatus | None:
        if ctx is not None and self._ctx is not ctx:
            return None
        for key, value in changes.items():
            if hasattr(self._status, key):
                setattr(self._status, key, value)
        return replace(self._status)

    def _emit_snapshot(self, snapshot: RuntimeStatus | None) -> None:
        if snapshot is None or self.on_status is None:
            return
        try:
            self.on_status(snapshot)
        except Exception:
            # A broken GUI callback must never break the network engine.
            pass

    def _set_status(self, ctx: RunContext, **changes: object) -> RuntimeStatus | None:
        with self._cond:
            snapshot = self._update_status_locked(ctx, **changes)
        self._emit_snapshot(snapshot)
        return snapshot

    # ------------------------------------------------------------------
    # Start / stop
    # ------------------------------------------------------------------
    def start(self) -> bool:
        with self._cond:
            if self._running:
                return False
            self._run_counter += 1
            with self._lock:
                cfg = self._config
            ctx = RunContext(
                run_id=self._run_counter,
                target_host=cfg.target_host,
                target_port=cfg.target_port,
                listen_host=cfg.listen_host,
                listen_port=cfg.listen_port,
                oauth_client_id=cfg.oauth_client_id,
            )
            self._ctx = ctx
            self._running = True
            snapshot = self._update_status_locked(
                ctx,
                running=True,
                phase="starting",
                detail="正在初始化连接",
                auth_name=None,
                auth_uuid=None,
                upstream="disconnected",
                listener="stopped",
                listener_address=None,
                mode="idle",
                target=f"{cfg.target_host}:{cfg.target_port}",
                protocol=cfg.protocol_version,
                retry_attempt=0,
                retry_in=None,
                last_keepalive_at=None,
                keepalives_answered=0,
                relay_client=None,
                relay_started_at=None,
                bytes_client_to_server=0,
                bytes_server_to_client=0,
                error=None,
            )
        thread = threading.Thread(
            target=self._coordinator,
            args=(ctx,),
            name=f"coordinator-{ctx.run_id}",
            daemon=True,
        )
        ctx.coordinator_thread = thread
        thread.start()
        self._emit_snapshot(snapshot)
        return True

    def stop(self, *, wait: bool = False, timeout: float = 3.0) -> None:
        with self._cond:
            ctx = self._ctx
            if ctx is None or not self._running:
                return
            already_stopping = ctx.stop_event.is_set()
            ctx.stop_event.set()
            self._cond.notify_all()
            snapshot = None
            if not already_stopping:
                snapshot = self._update_status_locked(
                    ctx,
                    phase="stopping",
                    detail="正在断开连接并清理会话、监听与上游",
                    mode="idle",
                    retry_in=None,
                )
            thread = ctx.coordinator_thread
        self._emit_snapshot(snapshot)

        listener = ctx.listener_sock
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        self._abort_run_sockets(ctx)
        with self._cond:
            bot = ctx.bot
        if bot is not None:
            bot.request_stop("用户点击断开连接")
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    # ------------------------------------------------------------------
    # Coordinator
    # ------------------------------------------------------------------
    def _coordinator(self, ctx: RunContext) -> None:
        fatal: str | None = None
        attempt = 0
        listener_sock: socket.socket | None = None
        accept_thread: threading.Thread | None = None
        try:
            target_host, target_port = ctx.target_host, ctx.target_port
            listen_host, listen_port = ctx.listen_host, ctx.listen_port
            oauth_client_id = ctx.oauth_client_id

            self._set_status(
                ctx,
                phase="authenticating",
                detail="正在验证 Microsoft 正版账号并准备访问令牌",
                upstream="disconnected",
                listener="stopped",
                mode="idle",
            )
            session = self.auth.ensure_session(oauth_client_id, cancel_event=ctx.stop_event)
            if ctx.stop_event.is_set():
                return
            ctx.session = session
            self._set_status(
                ctx,
                auth_name=session.profile.name,
                auth_uuid=session.profile.id,
                detail=f"正版认证成功：{session.profile.name}，正在获取账号会话锁",
            )

            mutex = AccountMutex(
                session.profile.id,
                data_dir=self.auth.store.path.parent,
            )
            mutex.acquire()
            ctx.account_mutex = mutex
            if ctx.stop_event.is_set():
                return

            self._set_status(
                ctx,
                phase="binding",
                detail=f"正在启动本地监听 {listen_host}:{listen_port}",
                listener="starting",
                upstream="disconnected",
                mode="idle",
            )
            listener_sock, ctx.listener_address = self._bind_listener(listen_host, listen_port)
            ctx.listener_sock = listener_sock
            accept_thread = threading.Thread(
                target=self._accept_loop,
                args=(ctx, listener_sock),
                name=f"local-accept-{ctx.run_id}",
                daemon=True,
            )
            ctx.accept_thread = accept_thread
            accept_thread.start()
            self._set_status(
                ctx,
                listener="listening",
                listener_address=ctx.listener_address,
                detail=f"本地监听已启动（{ctx.listener_address}），正在连接上游 {target_host}:{target_port}",
            )
            self.log.info(
                "本地监听已启动：%s；上游目标：%s:%d；正版账号：%s",
                ctx.listener_address,
                target_host,
                target_port,
                session.profile.name,
            )
            if ctx.listen_host not in ("127.0.0.1", "::1", "localhost"):
                self.log.warning(
                    "本地监听地址 %s 不是环回地址：局域网内其他设备可尝试接入；"
                    "接入客户端仍必须使用同一正版账号，请确保网络环境可信",
                    ctx.listen_host,
                )

            while not ctx.stop_event.is_set():
                waited_for_relay = False
                with self._cond:
                    while ctx.relay_pending and not ctx.stop_event.is_set():
                        waited_for_relay = True
                        self._cond.wait(timeout=0.5)
                if ctx.stop_event.is_set():
                    break

                try:
                    session = self.auth.ensure_session(
                        oauth_client_id, cancel_event=ctx.stop_event
                    )
                except AuthCancelled:
                    break
                except AuthError as exc:
                    fatal = str(exc)
                    self.log.error("上游认证失败：%s", exc)
                    break
                if ctx.stop_event.is_set():
                    break
                if ctx.session is None or ctx.session.profile.id != session.profile.id:
                    fatal = "认证账号在运行期间发生变化，已停止以避免多账号会话混用"
                    self.log.error(fatal)
                    break
                ctx.session = session
                if waited_for_relay:
                    # A relay handoff is a planned transition, not a retry.
                    attempt = 0
                    # Give the server a brief moment to process the local
                    # client's FIN before the bot logs in again. This avoids a
                    # needless "already connected" race at the session layer.
                    grace_deadline = time.monotonic() + 0.6
                    with self._cond:
                        while (
                            not ctx.stop_event.is_set()
                            and not ctx.relay_pending
                            and time.monotonic() < grace_deadline
                        ):
                            self._cond.wait(
                                timeout=min(0.1, max(0.01, grace_deadline - time.monotonic()))
                            )
                    if ctx.stop_event.is_set():
                        break
                    if ctx.relay_pending:
                        continue

                # Create the bot object, then decide under the condition lock
                # whether it is allowed to take the single upstream slot.
                bot = self._create_bot(ctx, session)
                with self._cond:
                    if ctx.stop_event.is_set() or ctx.relay_pending:
                        continue
                    ctx.bot = bot
                    ctx.bot_idle.clear()
                    snapshot = self._update_status_locked(
                        ctx,
                        phase="connecting",
                        detail=f"正在登录 {target_host}:{target_port}（{session.profile.name}）",
                        upstream="connecting",
                        mode="keepalive",
                        retry_in=None,
                        retry_attempt=attempt,
                        error=None,
                    )
                self._emit_snapshot(snapshot)

                bot_error: Exception | None = None
                try:
                    bot.run()
                except BotStopped as exc:
                    bot_error = exc
                except Exception as exc:  # noqa: BLE001 - classified below
                    bot_error = exc
                    if not isinstance(
                        exc,
                        (
                            ServerDisconnect,
                            RelayProtocolError,
                            AuthError,
                            OSError,
                            ConnectionClosed,
                        ),
                    ):
                        self.log.exception("保活端出现未预期错误")
                finally:
                    with self._cond:
                        if ctx.bot is bot:
                            ctx.bot = None
                        ctx.bot_idle.set()
                        self._cond.notify_all()

                if ctx.stop_event.is_set():
                    break
                if ctx.relay_pending:
                    self.log.info("保活端已让出上游会话，等待本地客户端接管完成")
                    continue

                reason, needs_token_refresh, requires_login = self._classify_bot_end(bot_error)
                if bot.reached_play:
                    attempt = 0
                if bot_error is None:
                    self.log.warning("上游连接已结束，未返回具体错误")
                else:
                    self.log.warning("上游保活连接已断开：%s", reason)
                if requires_login:
                    fatal = reason
                    break
                if needs_token_refresh:
                    self.auth.invalidate_minecraft_token()
                if not self._config.auto_reconnect:
                    fatal = f"上游连接已断开（自动重连已关闭）：{reason}"
                    break

                duplicate = self._looks_like_duplicate_login(bot_error)
                attempt += 1
                delay = self._compute_backoff(attempt, duplicate=duplicate)
                extra = "；检测到同一账号可能在官方客户端登录，已延长退避以避免互踢" if duplicate else ""
                self.log.info(
                    "将在 %.1f 秒后进行第 %d 次重连（%s）%s",
                    delay,
                    attempt,
                    "指数退避+随机抖动",
                    extra,
                )
                self._set_status(
                    ctx,
                    phase="reconnect_wait",
                    detail=f"上游连接已断开：{reason}；{delay:.1f} 秒后进行第 {attempt} 次重连{extra}",
                    upstream="disconnected",
                    mode="backoff",
                    retry_attempt=attempt,
                    retry_in=delay,
                )
                deadline = time.monotonic() + delay
                with self._cond:
                    while (
                        not ctx.stop_event.is_set()
                        and not ctx.relay_pending
                        and time.monotonic() < deadline
                    ):
                        self._cond.wait(timeout=min(0.25, max(0.01, deadline - time.monotonic())))
                if ctx.stop_event.is_set():
                    break
                if ctx.relay_pending:
                    continue

            if ctx.stop_event.is_set():
                self.log.info("正在断开连接并清理本地监听、上游与账号会话锁")

        except AuthCancelled:
            fatal = None
        except AccountInUseError as exc:
            fatal = str(exc)
            self.log.error("账号会话锁获取失败：%s", exc)
        except AuthError as exc:
            fatal = str(exc)
            self.log.error("认证失败：%s", exc)
        except OSError as exc:
            fatal = f"本地监听或网络错误：{exc}"
            self.log.error(fatal)
        except Exception as exc:  # noqa: BLE001 - final safety net
            fatal = f"未预期错误：{exc}"
            self.log.exception("引擎协调器出现未预期错误")
        finally:
            # Close the listener first so no new local clients are accepted,
            # then interrupt every in-flight socket and thread.
            current_listener = ctx.listener_sock
            ctx.listener_sock = None
            if current_listener is not None:
                try:
                    current_listener.close()
                except OSError:
                    pass
            self._abort_run_sockets(ctx)
            with self._cond:
                bot = ctx.bot
            if bot is not None:
                bot.request_stop("断开连接")
            if accept_thread is not None:
                accept_thread.join(timeout=1.5)
            self._join_client_threads(ctx, timeout=2.5)
            if bot is not None or ctx.bot is not None:
                ctx.bot_idle.wait(timeout=1.5)
            if ctx.account_mutex is not None:
                try:
                    ctx.account_mutex.release()
                except Exception:
                    pass
                ctx.account_mutex = None
            ctx.session = None
            ctx.bot = None
            ctx.active_relay = None
            ctx.relay_pending = False

            with self._cond:
                if self._ctx is ctx:
                    self._ctx = None
                self._running = False
                self._status.running = False
                self._status.phase = "error" if fatal else "stopped"
                self._status.detail = f"连接错误：{fatal}" if fatal else "未连接"
                self._status.error = fatal
                self._status.auth_name = None
                self._status.auth_uuid = None
                self._status.upstream = "disconnected"
                self._status.listener = "stopped"
                self._status.listener_address = None
                self._status.mode = "idle"
                self._status.retry_attempt = 0
                self._status.retry_in = None
                self._status.relay_client = None
                self._status.relay_started_at = None
                self._status.target = f"{self._config.target_host}:{self._config.target_port}"
                self._status.protocol = self._config.protocol_version
                snapshot = replace(self._status)
                self._cond.notify_all()
            if fatal:
                self.log.error("连接已停止：%s", fatal)
            else:
                self.log.info("已断开连接：本地监听、上游连接与运行会话状态已清理")
            self._emit_snapshot(snapshot)

    # ------------------------------------------------------------------
    # Bot callbacks
    # ------------------------------------------------------------------
    def _create_bot(self, ctx: RunContext, session: AuthSession) -> MinecraftBot:
        bot = MinecraftBot(
            host=ctx.target_host,
            port=ctx.target_port,
            session=session,
            join_func=self._join_func,
            keepalive_timeout_getter=lambda: int(self._config.keepalive_timeout_seconds),
            logger=logging.getLogger("mc_relay.bot"),
        )
        bot.on_online = lambda: self._on_bot_online(ctx, bot, session)
        bot.on_keepalive = lambda: self._on_bot_keepalive(ctx)
        bot.on_progress = lambda text: self._on_bot_progress(ctx, text)
        return bot

    def _on_bot_online(self, ctx: RunContext, bot: MinecraftBot, session: AuthSession) -> None:
        with self._cond:
            if self._ctx is not ctx or ctx.bot is not bot:
                return
            snapshot = self._update_status_locked(
                ctx,
                phase="online_idle",
                detail=f"已在线，正在保持会话（{ctx.target_host}:{ctx.target_port}）",
                upstream="online",
                mode="keepalive",
                retry_attempt=0,
                retry_in=None,
                error=None,
            )
        if snapshot is not None:
            self.log.info(
                "保活端已上线并进入游戏状态：%s @ %s:%d（等待服务端 KeepAlive 后原样应答）",
                session.profile.name,
                ctx.target_host,
                ctx.target_port,
            )
            self._emit_snapshot(snapshot)

    def _on_bot_keepalive(self, ctx: RunContext) -> None:
        with self._cond:
            if self._ctx is not ctx:
                return
            self._status.keepalives_answered += 1
            self._status.last_keepalive_at = time.time()
            snapshot = replace(self._status)
        self._emit_snapshot(snapshot)

    def _on_bot_progress(self, ctx: RunContext, text: str) -> None:
        with self._cond:
            if (
                self._ctx is not ctx
                or self._status.phase != "connecting"
                or self._status.upstream != "connecting"
            ):
                return
            self._status.detail = text
            snapshot = replace(self._status)
        self._emit_snapshot(snapshot)

    # ------------------------------------------------------------------
    # Error classification / backoff
    # ------------------------------------------------------------------
    def _classify_bot_end(self, error: Exception | None) -> tuple[str, bool, bool]:
        """Return (human reason, needs token refresh, requires re-login)."""

        if error is None:
            return "上游连接已结束", False, False
        if isinstance(error, ServerDisconnect):
            reason = f"服务器断开：{error.reason}"
            lowered = error.reason.lower()
            markers = (
                "invalid session",
                "failed to verify username",
                "invalid token",
                "not authenticated",
                "会话无效",
                "验证用户名失败",
                "登录令牌",
                "认证失败",
            )
            return reason, any(marker in lowered for marker in markers), False
        if isinstance(error, KeepAliveTimeout):
            return str(error), False, False
        if isinstance(error, AuthError):
            return str(error), False, error.requires_login
        if isinstance(error, BotStopped):
            return error.reason, False, False
        if isinstance(error, ConnectionClosed):
            return str(error), False, False
        if isinstance(error, RelayProtocolError):
            return f"协议/连接错误：{error}", False, False
        if isinstance(error, OSError):
            return f"网络错误：{error}", False, False
        return f"内部错误：{error}", False, False

    @staticmethod
    def _looks_like_duplicate_login(error: Exception | None) -> bool:
        if not isinstance(error, ServerDisconnect):
            return False
        text = error.reason.lower()
        markers = (
            "already logged in",
            "already connected",
            "another location",
            "duplicate login",
            "已从其他位置",
            "已在其他地方",
            "已在另一地点",
            "你已在线",
            "已在线，请勿",
            "重复登录",
            "其他设备登录",
        )
        return any(marker in text for marker in markers)

    def _compute_backoff(self, attempt: int, *, duplicate: bool = False) -> float:
        cfg = self._config
        initial = max(0.2, float(cfg.reconnect_initial_seconds))
        maximum = max(initial, float(cfg.reconnect_max_seconds))
        exponent = min(max(attempt - 1, 0), 30)
        raw_delay = min(maximum, initial * (2.0**exponent))
        jitter = min(0.5, max(0.0, float(cfg.reconnect_jitter)))
        factor = self._random.uniform(1.0 - jitter, 1.0 + jitter) if jitter else 1.0
        delay = min(maximum, raw_delay * factor)
        if duplicate:
            # Avoid a kick/reconnect fight with a game client launched outside
            # the local relay for the same account.
            delay = max(delay, 60.0)
        return max(0.05, delay)

    # ------------------------------------------------------------------
    # Listener and accepted-client lifecycle
    # ------------------------------------------------------------------
    def _bind_listener(self, host: str, port: int) -> tuple[socket.socket, str]:
        bind_host = "127.0.0.1" if host.lower() == "localhost" else host
        try:
            infos = socket.getaddrinfo(
                bind_host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
            )
        except socket.gaierror as exc:
            raise OSError(f"无法解析本地监听地址 {host}：{exc}") from exc
        errors: list[str] = []
        for family, socktype, proto, _canonname, sockaddr in infos:
            listener = socket.socket(family, socktype, proto)
            try:
                if os.name != "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(sockaddr)
                listener.listen(16)
                listener.settimeout(0.5)
                actual_port = int(listener.getsockname()[1])
                display = f"[{bind_host}]:{actual_port}" if ":" in bind_host else f"{bind_host}:{actual_port}"
                return listener, display
            except OSError as exc:
                errors.append(f"{sockaddr[0]}: {exc}")
                try:
                    listener.close()
                except OSError:
                    pass
        raise OSError(
            f"无法监听 {host}:{port}（端口可能已被占用）：" + ("；".join(errors) or "没有可用地址")
        )

    def _accept_loop(self, ctx: RunContext, listener: socket.socket) -> None:
        while not ctx.stop_event.is_set():
            try:
                conn, addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if ctx.stop_event.is_set():
                self._force_close(conn)
                break
            try:
                conn.settimeout(5.0)
            except OSError:
                self._force_close(conn)
                continue
            if not self._register_socket(ctx, conn, "client_sockets"):
                self._force_close(conn)
                break
            thread = threading.Thread(
                target=self._client_thread_entry,
                args=(ctx, conn, addr),
                name=f"local-client-{ctx.run_id}",
                daemon=True,
            )
            with ctx.thread_lock:
                ctx.client_threads.add(thread)
            try:
                thread.start()
            except RuntimeError:
                with ctx.thread_lock:
                    ctx.client_threads.discard(thread)
                self._unregister_socket(ctx, conn, "client_sockets")
                self._force_close(conn)

    def _client_thread_entry(
        self, ctx: RunContext, conn: socket.socket, addr: tuple
    ) -> None:
        try:
            self._handle_local_client(ctx, conn, addr)
        except Exception as exc:  # noqa: BLE001 - client sockets must never kill engine
            if not ctx.stop_event.is_set():
                self.log.debug("本地客户端处理异常：%s", exc)
        finally:
            self._unregister_socket(ctx, conn, "client_sockets")
            self._force_close(conn)
            with ctx.thread_lock:
                ctx.client_threads.discard(threading.current_thread())

    # ------------------------------------------------------------------
    # Local handshake sniffing / account gate
    # ------------------------------------------------------------------
    def _handle_local_client(self, ctx: RunContext, conn: socket.socket, addr: tuple) -> None:
        peer = f"{addr[0]}:{addr[1]}"
        try:
            first = _recv_exact_socket(conn, 1, ctx.stop_event, timeout=5.0)
            if first == b"\xfe":
                # Legacy Server List Ping: forward opaquely on a temporary
                # upstream TCP connection; it does not log in and therefore
                # never competes with the keep-alive session.
                self.log.debug("本地 %s 发起旧版服务器列表 Ping（不影响保活会话）", peer)
                self._handle_probe(ctx, conn, b"\xfe", peer)
                return
            handshake_body = _read_frame_socket(
                conn, ctx.stop_event, first_byte=first[0], max_frame=4096, timeout=5.0
            )
            info = parse_handshake_body(handshake_body)
        except (OSError, EOFError, TimeoutError, ProtocolError, ConnectionClosed) as exc:
            if not ctx.stop_event.is_set():
                self.log.debug("本地 %s 握手嗅探失败：%s", peer, exc)
            return

        if info.next_state == 1:
            try:
                rewritten = rewrite_handshake(info, ctx.target_host, ctx.target_port)
            except ProtocolError as exc:
                self.log.debug("本地 %s 状态握手无法改写：%s", peer, exc)
                return
            self._handle_probe(ctx, conn, rewritten, peer)
            return
        if info.next_state not in (2, 3):
            return

        try:
            login_body = _read_frame_socket(
                conn, ctx.stop_event, max_frame=4096, timeout=5.0
            )
            login = parse_login_start_body(
                login_body, protocol_version=info.protocol_version
            )
        except (OSError, EOFError, TimeoutError, ProtocolError, ConnectionClosed) as exc:
            if not ctx.stop_event.is_set():
                self.log.debug("本地 %s 的 Login Start 无法解析：%s", peer, exc)
                self._send_login_disconnect(
                    conn,
                    "无法解析登录请求。请确认使用未被修改的正版 Minecraft Java 客户端；"
                    "若问题持续出现，请更新本工具。",
                )
            return

        profile = ctx.session.profile if ctx.session is not None else None
        if profile is None:
            self._send_login_disconnect(conn, "工具尚未完成正版认证，请稍后重试。")
            return
        if not login_matches_profile(login, profile):
            message = (
                f"本地客户端账号（{login.username}）与工具登录的正版账号（{profile.name}）不一致。"
                "为避免同一账号会话冲突，已拒绝接入；工具的保活连接保持在线。"
                "请使用同一 Microsoft 账号登录官方启动器后再连接本地地址。"
            )
            self._send_login_disconnect(conn, message)
            self.log.warning(
                "拒绝本地客户端 %s：账号不一致（客户端=%s/%s，工具=%s/%s）；保活连接不受影响",
                peer,
                login.username,
                login.uuid.hex if login.uuid is not None else "未提供UUID",
                profile.name,
                profile.id,
            )
            return
        if login.uuid is None:
            self.log.warning(
                "客户端协议 %d 的 Login Start 未提供 UUID，已仅按用户名核对为同一正版账号；"
                "实际正版验证仍由目标服务器完成",
                info.protocol_version,
            )

        try:
            rewritten = rewrite_handshake(info, ctx.target_host, ctx.target_port)
        except ProtocolError as exc:
            self._send_login_disconnect(conn, f"无法转发握手：{exc}")
            self.log.warning("本地客户端 %s 握手无法改写：%s", peer, exc)
            return
        # The Login Start frame is forwarded byte-for-byte after the virtual
        # host is rewritten in the handshake. All later packets are opaque.
        login_frame = encode_varint(len(login_body)) + login_body
        self._relay_local_login(
            ctx,
            conn,
            peer,
            login.username,
            rewritten,
            login_frame,
            client_protocol=info.protocol_version,
        )

    def _relay_local_login(
        self,
        ctx: RunContext,
        conn: socket.socket,
        peer: str,
        username: str,
        rewritten_handshake: bytes,
        login_frame: bytes,
        *,
        client_protocol: int,
    ) -> None:
        if not ctx.relay_gate.acquire(blocking=False):
            self._send_login_disconnect(
                conn, "已有本地客户端正在使用中继，请关闭其他客户端后重试；工具的保活连接不受影响。"
            )
            self.log.warning("本地客户端 %s 被拒绝：已有另一个客户端正在中继", peer)
            return
        upstream: socket.socket | None = None
        c2s_total = 0
        s2c_total = 0
        try:
            with self._cond:
                if ctx.stop_event.is_set():
                    return
                ctx.relay_pending = True
                bot = ctx.bot
                snapshot = self._update_status_locked(
                    ctx,
                    phase="relay_handoff",
                    detail=f"本地客户端 {username} 已接入，正在关闭保活端并移交单一账号会话",
                    upstream="handoff",
                    mode="keepalive",
                    retry_in=None,
                )
            self._emit_snapshot(snapshot)
            self.log.info(
                "本地客户端 %s（%s，协议 %d）请求接管账号会话；先停止保活上游以避免同账号重复登录",
                peer,
                username,
                client_protocol,
            )
            if bot is not None:
                bot.request_stop("将会话移交给本地 Minecraft 客户端")
            while not ctx.bot_idle.wait(timeout=0.2):
                if ctx.stop_event.is_set():
                    return
            if ctx.stop_event.is_set():
                return

            try:
                upstream = self._connect_raw(ctx, ctx.target_host, ctx.target_port)
            except Exception as exc:  # noqa: BLE001 - report to client, resume bot
                self.log.error("本地客户端接管时连接上游失败：%s", exc)
                self._send_login_disconnect(
                    conn, f"工具连接上游服务器失败：{exc}。保活连接将自动恢复，请稍后重试。"
                )
                return
            upstream.settimeout(5.0)
            conn.settimeout(5.0)
            upstream.sendall(rewritten_handshake + login_frame)
            upstream.settimeout(None)
            conn.settimeout(None)

            with self._cond:
                if ctx.stop_event.is_set():
                    return
                ctx.active_relay = ActiveRelay(conn, upstream, peer)
                snapshot = self._update_status_locked(
                    ctx,
                    phase="relay",
                    detail=f"本地客户端 {peer} 已接管会话，后续加密流量正在透明中继",
                    upstream="relay",
                    mode="relay",
                    relay_client=peer,
                    relay_started_at=time.time(),
                    bytes_client_to_server=0,
                    bytes_server_to_client=0,
                    retry_attempt=0,
                    retry_in=None,
                    error=None,
                )
            self._emit_snapshot(snapshot)
            self.log.info(
                "本地客户端 %s 已接管账号 %s 的服务器会话（客户端协议 %d，保活端协议 %d）；开始透明中继 %s → %s:%d",
                peer,
                username,
                client_protocol,
                SUPPORTED_PROTOCOL,
                ctx.listener_address or "local",
                ctx.target_host,
                ctx.target_port,
            )

            def on_tick(c2s: int, s2c: int) -> None:
                with self._cond:
                    if (
                        self._ctx is not ctx
                        or ctx.active_relay is None
                        or ctx.active_relay.peer != peer
                    ):
                        return
                    tick_snapshot = self._update_status_locked(
                        ctx,
                        bytes_client_to_server=c2s,
                        bytes_server_to_client=s2c,
                    )
                self._emit_snapshot(tick_snapshot)

            c2s_total, s2c_total, reason = self._pump_raw(
                ctx, conn, upstream, on_tick=on_tick
            )
            self.log.info(
                "本地客户端 %s 中继结束（%s）：客户端→上游 %d 字节，上游→客户端 %d 字节",
                peer,
                reason,
                c2s_total,
                s2c_total,
            )
        except Exception as exc:  # noqa: BLE001 - keep the engine alive
            if not ctx.stop_event.is_set():
                self.log.warning("本地客户端 %s 接管/中继失败：%s", peer, exc)
        finally:
            if upstream is not None:
                self._unregister_socket(ctx, upstream, "upstream_sockets")
                self._force_close(upstream)
            with self._cond:
                if ctx.active_relay is not None and ctx.active_relay.client_sock is conn:
                    ctx.active_relay = None
                snapshot = None
                if self._ctx is ctx and not ctx.stop_event.is_set():
                    snapshot = self._update_status_locked(
                        ctx,
                        phase="resuming",
                        detail="客户端中继已结束，正在恢复工具保活连接",
                        upstream="disconnected",
                        mode="idle",
                        relay_client=None,
                        relay_started_at=None,
                        retry_attempt=0,
                        retry_in=None,
                        bytes_client_to_server=c2s_total,
                        bytes_server_to_client=s2c_total,
                    )
                elif self._ctx is ctx:
                    self._update_status_locked(
                        ctx, relay_client=None, relay_started_at=None, mode="idle"
                    )
            # Emit "resuming" before waking the coordinator so the GUI never
            # observes the new "connecting" state followed by a stale one.
            self._emit_snapshot(snapshot)
            with self._cond:
                ctx.relay_pending = False
                self._cond.notify_all()
            ctx.relay_gate.release()

    # ------------------------------------------------------------------
    # Raw TCP helpers
    # ------------------------------------------------------------------
    def _register_socket(self, ctx: RunContext, sock: socket.socket, attr: str) -> bool:
        with ctx.sock_lock:
            if ctx.stop_event.is_set():
                return False
            getattr(ctx, attr).add(sock)
            return True

    def _unregister_socket(self, ctx: RunContext, sock: socket.socket, attr: str) -> None:
        with ctx.sock_lock:
            getattr(ctx, attr).discard(sock)

    def _abort_run_sockets(self, ctx: RunContext) -> None:
        with ctx.sock_lock:
            sockets = list(ctx.client_sockets) + list(ctx.upstream_sockets)
        for sock in sockets:
            self._force_close(sock)

    @staticmethod
    def _force_close(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _join_client_threads(self, ctx: RunContext, *, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            with ctx.thread_lock:
                threads = [
                    t for t in ctx.client_threads if t is not threading.current_thread() and t.is_alive()
                ]
            if not threads:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            threads[0].join(timeout=min(0.3, remaining))

    def _connect_raw(self, ctx: RunContext, host: str, port: int) -> socket.socket:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ConnectionClosed(f"无法解析上游地址 {host}：{exc}") from exc
        last_error: Exception | None = None
        for family, socktype, proto, _canonname, sockaddr in infos:
            if ctx.stop_event.is_set():
                raise ConnectionClosed("连接已停止")
            sock = socket.socket(family, socktype, proto)
            registered = False
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                sock.settimeout(8.0)
                if not self._register_socket(ctx, sock, "upstream_sockets"):
                    self._force_close(sock)
                    raise ConnectionClosed("连接已停止")
                registered = True
                sock.connect(sockaddr)
                if ctx.stop_event.is_set():
                    raise ConnectionClosed("连接已停止")
                sock.settimeout(None)
                return sock
            except ConnectionClosed:
                if registered:
                    self._unregister_socket(ctx, sock, "upstream_sockets")
                self._force_close(sock)
                raise
            except OSError as exc:
                last_error = exc
                if registered:
                    self._unregister_socket(ctx, sock, "upstream_sockets")
                self._force_close(sock)
        raise ConnectionClosed(f"无法连接上游 {host}:{port}：{last_error}")

    def _handle_probe(
        self, ctx: RunContext, conn: socket.socket, prefix: bytes, peer: str
    ) -> None:
        upstream: socket.socket | None = None
        try:
            upstream = self._connect_raw(ctx, ctx.target_host, ctx.target_port)
            upstream.settimeout(5.0)
            upstream.sendall(prefix)
            upstream.settimeout(None)
            conn.settimeout(None)
            c2s, s2c, reason = self._pump_raw(ctx, conn, upstream)
            if not ctx.stop_event.is_set():
                self.log.debug(
                    "本地 %s 状态查询中继结束（%s）：%d/%d 字节；保活会话未受影响",
                    peer,
                    reason,
                    c2s,
                    s2c,
                )
        except Exception as exc:  # noqa: BLE001 - probe failures are non-fatal
            if not ctx.stop_event.is_set():
                self.log.debug("本地 %s 状态查询中继失败：%s", peer, exc)
        finally:
            if upstream is not None:
                self._unregister_socket(ctx, upstream, "upstream_sockets")
                self._force_close(upstream)

    def _pump_raw(
        self,
        ctx: RunContext,
        client: socket.socket,
        upstream: socket.socket,
        *,
        on_tick: Callable[[int, int], None] | None = None,
    ) -> tuple[int, int, str]:
        """Bidirectionally relay opaque bytes with backpressure and ordering."""

        c2s = 0
        s2c = 0
        last_tick = time.monotonic()
        try:
            client.settimeout(None)
            upstream.settimeout(None)
        except OSError:
            return 0, 0, "socket closed"
        while not ctx.stop_event.is_set():
            try:
                readable, _writable, _exceptional = select.select(
                    [client, upstream], [], [], 0.2
                )
            except (OSError, ValueError):
                return c2s, s2c, "socket closed"
            if not readable:
                if on_tick is not None and time.monotonic() - last_tick >= 0.4:
                    on_tick(c2s, s2c)
                    last_tick = time.monotonic()
                continue
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    return c2s, s2c, "connection reset"
                if not data:
                    return c2s, s2c, "client closed" if sock is client else "upstream closed"
                destination = upstream if sock is client else client
                try:
                    destination.sendall(data)
                except OSError:
                    return c2s, s2c, "send failed"
                if sock is client:
                    c2s += len(data)
                else:
                    s2c += len(data)
            if on_tick is not None and time.monotonic() - last_tick >= 0.4:
                on_tick(c2s, s2c)
                last_tick = time.monotonic()
        return c2s, s2c, "stopped"

    @staticmethod
    def _send_login_disconnect(conn: socket.socket, message: str) -> None:
        try:
            payload = encode_string(
                json.dumps({"text": message, "color": "red"}, ensure_ascii=False),
                max_chars=32767,
            )
            conn.settimeout(3.0)
            conn.sendall(encode_frame(0x00, payload))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Buffered sniff helpers for the unencrypted local handshake / Login Start
# ---------------------------------------------------------------------------


def _recv_exact_socket(
    sock: socket.socket,
    count: int,
    stop_event: threading.Event,
    *,
    timeout: float = 5.0,
    deadline: float | None = None,
) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    end = deadline if deadline is not None else time.monotonic() + timeout
    while remaining > 0:
        if stop_event.is_set():
            raise ConnectionClosed("连接已停止")
        wait = end - time.monotonic()
        if wait <= 0:
            raise TimeoutError("本地客户端握手超时")
        sock.settimeout(max(0.02, min(0.25, wait)))
        try:
            chunk = sock.recv(remaining)
        except socket.timeout:
            continue
        if not chunk:
            raise EOFError("本地客户端关闭了连接")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_frame_socket(
    sock: socket.socket,
    stop_event: threading.Event,
    *,
    first_byte: int | None = None,
    max_frame: int = 4096,
    timeout: float = 5.0,
) -> bytes:
    end = time.monotonic() + timeout
    value = 0
    shift = 0
    count = 0
    if first_byte is None:
        byte = _recv_exact_socket(sock, 1, stop_event, deadline=end)[0]
    else:
        byte = first_byte
    while True:
        value |= (byte & 0x7F) << shift
        count += 1
        if not byte & 0x80:
            break
        if count >= 5:
            raise ProtocolError("握手帧长度 VarInt 非法")
        byte = _recv_exact_socket(sock, 1, stop_event, deadline=end)[0]
        shift += 7
    if value <= 0 or value > max_frame:
        raise ProtocolError(f"握手帧长度无效（{value}）")
    return _recv_exact_socket(sock, value, stop_event, deadline=end)
