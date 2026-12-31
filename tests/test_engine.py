from __future__ import annotations

import json
import queue
import socket
import struct
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from mc_relay.auth import MinecraftProfile
from mc_relay.config import AppConfig, validate_config
from mc_relay.engine import RelayEngine, RuntimeStatus, login_matches_profile
from mc_relay.protocol import (
    ByteReader,
    LoginStartInfo,
    PacketConnection,
    RelayProtocolError,
    format_chat_json,
    encode_string,
    encode_varint,
)

from .helpers import (
    FakeMinecraftServer,
    client_login_and_echo,
    free_tcp_port,
    make_authenticated_manager,
    wait_until,
)

CLIENT_ID = "11111111-1111-4111-8111-111111111111"
PROFILE_ID = "11223344556677889900aabbccddeeff"
PROFILE_NAME = "RelayTester"


@pytest.fixture
def server():
    srv = FakeMinecraftServer(keepalive_interval=0.12)
    try:
        yield srv
    finally:
        srv.close()


def _make_config(tmp_path: Path, server: FakeMinecraftServer, **overrides) -> AppConfig:
    listen_port = overrides.pop("listen_port", free_tcp_port())
    base = AppConfig(
        target_host="127.0.0.1",
        target_port=server.port,
        listen_host="127.0.0.1",
        listen_port=listen_port,
        protocol_version=765,
        oauth_client_id=CLIENT_ID,
        auto_reconnect=True,
        reconnect_initial_seconds=0.2,
        reconnect_max_seconds=0.5,
        reconnect_jitter=0.0,
        keepalive_auto_response=True,
        keepalive_timeout_seconds=30,
        log_level="DEBUG",
        log_file=str(tmp_path / "relay.log"),
    )
    return validate_config(replace(base, **overrides), base_dir=tmp_path)


def _make_engine(tmp_path: Path, server: FakeMinecraftServer, **overrides):
    config = _make_config(tmp_path, server, **overrides)
    auth, http, session = make_authenticated_manager(
        tmp_path,
        client_id=CLIENT_ID,
        profile_id=PROFILE_ID,
        profile_name=PROFILE_NAME,
    )
    statuses: list[RuntimeStatus] = []
    lock = threading.Lock()

    def on_status(snapshot: RuntimeStatus) -> None:
        with lock:
            statuses.append(snapshot)

    engine = RelayEngine(config, auth, on_status=on_status)
    return engine, auth, http, session, statuses, config


def _wait_online(engine: RelayEngine, timeout: float = 8.0) -> RuntimeStatus:
    wait_until(
        lambda: engine.status.phase == "online_idle",
        timeout=timeout,
        message=f"engine online_idle; current={engine.status}",
    )
    return engine.status


def _wait_stopped(engine: RelayEngine, timeout: float = 8.0) -> RuntimeStatus:
    wait_until(
        lambda: not engine.running,
        timeout=timeout,
        message=f"engine stopped; current={engine.status}",
    )
    return engine.status


def test_bot_connects_online_answers_keepalive_and_cleanly_stops(server, tmp_path: Path) -> None:
    engine, auth, _http, _session, statuses, config = _make_engine(tmp_path, server)
    assert engine.start() is True
    status = _wait_online(engine)
    assert status.listener == "listening"
    assert status.upstream == "online"
    assert status.mode == "keepalive"
    assert status.listener_address == f"127.0.0.1:{config.listen_port}"
    assert status.target == f"127.0.0.1:{server.port}"
    assert any(s.phase == "connecting" for s in statuses)
    assert any(s.phase == "online_idle" for s in statuses)

    wait_until(
        lambda: len(server.snapshot()["keepalives_received"]) >= 2,
        timeout=8.0,
        message="server keepalive replies",
    )
    wait_until(lambda: engine.status.keepalives_answered >= 2, timeout=5.0, message="engine keepalive count")
    snap = server.snapshot()
    assert len(snap["records"]) == 1
    record = snap["records"][0]
    assert record["protocol"] == 765
    assert record["host"] == "127.0.0.1"
    assert record["port"] == server.port
    assert record["username"] == PROFILE_NAME
    assert record["uuid"] == PROFILE_ID
    assert record["play"] is True
    assert record["compressed"] is True
    assert record["config_pong"] is True
    assert snap["max_active_logins"] == 1
    assert snap["errors"] == []
    assert auth.has_saved_login() is True

    engine.stop(wait=True, timeout=5.0)
    final = _wait_stopped(engine)
    assert final.phase == "stopped"
    assert final.running is False
    assert final.listener == "stopped"
    assert final.upstream == "disconnected"
    assert final.relay_client is None
    assert final.error is None
    wait_until(
        lambda: len(server.snapshot()["active_logins"]) == 0,
        timeout=5.0,
        message="server session closed after stop",
    )
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", config.listen_port), timeout=0.5)

    # The account mutex and listener must be released, allowing a clean restart.
    assert engine.start() is True
    _wait_online(engine)
    wait_until(lambda: len(server.play_records()) >= 2, timeout=8.0, message="second bot session")
    engine.stop(wait=True, timeout=5.0)
    _wait_stopped(engine)
    wait_until(lambda: len(server.snapshot()["active_logins"]) == 0, timeout=5.0)


