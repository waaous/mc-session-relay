"""Minecraft Java wire primitives for the 1.20.4 keep-alive endpoint.

Only the packet shapes needed by the headless keep-alive client and the local
handshake sniffer are parsed. Everything after the local client's Login Start
is relayed as an opaque, ordered byte stream, so local clients may use any
protocol version accepted by the target server.
"""

from __future__ import annotations

import hashlib
import json
import socket
import struct
import threading
import uuid
import zlib
from dataclasses import dataclass
from typing import Any

from .constants import SUPPORTED_PROTOCOL

MAX_FRAME_SIZE = 8 * 1024 * 1024
MAX_UNCOMPRESSED_SIZE = 16 * 1024 * 1024
MAX_RX_BUFFER = MAX_FRAME_SIZE + 64


class RelayProtocolError(Exception):
    """Base error for protocol/transport failures."""


class ProtocolError(RelayProtocolError):
    """Malformed or illegal packet data."""


class ConnectionClosed(RelayProtocolError):
    """The peer closed the TCP connection."""


class PacketTimeout(RelayProtocolError):
    """No complete packet arrived before the deadline."""


class ServerDisconnect(RelayProtocolError):
    """The server sent a protocol-level disconnect packet."""

    def __init__(self, reason: str, *, state: str):
        self.reason = reason
        self.state = state
        super().__init__(reason)


# ---------------------------------------------------------------------------
# VarInt / basic types
# ---------------------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        part = value & 0x7F
        value >>= 7
        if value:
            out.append(part | 0x80)
        else:
            out.append(part)
            return bytes(out)


def decode_varint(data: bytes | bytearray | memoryview, offset: int = 0) -> tuple[int, int]:
    """Decode a protocol VarInt (max 5 bytes)."""

    value = 0
    for index in range(5):
        if offset + index >= len(data):
            raise ValueError("truncated VarInt")
        byte = data[offset + index]
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, offset + index + 1
    raise ProtocolError("VarInt 超过 5 个字节")


def encode_string(value: str, *, max_chars: int = 32767) -> bytes:
    if len(value) > max_chars:
        raise ProtocolError("字符串过长")
    raw = value.encode("utf-8")
    return encode_varint(len(raw)) + raw


def encode_bytearray(value: bytes) -> bytes:
    return encode_varint(len(value)) + value


class ByteReader:
    """Bounds-checked reader for packet payloads."""

    def __init__(self, data: bytes | bytearray | memoryview, *, initial_offset: int = 0):
        self.data = bytes(data)
        self.pos = initial_offset

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def read(self, count: int) -> bytes:
        if count < 0 or self.pos + count > len(self.data):
            raise ProtocolError("数据包长度不足")
        out = self.data[self.pos : self.pos + count]
        self.pos += count
        return out

    def read_varint(self) -> int:
        value, new_pos = decode_varint(self.data, self.pos)
        self.pos = new_pos
        return value

    def read_string(self, *, max_chars: int = 32767, max_bytes: int = 4 * 1024 * 1024) -> str:
        length = self.read_varint()
        if length > max_bytes:
            raise ProtocolError("字符串字节长度超出限制")
        raw = self.read(length)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError("字符串不是有效的 UTF-8") from exc
        if len(text) > max_chars:
            raise ProtocolError("字符串字符长度超出限制")
        return text

    def read_bytearray(self, *, max_bytes: int = 1024 * 1024) -> bytes:
        length = self.read_varint()
        if length > max_bytes:
            raise ProtocolError("字节数组长度超出限制")
        return self.read(length)

    def read_bool(self) -> bool:
        value = self.read(1)[0]
        if value not in (0, 1):
            raise ProtocolError("布尔值编码无效")
        return bool(value)

    def read_u8(self) -> int:
        return self.read(1)[0]

    def read_i8(self) -> int:
        return struct.unpack(">b", self.read(1))[0]

    def read_u16(self) -> int:
        return struct.unpack(">H", self.read(2))[0]

    def read_i32(self) -> int:
        return struct.unpack(">i", self.read(4))[0]

    def read_i64(self) -> int:
        return struct.unpack(">q", self.read(8))[0]

    def read_uuid(self) -> uuid.UUID:
        return uuid.UUID(bytes=self.read(16))

    def finish(self, label: str = "数据包") -> None:
        if self.remaining != 0:
            raise ProtocolError(f"{label}末尾存在 {self.remaining} 个未解析字节")


# ---------------------------------------------------------------------------
# Framing and compression
# ---------------------------------------------------------------------------


def encode_frame(
    packet_id: int,
    payload: bytes = b"",
    *,
    compression_threshold: int | None = None,
) -> bytes:
    body = encode_varint(packet_id) + payload
    if compression_threshold is None:
        return encode_varint(len(body)) + body
    if len(body) >= compression_threshold:
        compressed = zlib.compress(body)
        inner = encode_varint(len(body)) + compressed
    else:
        inner = b"\x00" + body
    return encode_varint(len(inner)) + inner


