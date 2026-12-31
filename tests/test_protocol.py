from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import time
import uuid
import zlib

import pytest

from mc_relay.protocol import (
    ByteReader,
    PacketConnection,
    PacketTimeout,
    ProtocolError,
    _try_extract_frame,
    build_handshake_frame,
    decode_varint,
    encode_frame,
    encode_string,
    encode_varint,
    format_chat_json,
    format_nbt_reason,
    minecraft_server_hash,
    parse_handshake_body,
    parse_login_start_body,
    rewrite_handshake,
)


@pytest.mark.parametrize("value", [0, 1, 127, 128, 255, 300, 25565, 765, 2_147_483_647])
def test_varint_roundtrip(value: int) -> None:
    encoded = encode_varint(value)
    assert len(encoded) <= 5
    decoded, end = decode_varint(encoded)
    assert (decoded, end) == (value, len(encoded))


def test_varint_negative_and_truncated() -> None:
    assert encode_varint(-1) == b"\xff\xff\xff\xff\x0f"
    assert decode_varint(b"\xff\xff\xff\xff\x0f")[0] == 0xFFFFFFFF
    with pytest.raises(ValueError):
        decode_varint(b"\x80")
    with pytest.raises(ProtocolError):
        decode_varint(b"\x80\x80\x80\x80\x80\x00")


def test_byte_reader_bounds_and_strings() -> None:
    reader = ByteReader(encode_string("你好") + struct.pack(">q", -5))
    assert reader.read_string() == "你好"
    assert reader.read_i64() == -5
    reader.finish()
    with pytest.raises(ProtocolError):
        ByteReader(b"\x01").read(2)
    with pytest.raises(ProtocolError):
        ByteReader(b"\x02").read_bool()


@pytest.mark.parametrize("threshold", [None, 0, 1, 32, 1000])
def test_frame_encode_decode_roundtrip(threshold: int | None) -> None:
    payload = os.urandom(300)
    frame = encode_frame(0x17, payload, compression_threshold=threshold)
    buffer = bytearray(frame)
    extracted = _try_extract_frame(buffer, compression_threshold=threshold)
    assert extracted is not None
    packet_id, decoded, consumed = extracted
    assert (packet_id, decoded, consumed) == (0x17, payload, len(frame))


def test_uncompressed_frame_with_compression_enabled_has_zero_data_length() -> None:
    frame = encode_frame(0x02, b"small", compression_threshold=128)
    buffer = bytearray(frame)
    body_length, pos = decode_varint(frame)
    body = frame[pos : pos + body_length]
    assert decode_varint(body)[0] == 0
    assert _try_extract_frame(buffer, compression_threshold=128)[:2] == (0x02, b"small")


def test_frame_partial_and_oversize() -> None:
    frame = encode_frame(0x01, b"abc", compression_threshold=None)
    assert _try_extract_frame(bytearray(frame[:-1]), compression_threshold=None) is None
    with pytest.raises(ProtocolError):
        _try_extract_frame(bytearray(encode_varint(8 * 1024 * 1024 + 1)), compression_threshold=None)
    bad = encode_varint(1) + b"\x80"
    with pytest.raises(ProtocolError):
        _try_extract_frame(bytearray(bad), compression_threshold=None)


def test_decompression_length_mismatch_rejected() -> None:
    body = b"\x7f" + b"x" * 10
    compressed = zlib.compress(body)
    inner = encode_varint(999) + compressed
    frame = encode_varint(len(inner)) + inner
    with pytest.raises(ProtocolError):
        _try_extract_frame(bytearray(frame), compression_threshold=1)


def test_packet_connection_encryption_compression_and_poll_preservation() -> None:
    left, right = socket.socketpair()
    try:
        client = PacketConnection(left)
        server = PacketConnection(right)
        secret = os.urandom(16)
        client.enable_encryption(secret)
        server.enable_encryption(secret)
        client.set_compression(16)
        server.set_compression(16)
        payload = os.urandom(200)
        client.send_packet(0x42, payload)
        assert server.recv_packet(deadline=__import__("time").monotonic() + 2) == (0x42, payload)

        server.send_packet(0x10, b"hello")
        assert client.recv_packet(deadline=time.monotonic() + 2) == (0x10, b"hello")
    finally:
        left.close()
        right.close()


def test_packet_connection_partial_frame_survives_poll_timeout() -> None:
    left, right = socket.socketpair()
    try:
        client = PacketConnection(left)
        server = PacketConnection(right)
        payload = os.urandom(200)
        frame = encode_frame(0x10, payload)
        server.sock.sendall(frame[:1])
        with pytest.raises(PacketTimeout):
            client.recv_packet(deadline=time.monotonic() + 0.05, poll_interval=0.01)
        server.sock.sendall(frame[1:])
        assert client.recv_packet(deadline=time.monotonic() + 2) == (0x10, payload)
    finally:
        left.close()
        right.close()


