from __future__ import annotations

import logging
import os
import queue
import time
from pathlib import Path
from tkinter import Tk

import pytest

from mc_relay import gui as gui_module
from mc_relay.auth import AuthManager, DeviceCode
from mc_relay.config import ConfigStore, default_config
from mc_relay.constants import DEFAULT_OAUTH_CLIENT_ID
from mc_relay.engine import RuntimeStatus
from mc_relay.gui import RelayApp
from mc_relay.logging_setup import setup_logging
from mc_relay.secure_store import TokenStore

from .helpers import make_authenticated_manager

pytestmark = pytest.mark.skipif(os.name != "nt", reason="GUI tests target the Windows desktop build")


def _close_logging() -> None:
    logger = logging.getLogger("mc_relay")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


@pytest.fixture
def gui_env(tmp_path: Path):
    root = Tk()
    root.withdraw()
    config = default_config(tmp_path)
    config = config.__class__(**{**config.to_dict(), "log_file": str(tmp_path / "logs" / "relay.log")})
    store = ConfigStore(tmp_path)
    store.save(config)
    log_queue: queue.Queue = queue.Queue()
    setup_logging("DEBUG", config.log_file, gui_queue=log_queue)
    auth = AuthManager(TokenStore(tmp_path / "auth.dat"))
    app = RelayApp(root, store.load(), store, auth, log_queue)
    root.update()
    try:
        yield app, root, tmp_path, store, auth
    finally:
        if app.engine.running:
            app.engine.stop(wait=True, timeout=3.0)
        try:
            root.destroy()
        except Exception:
            pass
        _close_logging()


def test_initial_window_reflects_defaults_and_login_state(gui_env, monkeypatch) -> None:
    app, root, _tmp_path, _store, _auth = gui_env
    assert "MC 会话中继" in root.title()
    assert app.card_values["state"].cget("text") == "未连接"
    assert app.card_values["auth"].cget("text") == "未登录"
    assert app.card_values["upstream"].cget("text") == "未连接"
    assert app.card_values["listener"].cget("text") == "未监听"
    assert app.card_values["mode"].cget("text") == "空闲"
    assert "3c3u.org:25565" in app.card_values["target"].cget("text")
    assert "765" in app.card_values["target"].cget("text")
    assert str(app.start_btn.cget("state")) == "normal"
    assert str(app.disconnect_btn.cget("state")) == "disabled"
    assert str(app.login_btn.cget("state")) == "normal"
    assert str(app.logout_btn.cget("state")) == "disabled"
    assert "本地客户端接入地址：127.0.0.1:25565" in app.hint_var.get()
    assert "配置文件：" in app.hint_var.get()
    app._poll_queue()
    root.update()
    assert app.log_text.get("1.0", "end").strip() != ""

    messages: list[str] = []
    monkeypatch.setattr(
        gui_module.messagebox, "showinfo", lambda *args, **kwargs: messages.append(args[1])
    )
    app._on_start()
    root.update()
    assert app.engine.running is False
    assert messages and "登录 Microsoft" in messages[0]