def _decode_frame_body(
    frame: bytes,
    *,
    compression_threshold: int | None,
) -> tuple[int, bytes]:
    if compression_threshold is None:
        raw = frame
    else:
        try:
            data_length, pos = decode_varint(frame, 0)
        except ValueError as exc:
            raise ProtocolError("压缩帧头不完整") from exc
        if data_length > MAX_UNCOMPRESSED_SIZE:
            raise ProtocolError("解压后数据包过大")
        if data_length == 0:
            raw = frame[pos:]
        else:
            try:
                raw = zlib.decompress(frame[pos:])
            except zlib.error as exc:
                raise ProtocolError("zlib 解压失败") from exc
            if len(raw) != data_length:
                raise ProtocolError("解压长度与声明长度不一致")
    if not raw:
        raise ProtocolError("空数据包")
    try:
        packet_id, pos = decode_varint(raw, 0)
    except ValueError as exc:
        raise ProtocolError("数据包 ID 不完整") from exc
    return packet_id, raw[pos:]


def _try_extract_frame(
    buffer: bytearray,
    *,
    compression_threshold: int | None,
) -> tuple[int, bytes, int] | None:
    """Return (packet_id, payload, consumed_bytes) if a full frame is buffered."""

    if not buffer:
        return None
    # A frame length is at most 3 bytes for the protocol's size limits.
    length_value = 0
    length_bytes = 0
    for index in range(min(len(buffer), 4)):
        byte = buffer[index]
        length_value |= (byte & 0x7F) << (7 * index)
        length_bytes += 1
        if not byte & 0x80:
            break
    else:
        if len(buffer) >= 4:
            raise ProtocolError("数据帧长度 VarInt 非法或过长")
        return None
    if length_bytes == 4 and buffer[length_bytes - 1] & 0x80:
        raise ProtocolError("数据帧长度 VarInt 非法或过长")
    if length_value == 0:
        raise ProtocolError("空数据帧")
    if length_value > MAX_FRAME_SIZE:
        raise ProtocolError(f"数据帧过大（{length_value} 字节）")
    total = length_bytes + length_value
    if len(buffer) < total:
        return None
    frame = bytes(buffer[length_bytes:total])
    packet_id, payload = _decode_frame_body(
        frame, compression_threshold=compression_threshold
    )
    return packet_id, payload, total


class PacketConnection:
    """Buffered, optionally encrypted/compressed packet stream over a socket.

    Incoming bytes are buffered so a poll timeout can never split a frame and
    corrupt the stream. Encryption is AES/CFB8 with key == IV == shared secret,
    as required by the Minecraft Java protocol.
    """

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.compression_threshold: int | None = None
        self._encryptor = None
        self._decryptor = None
        self._buffer = bytearray()
        self._send_lock = threading.Lock()

    def enable_encryption(self, shared_secret: bytes) -> None:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

        try:
            from cryptography.hazmat.decrepit.ciphers.modes import CFB8
        except ImportError:  # cryptography < 43
            from cryptography.hazmat.primitives.ciphers.modes import CFB8

        if len(shared_secret) != 16:
            raise ProtocolError("AES 共享密钥必须为 16 字节")
        cipher = Cipher(algorithms.AES(shared_secret), CFB8(shared_secret))
        self._encryptor = cipher.encryptor()
        self._decryptor = cipher.decryptor()

    def set_compression(self, threshold: int | None) -> None:
        if threshold is not None and threshold < 0:
            threshold = None
        self.compression_threshold = threshold

    def _outbound(self, frame: bytes) -> bytes:
        if self._encryptor is None:
            return frame
        return self._encryptor.update(frame)

    def send_packet(self, packet_id: int, payload: bytes = b"") -> None:
        frame = encode_frame(
            packet_id,
            payload,
            compression_threshold=self.compression_threshold,
        )
        data = self._outbound(frame)
        with self._send_lock:
            # recv_packet() uses a short socket timeout for cooperative polling;
            # sending is infrequent and small, so give each write a safe timeout.
            self.sock.settimeout(5.0)
            self.sock.sendall(data)

    def send_raw(self, data: bytes) -> None:
        with self._send_lock:
            self.sock.settimeout(5.0)
            self.sock.sendall(self._outbound(data))

    def recv_packet(
        self,
        *,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
        poll_interval: float = 0.2,
    ) -> tuple[int, bytes]:
        """Receive one packet, preserving partial frames across poll timeouts."""

        import time

        while True:
            extracted = _try_extract_frame(
                self._buffer,
                compression_threshold=self.compression_threshold,
            )
            if extracted is not None:
                packet_id, payload, consumed = extracted
                del self._buffer[:consumed]
                return packet_id, payload
            if stop_event is not None and stop_event.is_set():
                raise ConnectionClosed("连接已停止")
            now = time.monotonic()
            remaining = None if deadline is None else deadline - now
            if remaining is not None and remaining <= 0:
                raise PacketTimeout("等待数据包超时")
            if len(self._buffer) > MAX_RX_BUFFER:
                raise ProtocolError("接收缓冲区超过限制")
            wait = poll_interval if remaining is None else min(poll_interval, remaining)
            self.sock.settimeout(max(0.001, wait))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionClosed("对端关闭了 TCP 连接")
            if self._decryptor is not None:
                chunk = self._decryptor.update(chunk)
            self._buffer.extend(chunk)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Encryption helpers (online-mode login)