def test_handshake_parse_rewrite_and_login_start() -> None:
    body = (
        b"\x00"
        + encode_varint(765)
        + encode_string("local.test\x00FML3\x00")
        + struct.pack(">H", 25565)
        + encode_varint(2)
    )
    info = parse_handshake_body(body)
    assert info.protocol_version == 765
    assert info.next_state == 2
    rewritten = rewrite_handshake(info, "3c3u.org", 25565)
    length, pos = decode_varint(rewritten)
    parsed = parse_handshake_body(rewritten[pos : pos + length])
    assert parsed.server_address == "3c3u.org\x00FML3\x00"
    assert parsed.server_port == 25565
    assert parsed.next_state == 2
    with pytest.raises(ProtocolError):
        parse_handshake_body(body + b"\x00")

    uid = uuid.uuid4()
    login = parse_login_start_body(b"\x00" + encode_string("Player") + uid.bytes)
    assert login.username == "Player"
    assert login.uuid == uid
    with pytest.raises(ProtocolError):
        parse_login_start_body(b"\x01" + encode_string("Player") + uid.bytes)


def test_handshake_accepts_transfer_intent() -> None:
    body = (
        b"\x00"
        + encode_varint(774)
        + encode_string("3c3u.org")
        + struct.pack(">H", 25565)
        + encode_varint(3)
    )
    info = parse_handshake_body(body)
    assert (info.protocol_version, info.next_state) == (774, 3)
    rewritten = rewrite_handshake(info, "127.0.0.1", 25565)
    length, pos = decode_varint(rewritten)
    parsed = parse_handshake_body(rewritten[pos : pos + length])
    assert (parsed.protocol_version, parsed.next_state) == (774, 3)


def test_login_start_parser_supports_multiple_protocol_versions() -> None:
    uid = uuid.uuid4()
    # 1.8-style Login Start: name only (protocol 760 and older).
    legacy = parse_login_start_body(b"\x00" + encode_string("Legacy"), protocol_version=760)
    assert (legacy.username, legacy.uuid) == ("Legacy", None)

    # 1.19.3-1.20.1: Has-UUID flag + optional UUID.
    no_uuid = parse_login_start_body(
        b"\x00" + encode_string("Optional") + b"\x00", protocol_version=762
    )
    assert (no_uuid.username, no_uuid.uuid) == ("Optional", None)
    with_uuid = parse_login_start_body(
        b"\x00" + encode_string("Optional") + b"\x01" + uid.bytes, protocol_version=762
    )
    assert (with_uuid.username, with_uuid.uuid) == ("Optional", uid)

    # 1.20.2-1.20.4 and 1.21.11 (774): name + UUID. Unknown trailing fields
    # from future/newer protocols must not break the account gate.
    for protocol in (764, 765, 774, 775):
        parsed = parse_login_start_body(
            b"\x00" + encode_string("Modern") + uid.bytes + b"\x00\x01future-extra",
            protocol_version=protocol,
        )
        assert (parsed.username, parsed.uuid) == ("Modern", uid)

    with pytest.raises(ProtocolError):
        parse_login_start_body(b"\x00" + encode_string("Modern"), protocol_version=774)


def test_handshake_frame_builder_matches_rewrite() -> None:
    frame = build_handshake_frame(765, "3c3u.org", 25565, 1)
    length, pos = decode_varint(frame)
    info = parse_handshake_body(frame[pos : pos + length])
    assert (info.protocol_version, info.server_address, info.server_port, info.next_state) == (
        765,
        "3c3u.org",
        25565,
        1,
    )


def test_minecraft_server_hash_uses_signed_twos_complement() -> None:
    public_key = b"public-key-bytes"
    server_id = ""
    for counter in range(1000):
        secret = counter.to_bytes(16, "big")
        digest = hashlib.sha1(server_id.encode() + secret + public_key).digest()
        if digest[0] & 0x80:
            break
    else:  # pragma: no cover
        pytest.fail("failed to find a negative digest")
    number = int.from_bytes(digest, "big", signed=True)
    expected = "-" + format(-number, "x")
    assert minecraft_server_hash(server_id, secret, public_key) == expected


def test_chat_json_flattening() -> None:
    raw = json.dumps(
        {"text": "已断开：", "extra": [{"text": "测试", "color": "red"}, " 消息"]},
        ensure_ascii=False,
    )
    assert format_chat_json(raw) == "已断开：测试 消息"
    assert format_chat_json("not-json") == "not-json"


def _nbt_string(name: str, value: str) -> bytes:
    name_raw = name.encode()
    value_raw = value.encode()
    return (
        b"\x08"
        + struct.pack(">H", len(name_raw))
        + name_raw
        + struct.pack(">H", len(value_raw))
        + value_raw
    )


def test_nbt_disconnect_reason() -> None:
    payload = b"\x0a" + _nbt_string("text", "你已被服务器移出") + b"\x00"
    assert format_nbt_reason(payload) == "你已被服务器移出"
    extra_name = b"extra"
    nested = (
        b"\x0a"
        + _nbt_string("text", "原因：")
        + b"\x09"
        + struct.pack(">H", len(extra_name))
        + extra_name
        + b"\x0a"
        + struct.pack(">i", 2)
        + _nbt_string("text", "测试")
        + b"\x00"
        + _nbt_string("text", "结束")
        + b"\x00"
        + b"\x00"
    )
    assert format_nbt_reason(nested) == "原因：测试结束"
    assert isinstance(format_nbt_reason(b"\xffbad"), str)