def test_status_updates_cards_buttons_and_metrics(gui_env) -> None:
    app, root, _tmp_path, _store, _auth = gui_env
    relay = RuntimeStatus(
        running=True,
        phase="relay",
        detail="本地客户端 127.0.0.1:45678 已接管会话，后续加密流量正在透明中继",
        auth_name="RelayTester",
        auth_uuid="11223344556677889900aabbccddeeff",
        upstream="relay",
        listener="listening",
        listener_address="127.0.0.1:25565",
        mode="relay",
        target="3c3u.org:25565",
        protocol=765,
        retry_attempt=0,
        keepalives_answered=4,
        last_keepalive_at=time.time(),
        relay_client="127.0.0.1:45678",
        bytes_client_to_server=2048,
        bytes_server_to_client=4096,
    )
    app._apply_status(relay)
    root.update()
    assert app.card_values["state"].cget("text") == "在线（客户端中继）"
    assert app.card_values["auth"].cget("text") == "已认证 · RelayTester"
    assert app.card_values["upstream"].cget("text") == "由本地客户端接管"
    assert app.card_values["listener"].cget("text") == "监听中 · 127.0.0.1:25565"
    assert app.card_values["mode"].cget("text") == "客户端透明中继"
    assert "客户端透明中继" not in app.detail_label.cget("text")
    assert "KeepAlive 应答 4 次" in app.metrics_var.get()
    assert "2.0 KiB" in app.metrics_var.get() and "4.0 KiB" in app.metrics_var.get()
    assert str(app.start_btn.cget("state")) == "disabled"
    assert str(app.disconnect_btn.cget("state")) == "normal"
    assert str(app.login_btn.cget("state")) == "disabled"
    assert str(app.logout_btn.cget("state")) == "disabled"
    assert app.account_value.cget("text").startswith("已认证 · RelayTester")

    waiting = RuntimeStatus(
        running=True,
        phase="reconnect_wait",
        detail="等待重连",
        upstream="disconnected",
        listener="listening",
        listener_address="127.0.0.1:25565",
        mode="backoff",
        target="3c3u.org:25565",
        retry_attempt=2,
        retry_in=6.0,
        keepalives_answered=4,
    )
    app._apply_status(waiting)
    root.update()
    assert app.card_values["state"].cget("text") == "等待重连"
    assert app.card_values["upstream"].cget("text") == "已断开 · 等待重连"
    assert app.card_values["mode"].cget("text") == "退避重连 · 第 2 次"
    assert str(app.disconnect_btn.cget("state")) == "normal"

    stopped = RuntimeStatus(running=False, phase="stopped", detail="未连接", target="3c3u.org:25565")
    app._apply_status(stopped)
    root.update()
    assert app.card_values["state"].cget("text") == "未连接"
    assert app.card_values["listener"].cget("text") == "未监听"
    assert str(app.start_btn.cget("state")) == "normal"
    assert str(app.disconnect_btn.cget("state")) == "disabled"


def test_device_code_panel_and_cancel_flow(gui_env, monkeypatch) -> None:
    app, root, _tmp_path, _store, _auth = gui_env
    opened: list[str] = []
    monkeypatch.setattr(gui_module.webbrowser, "open", lambda url: opened.append(url))
    app.auth_attempt_id = 7
    app.auth_flow_active = True
    app.auth_cancel = __import__("threading").Event()
    app._render_status()
    device = DeviceCode(
        device_code="device-secret",
        user_code="ABCD-EFGH",
        verification_uri="https://www.microsoft.com/link",
        expires_in=900,
        interval=5,
        message="",
    )
    app._show_device_code(device)
    root.update()
    assert app.device_code_var.get() == "ABCD-EFGH"
    assert app.device_frame.winfo_manager() == "grid"
    assert opened == ["https://www.microsoft.com/link"]
    assert app.card_values["auth"].cget("text") == "等待 Microsoft 授权…"
    assert str(app.login_btn.cget("state")) == "disabled"
    assert str(app.start_btn.cget("state")) == "disabled"
    assert "device-secret" not in app.log_text.get("1.0", "end")
    assert "ABCD-EFGH" not in app.log_text.get("1.0", "end")

    app._cancel_auth_flow()
    root.update()
    assert app.auth_flow_active is False
    assert app.device_code is None
    assert app.device_frame.winfo_manager() == ""
    assert str(app.start_btn.cget("state")) == "normal"
    assert str(app.login_btn.cget("state")) == "normal"


