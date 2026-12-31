"""Post-build / installation self-test that needs no network or account."""

from __future__ import annotations

import os
import platform
import socket
import sys
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Callable

from .account_lock import AccountMutex
from .config import ConfigStore, default_config
from .constants import APP_NAME, APP_VERSION
from .protocol import (
    PacketConnection,
    _try_extract_frame,
    encode_frame,
    encrypt_login_secret,
)
from .secure_store import TokenStore


def run_self_test(report_path: str | os.PathLike[str] | None = None) -> int:
    lines: list[str] = [
        f"{APP_NAME} {APP_VERSION} self-test",
        f"Python {sys.version.split()[0]} · {platform.platform()}",
    ]
    failures = 0

    def check(name: str, func: Callable[[], None]) -> None:
        nonlocal failures
        try:
            func()
        except Exception as exc:  # noqa: BLE001 - report every failed check
            failures += 1
            lines.append(f"FAIL  {name}: {type(exc).__name__}: {exc}")
        else:
            lines.append(f"PASS  {name}")

    def protocol_and_crypto() -> None:
        payload = os.urandom(257)
        for threshold in (None, 0, 32):
            frame = encode_frame(0x17, payload, compression_threshold=threshold)
            assert _try_extract_frame(bytearray(frame), compression_threshold=threshold) == (
                0x17,
                payload,
                len(frame),
            )
        left, right = socket.socketpair()
        try:
            client = PacketConnection(left)
            server = PacketConnection(right)
            secret = os.urandom(16)
            client.enable_encryption(secret)
            server.enable_encryption(secret)
            client.set_compression(16)
            server.set_compression(16)
            client.send_packet(0x42, payload)
            assert server.recv_packet(deadline=time.monotonic() + 2.0) == (0x42, payload)
        finally:
            left.close()
            right.close()

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        public_der = private_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        shared_secret = b"0123456789abcdef"
        token = b"test"
        enc_secret, enc_token = encrypt_login_secret(public_der, shared_secret, token)
        assert private_key.decrypt(enc_secret, padding.PKCS1v15()) == shared_secret
        assert private_key.decrypt(enc_token, padding.PKCS1v15()) == token

    def config_roundtrip() -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigStore(temp_dir)
            config = default_config(Path(temp_dir))
            config = replace(
                config,
                target_host="127.0.0.1",
                target_port=25566,
                listen_port=25567,
                log_file=str(Path(temp_dir) / "logs" / "self-test.log"),
            )
            saved = store.save(config)
            assert store.load() == saved

    def dpapi_roundtrip() -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = TokenStore(Path(temp_dir) / "auth.dat")
            record = {
                "refresh_token": "selftest-refresh-secret",
                "mc_access_token": "selftest-access-secret",
            }
            store.save(record)
            raw = store.path.read_text(encoding="ascii")
            assert "selftest-" not in raw
            assert store.load() == record
            store.clear()
            assert store.load() is None

    def account_mutex_roundtrip() -> None:
        account_id = "self-test-" + uuid.uuid4().hex
        first = AccountMutex(account_id)
        first.acquire()
        first.release()
        second = AccountMutex(account_id)
        second.acquire()
        second.release()

    def gui_modules() -> None:
        import tkinter  # noqa: F401

        from . import gui  # noqa: F401

    check("协议 VarInt/压缩帧/AES-CFB8/RSA 加密", protocol_and_crypto)
    check("配置保存与读取", config_roundtrip)
    check("Windows DPAPI 令牌加解密", dpapi_roundtrip)
    check("单账号跨实例互斥锁", account_mutex_roundtrip)
    check("GUI 模块可导入", gui_modules)
    lines.append("RESULT: OK" if failures == 0 else f"RESULT: {failures} FAILED")
    text = "\n".join(lines) + "\n"
    if report_path:
        path = Path(report_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    else:
        try:
            print(text, end="")
        except Exception:
            pass
    return 0 if failures == 0 else 1


def run_gui_smoke_test(report_path: str | os.PathLike[str] | None = None) -> int:
    """Build the real Tk main window in a hidden root, without network I/O."""

    import logging
    import queue

    from .auth import AuthManager
    from .gui import RelayApp
    from .logging_setup import setup_logging

    lines = [
        f"{APP_NAME} {APP_VERSION} GUI smoke test",
        f"Python {sys.version.split()[0]} · {platform.platform()}",
    ]
    exit_code = 0
    app = None
    root = None
    try:
        import tkinter as tk

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            base = Path(temp_dir)
            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-alpha", 0.0)
            except Exception:
                pass
            config = default_config(base)
            config = replace(config, log_file=str(base / "logs" / "gui-smoke.log"))
            store = ConfigStore(base)
            store.save(config)
            events: "queue.Queue[tuple]" = queue.Queue()
            setup_logging(config.log_level, config.log_file, gui_queue=events)
            auth = AuthManager(TokenStore(base / "auth.dat"))
            app = RelayApp(root, store.load(), store, auth, events)
            root.update()
            app._poll_queue()
            root.update()
            assert app.card_values["state"].cget("text") == "未连接"
            assert app.card_values["auth"].cget("text") == "未登录"
            assert app.card_values["mode"].cget("text") == "空闲"
            assert "3c3u.org:25565" in app.card_values["target"].cget("text")
            assert "765" in app.card_values["target"].cget("text")
            assert int(app.log_text.index("end-1c").split(".")[0]) >= 1
            assert str(app.start_btn.cget("state")) == "normal"
            assert str(app.disconnect_btn.cget("state")) == "disabled"
            assert "本地客户端接入地址：127.0.0.1:25565" in app.hint_var.get()
            lines.append("PASS  Tk 主窗口创建、主题样式、六个状态卡与日志区域")
            lines.append("PASS  开始/断开/登录控件初始状态与默认配置联动")
            lines.append("RESULT: OK")
    except Exception as exc:  # noqa: BLE001 - report every failed check
        exit_code = 1
        lines.append(f"FAIL  GUI smoke test: {type(exc).__name__}: {exc}")
        lines.append("RESULT: FAILED")
    finally:
        if app is not None:
            try:
                if app.engine.running:
                    app.engine.stop(wait=True, timeout=2.0)
            except Exception:
                pass
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        logger = logging.getLogger("mc_relay")
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
    text = "\n".join(lines) + "\n"
    if report_path:
        path = Path(report_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    else:
        try:
            print(text, end="")
        except Exception:
            pass
    return exit_code
