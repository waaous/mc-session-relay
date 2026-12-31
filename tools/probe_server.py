"""Read-only connectivity probe for a Minecraft Java server.

It performs a Server List Ping and then stops at the Encryption Request of the
login state. No Microsoft credentials are used, no session-join request is
sent, and no authenticated player joins the server.
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mc_relay.protocol import (  # noqa: E402
    ByteReader,
    ConnectionClosed,
    PacketConnection,
    PacketTimeout,
    ProtocolError,
    encode_string,
    encode_varint,
    format_chat_json,
)


def _handshake_payload(protocol_version: int, host: str, port: int, next_state: int) -> bytes:
    return (
        encode_varint(protocol_version)
        + encode_string(host)
        + struct.pack(">H", port)
        + encode_varint(next_state)
    )


def probe_status(host: str, port: int, timeout: float, protocol_version: int) -> None:
    sock = socket.create_connection((host, port), timeout=timeout)
    conn = PacketConnection(sock)
    try:
        conn.send_packet(0x00, _handshake_payload(protocol_version, host, port, 1))
        conn.send_packet(0x00)
        deadline = time.monotonic() + timeout
        packet_id, payload = conn.recv_packet(deadline=deadline)
        if packet_id != 0x00:
            raise RuntimeError(f"状态响应包 ID 异常：0x{packet_id:02x}")
        data = json.loads(ByteReader(payload).read_string(max_chars=32767, max_bytes=1024 * 1024))
        version = data.get("version", {})
        players = data.get("players", {})
        print(
            f"状态查询成功：{version.get('name')} / 协议 {version.get('protocol')}；"
            f"在线 {players.get('online')} / 上限 {players.get('max')}"
        )
        start = time.monotonic()
        nonce = int(time.time() * 1000)
        conn.send_packet(0x01, struct.pack(">q", nonce))
        pong_id, pong_payload = conn.recv_packet(deadline=time.monotonic() + timeout)
        if pong_id != 0x01 or pong_payload != struct.pack(">q", nonce):
            raise RuntimeError("Pong 响应不匹配")
        print(f"Ping/Pong 往返：{(time.monotonic() - start) * 1000:.1f} ms")
    finally:
        conn.close()


def probe_login_phase(host: str, port: int, timeout: float, protocol_version: int) -> None:
    name = "Probe" + uuid.uuid4().hex[:6]
    profile_uuid = uuid.uuid4()
    sock = socket.create_connection((host, port), timeout=timeout)
    conn = PacketConnection(sock)
    try:
        conn.send_packet(0x00, _handshake_payload(protocol_version, host, port, 2))
        conn.send_packet(0x00, encode_string(name) + profile_uuid.bytes)
        packet_id, payload = conn.recv_packet(deadline=time.monotonic() + timeout)
        if packet_id == 0x00:
            reason = format_chat_json(
                ByteReader(payload).read_string(max_chars=32767, max_bytes=512 * 1024)
            )
            print(f"服务器在登录阶段直接断开：{reason}")
            return
        if packet_id == 0x01:
            reader = ByteReader(payload)
            server_id = reader.read_string(max_chars=64, max_bytes=256)
            public_key = reader.read_bytearray(max_bytes=4096)
            verify_token = reader.read_bytearray(max_bytes=1024)
            # 1.20.5+ appends Should Authenticate (boolean). It is irrelevant
            # to read-only probing but must not make the probe fail.
            extra = ""
            if reader.remaining == 1:
                extra = f"；Should Authenticate={reader.read_bool()}"
            else:
                reader.finish("Encryption Request")
            print(
                "登录阶段响应：Encryption Request（在线模式校验已启用）\n"
                f"  serverId 长度：{len(server_id)}；RSA 公钥 DER：{len(public_key)} 字节；"
                f"verify token：{len(verify_token)} 字节{extra}\n"
                "  已检测到正版加密握手；探测到此为止，未提交任何账号信息或会话加入请求。"
            )
            return
        print(f"登录阶段收到未预期包：0x{packet_id:02x}（{len(payload)} 字节）")
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Minecraft Java server connectivity probe")
    parser.add_argument("--host", default="3c3u.org")
    parser.add_argument("--port", type=int, default=25565)
    parser.add_argument("--protocol", type=int, default=765, help="handshake protocol version (default: 765)")
    parser.add_argument("--timeout", type=float, default=8.0)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1–65535 之间")
    if not 1 <= args.protocol <= 10000:
        parser.error("协议版本必须是正整数")
    print(f"目标：{args.host}:{args.port}（登录握手协议 {args.protocol}）")
    try:
        probe_status(args.host, args.port, args.timeout, args.protocol)
        probe_login_phase(args.host, args.port, args.timeout, args.protocol)
    except (OSError, RuntimeError, ConnectionClosed, PacketTimeout, ProtocolError, ValueError) as exc:
        print(f"探测失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