def test_settings_dialog_validates_and_saves_with_live_linkage(gui_env, monkeypatch) -> None:
    app, root, tmp_path, store, _auth = gui_env
    errors: list[list[str]] = []
    monkeypatch.setattr(
        gui_module.messagebox, "showerror", lambda title, message, **kwargs: errors.append([title, message])
    )

    app._on_settings()
    root.update()
    dialog = app._settings_dialog
    assert dialog is not None
    dialog.top.withdraw()
    assert len(dialog.notebook.tabs()) == 4
    assert dialog.var_target_host.get() == "3c3u.org"
    assert dialog.var_target_port.get() == "25565"
    assert dialog.var_listen_host.get() == "127.0.0.1"
    assert dialog.var_listen_port.get() == "25565"
    assert dialog.var_oauth_client_id.get() == DEFAULT_OAUTH_CLIENT_ID
    assert dialog.var_auto_reconnect.get() is True
    assert dialog.var_keepalive_auto.get() is True
    assert dialog.var_keepalive_timeout.get() == "90"
    assert dialog.var_log_level.get() == "INFO"

    # Invalid port stays in the dialog and is reported.
    dialog.var_target_port.set("not-a-port")
    dialog._save()
    root.update()
    assert app._settings_dialog is dialog
    assert errors and errors[-1][0] == "配置校验失败"
    assert "目标服务器端口" in errors[-1][1]
    assert dialog.notebook.index(dialog.notebook.select()) == 0

    # Validation errors spanning tabs are all listed.
    dialog.var_target_host.set("bad host")
    dialog.var_keepalive_timeout.set("5")
    dialog.var_log_level.set("DEBUG")
    dialog.var_target_port.set("25566")
    dialog._save()
    root.update()
    assert app._settings_dialog is dialog
    joined = errors[-1][1]
    assert "目标服务器地址" in joined and "保活超时" in joined

    # A valid save updates disk, live engine config, labels and closes the dialog.
    dialog.var_target_host.set("127.0.0.1")
    dialog.var_target_port.set("25566")
    dialog.var_listen_port.set("25567")
    dialog.var_auto_reconnect.set(False)
    dialog.var_reconnect_initial.set("2")
    dialog.var_reconnect_max.set("30")
    dialog.var_reconnect_jitter.set("10")
    dialog.var_keepalive_timeout.set("60")
    dialog.var_log_level.set("DEBUG")
    dialog._save()
    root.update()
    assert app._settings_dialog is None
    assert app.config.target_host == "127.0.0.1"
    assert app.config.target_port == 25566
    assert app.config.listen_port == 25567
    assert app.config.auto_reconnect is False
    assert app.config.reconnect_initial_seconds == 2.0
    assert app.config.reconnect_max_seconds == 30.0
    assert app.config.reconnect_jitter == 0.1
    assert app.config.keepalive_timeout_seconds == 60
    assert app.config.log_level == "DEBUG"
    assert store.load() == app.config
    assert app.engine._config == app.config
    assert "127.0.0.1:25566" in app.card_values["target"].cget("text")
    assert "127.0.0.1:25567" in app.hint_var.get()
    logging.getLogger("mc_relay").info("post-save-log-line")
    # Flush the GUI queue so the new log level/path wiring is exercised.
    app._poll_queue()
    root.update()


def test_settings_restore_defaults_and_cancel(gui_env, monkeypatch) -> None:
    app, root, tmp_path, _store, _auth = gui_env
    monkeypatch.setattr(gui_module.messagebox, "askyesno", lambda *args, **kwargs: True)
    dialog = gui_module.SettingsDialog(
        app, app.config, app.store, app.auth, app._apply_config_from_settings
    )
    app._settings_dialog = dialog
    dialog.top.withdraw()
    dialog.var_target_host.set("example.org")
    dialog.var_target_port.set("25566")
    dialog.var_keepalive_timeout.set("123")
    dialog._restore_defaults()
    assert dialog.var_target_host.get() == "3c3u.org"
    assert dialog.var_target_port.get() == "25565"
    assert dialog.var_keepalive_timeout.get() == "90"
    dialog._cancel()
    root.update()
    assert app._settings_dialog is None
    assert app.config.target_host == "3c3u.org"
    assert not (tmp_path / "config.json").read_text(encoding="utf-8").count("example.org")


def test_saved_login_is_shown_and_login_controls_enable(tmp_path: Path) -> None:
    auth, _http, session = make_authenticated_manager(
        tmp_path,
        client_id=DEFAULT_OAUTH_CLIENT_ID,
        profile_id="11223344556677889900aabbccddeeff",
        profile_name="RelayTester",
    )
    root = Tk()
    root.withdraw()
    config = default_config(tmp_path)
    config = config.__class__(**{**config.to_dict(), "log_file": str(tmp_path / "logs" / "relay.log")})
    store = ConfigStore(tmp_path)
    store.save(config)
    log_queue: queue.Queue = queue.Queue()
    setup_logging("INFO", config.log_file, gui_queue=log_queue)
    app = RelayApp(root, store.load(), store, auth, log_queue)
    root.update()
    try:
        assert app.auth_logged_in is True
        assert app.card_values["auth"].cget("text") == "已登录 · RelayTester"
        assert "令牌已加密保存" in app.account_value.cget("text")
        assert app.login_btn.cget("text") == "重新登录"
        assert str(app.logout_btn.cget("state")) == "normal"
        assert str(app.start_btn.cget("state")) == "normal"
        assert app.has_saved is True
        assert app.saved_profile is not None and app.saved_profile.name == "RelayTester"
        # Auth status reflects session data immediately after a successful device login.
        app.auth_attempt_id = 3
        app.auth_flow_active = True
        app._auth_login_succeeded(session)
        root.update()
        assert app.auth_flow_active is False
        assert app.card_values["auth"].cget("text") == "已登录 · RelayTester"
    finally:
        root.destroy()
        _close_logging()
