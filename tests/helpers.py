"""Test doubles: a protocol-speaking fake Minecraft server and fake OAuth HTTP."""

from __future__ import annotations

import copy
import json
import os
import socket
import struct
import threading
import time
import uuid
from typing import Any, Callable

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from mc_relay.auth import (
    MC_ENTITLEMENTS_URL,
    MC_LOGIN_URL,
    MC_PROFILE_URL,
    MS_DEVICE_CODE_URL,
    MS_TOKEN_URL,
    SESSION_JOIN_URL,
    XBOX_AUTH_URL,
    XSTS_AUTH_URL,
    AuthManager,
)
from mc_relay.bot import _client_information_payload
from mc_relay.protocol import (
    ByteReader,
    ConnectionClosed,
    PacketConnection,
    PacketTimeout,
    ProtocolError,
    encode_bytearray,
    encode_string,
    encode_varint,
    format_nbt_reason,
)
from mc_relay.secure_store import TokenStore


def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 8.0,
    interval: float = 0.02,
    message: str = "condition",
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"等待超时：{message}（最后结果：{last!r}）")


def free_tcp_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


class FakeHttp:
    """Injectable HTTP double for AuthManager tests."""

    def __init__(self, routes: dict[str, Any]):
        self.routes = routes
        self.calls: list[tuple[str, str, Any]] = []
        self._lock = threading.Lock()

    def _resolve(self, method: str, url: str, payload: Any) -> dict[str, Any]:
        with self._lock:
            self.calls.append((method, url, copy.deepcopy(payload)))
        if url not in self.routes:
            raise AssertionError(f"FakeHttp 未配置路由：{method} {url}")
        response = self.routes[url]
        if isinstance(response, list):
            if not response:
                raise AssertionError(f"FakeHttp 路由响应已用尽：{url}")
            response = response.pop(0)
        if callable(response):
            response = response(payload)
        if isinstance(response, BaseException):
            raise response
        return copy.deepcopy(response)

    def post_form(self, url: str, form: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return self._resolve("POST_FORM", url, form)

    def post_json(
        self,
        url: str,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._resolve("POST_JSON", url, {"body": body, "headers": headers or {}})

    def get_json(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        return self._resolve("GET", url, {"headers": headers or {}})


def auth_routes(
    *,
    profile_id: str = "11223344556677889900aabbccddeeff",
    profile_name: str = "RelayTester",
    refresh_token: str = "ms-refresh-token-1",
    mc_token: str = "mc-access-token-1",
    expires_in: int = 86400,
) -> dict[str, Any]:
    return {
        MS_DEVICE_CODE_URL: {
            "device_code": "device-code-secret",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://www.microsoft.com/link",
            "expires_in": 900,
            "interval": 0.01,
            "message": "test",
        },
        MS_TOKEN_URL: {
            "access_token": "ms-access-token-1",
            "refresh_token": refresh_token,
            "expires_in": 3600,
        },
        XBOX_AUTH_URL: {
            "Token": "xbl-token",
            "DisplayClaims": {"xui": [{"uhs": "userhash"}]},
        },
        XSTS_AUTH_URL: {
            "Token": "xsts-token",
            "DisplayClaims": {"xui": [{"uhs": "userhash"}]},
        },
        MC_LOGIN_URL: {
            "access_token": mc_token,
            "expires_in": expires_in,
            "token_type": "Bearer",
        },
        MC_ENTITLEMENTS_URL: {
            "items": [{"name": "product_minecraft"}, {"name": "game_minecraft"}]
        },
        MC_PROFILE_URL: {"id": profile_id, "name": profile_name},
        SESSION_JOIN_URL: {},
    }


def make_authenticated_manager(
    tmp_path,
    *,
    client_id: str = "11111111-1111-4111-8111-111111111111",
    profile_id: str = "11223344556677889900aabbccddeeff",
    profile_name: str = "RelayTester",
    clock_value: float = 1_800_000_000.0,
    **route_overrides: Any,
) -> tuple[AuthManager, FakeHttp, Any]:
    routes = auth_routes(profile_id=profile_id, profile_name=profile_name)
    routes.update(route_overrides)
    http = FakeHttp(routes)
    auth = AuthManager(
        TokenStore(tmp_path / "auth.dat"),
        http=http,
        sleep_func=lambda _seconds: None,
        clock=lambda: clock_value,
    )
    device = auth.start_device_flow(client_id)
    session = auth.complete_device_login(device, client_id)
    return auth, http, session


class FakeMinecraftServer:
    """A tiny 1.20.4 protocol server for keep-alive and relay integration tests.

    It performs a real RSA/AES login exchange (but intentionally does not call
    Mojang), sends Set Compression, completes the configuration state, and
    then sends periodic KeepAlives. A play-state plugin message on channel
    ``test:echo`` is echoed back, which proves opaque relay of game packets.
    """

    def __init__(
        self,
        *,
        keepalive_interval: float = 0.15,
        compression_threshold: int = 64,
        config_ping: bool = True,
    ):
        self.keepalive_interval = keepalive_interval
        self.compression_threshold = compression_threshold
        self.config_ping = config_ping
        self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        self.public_der = self._private_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(32)
        self._listener.settimeout(0.2)
        self.host = "127.0.0.1"
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._sessions: list[_FakeSession] = []
        self._next_sid = 0
        self.records: list[dict[str, Any]] = []
        self.active_logins: set[int] = set()
        self.max_active_logins = 0
        self.keepalives_received: list[tuple[int, int]] = []
        self.status_handshakes: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="fake-mc-accept", daemon=True
        )
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                sock, addr = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._next_sid += 1
                sid = self._next_sid
                session = _FakeSession(self, sock, sid)
                self._sessions.append(session)
            threading.Thread(
                target=session.run, name=f"fake-mc-session-{sid}", daemon=True
            ).start()

    def next_login_id(self) -> int:
        with self._lock:
            if not self.records:
                raise AssertionError("尚无登录记录")
            return int(self.records[-1]["id"])

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "records": copy.deepcopy(self.records),
                "active_logins": sorted(self.active_logins),
                "max_active_logins": self.max_active_logins,
                "keepalives_received": list(self.keepalives_received),
                "status_handshakes": copy.deepcopy(self.status_handshakes),
                "errors": list(self.errors),
            }

    def play_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r for r in self.records if r.get("play")]

    def drop_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions)
        for session in sessions:
            session.close()

    def close(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self.drop_all()
        self._accept_thread.join(timeout=2.0)

    def _register_login(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.records.append(record)
            self.active_logins.add(record["id"])
            self.max_active_logins = max(self.max_active_logins, len(self.active_logins))

    def _close_login(self, sid: int) -> None:
        with self._lock:
            self.active_logins.discard(sid)
            for record in self.records:
                if record["id"] == sid:
                    record["closed"] = True

    def _mark_play(self, sid: int) -> None:
        with self._lock:
            for record in self.records:
                if record["id"] == sid:
                    record["play"] = True

    def _record_keepalive(self, sid: int, value: int) -> None:
        with self._lock:
            self.keepalives_received.append((sid, value))

    def _record_status(self, host: str, port: int, protocol: int) -> None:
        with self._lock:
            self.status_handshakes.append(
                {"host": host, "port": port, "protocol": protocol}
            )

    def _record_error(self, text: str) -> None:
        with self._lock:
            self.errors.append(text)


class _FakeSession:
    def __init__(self, server: FakeMinecraftServer, sock: socket.socket, sid: int):
        self.server = server
        self.sock = sock
        self.sid = sid
        self.conn = PacketConnection(sock)
        self.stop = threading.Event()
        self._closed = False
        self._keepalive_value = 0
        self._login_started = False

    def close(self) -> None:
        self.stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def run(self) -> None:
        try:
            self._run()
        except (ConnectionClosed, PacketTimeout, OSError):
            pass
        except Exception as exc:  # noqa: BLE001
            if not self.stop.is_set() and not self.server._stop.is_set():
                self.server._record_error(f"session {self.sid}: {exc!r}")
        finally:
            self.close()
            self.conn.close()
            if self._login_started:
                self.server._close_login(self.sid)

    def _recv(self, timeout: float = 5.0) -> tuple[int, bytes]:
        return self.conn.recv_packet(
            stop_event=self.stop, deadline=time.monotonic() + timeout, poll_interval=0.05
        )

    def _run(self) -> None:
        packet_id, payload = self._recv()
        if packet_id != 0x00:
            raise ProtocolError("expected handshake")
        reader = ByteReader(payload)
        protocol_version = reader.read_varint()
        host = reader.read_string(max_chars=255, max_bytes=1024)
        port = reader.read_u16()
        next_state = reader.read_varint()
        reader.finish("handshake")
        if next_state == 1:
            self._handle_status(host, port, protocol_version)
            return
        if next_state not in (2, 3):
            raise ProtocolError("invalid next_state")
        self._handle_login(host, port, protocol_version)

    def _handle_status(self, host: str, port: int, protocol_version: int) -> None:
        self.server._record_status(host, port, protocol_version)
        packet_id, _payload = self._recv()
        if packet_id != 0x00:
            return
        response = {
            "version": {"name": "Fake 1.20.4", "protocol": 765},
            "players": {"max": 100, "online": 1, "sample": []},
            "description": {"text": "fake server status"},
        }
        self.conn.send_packet(0x00, encode_string(json.dumps(response)))
        while not self.stop.is_set():
            try:
                packet_id, payload = self._recv(timeout=5.0)
            except (PacketTimeout, ConnectionClosed):
                return
            if packet_id == 0x01 and len(payload) == 8:
                self.conn.send_packet(0x01, payload)
            else:
                return

    def _handle_login(self, host: str, port: int, protocol_version: int) -> None:
        packet_id, payload = self._recv()
        if packet_id != 0x00:
            raise ProtocolError("expected Login Start")
        reader = ByteReader(payload)
        username = reader.read_string(max_chars=16, max_bytes=64)
        player_uuid = reader.read_uuid()
        reader.finish("login start")
        self._login_started = True
        self.server._register_login(
            {
                "id": self.sid,
                "host": host,
                "port": port,
                "protocol": protocol_version,
                "username": username,
                "uuid": player_uuid.hex,
                "play": False,
                "closed": False,
                "compressed": False,
            }
        )
        verify_token = b"\x12\x34\x56\x78"
        self.conn.send_packet(
            0x01,
            encode_string("")
            + encode_bytearray(self.server.public_der)
            + encode_bytearray(verify_token),
        )
        packet_id, payload = self._recv()
        if packet_id != 0x01:
            raise ProtocolError("expected Encryption Response")
        reader = ByteReader(payload)
        encrypted_secret = reader.read_bytearray(max_bytes=1024)
        encrypted_token = reader.read_bytearray(max_bytes=1024)
        reader.finish("encryption response")
        secret = self.server._private_key.decrypt(encrypted_secret, padding.PKCS1v15())
        token = self.server._private_key.decrypt(encrypted_token, padding.PKCS1v15())
        if token != verify_token:
            raise ProtocolError("verify token mismatch")
        if len(secret) != 16:
            raise ProtocolError("shared secret length invalid")
        self.conn.enable_encryption(secret)
        if self.server.compression_threshold is not None:
            self.conn.send_packet(0x03, encode_varint(self.server.compression_threshold))
            self.conn.set_compression(self.server.compression_threshold)
            with self.server._lock:
                for record in self.server.records:
                    if record["id"] == self.sid:
                        record["compressed"] = True
        self.conn.send_packet(
            0x02,
            player_uuid.bytes + encode_string(username) + encode_varint(0),
        )
        packet_id, payload = self._recv()
        if packet_id != 0x03:
            raise ProtocolError("expected Login Acknowledged")

        # Configuration state.
        self.conn.send_packet(0x05, b"\x0a\x00")  # empty anonymous NBT registry
        self.conn.send_packet(0x08, encode_varint(1) + encode_string("minecraft:vanilla"))
        if self.server.config_ping:
            self.conn.send_packet(0x04, struct.pack(">i", 4242))
        self.conn.send_packet(0x02)
        config_saw_pong = False
        while True:
            packet_id, payload = self._recv()
            if packet_id == 0x00:
                continue
            if packet_id == 0x04:
                config_saw_pong = struct.unpack(">i", payload[:4])[0] == 4242
                continue
            if packet_id == 0x03:
                self.conn.send_packet(0x03, payload[:8])
                continue
            if packet_id == 0x02:
                break
        if self.server.config_ping and not config_saw_pong:
            self.server._record_error(f"session {self.sid}: config pong missing")
        self.server._mark_play(self.sid)
        with self.server._lock:
            for record in self.server.records:
                if record["id"] == self.sid:
                    record["config_pong"] = config_saw_pong
        self._play_loop()

    def _play_loop(self) -> None:
        self.conn.sock.settimeout(None)
        next_keepalive = time.monotonic() + 0.05
        while not self.stop.is_set():
            now = time.monotonic()
            if now >= next_keepalive:
                self._keepalive_value += 1
                self.conn.send_packet(
                    0x24, struct.pack(">q", self._keepalive_value)
                )
                next_keepalive = now + self.server.keepalive_interval
            try:
                packet_id, payload = self.conn.recv_packet(
                    stop_event=self.stop,
                    deadline=time.monotonic() + 0.04,
                    poll_interval=0.02,
                )
            except PacketTimeout:
                continue
            if packet_id == 0x15:
                if len(payload) == 8:
                    self.server._record_keepalive(
                        self.sid, struct.unpack(">q", payload)[0]
                    )
            elif packet_id == 0x10:
                # Echo custom payloads back on the clientbound channel.
                self.conn.send_packet(0x18, payload)
            elif packet_id == 0x24:
                pass
            else:
                # Other legitimate client packets (chunk batch ack, resource
                # pack result, movement, etc.) need no server-side response.
                pass


def client_login_and_echo(
    host: str,
    port: int,
    *,
    username: str,
    profile_uuid: str,
    handshake_host: str = "local.test",
    handshake_port: int = 25565,
    echo_payload: bytes = b"relay-check",
    protocol_version: int = 765,
    timeout: float = 10.0,
    echo_received_event: threading.Event | None = None,
    release_event: threading.Event | None = None,
) -> bytes:
    """Act as a local Minecraft client through the relay.

    The helper uses the 1.20.4 login/configuration packet flow. Setting
    ``protocol_version`` lets tests prove that the local proxy does not reject
    a non-765 handshake before relaying it; the fake server likewise does not
    implement version translation.
    """

    sock = socket.create_connection((host, port), timeout=timeout)
    conn = PacketConnection(sock)
    deadline = time.monotonic() + timeout
    try:
        conn.send_packet(
            0x00,
            encode_varint(protocol_version)
            + encode_string(handshake_host)
            + struct.pack(">H", handshake_port)
            + encode_varint(2),
        )
        conn.send_packet(
            0x00,
            encode_string(username) + uuid.UUID(hex=profile_uuid).bytes,
        )
        state = "login"
        while time.monotonic() < deadline:
            packet_id, payload = conn.recv_packet(
                deadline=deadline, poll_interval=0.05
            )
            if state == "login":
                if packet_id == 0x00:
                    reason = ByteReader(payload).read_string(
                        max_chars=32767, max_bytes=512 * 1024
                    )
                    raise AssertionError(f"客户端登录被拒绝：{reason}")
                if packet_id == 0x01:
                    reader = ByteReader(payload)
                    _server_id = reader.read_string(max_chars=64, max_bytes=256)
                    public_key = reader.read_bytearray(max_bytes=4096)
                    verify_token = reader.read_bytearray(max_bytes=1024)
                    public = serialization.load_der_public_key(public_key)
                    secret = os.urandom(16)
                    enc_secret = public.encrypt(secret, padding.PKCS1v15())
                    enc_token = public.encrypt(verify_token, padding.PKCS1v15())
                    conn.send_packet(
                        0x01,
                        encode_bytearray(enc_secret) + encode_bytearray(enc_token),
                    )
                    conn.enable_encryption(secret)
                elif packet_id == 0x03:
                    threshold = ByteReader(payload).read_varint()
                    conn.set_compression(threshold)
                elif packet_id == 0x02:
                    conn.send_packet(0x03)
                    state = "config"
                    conn.send_packet(0x00, _client_information_payload())
            elif state == "config":
                if packet_id == 0x01:
                    raise AssertionError(f"配置阶段被拒绝：{format_nbt_reason(payload)}")
                if packet_id == 0x03:
                    conn.send_packet(0x03, payload[:8])
                elif packet_id == 0x04:
                    conn.send_packet(0x04, payload[:4])
                elif packet_id == 0x02:
                    conn.send_packet(0x02)
                    state = "play"
                    conn.send_packet(0x10, encode_string("test:echo") + echo_payload)
            elif state == "play":
                if packet_id == 0x1B:
                    raise AssertionError(f"游戏阶段被踢出：{format_nbt_reason(payload)}")
                if packet_id == 0x24:
                    conn.send_packet(0x15, payload[:8])
                elif packet_id == 0x33:
                    conn.send_packet(0x24, payload[:4])
                elif packet_id == 0x18:
                    reader = ByteReader(payload)
                    channel = reader.read_string(max_chars=256, max_bytes=1024)
                    if channel == "test:echo":
                        if echo_received_event is not None:
                            echo_received_event.set()
                        if release_event is not None:
                            release_event.wait(timeout=5.0)
                        return reader.read(reader.remaining)
        raise TimeoutError("等待中继回显超时")
    finally:
        conn.close()