@pytest.mark.parametrize("client_protocol", [765, 774])
def test_local_client_handoff_relays_encrypted_traffic_then_resumes_bot(
    server, tmp_path: Path, client_protocol: int
) -> None:
    engine, _auth, _http, _session, _statuses, config = _make_engine(tmp_path, server)
    assert engine.start()
    _wait_online(engine)
    first = server.play_records()[0]
    assert first["id"] == 1

    echo_received = threading.Event()
    release_client = threading.Event()
    result: queue.Queue = queue.Queue()

    def run_client() -> None:
        try:
            echoed = client_login_and_echo(
                "127.0.0.1",
                config.listen_port,
                username=PROFILE_NAME,
                profile_uuid=PROFILE_ID,
                handshake_host="local.test",
                handshake_port=25565,
                echo_payload=b"relay-check-123",
                protocol_version=client_protocol,
                echo_received_event=echo_received,
                release_event=release_client,
            )
            result.put(("ok", echoed))
        except Exception as exc:  # noqa: BLE001
            result.put(("error", repr(exc)))

    client_thread = threading.Thread(target=run_client, daemon=True)
    client_thread.start()
    assert echo_received.wait(8.0), f"echo not received; engine={engine.status}; server={server.snapshot()}"

    wait_until(
        lambda: engine.status.phase == "relay",
        timeout=5.0,
        message=f"relay phase; current={engine.status}",
    )
    wait_until(
        lambda: len(server.play_records()) >= 2,
        timeout=5.0,
        message=f"client session in play; server={server.snapshot()}",
    )
    wait_until(
        lambda: engine.status.bytes_client_to_server > 0 and engine.status.bytes_server_to_client > 0,
        timeout=5.0,
        message="relay byte counters",
    )
    relay_status = engine.status
    assert relay_status.mode == "relay"
    assert relay_status.upstream == "relay"
    assert relay_status.relay_client is not None
    assert relay_status.listener == "listening"
    assert relay_status.auth_name == PROFILE_NAME

    snap_while_relaying = server.snapshot()
    records = snap_while_relaying["records"]
    assert len(records) == 2
    bot_record, client_record = records[0], records[1]
    assert bot_record["id"] == 1 and bot_record["closed"] is True
    assert client_record["id"] == 2 and client_record["play"] is True
    # The local client said "local.test"; the proxy rewrote it to the target.
    assert client_record["host"] == "127.0.0.1"
    assert client_record["port"] == server.port
    assert client_record["username"] == PROFILE_NAME
    assert client_record["uuid"] == PROFILE_ID
    assert client_record["protocol"] == client_protocol
    # Single-account invariant: the tool's bot was closed before the client
    # logged in, so the server never held two sessions for this account.
    assert snap_while_relaying["max_active_logins"] == 1
    assert snap_while_relaying["active_logins"] == [client_record["id"]]
    assert snap_while_relaying["errors"] == []

    release_client.set()
    client_thread.join(timeout=5.0)
    assert not client_thread.is_alive()
    outcome, value = result.get(timeout=2.0)
    assert outcome == "ok", value
    assert value == b"relay-check-123"

    wait_until(
        lambda: engine.status.phase == "online_idle" and len(server.play_records()) >= 3,
        timeout=10.0,
        message=f"bot resume; engine={engine.status}; server={server.snapshot()}",
    )
    wait_until(
        lambda: any(sid == 3 for sid, _value in server.snapshot()["keepalives_received"]),
        timeout=8.0,
        message="resumed bot keepalive",
    )
    wait_until(lambda: len(server.snapshot()["active_logins"]) == 1, timeout=5.0)
    snap_after = server.snapshot()
    assert max(snap_after["max_active_logins"], 1) == 1
    assert snap_after["max_active_logins"] == 1
    assert snap_after["active_logins"] == [3]
    assert snap_after["errors"] == []
    assert engine.status.relay_client is None
    assert engine.status.mode == "keepalive"
    assert engine.status.phase == "online_idle"

    engine.stop(wait=True, timeout=5.0)
    _wait_stopped(engine)
    wait_until(lambda: len(server.snapshot()["active_logins"]) == 0, timeout=5.0)