# ---------------------------------------------------------------------------


def minecraft_server_hash(server_id: str, shared_secret: bytes, public_key: bytes) -> str:
    """Return the signed two's-complement SHA-1 hex digest used by Mojang."""

    digest = hashlib.sha1(
        server_id.encode("utf-8") + shared_secret + public_key
    ).digest()
    number = int.from_bytes(digest, "big", signed=True)
    if number < 0:
        return "-" + format(-number, "x")
    return format(number, "x")


def encrypt_login_secret(
    public_key_der: bytes, shared_secret: bytes, verify_token: bytes
) -> tuple[bytes, bytes]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    public_key = serialization.load_der_public_key(public_key_der)
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise ProtocolError("服务器公钥不是 RSA 公钥")
    encrypted_secret = public_key.encrypt(shared_secret, padding.PKCS1v15())
    encrypted_token = public_key.encrypt(verify_token, padding.PKCS1v15())
    return encrypted_secret, encrypted_token


# ---------------------------------------------------------------------------
# Chat / disconnect component helpers
# ---------------------------------------------------------------------------


def _flatten_component(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_flatten_component(item) for item in node)
    if isinstance(node, dict):
        parts: list[str] = []
        if isinstance(node.get("text"), str):
            parts.append(node["text"])
        elif isinstance(node.get("translate"), str):
            parts.append(node["translate"])
        if "with" in node:
            parts.append(_flatten_component(node["with"]))
        if "extra" in node:
            parts.append(_flatten_component(node["extra"]))
        return "".join(parts)
    return str(node)


def format_chat_json(raw: str) -> str:
    """Flatten a JSON text component into readable text."""

    text = raw
    try:
        component = json.loads(raw)
        text = _flatten_component(component)
    except (ValueError, TypeError):
        pass
    text = " ".join(text.replace("\r", "\n").split())
    return text[:800] if text else "服务器未提供断开原因"


class _NBTReader:
    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def _take(self, count: int) -> bytes:
        if count < 0 or self.pos + count > len(self.data):
            raise ProtocolError("NBT 数据不完整")
        out = self.data[self.pos : self.pos + count]
        self.pos += count
        return out

    def _u8(self) -> int:
        return self._take(1)[0]

    def _i16(self) -> int:
        return struct.unpack(">h", self._take(2))[0]

    def _i32(self) -> int:
        return struct.unpack(">i", self._take(4))[0]

    def _string(self) -> str:
        length = struct.unpack(">H", self._take(2))[0]
        raw = self._take(length)
        return raw.decode("utf-8", errors="replace")

    def _payload(self, tag_type: int, depth: int) -> Any:
        if depth > 48:
            raise ProtocolError("NBT 嵌套过深")
        if tag_type == 0:
            return None
        if tag_type == 1:
            return struct.unpack(">b", self._take(1))[0]
        if tag_type == 2:
            return self._i16()
        if tag_type == 3:
            return self._i32()
        if tag_type == 4:
            return struct.unpack(">q", self._take(8))[0]
        if tag_type == 5:
            return struct.unpack(">f", self._take(4))[0]
        if tag_type == 6:
            return struct.unpack(">d", self._take(8))[0]
        if tag_type == 7:
            length = self._i32()
            if not 0 <= length <= 16 * 1024 * 1024:
                raise ProtocolError("NBT 字节数组长度无效")
            return self._take(length)
        if tag_type == 8:
            return self._string()
        if tag_type == 9:
            element_type = self._u8()
            length = self._i32()
            if not 0 <= length <= 1024 * 1024:
                raise ProtocolError("NBT 列表长度无效")
            return [self._payload(element_type, depth + 1) for _ in range(length)]
        if tag_type == 10:
            result: dict[str, Any] = {}
            while True:
                child_type = self._u8()
                if child_type == 0:
                    return result
                name = self._string()
                result[name] = self._payload(child_type, depth + 1)
        if tag_type == 11:
            length = self._i32()
            if not 0 <= length <= 4 * 1024 * 1024:
                raise ProtocolError("NBT 整型数组长度无效")
            return [self._i32() for _ in range(length)]
        if tag_type == 12:
            length = self._i32()
            if not 0 <= length <= 2 * 1024 * 1024:
                raise ProtocolError("NBT 长整型数组长度无效")
            return [struct.unpack(">q", self._take(8))[0] for _ in range(length)]
        raise ProtocolError(f"未知 NBT 标签类型 {tag_type}")


