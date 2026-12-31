"""Headless Minecraft Java 1.20.4 client used for authenticated keep-alive."""

from __future__ import annotations

import logging
import os
import socket
import struct
import threading
import time
import uuid
from typing import Callable

from .auth import AuthError, AuthSession
from .constants import SUPPORTED_PROTOCOL
from .protocol import (
    ByteReader,
    ConnectionClosed,
    PacketConnection,
    PacketTimeout,
    ProtocolError,
    RelayProtocolError,
    ServerDisconnect,
    encode_bytearray,
    encode_string,
    encode_varint,
    encrypt_login_secret,
    format_chat_json,
    format_nbt_reason,
    minecraft_server_hash,
)

# Serverbound login
SB_LOGIN_START = 0x00
SB_ENCRYPTION_RESPONSE = 0x01
SB_LOGIN_PLUGIN_RESPONSE = 0x02
SB_LOGIN_ACKNOWLEDGED = 0x03

# Clientbound login
CB_LOGIN_DISCONNECT = 0x00
CB_ENCRYPTION_REQUEST = 0x01
CB_LOGIN_SUCCESS = 0x02
CB_SET_COMPRESSION = 0x03
CB_LOGIN_PLUGIN_REQUEST = 0x04

# Configuration (1.20.3/1.20.4 layout)
CB_CONFIG_CUSTOM_PAYLOAD = 0x00
CB_CONFIG_DISCONNECT = 0x01
CB_CONFIG_FINISH = 0x02
CB_CONFIG_KEEPALIVE = 0x03
CB_CONFIG_PING = 0x04
CB_CONFIG_REGISTRY = 0x05
CB_CONFIG_REMOVE_RESOURCE_PACK = 0x06
CB_CONFIG_ADD_RESOURCE_PACK = 0x07
CB_CONFIG_FEATURE_FLAGS = 0x08
CB_CONFIG_TAGS = 0x09

SB_CONFIG_SETTINGS = 0x00
SB_CONFIG_CUSTOM_PAYLOAD = 0x01
SB_CONFIG_FINISH = 0x02
SB_CONFIG_KEEPALIVE = 0x03
SB_CONFIG_PONG = 0x04
SB_CONFIG_RESOURCE_PACK_RECEIVE = 0x05

# Play (1.20.3/1.20.4 layout)
CB_PLAY_CHUNK_BATCH_START = 0x0D
CB_PLAY_CUSTOM_PAYLOAD = 0x18
CB_PLAY_KICK = 0x1B
CB_PLAY_KEEPALIVE = 0x24
CB_PLAY_LOGIN = 0x29
CB_PLAY_PING = 0x33
CB_PLAY_ADD_RESOURCE_PACK = 0x44
CB_PLAY_START_CONFIGURATION = 0x67

SB_PLAY_CHUNK_BATCH_RECEIVED = 0x07
SB_PLAY_CONFIGURATION_ACKNOWLEDGED = 0x0B
SB_PLAY_KEEPALIVE = 0x15
SB_PLAY_PONG = 0x24
SB_PLAY_RESOURCE_PACK_RECEIVE = 0x28

RESOURCE_PACK_DECLINED = 1
DESIRED_CHUNKS_PER_TICK = 8.0


class BotStopped(RelayProtocolError):
    """The bot was stopped intentionally (engine stop or session handoff)."""

    def __init__(self, reason: str = "上游会话已停止"):
        self.reason = reason
        super().__init__(reason)


class KeepAliveTimeout(RelayProtocolError):
    pass


def _client_information_payload() -> bytes:
    # locale, view distance 2, chat mode enabled, chat colors, all skin parts,
    # right main hand, text filtering off, server listings on.
    return (
        encode_string("zh_cn")
        + struct.pack(">b", 2)
        + encode_varint(0)
        + b"\x01"
        + bytes([0x7F])
        + encode_varint(1)
        + b"\x00"
        + b"\x01"
    )