def test_login_gate_accepts_old_and_modern_login_start_variants() -> None:
    profile = MinecraftProfile(PROFILE_ID, PROFILE_NAME)
    profile_uuid = uuid.UUID(hex=PROFILE_ID)
    assert login_matches_profile(LoginStartInfo(PROFILE_NAME, profile_uuid), profile)
    assert login_matches_profile(LoginStartInfo(PROFILE_NAME.upper(), profile_uuid), profile)
    # Old clients (or 1.19.3-1.20.1 with Has-UUID=false) only expose a name.
    assert login_matches_profile(LoginStartInfo(PROFILE_NAME, None), profile)
    assert not login_matches_profile(LoginStartInfo("DifferentUser", profile_uuid), profile)
    assert not login_matches_profile(LoginStartInfo(PROFILE_NAME, uuid.uuid4()), profile)


def test_mismatched_local_client_is_rejected_and_bot_stays_online(server, tmp_path: Path) -> None:
    engine, _auth, _http, _session, _statuses, config = _make_engine(tmp_path, server)
    assert engine.start()
    _wait_online(engine)
    baseline_keepalives = len(server.snapshot()["keepalives_received"])

    sock = socket.create_connection(("127.0.0.1", config.listen_port), timeout=3.0)
    conn = PacketConnection(sock)
    try:
        conn.send_packet(
            0x00,
            encode_varint(765)
            + encode_string("local.test")
            + struct.pack(">H", 25565)
            + encode_varint(2),
        )
        conn.send_packet(
            0x00,
            encode_string("DifferentUser") + uuid.uuid4().bytes,
        )
        packet_id, payload = conn.recv_packet(deadline=time.monotonic() + 5.0)
        assert packet_id == 0x00
        reason = format_chat_json(
            ByteReader(payload).read_string(max_chars=32767, max_bytes=512 * 1024)
        )
        assert "不一致" in reason
        assert "保活连接保持在线" in reason
    finally:
        conn.close()

    wait_until(
        lambda: len(server.snapshot()["keepalives_received"]) > baseline_keepalives + 1,
        timeout=6.0,
        message="bot keepalives continue after rejecting mismatched client",
    )
    snap = server.snapshot()
    assert len(snap["records"]) == 1
    assert snap["active_logins"] == [1]
    assert snap["max_active_logins"] == 1
    assert engine.status.phase == "online_idle"
    assert engine.status.mode == "keepalive"
    assert engine.status.relay_client is None

    engine.stop(wait=True, timeout=5.0)
    _wait_stopped(engine)


def test_status_ping_uses_temporary_upstream_without_interrupting_bot(server, tmp_path: Path) -> None:
    engine, _auth, _http, _session, _statuses, config = _make_engine(tmp_path, server)
    assert engine.start()
    _wait_online(engine)

    sock = socket.create_connection(("127.0.0.1", config.listen_port), timeout=3.0)
    conn = PacketConnection(sock)
    try:
        conn.send_packet(
            0x00,
            encode_varint(765)
            + encode_string("local.test")
            + struct.pack(">H", 25565)
            + encode_varint(1),
        )
        conn.send_packet(0x00)
        packet_id, payload = conn.recv_packet(deadline=time.monotonic() + 5.0)
        assert packet_id == 0x00
        response = json.loads(
            ByteReader(payload).read_string(max_chars=32767, max_bytes=1024 * 1024)
        )
        assert response["version"]["protocol"] == 765
        assert response["description"]["text"] == "fake server status"
        conn.send_packet(0x01, struct.pack(">q", 123456789))
        pong_id, pong_payload = conn.recv_packet(deadline=time.monotonic() + 5.0)
        assert (pong_id, pong_payload) == (0x01, struct.pack(">q", 123456789))
    finally:
        conn.close()

    wait_until(
        lambda: len(server.snapshot()["status_handshakes"]) >= 1,
        timeout=5.0,
        message="status request reached fake server",
    )
    snap = server.snapshot()
    assert snap["status_handshakes"][-1]["host"] == "127.0.0.1"
    assert snap["status_handshakes"][-1]["protocol"] == 765
    assert len(snap["records"]) == 1
    assert snap["max_active_logins"] == 1
    assert engine.status.phase == "online_idle"
    assert engine.status.mode == "keepalive"

    engine.stop(wait=True, timeout=5.0)
    _wait_stopped(engine)


def test_auto_reconnect_after_upstream_drop(server, tmp_path: Path) -> None:
    engine, _auth, _http, _session, _statuses, _config = _make_engine(tmp_path, server)
    assert engine.start()
    _wait_online(engine)
    first_id = server.play_records()[0]["id"]
    server.drop_all()
    wait_until(
        lambda: len(server.play_records()) >= 2 and engine.status.phase == "online_idle",
        timeout=8.0,
        message=f"auto reconnect; engine={engine.status}; server={server.snapshot()}",
    )
    second = server.play_records()[1]
    assert second["id"] != first_id
    wait_until(
        lambda: any(sid == second["id"] for sid, _value in server.snapshot()["keepalives_received"]),
        timeout=6.0,
        message="keepalive on reconnected bot",
    )
    assert engine.running is True
    assert server.snapshot()["max_active_logins"] == 1

    engine.stop(wait=True, timeout=5.0)
    _wait_stopped(engine)