def format_nbt_reason(payload: bytes) -> str:
    """Read the text from a 1.20.3+ network-NBT disconnect component.

    Falls back to a printable UTF-8 scan so an unusual server encoding still
    yields a useful log line instead of hiding the disconnect reason.
    """

    if not payload:
        return "服务器未提供断开原因"
    for named in (False, True):
        try:
            reader = _NBTReader(payload)
            root_type = reader._u8()
            if root_type != 10:
                continue
            if named:
                reader._string()
            component = reader._payload(root_type, 0)
            text = " ".join(_flatten_component(component).replace("\r", "\n").split())
            if text:
                return text[:800]
        except Exception:
            continue
    fallback = payload.decode("utf-8", errors="ignore")
    fallback = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in fallback)
    fallback = " ".join(fallback.split())
    return fallback[:800] if fallback else "无法解析服务器断开原因"


# ---------------------------------------------------------------------------
# Handshake / Login Start sniffing for the local proxy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HandshakeInfo:
    protocol_version: int
    server_address: str
    server_port: int
    next_state: int


def parse_handshake_body(body: bytes) -> HandshakeInfo:
    reader = ByteReader(body)
    if reader.read_varint() != 0x00:
        raise ProtocolError("握手包 ID 不是 0x00")
    protocol_version = reader.read_varint()
    server_address = reader.read_string(max_chars=255, max_bytes=1024)
    server_port = reader.read_u16()
    next_state = reader.read_varint()
    reader.finish("握手包")
    # 1 = status, 2 = login, 3 = transfer (introduced in 1.20.5).
    if next_state not in (1, 2, 3):
        raise ProtocolError("握手 next_state 无效")
    return HandshakeInfo(protocol_version, server_address, server_port, next_state)


def build_handshake_body(
    protocol_version: int,
    server_address: str,
    server_port: int,
    next_state: int,
) -> bytes:
    if not 1 <= server_port <= 65535:
        raise ProtocolError("握手端口无效")
    return (
        b"\x00"
        + encode_varint(protocol_version)
        + encode_string(server_address, max_chars=255)
        + struct.pack(">H", server_port)
        + encode_varint(next_state)
    )


def build_handshake_frame(
    protocol_version: int,
    target_host: str,
    target_port: int,
    next_state: int,
    *,
    preserve_suffix: str = "",
) -> bytes:
    host = target_host + preserve_suffix
    body = build_handshake_body(protocol_version, host, target_port, next_state)
    return encode_varint(len(body)) + body


def rewrite_handshake(info: HandshakeInfo, target_host: str, target_port: int) -> bytes:
    """Rewrite the virtual host/port while preserving extra Forge-style suffix."""

    suffix = ""
    if "\x00" in info.server_address:
        suffix = info.server_address[info.server_address.index("\x00") :]
    if len(target_host) + len(suffix) > 255:
        raise ProtocolError("改写后的服务器地址超过 255 个字符")
    return build_handshake_frame(
        info.protocol_version,
        target_host,
        target_port,
        info.next_state,
        preserve_suffix=suffix,
    )


@dataclass(frozen=True)
class LoginStartInfo:
    username: str
    uuid: uuid.UUID | None


def parse_login_start_body(
    body: bytes, *, protocol_version: int = SUPPORTED_PROTOCOL
) -> LoginStartInfo:
    """Parse the account fields needed for the local same-account gate.

    Login Start has changed across Java Edition versions:

    * protocol <= 760 (1.19.2 and older): Name only
    * protocol 761-763 (1.19.3-1.20.1): Name + Has-UUID flag + optional UUID
    * protocol >= 764 (1.20.2+): Name + UUID

    Any trailing fields introduced by newer clients are deliberately ignored
    here; the original Login Start frame is forwarded byte-for-byte. The
    helper is only used to answer "is this the same account?".
    """

    reader = ByteReader(body)
    if reader.read_varint() != 0x00:
        raise ProtocolError("Login Start 包 ID 不是 0x00")
    username = reader.read_string(max_chars=16, max_bytes=64)
    if protocol_version >= 764:
        player_uuid: uuid.UUID | None = reader.read_uuid()
    elif protocol_version >= 761:
        has_uuid = reader.read_bool()
        player_uuid = reader.read_uuid() if has_uuid else None
    else:
        player_uuid = None
    if not username:
        raise ProtocolError("用户名为空")
    return LoginStartInfo(username, player_uuid)