class MinecraftBot:
    """A protocol-compliant idle player that answers server keep-alives.

    It never sends an unsolicited KeepAlive: Minecraft only allows the client
    to echo the server's KeepAlive ID. Resource packs are declined truthfully
    (the headless client cannot load them), and chunk batches are acknowledged
    with a modest desired rate.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        session: AuthSession,
        join_func: Callable[[AuthSession, str], None],
        keepalive_timeout_getter: Callable[[], int],
        on_online: Callable[[], None] | None = None,
        on_keepalive: Callable[[], None] | None = None,
        on_progress: Callable[[str], None] | None = None,
        logger: logging.Logger | None = None,
        connect_timeout: float = 6.0,
        poll_interval: float = 0.2,
    ):
        if port < 1 or port > 65535:
            raise ValueError("无效端口")
        self.host = host
        self.port = port
        self.session = session
        self.join_func = join_func
        self.keepalive_timeout_getter = keepalive_timeout_getter
        self.on_online = on_online
        self.on_keepalive = on_keepalive
        self.on_progress = on_progress
        self.log = logger or logging.getLogger("mc_relay.bot")
        self.connect_timeout = connect_timeout
        self.poll_interval = poll_interval
        self._monotonic = time.monotonic
        self._abort_event = threading.Event()
        self._abort_reason = ""
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._conn: PacketConnection | None = None
        self._state = "handshake"
        self._encryption_enabled = False
        self.reached_play = False
        self.keepalives_answered = 0
        self.keepalive_ids: list[int] = []
        self._brand_seen = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def request_stop(self, reason: str = "上游会话已停止") -> None:
        if self._abort_event.is_set():
            return
        self._abort_reason = reason
        self._abort_event.set()
        self.log.info("正在关闭上游连接：%s", reason)
        with self._sock_lock:
            sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _progress(self, text: str) -> None:
        if self.on_progress is not None:
            try:
                self.on_progress(text)
            except Exception:
                pass

    def _set_sock(self, sock: socket.socket) -> None:
        with self._sock_lock:
            if self._abort_event.is_set():
                try:
                    sock.close()
                except OSError:
                    pass
                raise BotStopped(self._abort_reason or "上游会话已停止")
            self._sock = sock

    def run(self) -> None:
        try:
            self._connect_tcp()
            if self._abort_event.is_set():
                raise BotStopped(self._abort_reason or "上游会话已停止")
            assert self._conn is not None
            self._send_login_start()
            self._run_packet_loop()
        except BotStopped:
            raise
        except ServerDisconnect:
            raise
        except KeepAliveTimeout:
            raise
        except AuthError:
            raise
        except (RelayProtocolError, OSError) as exc:
            if self._abort_event.is_set():
                raise BotStopped(self._abort_reason or "上游会话已停止") from exc
            if isinstance(exc, RelayProtocolError):
                raise
            raise ConnectionClosed(f"上游连接异常：{exc}") from exc
        finally:
            self._close()

    def _close(self) -> None:
        with self._sock_lock:
            sock = self._sock
            self._sock = None
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()
        elif sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _connect_tcp(self) -> None:
        self._progress(f"正在连接 {self.host}:{self.port}")
        try:
            infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ConnectionClosed(f"无法解析目标服务器地址 {self.host}：{exc}") from exc
        last_error: OSError | None = None
        for family, socktype, proto, _canonname, sockaddr in infos:
            if self._abort_event.is_set():
                raise BotStopped(self._abort_reason or "上游会话已停止")
            sock = socket.socket(family, socktype, proto)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if os.name == "nt" and hasattr(socket, "SIO_KEEPALIVE_VALS"):
                    try:
                        sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30_000, 5_000))
                    except OSError:
                        pass
                sock.settimeout(self.connect_timeout)
                self._set_sock(sock)
                sock.connect(sockaddr)
                if self._abort_event.is_set():
                    raise BotStopped(self._abort_reason or "上游会话已停止")
                self._conn = PacketConnection(sock)
                return
            except BotStopped:
                try:
                    sock.close()
                except OSError:
                    pass
                raise
            except OSError as exc:
                last_error = exc
                with self._sock_lock:
                    if self._sock is sock:
                        self._sock = None
                try:
                    sock.close()
                except OSError:
                    pass
        raise ConnectionClosed(f"无法连接上游 {self.host}:{self.port}：{last_error}")

    # ------------------------------------------------------------------
    # Packet loop
    # ------------------------------------------------------------------
    def _send_login_start(self) -> None:
        assert self._conn is not None
        try:
            profile_uuid = uuid.UUID(hex=self.session.profile.id)
        except ValueError as exc:
            raise ProtocolError("正版账号 UUID 无效") from exc
        self._conn.send_packet(
            0x00,
            encode_varint(SUPPORTED_PROTOCOL)
            + encode_string(self.host, max_chars=255)
            + struct.pack(">H", self.port)
            + encode_varint(2),
        )
        self._conn.send_packet(
            SB_LOGIN_START,
            encode_string(self.session.profile.name, max_chars=16) + profile_uuid.bytes,
        )
        self._state = "login"
        self.log.info(
            "已向 %s:%s 发送登录握手（协议 %d），账号 %s",
            self.host,
            self.port,
            SUPPORTED_PROTOCOL,
            self.session.profile.name,
        )

    def _run_packet_loop(self) -> None:
        assert self._conn is not None
        last_received = self._monotonic()
        while True:
            timeout_seconds = max(30, int(self.keepalive_timeout_getter()))
            deadline = last_received + timeout_seconds
            try:
                packet_id, payload = self._conn.recv_packet(
                    stop_event=self._abort_event,
                    deadline=deadline,
                    poll_interval=self.poll_interval,
                )
            except PacketTimeout as exc:
                raise KeepAliveTimeout(
                    f"超过 {timeout_seconds} 秒未收到服务器数据包，判定上游连接失效"
                ) from exc
            except ConnectionClosed as exc:
                if self._abort_event.is_set():
                    raise BotStopped(self._abort_reason or "上游会话已停止") from exc
                raise
            last_received = self._monotonic()
            if self._state == "login":
                self._handle_login(packet_id, payload)
            elif self._state == "config":
                self._handle_config(packet_id, payload)
            elif self._state == "play":
                self._handle_play(packet_id, payload)
            else:  # pragma: no cover - defensive
                raise ProtocolError(f"内部状态无效：{self._state}")

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------
    def _handle_login(self, packet_id: int, payload: bytes) -> None:
        assert self._conn is not None
        if packet_id == CB_LOGIN_DISCONNECT:
            reason = format_chat_json(ByteReader(payload).read_string(max_chars=32767, max_bytes=512 * 1024))
            raise ServerDisconnect(reason, state="login")
        if packet_id == CB_ENCRYPTION_REQUEST:
            if self._encryption_enabled:
                raise ProtocolError("服务器重复发送 Encryption Request")
            reader = ByteReader(payload)
            server_id = reader.read_string(max_chars=64, max_bytes=256)
            public_key = reader.read_bytearray(max_bytes=4096)
            verify_token = reader.read_bytearray(max_bytes=1024)
            reader.finish("Encryption Request")
            self._do_encryption(server_id, public_key, verify_token)
            return
        if packet_id == CB_LOGIN_SUCCESS:
            reader = ByteReader(payload)
            returned_uuid = reader.read_uuid()
            returned_name = reader.read_string(max_chars=16, max_bytes=64)
            if returned_uuid.hex != self.session.profile.id:
                self.log.warning(
                    "服务器返回的账号 UUID 与本地档案不同：%s（本地 %s）",
                    returned_uuid.hex,
                    self.session.profile.id,
                )
            if returned_name.lower() != self.session.profile.name.lower():
                self.log.warning(
                    "服务器返回的角色名与本地档案不同：%s（本地 %s）",
                    returned_name,
                    self.session.profile.name,
                )
            self._conn.send_packet(SB_LOGIN_ACKNOWLEDGED)
            self._state = "config"
            self.log.info("正版登录验证成功：%s，进入配置阶段", returned_name)
            self._progress("正版验证成功，正在同步服务器配置")
            self._send_client_information()
            return
        if packet_id == CB_SET_COMPRESSION:
            threshold = ByteReader(payload).read_varint()
            # Negative thresholds disable compression in vanilla; treat any
            # negative value as "off" rather than passing it into framing.
            self._conn.set_compression(threshold if threshold >= 0 else None)
            self.log.debug("服务器启用数据包压缩：阈值 %d", threshold)
            return
        if packet_id == CB_LOGIN_PLUGIN_REQUEST:
            reader = ByteReader(payload)
            message_id = reader.read_varint()
            channel = reader.read_string(max_chars=256, max_bytes=1024)
            self._conn.send_packet(
                SB_LOGIN_PLUGIN_RESPONSE, encode_varint(message_id) + b"\x00"
            )
            self.log.warning("服务器请求登录插件通道 %s；保活端不具备该插件，已按协议回复“未理解”", channel)
            return
        self.log.debug("登录阶段忽略未知数据包 0x%02x（%d 字节）", packet_id, len(payload))

    def _do_encryption(self, server_id: str, public_key: bytes, verify_token: bytes) -> None:
        assert self._conn is not None
        shared_secret = os.urandom(16)
        try:
            encrypted_secret, encrypted_token = encrypt_login_secret(
                public_key, shared_secret, verify_token
            )
        except Exception as exc:
            raise ProtocolError(f"无法使用服务器 RSA 公钥加密登录密钥：{exc}") from exc
        server_hash = minecraft_server_hash(server_id, shared_secret, public_key)
        self._progress("正在向 Mojang 会话服务器验证正版登录")
        # Authenticate with Mojang before revealing the encrypted secret. If
        # this fails, the server never receives a valid Encryption Response.
        self.join_func(self.session, server_hash)
        self._conn.send_packet(
            SB_ENCRYPTION_RESPONSE,
            encode_bytearray(encrypted_secret) + encode_bytearray(encrypted_token),
        )
        self._conn.enable_encryption(shared_secret)
        self._encryption_enabled = True
        self.log.info("已启用 Minecraft AES/CFB8 加密并发送加密握手响应")
        self._progress("加密握手完成，等待服务器确认登录")

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def _send_client_information(self) -> None:
        assert self._conn is not None
        self._conn.send_packet(SB_CONFIG_SETTINGS, _client_information_payload())

    def _handle_config(self, packet_id: int, payload: bytes) -> None:
        assert self._conn is not None
        if packet_id == CB_CONFIG_DISCONNECT:
            raise ServerDisconnect(format_nbt_reason(payload), state="config")
        if packet_id == CB_CONFIG_FINISH:
            self._conn.send_packet(SB_CONFIG_FINISH)
            self._state = "play"
            self.reached_play = True
            self.log.info("服务器配置阶段完成，保活端已在线")
            if self.on_online is not None:
                self.on_online()
            return
        if packet_id == CB_CONFIG_KEEPALIVE:
            value = ByteReader(payload).read_i64()
            self._conn.send_packet(SB_CONFIG_KEEPALIVE, payload[:8])
            self._mark_keepalive(value, stage="配置")
            return
        if packet_id == CB_CONFIG_PING:
            value = ByteReader(payload).read_i32()
            self._conn.send_packet(SB_CONFIG_PONG, struct.pack(">i", value))
            self.log.debug("已应答配置阶段 Ping：%d", value)
            return
        if packet_id == CB_CONFIG_ADD_RESOURCE_PACK:
            self._decline_resource_pack(payload, reply_packet=SB_CONFIG_RESOURCE_PACK_RECEIVE, stage="配置")
            return
        if packet_id == CB_CONFIG_CUSTOM_PAYLOAD:
            self._note_custom_payload(payload)
            return
        if packet_id in (
            CB_CONFIG_REGISTRY,
            CB_CONFIG_REMOVE_RESOURCE_PACK,
            CB_CONFIG_FEATURE_FLAGS,
            CB_CONFIG_TAGS,
        ):
            return
        self.log.debug("配置阶段忽略未知数据包 0x%02x（%d 字节）", packet_id, len(payload))

    # ------------------------------------------------------------------
    # Play
    # ------------------------------------------------------------------
    def _handle_play(self, packet_id: int, payload: bytes) -> None:
        assert self._conn is not None
        if packet_id == CB_PLAY_KEEPALIVE:
            if len(payload) != 8:
                raise ProtocolError("KeepAlive 数据包长度不是 8 字节")
            value = struct.unpack(">q", payload)[0]
            self._conn.send_packet(SB_PLAY_KEEPALIVE, payload)
            self._mark_keepalive(value, stage="游戏")
            return
        if packet_id == CB_PLAY_KICK:
            raise ServerDisconnect(format_nbt_reason(payload), state="play")
        if packet_id == CB_PLAY_START_CONFIGURATION:
            self._conn.send_packet(SB_PLAY_CONFIGURATION_ACKNOWLEDGED)
            self._state = "config"
            self.log.info("服务器要求重新进入配置阶段")
            self._send_client_information()
            return
        if packet_id == CB_PLAY_PING:
            value = ByteReader(payload).read_i32()
            self._conn.send_packet(SB_PLAY_PONG, struct.pack(">i", value))
            self.log.debug("已应答游戏阶段 Ping：%d", value)
            return
        if packet_id == CB_PLAY_CHUNK_BATCH_START:
            self._conn.send_packet(
                SB_PLAY_CHUNK_BATCH_RECEIVED,
                struct.pack(">f", DESIRED_CHUNKS_PER_TICK),
            )
            return
        if packet_id == CB_PLAY_ADD_RESOURCE_PACK:
            self._decline_resource_pack(payload, reply_packet=SB_PLAY_RESOURCE_PACK_RECEIVE, stage="游戏")
            return
        if packet_id == CB_PLAY_CUSTOM_PAYLOAD:
            self._note_custom_payload(payload)
            return
        if packet_id == CB_PLAY_LOGIN:
            self.log.debug("收到 Join Game，保持在线并忽略世界数据")
            return
        # Movement, chunk, entity, inventory, chat and scoreboard packets need
        # no response from an idle client.

    def _mark_keepalive(self, value: int, *, stage: str) -> None:
        self.keepalives_answered += 1
        self.keepalive_ids.append(value)
        if len(self.keepalive_ids) > 32:
            del self.keepalive_ids[:16]
        self.log.debug("已原样应答%s阶段 KeepAlive：%d", stage, value)
        if self.on_keepalive is not None:
            try:
                self.on_keepalive()
            except Exception:
                pass

    def _decline_resource_pack(self, payload: bytes, *, reply_packet: int, stage: str) -> None:
        assert self._conn is not None
        try:
            reader = ByteReader(payload)
            pack_uuid = reader.read_uuid()
            _url = reader.read_string(max_chars=4096, max_bytes=8192)
            _hash = reader.read_string(max_chars=256, max_bytes=512)
            forced = reader.read_bool()
        except ProtocolError as exc:
            self.log.warning("%s阶段资源包请求解析失败，已忽略：%s", stage, exc)
            return
        self._conn.send_packet(
            reply_packet, pack_uuid.bytes + encode_varint(RESOURCE_PACK_DECLINED)
        )
        self.log.warning(
            "服务器%s阶段%s资源包 %s；保活端不加载资源包，已按协议回复“拒绝”",
            stage,
            "强制" if forced else "可选",
            pack_uuid,
        )

    def _note_custom_payload(self, payload: bytes) -> None:
        if self._brand_seen:
            return
        try:
            channel = ByteReader(payload).read_string(max_chars=256, max_bytes=1024)
        except ProtocolError:
            return
        if channel == "minecraft:brand":
            self._brand_seen = True
            self.log.debug("服务器已发送品牌信息")