def test_auto_reconnect_disabled_stops_cleanly_after_drop(server, tmp_path: Path) -> None:
    engine, _auth, _http, _session, _statuses, _config = _make_engine(
        tmp_path, server, auto_reconnect=False
    )
    assert engine.start()
    _wait_online(engine)
    server.drop_all()
    final = _wait_stopped(engine, timeout=8.0)
    assert final.phase == "error"
    assert final.error is not None and "自动重连已关闭" in final.error
    assert len(server.play_records()) == 1
    wait_until(lambda: len(server.snapshot()["active_logins"]) == 0, timeout=5.0)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", engine._config.listen_port), timeout=0.5)


def test_second_engine_for_same_account_is_blocked_by_session_mutex(server, tmp_path: Path) -> None:
    engine1, auth, http, _session, _statuses, _config = _make_engine(tmp_path, server)
    assert engine1.start()
    _wait_online(engine1)

    config2 = _make_config(tmp_path, server, listen_port=free_tcp_port())
    statuses2: list[RuntimeStatus] = []
    engine2 = RelayEngine(config2, auth, on_status=statuses2.append)
    assert engine2.start()
    final2 = _wait_stopped(engine2, timeout=8.0)
    assert final2.phase == "error"
    assert final2.error is not None and "另一个" in final2.error
    assert engine1.status.phase == "online_idle"
    baseline = len(server.snapshot()["keepalives_received"])
    wait_until(
        lambda: len(server.snapshot()["keepalives_received"]) > baseline + 1,
        timeout=6.0,
        message="first engine keeps running after second engine is rejected",
    )
    assert len(server.snapshot()["records"]) == 1
    assert server.snapshot()["max_active_logins"] == 1

    engine1.stop(wait=True, timeout=5.0)
    _wait_stopped(engine1)


def test_disconnect_during_client_relay_closes_listener_and_upstream(server, tmp_path: Path) -> None:
    engine, _auth, _http, _session, _statuses, config = _make_engine(tmp_path, server)
    assert engine.start()
    _wait_online(engine)

    sock = socket.create_connection(("127.0.0.1", config.listen_port), timeout=3.0)
    conn = PacketConnection(sock)
    conn.send_packet(
        0x00,
        encode_varint(765)
        + encode_string("local.test")
        + struct.pack(">H", 25565)
        + encode_varint(2),
    )
    conn.send_packet(0x00, encode_string(PROFILE_NAME) + uuid.UUID(hex=PROFILE_ID).bytes)
    try:
        wait_until(
            lambda: engine.status.phase == "relay" and len(server.snapshot()["active_logins"]) == 1,
            timeout=8.0,
            message=f"client relay started; engine={engine.status}; server={server.snapshot()}",
        )
        assert server.snapshot()["active_logins"] == [2]
        assert server.snapshot()["max_active_logins"] == 1
        engine.stop(wait=True, timeout=5.0)
        final = _wait_stopped(engine)
        assert final.phase == "stopped"
        assert final.listener == "stopped"
        assert final.relay_client is None
        wait_until(
            lambda: len(server.snapshot()["active_logins"]) == 0,
            timeout=5.0,
            message="upstream client session closed on disconnect",
        )
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", config.listen_port), timeout=0.5)
        # The local client's connection must also be closed by the tool. It
        # may still have the encryption request buffered, so drain until EOF.
        with pytest.raises((OSError, ConnectionError, RelayProtocolError)):
            drain_deadline = time.monotonic() + 2.0
            while time.monotonic() < drain_deadline:
                conn.recv_packet(
                    stop_event=None, deadline=drain_deadline, poll_interval=0.05
                )
    finally:
        conn.close()


def test_duplicate_login_messages_increase_backoff() -> None:
    from mc_relay.protocol import ServerDisconnect

    engine = object.__new__(RelayEngine)
    engine._random = __import__("random").Random(0)
    engine._config = AppConfig(
        reconnect_initial_seconds=0.2,
        reconnect_max_seconds=0.5,
        reconnect_jitter=0.0,
    )
    err = ServerDisconnect("You are already logged in from another location", state="play")
    assert engine._looks_like_duplicate_login(err) is True
    assert engine._compute_backoff(1, duplicate=True) == 60.0
    assert engine._compute_backoff(1, duplicate=False) == 0.2
    assert engine._compute_backoff(2, duplicate=False) == 0.4
    assert engine._compute_backoff(20, duplicate=False) == 0.5
    assert engine._looks_like_duplicate_login(ServerDisconnect("普通踢出", state="play")) is False
