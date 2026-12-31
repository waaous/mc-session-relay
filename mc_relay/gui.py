"""Tkinter GUI for MC 会话中继 (main window + separate settings page)."""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import sys
import threading
import time
import webbrowser
from dataclasses import replace
from pathlib import Path
from tkinter import BooleanVar, END, LEFT, RIGHT, StringVar, Tk, Toplevel, filedialog, font as tkfont, messagebox, ttk
import tkinter as tk

from .auth import AuthCancelled, AuthError, AuthManager, AuthSession, DeviceCode
from .config import (
    AppConfig,
    ConfigError,
    ConfigStore,
    ConfigValidationError,
    default_config,
    default_data_dir,
    default_log_file,
    validate_config,
)
from .constants import (
    APP_NAME,
    APP_VERSION,
    AUTH_METHOD_LABEL,
    LOG_LEVELS,
)
from .engine import RelayEngine, RuntimeStatus
from .logging_setup import setup_logging
from .secure_store import TokenStore

COLORS = {
    "bg": "#0b1220",
    "card": "#111c31",
    "card2": "#16243c",
    "card3": "#0d1729",
    "border": "#263853",
    "fg": "#e5edf8",
    "muted": "#8fa4bf",
    "faint": "#647893",
    "accent": "#38bdf8",
    "accent_dark": "#0284c7",
    "accent_darker": "#0369a1",
    "green": "#22c55e",
    "green_dark": "#15803d",
    "red": "#ef4444",
    "red_dark": "#b91c1c",
    "amber": "#fbbf24",
    "amber_dark": "#b45309",
    "button": "#26364f",
    "button_hover": "#344b6c",
    "entry": "#0b1629",
    "log_bg": "#070d18",
    "info_bg": "#0f2137",
    "info_fg": "#bfdbfe",
    "select": "#1e3a5f",
}

AZURE_APP_REGISTRATIONS_URL = "https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade"
MOJANG_APP_REVIEW_URL = "https://aka.ms/mce-reviewappid"


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _choose_font(root: Tk) -> str:
    try:
        available = set(tkfont.families(root))
    except tk.TclError:
        available = set()
    for name in ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "Noto Sans CJK SC", "Arial"):
        if name in available:
            return name
    return "Arial"


def _resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative


def _format_bytes(count: int) -> str:
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{count} B"


def _center_window(window: tk.Misc, width: int, height: int, parent: tk.Misc | None = None) -> None:
    window.update_idletasks()
    if parent is not None:
        try:
            px = parent.winfo_rootx()
            py = parent.winfo_rooty()
            pw = parent.winfo_width()
            ph = parent.winfo_height()
            x = px + max(0, (pw - width) // 2)
            y = py + max(0, (ph - height) // 2)
        except tk.TclError:
            x, y = 100, 100
    else:
        x = max(0, (window.winfo_screenwidth() - width) // 2)
        y = max(0, (window.winfo_screenheight() - height) // 2)
    window.geometry(f"{width}x{height}+{x}+{y}")


def _fit_window(
    window: tk.Misc,
    preferred_width: int,
    preferred_height: int,
    parent: tk.Misc | None = None,
) -> None:
    """Grow a window when DPI-scaled fonts make the requested size larger."""

    window.update_idletasks()
    try:
        required_width = int(window.winfo_reqwidth()) + 24
        required_height = int(window.winfo_reqheight()) + 24
        screen_width = int(window.winfo_screenwidth())
        screen_height = int(window.winfo_screenheight())
        width = min(max(480, screen_width - 40), max(preferred_width, required_width))
        height = min(max(480, screen_height - 90), max(preferred_height, required_height))
    except tk.TclError:
        width, height = preferred_width, preferred_height
    _center_window(window, width, height, parent)


def configure_theme(root: Tk) -> tuple[ttk.Style, str]:
    family = _choose_font(root)
    root.configure(bg=COLORS["bg"])
    root.option_add("*TCombobox*Listbox.background", COLORS["entry"])
    root.option_add("*TCombobox*Listbox.foreground", COLORS["fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", COLORS["select"])
    root.option_add("*TCombobox*Listbox.selectForeground", COLORS["fg"])
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    bg = COLORS["bg"]
    style.configure(".", font=(family, 10), background=bg, foreground=COLORS["fg"])
    style.configure("TFrame", background=bg)
    style.configure("Tab.TFrame", background=bg)
    style.configure("Card.TFrame", background=COLORS["card"])
    style.configure("TLabel", background=bg, foreground=COLORS["fg"])
    style.configure("Muted.TLabel", background=bg, foreground=COLORS["muted"], font=(family, 9))
    style.configure("Field.TLabel", background=bg, foreground=COLORS["fg"], font=(family, 10))
    style.configure("Section.TLabel", background=bg, foreground=COLORS["accent"], font=(family, 11, "bold"))
    style.configure("Hint.TLabel", background=bg, foreground=COLORS["muted"], font=(family, 9))
    style.configure("Title.TLabel", background=bg, foreground=COLORS["fg"], font=(family, 20, "bold"))
    style.configure("Subtitle.TLabel", background=bg, foreground=COLORS["muted"], font=(family, 9))
    style.configure(
        "Primary.TButton",
        background=COLORS["accent_dark"],
        foreground="#ffffff",
        padding=(18, 10),
        borderwidth=0,
        focusthickness=0,
        font=(family, 10, "bold"),
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", "#33445e"),
            ("pressed", COLORS["accent_darker"]),
            ("active", "#0ea5e9"),
        ],
        foreground=[("disabled", "#7c8ca3")],
    )
    style.configure(
        "Danger.TButton",
        background=COLORS["red_dark"],
        foreground="#ffffff",
        padding=(18, 10),
        borderwidth=0,
        focusthickness=0,
        font=(family, 10, "bold"),
    )
    style.map(
        "Danger.TButton",
        background=[("disabled", "#33445e"), ("pressed", "#991b1b"), ("active", "#dc2626")],
        foreground=[("disabled", "#7c8ca3")],
    )
    style.configure(
        "Secondary.TButton",
        background=COLORS["button"],
        foreground=COLORS["fg"],
        padding=(14, 9),
        borderwidth=0,
        focusthickness=0,
        font=(family, 10),
    )
    style.map(
        "Secondary.TButton",
        background=[("disabled", "#1e2b40"), ("pressed", "#1d2b42"), ("active", COLORS["button_hover"])],
        foreground=[("disabled", "#63748c")],
    )
    style.configure(
        "Small.TButton",
        background=COLORS["button"],
        foreground=COLORS["fg"],
        padding=(11, 6),
        borderwidth=0,
        focusthickness=0,
        font=(family, 9),
    )
    style.map(
        "Small.TButton",
        background=[("disabled", "#1e2b40"), ("pressed", "#1d2b42"), ("active", COLORS["button_hover"])],
        foreground=[("disabled", "#63748c")],
    )
    style.configure(
        "Link.TButton",
        background=COLORS["accent_darker"],
        foreground="#e0f2fe",
        padding=(11, 6),
        borderwidth=0,
        focusthickness=0,
        font=(family, 9),
    )
    style.map(
        "Link.TButton",
        background=[("pressed", "#075985"), ("active", "#0ea5e9")],
        foreground=[("active", "#ffffff")],
    )
    style.configure(
        "TEntry",
        fieldbackground=COLORS["entry"],
        foreground=COLORS["fg"],
        insertcolor=COLORS["fg"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["border"],
        darkcolor=COLORS["border"],
        selectbackground=COLORS["select"],
        selectforeground=COLORS["fg"],
        padding=(6, 5),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", COLORS["accent"])],
        lightcolor=[("focus", COLORS["accent"])],
        darkcolor=[("focus", COLORS["accent"])],
    )
    style.configure(
        "TCombobox",
        fieldbackground=COLORS["entry"],
        background=COLORS["button"],
        foreground=COLORS["fg"],
        arrowcolor=COLORS["fg"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["border"],
        darkcolor=COLORS["border"],
        selectbackground=COLORS["entry"],
        selectforeground=COLORS["fg"],
        padding=(6, 4),
    )
    style.map(
        "TCombobox",
        fieldbackground=[
            ("disabled", COLORS["card2"]),
            ("readonly", COLORS["entry"]),
        ],
        foreground=[("disabled", COLORS["muted"]), ("readonly", COLORS["fg"])],
        selectbackground=[("readonly", COLORS["entry"])],
        selectforeground=[("readonly", COLORS["fg"])],
        arrowcolor=[("disabled", COLORS["muted"])],
    )
    style.configure("TCheckbutton", background=bg, foreground=COLORS["fg"], focuscolor=bg, font=(family, 10))
    style.map(
        "TCheckbutton",
        background=[("active", bg)],
        foreground=[("disabled", COLORS["muted"])],
        indicatorcolor=[("selected", COLORS["accent"]), ("disabled", "#3a4a61")],
    )
    style.configure(
        "TNotebook",
        background=bg,
        borderwidth=0,
        tabmargins=(0, 0, 0, 0),
    )
    style.configure(
        "TNotebook.Tab",
        background=COLORS["card"],
        foreground=COLORS["muted"],
        padding=(16, 9),
        borderwidth=0,
        font=(family, 10, "bold"),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", COLORS["card2"]), ("active", "#1b2c48")],
        foreground=[("selected", COLORS["fg"]), ("active", COLORS["fg"])],
    )
    style.configure(
        "Vertical.TScrollbar",
        background="#2b3d5a",
        troughcolor=COLORS["log_bg"],
        bordercolor=COLORS["log_bg"],
        arrowcolor=COLORS["muted"],
        lightcolor="#2b3d5a",
        darkcolor="#2b3d5a",
    )
    style.map("Vertical.TScrollbar", background=[("active", "#3b5275")])
    return style, family


# ===========================================================================
# Settings window
# ===========================================================================


class SettingsDialog:
    TAB_TITLES = ("连接与中继", "正版认证", "重连与保活", "日志")

    def __init__(
        self,
        app: "RelayApp",
        config: AppConfig,
        store: ConfigStore,
        auth: AuthManager,
        on_saved,
    ) -> None:
        self.app = app
        self.base_config = config
        self.store = store
        self.auth = auth
        self.on_saved = on_saved
        self.family = app.family
        self.closed = False

        self.top = Toplevel(app.root)
        self.top.title(f"设置 — {APP_NAME}")
        self.top.configure(bg=COLORS["bg"])
        self.top.minsize(720, 760)
        self.top.transient(app.root)
        _center_window(self.top, 760, 800, app.root)
        self.top.protocol("WM_DELETE_WINDOW", self._cancel)
        self._build_variables(config)
        self._build()
        _fit_window(self.top, 760, 800, app.root)
        self.top.bind("<Escape>", lambda _event: self._cancel())
        self.top.after(10, self._activate)

    def _activate(self) -> None:
        if self.closed:
            return
        try:
            self.top.grab_set()
            self.top.focus_force()
        except tk.TclError:
            pass

    def _build_variables(self, config: AppConfig) -> None:
        self.var_target_host = StringVar(value=config.target_host)
        self.var_target_port = StringVar(value=str(config.target_port))
        self.var_listen_host = StringVar(value=config.listen_host)
        self.var_listen_port = StringVar(value=str(config.listen_port))
        self.var_auth_method = StringVar(value=AUTH_METHOD_LABEL)
        self.var_oauth_client_id = StringVar(value=config.oauth_client_id)
        self.var_auto_reconnect = BooleanVar(value=config.auto_reconnect)
        self.var_reconnect_initial = StringVar(value=f"{config.reconnect_initial_seconds:g}")
        self.var_reconnect_max = StringVar(value=f"{config.reconnect_max_seconds:g}")
        self.var_reconnect_jitter = StringVar(value=f"{config.reconnect_jitter * 100:g}")
        self.var_keepalive_auto = BooleanVar(value=True)
        self.var_keepalive_timeout = StringVar(value=str(config.keepalive_timeout_seconds))
        self.var_log_level = StringVar(value=config.log_level)
        self.var_log_file = StringVar(value=config.log_file)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = ttk.Frame(self.top, padding=(18, 16))
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="设置", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text="保存后会立即更新主界面。目标服务器、本地监听与 OAuth Client ID 的修改在下次“开始连接”时生效。",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 10))

        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)
        self.tabs: list[ttk.Frame] = []
        for title in self.TAB_TITLES:
            tab = ttk.Frame(self.notebook, style="Tab.TFrame", padding=(16, 14))
            self.notebook.add(tab, text=title)
            self.tabs.append(tab)

        self._build_connection_tab(self.tabs[0])
        self._build_auth_tab(self.tabs[1])
        self._build_reconnect_tab(self.tabs[2])
        self._build_log_tab(self.tabs[3])

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(
            buttons, text="恢复默认", style="Secondary.TButton", command=self._restore_defaults
        ).pack(side=LEFT)
        ttk.Button(
            buttons, text="取消", style="Secondary.TButton", command=self._cancel
        ).pack(side=RIGHT)
        ttk.Button(
            buttons, text="保存配置", style="Primary.TButton", command=self._save
        ).pack(side=RIGHT, padx=(0, 8))

    def _section(self, parent: ttk.Frame, row: int, title: str) -> None:
        ttk.Label(parent, text=title, style="Section.TLabel").grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(0, 8)
        )

    def _field_row(
        self,
        parent: ttk.Frame,
        row: int,
        label: str,
        var: StringVar,
        *,
        unit: str = "",
        width: int = 30,
    ) -> ttk.Entry:
        ttk.Label(parent, text=label, style="Field.TLabel").grid(
            row=row, column=0, sticky="w", padx=(0, 14), pady=7
        )
        entry = ttk.Entry(parent, textvariable=var, width=width)
        entry.grid(row=row, column=1, sticky="w", pady=7)
        if unit:
            ttk.Label(parent, text=unit, style="Hint.TLabel").grid(
                row=row, column=2, sticky="w", padx=(10, 0), pady=7
            )
        return entry

    def _hint(self, parent: ttk.Frame, row: int, text: str, *, pady: tuple[int, int] = (0, 14)) -> None:
        ttk.Label(
            parent,
            text=text,
            style="Hint.TLabel",
            wraplength=610,
            justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=pady)

    # ------------------------------------------------------------------
    def _build_connection_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(1, weight=1)
        self._section(tab, 0, "服务器与本地代理")
        self._field_row(tab, 1, "目标服务器地址", self.var_target_host, width=36)
        self._hint(tab, 2, "默认 3c3u.org；只填写主机名或 IP，不要包含 https:// 或端口。", pady=(0, 6))
        self._field_row(tab, 3, "目标服务器端口", self.var_target_port, width=12)
        self._hint(tab, 4, "默认 25565，可修改为 1–65535 的整数。", pady=(0, 6))
        self._field_row(tab, 5, "本地监听地址", self.var_listen_host, width=20)
        self._hint(tab, 6, "默认 127.0.0.1（仅本机可接入）。改为 0.0.0.0 或局域网 IP 会暴露给其他设备，请谨慎。", pady=(0, 6))
        self._field_row(tab, 7, "本地监听端口", self.var_listen_port, width=12)
        self._hint(tab, 8, "默认 25565。Minecraft 客户端将连接“本地监听地址:端口”，而不是直接连接目标服务器。", pady=(0, 6))
        self._section(tab, 9, "协议与会话模型")
        self._hint(
            tab,
            10,
            "保活端协议：Minecraft Java 1.20.4（765），用于在没有客户端接入时保持正版在线。"
            "本地客户端可以使用目标服务器支持的其他 Minecraft Java 版本（例如 1.21.x）："
            "工具校验握手与 Login Start 后，会按客户端原始协议透传全部后续数据，不限制客户端版本。\n\n"
            "同一账号的 Minecraft 客户端接入本地端口后，工具会先关闭保活端，再将该客户端的会话透明中继到目标服务器，"
            "并在客户端退出后恢复保活。这样可避免工具与客户端同时以同一账号登录而互踢。\n\n"
            "中继只改写握手包中的虚拟主机/端口，使其指向目标服务器；Login Start 及后续登录、加密、配置、"
            "游戏数据包均按原顺序、按原始 TCP 字节流转发。客户端必须使用与工具相同的正版账号，"
            "客户端所选版本是否能进入服务器由目标服务器决定。旧版客户端 Login Start 不含 UUID 时仅按用户名核对账号。",
            pady=(0, 0),
        )

    def _saved_account_summary(self) -> str:
        if not self.auth.has_saved_login():
            return "当前未保存正版账号。保存设置后可回到主界面点击“登录 Microsoft”。"
        profile = self.auth.saved_account(self.var_oauth_client_id.get().strip().lower())
        if profile is None:
            return "本机已保存账号令牌，但与当前填写的 OAuth Client ID 不匹配；保存后需要重新登录。"
        return f"本机已保存账号：{profile.name}（{profile.id[:8]}…）。更换 Client ID 后需要重新登录。"

    def _build_auth_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(1, weight=1)
        self._section(tab, 0, "Microsoft 正版账号")
        ttk.Label(tab, text="认证方式", style="Field.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 14), pady=7
        )
        method_box = ttk.Combobox(
            tab,
            textvariable=self.var_auth_method,
            values=(AUTH_METHOD_LABEL,),
            state="readonly",
            width=44,
        )
        method_box.grid(row=1, column=1, sticky="w", pady=7)
        self.oauth_entry = self._field_row(tab, 2, "OAuth Client ID", self.var_oauth_client_id, width=48)
        self._hint(
            tab,
            3,
            "认证使用 Microsoft OAuth 2.0 设备代码流：浏览器中显示一次性代码并完成授权；"
            "工具不会索取或保存 Microsoft 密码。随后依次验证 Xbox Live、XSTS、Minecraft Services，"
            "并读取正版角色档案。",
            pady=(0, 8),
        )
        ttk.Label(tab, text="默认 Client ID 说明", style="Field.TLabel").grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(2, 2)
        )
        self._hint(
            tab,
            5,
            "默认值 c36a9fb6-4f2a-41ff-90bd-ae7cc92031eb 是开源 Prism Launcher 公开发布的公共客户端 ID，"
            "不是本工具自有的 Azure 应用，也不是秘密。它可能随时变更或被限制；"
            "用于个人工具前请自行确认适用条款。若你拥有已获 Mojang 批准的 Client ID，请直接替换。"
            "新注册的 Azure 应用通常还需要向 Mojang 申请 Minecraft API 权限，否则 Minecraft Services "
            "会返回 403 Invalid app registration。",
            pady=(0, 6),
        )
        links = ttk.Frame(tab)
        links.grid(row=6, column=0, columnspan=3, sticky="w", pady=(0, 10))
        ttk.Button(
            links,
            text="打开 Azure 应用注册",
            style="Link.TButton",
            command=lambda: self._open_url(AZURE_APP_REGISTRATIONS_URL),
        ).pack(side=LEFT)
        ttk.Button(
            links,
            text="Mojang API 权限申请说明",
            style="Link.TButton",
            command=lambda: self._open_url(MOJANG_APP_REVIEW_URL),
        ).pack(side=LEFT, padx=(8, 0))
        self.auth_summary_var = StringVar(value=self._saved_account_summary())
        ttk.Label(
            tab,
            textvariable=self.auth_summary_var,
            style="Hint.TLabel",
            wraplength=610,
            justify="left",
        ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(2, 8))
        self._hint(
            tab,
            8,
            "安全说明：刷新令牌与 Minecraft 访问令牌使用 Windows DPAPI（当前 Windows 用户）加密后保存于本机；"
            "配置文件和日志中都不会写入密码或令牌。刷新令牌失效、被撤销或 Client ID 变更时，工具会提示重新登录。",
            pady=(0, 0),
        )

    def _build_reconnect_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(1, weight=1)
        self._section(tab, 0, "自动重连与退避")
        ttk.Checkbutton(
            tab,
            text="上游异常断开后自动重连",
            variable=self.var_auto_reconnect,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 8))
        self._field_row(tab, 2, "重连初始间隔", self.var_reconnect_initial, unit="秒", width=12)
        self._field_row(tab, 3, "重连最大间隔", self.var_reconnect_max, unit="秒", width=12)
        self._field_row(tab, 4, "随机抖动", self.var_reconnect_jitter, unit="± %", width=12)
        self._hint(
            tab,
            5,
            "退避公式：本次等待 = min(最大间隔, 初始间隔 × 2^(重连次数-1)) × (1 ± 随机抖动)。"
            "例如初始 3 秒、最大 120 秒、抖动 20%，依次约在 2.4–3.6 秒、4.8–7.2 秒、9.6–14.4 秒后重试。"
            "关闭自动重连时，上游异常断开后工具会停止并关闭本地监听，可再次点击“开始连接”。",
            pady=(0, 12),
        )
        self._section(tab, 6, "KeepAlive / 保活")
        ttk.Checkbutton(
            tab,
            text="自动应答服务端 KeepAlive（协议要求，固定开启）",
            variable=self.var_keepalive_auto,
            state="disabled",
        ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self._field_row(tab, 8, "保活超时判定", self.var_keepalive_timeout, unit="秒", width=12)
        self._hint(
            tab,
            9,
            "Minecraft 1.20.4 中 KeepAlive 由服务端发起，客户端只能原样回传同一个 KeepAlive ID，"
            "不能主动发送自造心跳（否则属于非法数据包）。工具会记录并应答配置阶段与游戏阶段的 KeepAlive/Ping，"
            "并在连续超过“保活超时判定”秒没有收到服务器任何数据时判定上游连接失效。"
            "常规服务器约每 15 秒发送一次 KeepAlive，建议保持 90 秒左右，允许范围 30–600 秒。",
            pady=(0, 12),
        )
        self._hint(
            tab,
            10,
            "若服务器踢出原因包含“已在其他地方登录 / already logged in / another location”等字样，"
            "说明同一账号可能在工具之外的游戏客户端登录。为避免互踢，工具会把下一次重连退避延长到至少 60 秒；"
            "建议始终让游戏客户端通过本地监听地址接入，不要直接连接目标服务器。",
            pady=(0, 0),
        )

    def _build_log_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(1, weight=1)
        self._section(tab, 0, "日志")
        ttk.Label(tab, text="日志级别", style="Field.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 14), pady=7
        )
        level_box = ttk.Combobox(
            tab,
            textvariable=self.var_log_level,
            values=LOG_LEVELS,
            state="readonly",
            width=16,
        )
        level_box.grid(row=1, column=1, sticky="w", pady=7)
        self._hint(tab, 2, "DEBUG 会记录每个 KeepAlive 等细节；日常使用建议 INFO。", pady=(0, 8))
        ttk.Label(tab, text="日志保存路径", style="Field.TLabel").grid(
            row=3, column=0, sticky="w", padx=(0, 14), pady=7
        )
        path_frame = ttk.Frame(tab)
        path_frame.grid(row=3, column=1, columnspan=2, sticky="ew", pady=7)
        path_frame.columnconfigure(0, weight=1)
        self.log_file_entry = ttk.Entry(path_frame, textvariable=self.var_log_file, width=46)
        self.log_file_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(
            path_frame,
            text="浏览…",
            style="Small.TButton",
            command=self._browse_log_file,
        ).grid(row=0, column=1, padx=(8, 0))
        self._hint(
            tab,
            4,
            "支持绝对路径，或以应用数据目录为基准的相对路径。保存时会创建父目录并验证文件可写。"
            "日志按 UTF-8 写入，单文件约 2 MB 自动轮转，最多保留 3 个历史文件。"
            "切换日志级别或路径会立即应用到界面与文件。",
            pady=(0, 12),
        )
        self._section(tab, 5, "说明")
        self._hint(
            tab,
            6,
            "界面日志只显示当前级别及以上的记录；“清空显示”只清空窗口，不删除磁盘上的日志文件。"
            "日志中不会记录 OAuth 访问令牌、刷新令牌或密码。",
            pady=(0, 0),
        )

    # ------------------------------------------------------------------
    def _open_url(self, url: str) -> None:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def _browse_log_file(self) -> None:
        current = Path(self.var_log_file.get().strip() or default_log_file(self.store.data_dir))
        try:
            initial_dir = current.parent if current.parent.exists() else self.store.data_dir
        except OSError:
            initial_dir = self.store.data_dir
        initial_dir.mkdir(parents=True, exist_ok=True)
        chosen = filedialog.asksaveasfilename(
            parent=self.top,
            title="选择日志保存路径",
            initialdir=str(initial_dir),
            initialfile=current.name or "relay.log",
            defaultextension=".log",
            filetypes=[("日志文件", "*.log"), ("所有文件", "*.*")],
        )
        if chosen:
            self.var_log_file.set(chosen)

    def _restore_defaults(self) -> None:
        if not messagebox.askyesno(
            "恢复默认值",
            "将表单恢复为默认值（目标 3c3u.org:25565、本地 127.0.0.1:25565 等）。\n"
            "这不会立即保存，仍需点击“保存配置”。是否继续？",
            parent=self.top,
        ):
            return
        defaults = default_config(self.store.data_dir)
        self.var_target_host.set(defaults.target_host)
        self.var_target_port.set(str(defaults.target_port))
        self.var_listen_host.set(defaults.listen_host)
        self.var_listen_port.set(str(defaults.listen_port))
        self.var_auth_method.set(AUTH_METHOD_LABEL)
        self.var_oauth_client_id.set(defaults.oauth_client_id)
        self.var_auto_reconnect.set(defaults.auto_reconnect)
        self.var_reconnect_initial.set(f"{defaults.reconnect_initial_seconds:g}")
        self.var_reconnect_max.set(f"{defaults.reconnect_max_seconds:g}")
        self.var_reconnect_jitter.set(f"{defaults.reconnect_jitter * 100:g}")
        self.var_keepalive_auto.set(True)
        self.var_keepalive_timeout.set(str(defaults.keepalive_timeout_seconds))
        self.var_log_level.set(defaults.log_level)
        self.var_log_file.set(defaults.log_file)
        if hasattr(self, "auth_summary_var"):
            self.auth_summary_var.set(self._saved_account_summary())

    def _show_errors(self, errors: list[str], *, tab_index: int | None = None) -> None:
        messagebox.showerror(
            "配置校验失败",
            "请修正以下问题：\n\n" + "\n".join("• " + error for error in errors),
            parent=self.top,
        )
        self._focus_errors(errors, tab_index=tab_index)

    def _focus_errors(self, errors: list[str], *, tab_index: int | None = None) -> None:
        if tab_index is not None:
            self.notebook.select(tab_index)
            return
        joined = " ".join(errors)
        if any(
            key in joined
            for key in ("OAuth", "Client ID", "认证", "账号", "令牌")
        ):
            self.notebook.select(1)
        elif any(
            key in joined
            for key in ("重连", "KeepAlive", "保活", "退避", "抖动", "间隔", "超时")
        ):
            self.notebook.select(2)
        elif "日志" in joined:
            self.notebook.select(3)
        else:
            self.notebook.select(0)

    def _parse(self, text: str, label: str, caster, tab_index: int):
        raw = text.strip()
        try:
            return caster(raw)
        except (TypeError, ValueError):
            raise ConfigValidationError([f"{label}格式无效：请填写数字"]) from None

    def _collect(self) -> AppConfig:
        try:
            target_port = self._parse(self.var_target_port.get(), "目标服务器端口", int, 0)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors, tab_index=0)
            raise
        try:
            listen_port = self._parse(self.var_listen_port.get(), "本地监听端口", int, 0)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors, tab_index=0)
            raise
        try:
            initial = self._parse(self.var_reconnect_initial.get(), "重连初始间隔", float, 2)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors, tab_index=2)
            raise
        try:
            maximum = self._parse(self.var_reconnect_max.get(), "重连最大间隔", float, 2)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors, tab_index=2)
            raise
        try:
            jitter_percent = self._parse(self.var_reconnect_jitter.get(), "随机抖动（%）", float, 2)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors, tab_index=2)
            raise
        try:
            keepalive_timeout = self._parse(self.var_keepalive_timeout.get(), "保活超时判定", int, 2)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors, tab_index=2)
            raise
        return replace(
            self.base_config,
            target_host=self.var_target_host.get().strip(),
            target_port=target_port,
            listen_host=self.var_listen_host.get().strip(),
            listen_port=listen_port,
            protocol_version=self.base_config.protocol_version,
            auth_method=self.base_config.auth_method,
            oauth_client_id=self.var_oauth_client_id.get().strip(),
            auto_reconnect=bool(self.var_auto_reconnect.get()),
            reconnect_initial_seconds=initial,
            reconnect_max_seconds=maximum,
            reconnect_jitter=jitter_percent / 100.0,
            keepalive_auto_response=True,
            keepalive_timeout_seconds=keepalive_timeout,
            log_level=self.var_log_level.get().strip().upper(),
            log_file=self.var_log_file.get().strip(),
        )

    def _save(self) -> None:
        try:
            candidate = self._collect()
        except ConfigValidationError:
            return
        try:
            normalised = validate_config(candidate, base_dir=self.store.data_dir)
        except ConfigValidationError as exc:
            self._show_errors(exc.errors)
            return
        try:
            saved = self.store.save(normalised)
        except (ConfigError, ConfigValidationError) as exc:
            errors = exc.errors if isinstance(exc, ConfigValidationError) else [str(exc)]
            self._show_errors(errors)
            return
        try:
            self.on_saved(saved)
        except Exception as exc:  # noqa: BLE001 - keep the dialog open for correction
            messagebox.showerror("应用配置失败", str(exc), parent=self.top)
            return
        self._close()

    def _close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.top.grab_release()
        except tk.TclError:
            pass
        try:
            self.top.destroy()
        except tk.TclError:
            pass
        self.app._on_settings_closed(self)

    def _cancel(self) -> None:
        self._close()


# ===========================================================================
# Main application window
# ===========================================================================


class RelayApp:
    def __init__(
        self,
        root: Tk,
        config: AppConfig,
        store: ConfigStore,
        auth: AuthManager,
        log_queue: "queue.Queue[tuple]",
    ) -> None:
        self.root = root
        self.config = config
        self.store = store
        self.auth = auth
        self.queue = log_queue
        self.style, self.family = configure_theme(root)
        self.status = RuntimeStatus(
            target=f"{config.target_host}:{config.target_port}",
            protocol=config.protocol_version,
        )
        self.engine = RelayEngine(config, auth, on_status=self._enqueue_status)
        self.auth_flow_active = False
        self.auth_cancel: threading.Event | None = None
        self.auth_attempt_id = 0
        self.device_code: DeviceCode | None = None
        self.has_saved = False
        self.auth_logged_in = False
        self.saved_profile = None
        self._settings_dialog: SettingsDialog | None = None
        self._log_trim_check = 0

        self.root.title(f"{APP_NAME} — 3c3u.org 连接保持与本地中继")
        self.root.minsize(920, 760)
        _center_window(self.root, 1020, 860)
        icon = _resource_path("assets/app.ico")
        if icon.exists():
            try:
                self.root.iconbitmap(default=str(icon))
            except tk.TclError:
                pass
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._set_wrap_lengths(1020)
        _fit_window(self.root, 1020, 860)
        self._refresh_auth_state()
        self._render_status()
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.after(80, self._poll_queue)
        logging.getLogger("mc_relay").info(
            "%s %s 已启动；目标 %s:%d；本地监听 %s:%d；日志级别 %s",
            APP_NAME,
            APP_VERSION,
            self.config.target_host,
            self.config.target_port,
            self.config.listen_host,
            self.config.listen_port,
            self.config.log_level,
        )
        if self.auth_logged_in and self.saved_profile is not None:
            logging.getLogger("mc_relay").info(
                "已读取本机 DPAPI 加密令牌：%s（%s）",
                self.saved_profile.name,
                self.saved_profile.id[:8] + "…",
            )

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _card(self, parent: tk.Frame, title: str) -> tk.Label:
        card = tk.Frame(parent, bg=COLORS["card"], highlightbackground=COLORS["border"], highlightthickness=1)
        card.grid(sticky="nsew", padx=5, pady=5)
        card.grid_columnconfigure(0, weight=1)
        tk.Label(
            card,
            text=title,
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(self.family, 9),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(11, 2))
        value = tk.Label(
            card,
            text="—",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(self.family, 12, "bold"),
            anchor="w",
            justify="left",
        )
        value.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 11))
        card.bind("<Configure>", lambda event, label=value: label.configure(wraplength=max(120, event.width - 28)))
        return value

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(20, 16))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x")
        title_box = ttk.Frame(header)
        title_box.pack(side=LEFT, fill="x", expand=True)
        ttk.Label(title_box, text="MC 会话中继", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_box,
            text="Minecraft Java 1.20.4 保活 · 客户端多版本透明中继 · 单账号会话管理",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))
        controls = ttk.Frame(header)
        controls.pack(side=RIGHT)
        self.start_btn = ttk.Button(
            controls, text="开始连接", style="Primary.TButton", command=self._on_start
        )
        self.start_btn.pack(side=RIGHT)
        self.disconnect_btn = ttk.Button(
            controls, text="断开连接", style="Danger.TButton", command=self._on_disconnect
        )
        self.disconnect_btn.pack(side=RIGHT, padx=(0, 8))
        self.settings_btn = ttk.Button(
            controls, text="设置", style="Secondary.TButton", command=self._on_settings
        )
        self.settings_btn.pack(side=RIGHT, padx=(0, 8))

        self.info_label = tk.Label(
            outer,
            text=(
                "单账号模型：同一时间只保留一个上游会话。无客户端时由工具保活；"
                "同一正版账号的 Minecraft 客户端接入本地端口时，工具会先关闭保活端，再将该客户端会话透明中继到目标服务器；"
                "客户端退出后自动恢复保活。请勿让同一账号在工具之外直接连接目标服务器。"
            ),
            bg=COLORS["info_bg"],
            fg=COLORS["info_fg"],
            font=(self.family, 9),
            justify="left",
            anchor="w",
            padx=13,
            pady=9,
        )
        self.info_label.pack(fill="x", pady=(14, 8))

        cards = ttk.Frame(outer)
        cards.pack(fill="x")
        for column in range(3):
            cards.grid_columnconfigure(column, weight=1, uniform="status_cards")
        for row in range(2):
            cards.grid_rowconfigure(row, weight=1)
        self.card_values: dict[str, tk.Label] = {}
        self.card_values["state"] = self._card(cards, "当前连接状态")
        self.card_values["auth"] = self._card(cards, "正版认证")
        self.card_values["upstream"] = self._card(cards, "上游服务器")
        self.card_values["listener"] = self._card(cards, "本地监听")
        self.card_values["mode"] = self._card(cards, "会话模式")
        self.card_values["target"] = self._card(cards, "目标服务器")
        self._place_cards(cards)

        self.detail_label = tk.Label(
            outer,
            text="尚未开始连接。请先登录 Microsoft 正版账号。",
            bg=COLORS["card3"],
            fg="#cbd5e1",
            font=(self.family, 9),
            justify="left",
            anchor="w",
            padx=12,
            pady=8,
            highlightbackground=COLORS["border"],
            highlightthickness=1,
        )
        self.detail_label.pack(fill="x", pady=(4, 2))
        self.metrics_var = StringVar(value="")
        self.metrics_label = tk.Label(
            outer,
            textvariable=self.metrics_var,
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            font=(self.family, 9),
            justify="left",
            anchor="w",
        )
        self.metrics_label.pack(fill="x", pady=(3, 7))

        lower = ttk.Frame(outer)
        lower.pack(fill="both", expand=True, pady=(2, 0))
        lower.grid_columnconfigure(0, weight=0)
        lower.grid_columnconfigure(1, weight=1)
        lower.grid_rowconfigure(0, weight=1)
        account_column = ttk.Frame(lower)
        account_column.grid(row=0, column=0, sticky="nw", padx=(0, 10))
        account_column.grid_columnconfigure(0, weight=1)
        log_column = ttk.Frame(lower)
        log_column.grid(row=0, column=1, sticky="nsew")
        log_column.grid_columnconfigure(0, weight=1)
        log_column.grid_rowconfigure(1, weight=1)
        self._build_account_panel(account_column)
        self._build_log_panel(log_column)
        self.hint_var = StringVar(value="")
        self.hint_label = tk.Label(
            outer,
            textvariable=self.hint_var,
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            font=(self.family, 9),
            justify="left",
            anchor="w",
        )
        self.hint_label.pack(fill="x", pady=(7, 0))
        self._update_static_texts()

    def _place_cards(self, cards: ttk.Frame) -> None:
        # Grid children are created in order: state, auth, upstream, listener, mode, target.
        labels = list(self.card_values.values())
        positions = [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2)]
        for label, (row, column) in zip(labels, positions):
            label.master.grid(row=row, column=column)

    def _build_account_panel(self, outer: ttk.Frame) -> None:
        panel = tk.Frame(
            outer,
            bg=COLORS["card"],
            highlightbackground=COLORS["border"],
            highlightthickness=1,
        )
        panel.pack(fill="x")
        panel.grid_columnconfigure(0, weight=1)
        tk.Label(
            panel,
            text="Microsoft 正版账号",
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(self.family, 9),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 0))
        self.account_value = tk.Label(
            panel,
            text="",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(self.family, 11, "bold"),
            anchor="w",
            justify="left",
            wraplength=380,
        )
        self.account_value.grid(row=1, column=0, columnspan=2, sticky="w", padx=14, pady=(2, 0))
        self.account_buttons = tk.Frame(panel, bg=COLORS["card"])
        self.account_buttons.grid(
            row=2, column=0, columnspan=2, sticky="w", padx=14, pady=(8, 0)
        )
        self.login_btn = ttk.Button(
            self.account_buttons, text="登录 Microsoft", style="Small.TButton", command=self._on_login
        )
        self.login_btn.pack(side=LEFT)
        self.logout_btn = ttk.Button(
            self.account_buttons, text="退出登录", style="Small.TButton", command=self._on_logout
        )
        self.logout_btn.pack(side=LEFT, padx=(7, 0))
        self.account_note = tk.Label(
            panel,
            text="设备代码流 · 无需密码 · 令牌经 Windows DPAPI 加密 · 日志不记录令牌",
            bg=COLORS["card"],
            fg=COLORS["faint"],
            font=(self.family, 8),
            anchor="w",
            justify="left",
            wraplength=380,
        )
        self.account_note.grid(
            row=3, column=0, columnspan=2, sticky="w", padx=14, pady=(6, 10)
        )

        self.device_frame = tk.Frame(panel, bg=COLORS["card2"])
        self.device_frame.grid_columnconfigure(0, weight=1)
        tk.Label(
            self.device_frame,
            text="请在浏览器中完成 Microsoft 授权",
            bg=COLORS["card2"],
            fg=COLORS["accent"],
            font=(self.family, 9, "bold"),
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 2))
        code_row = tk.Frame(self.device_frame, bg=COLORS["card2"])
        code_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 4))
        tk.Label(
            code_row,
            text="一次性代码",
            bg=COLORS["card2"],
            fg=COLORS["muted"],
            font=(self.family, 9),
        ).pack(side=LEFT, padx=(0, 10))
        self.device_code_var = StringVar(value="")
        tk.Label(
            code_row,
            textvariable=self.device_code_var,
            bg=COLORS["card2"],
            fg=COLORS["amber"],
            font=(self.family, 18, "bold"),
        ).pack(side=LEFT)
        device_buttons = tk.Frame(self.device_frame, bg=COLORS["card2"])
        device_buttons.grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(2, 10))
        self.open_uri_btn = ttk.Button(
            device_buttons, text="打开登录页", style="Link.TButton", command=self._open_device_uri
        )
        self.open_uri_btn.pack(side=LEFT)
        self.copy_code_btn = ttk.Button(
            device_buttons, text="复制代码", style="Small.TButton", command=self._copy_device_code
        )
        self.copy_code_btn.pack(side=LEFT, padx=(8, 0))
        self.cancel_login_btn = ttk.Button(
            device_buttons, text="取消登录", style="Small.TButton", command=lambda: self._cancel_auth_flow()
        )
        self.cancel_login_btn.pack(side=LEFT, padx=(8, 0))
        self.device_status_var = StringVar(value="等待浏览器授权，完成后此区域会自动关闭。")
        tk.Label(
            self.device_frame,
            textvariable=self.device_status_var,
            bg=COLORS["card2"],
            fg=COLORS["muted"],
            font=(self.family, 8),
            anchor="w",
            justify="left",
            wraplength=360,
        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=12, pady=(0, 9))
        self.device_frame.bind(
            "<Configure>",
            lambda event: self.device_status_var.set(self.device_status_var.get()),
        )

    def _build_log_panel(self, outer: ttk.Frame) -> None:
        log_header = ttk.Frame(outer)
        log_header.pack(fill="x", pady=(4, 5))
        ttk.Label(
            log_header, text="运行日志", style="Field.TLabel", font=(self.family, 10, "bold")
        ).pack(side=LEFT)
        ttk.Button(
            log_header, text="打开日志文件", style="Small.TButton", command=self._open_log_file
        ).pack(side=RIGHT)
        ttk.Button(
            log_header, text="清空显示", style="Small.TButton", command=self._clear_log_display
        ).pack(side=RIGHT, padx=(0, 7))
        self.auto_scroll = BooleanVar(value=True)
        ttk.Checkbutton(log_header, text="自动滚动", variable=self.auto_scroll).pack(
            side=RIGHT, padx=(0, 10)
        )

        log_frame = tk.Frame(outer, bg=COLORS["log_bg"], highlightbackground=COLORS["border"], highlightthickness=1)
        log_frame.pack(fill="both", expand=True)
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_frame,
            bg=COLORS["log_bg"],
            fg="#cbd5e1",
            insertbackground=COLORS["fg"],
            selectbackground=COLORS["select"],
            selectforeground=COLORS["fg"],
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            wrap="word",
            font=("Consolas", 9),
            height=10,
            padx=10,
            pady=8,
            state="disabled",
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.tag_configure("DEBUG", foreground="#7f93ad")
        self.log_text.tag_configure("INFO", foreground="#cbd5e1")
        self.log_text.tag_configure("WARNING", foreground=COLORS["amber"])
        self.log_text.tag_configure("ERROR", foreground="#f87171")
        self.log_text.tag_configure("CRITICAL", foreground="#fca5a5")

    def _update_static_texts(self) -> None:
        listen = f"[{self.config.listen_host}]:{self.config.listen_port}" if ":" in self.config.listen_host else f"{self.config.listen_host}:{self.config.listen_port}"
        self.hint_var.set(
            f"本地客户端接入地址：{listen}  ·  客户端版本由目标服务器决定（保活端 1.20.4）  ·  必须使用同一正版账号\n"
            f"配置文件：{self.store.path}  ·  日志文件：{self.config.log_file}"
        )

    # ------------------------------------------------------------------
    # Queue / status rendering
    # ------------------------------------------------------------------
    def _enqueue_status(self, snapshot: RuntimeStatus) -> None:
        self.queue.put(("status", snapshot))

    def _poll_queue(self) -> None:
        processed = 0
        try:
            while processed < 400:
                item = self.queue.get_nowait()
                processed += 1
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1], item[2])
                elif kind == "status":
                    self._apply_status(item[1])
                elif kind == "device_code":
                    _kind, attempt_id, device = item
                    if attempt_id == self.auth_attempt_id and self.auth_flow_active:
                        self._show_device_code(device)
                elif kind == "auth_success":
                    _kind, attempt_id, session = item
                    if attempt_id == self.auth_attempt_id and self.auth_flow_active:
                        self._auth_login_succeeded(session)
                    else:
                        # The browser authorization may finish just as the user
                        # cancels. Tokens are already persisted by then, so make
                        # the displayed account state match the secure store.
                        self._refresh_auth_state()
                        self._render_status()
                        logging.getLogger("mc_relay").info(
                            "检测到 Microsoft 授权在取消前已完成，已同步本机账号状态"
                        )
                elif kind == "auth_error":
                    _kind, attempt_id, message, _requires_login = item
                    if attempt_id == self.auth_attempt_id and self.auth_flow_active:
                        self._auth_login_failed(message)
                elif kind == "auth_cancelled":
                    _kind, attempt_id = item
                    if attempt_id == self.auth_attempt_id and self.auth_flow_active:
                        self._finish_auth_flow()
        except queue.Empty:
            pass
        if not self.root.winfo_exists():
            return
        self.root.after(80, self._poll_queue)

    def _append_log(self, levelno: int, text: str) -> None:
        if levelno >= logging.CRITICAL:
            tag = "CRITICAL"
        elif levelno >= logging.ERROR:
            tag = "ERROR"
        elif levelno >= logging.WARNING:
            tag = "WARNING"
        elif levelno >= logging.INFO:
            tag = "INFO"
        else:
            tag = "DEBUG"
        self.log_text.configure(state="normal")
        self.log_text.insert(END, text + "\n", tag)
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 1400:
            self.log_text.delete("1.0", f"{line_count - 1000}.0")
        self.log_text.configure(state="disabled")
        if self.auto_scroll.get():
            self.log_text.see(END)

    def _apply_status(self, snapshot: RuntimeStatus) -> None:
        previous_running = self.status.running
        self.status = snapshot
        if previous_running and not snapshot.running:
            self._refresh_auth_state()
        self._render_status()

    def _auth_display_text(self, *, short: bool) -> str:
        status = self.status
        if self.auth_flow_active:
            return "等待 Microsoft 授权…" if short else "等待 Microsoft 授权…\n请在下方查看一次性代码并在浏览器中完成登录"
        if status.running and status.auth_name:
            if short:
                return f"已认证 · {status.auth_name}"
            return f"已认证 · {status.auth_name}\nUUID {(status.auth_uuid or '')[:8]}… · 当前运行会话"
        if self.auth_logged_in and self.saved_profile is not None:
            if short:
                return f"已登录 · {self.saved_profile.name}"
            return f"已登录 · {self.saved_profile.name}\nUUID {self.saved_profile.id[:8]}… · 令牌已加密保存"
        if self.has_saved:
            return (
                "需要重新登录"
                if short
                else "本机已保存账号，但令牌不可用或 OAuth Client ID 已更改\n请点击“登录 Microsoft”重新授权"
            )
        return "未登录" if short else "未登录 · 请使用 Microsoft 正版账号完成设备代码授权"

    def _render_status(self) -> None:
        s = self.status
        state_text_map = {
            "stopped": "未连接",
            "starting": "正在启动…",
            "authenticating": "正在认证…",
            "binding": "正在监听…",
            "connecting": "正在连接…",
            "online_idle": "在线（保活中）",
            "relay_handoff": "会话移交中…",
            "relay": "在线（客户端中继）",
            "resuming": "正在恢复保活…",
            "reconnect_wait": "等待重连",
            "stopping": "正在断开…",
            "error": "连接错误",
        }
        state_text = state_text_map.get(s.phase, s.phase)
        state_color = COLORS["fg"]
        if s.phase in ("online_idle", "relay"):
            state_color = COLORS["green"] if s.phase == "online_idle" else COLORS["accent"]
        elif s.phase in ("connecting", "relay_handoff", "resuming", "starting", "authenticating", "binding"):
            state_color = COLORS["accent"]
        elif s.phase == "reconnect_wait":
            state_color = COLORS["amber"]
        elif s.phase == "error":
            state_color = COLORS["red"]
        elif s.phase == "stopping":
            state_color = COLORS["muted"]

        if s.phase in ("starting", "authenticating", "binding"):
            upstream_text = "未连接"
        elif s.upstream == "online":
            upstream_text = "已在线"
        elif s.upstream == "relay":
            upstream_text = "由本地客户端接管"
        elif s.upstream == "connecting":
            upstream_text = "正在登录…"
        elif s.upstream == "handoff":
            upstream_text = "正在移交…"
        elif s.phase == "reconnect_wait":
            upstream_text = "已断开 · 等待重连"
        else:
            upstream_text = "未连接"

        if s.listener == "listening" and s.listener_address:
            listener_text = f"监听中 · {s.listener_address}"
        elif s.listener == "starting":
            listener_text = "正在启动…"
        else:
            listener_text = "未监听"

        mode_map = {
            "online_idle": "保活在线",
            "relay": "客户端透明中继",
            "relay_handoff": "移交账号会话",
            "connecting": "登录 / 配置中",
            "resuming": "恢复保活中",
            "reconnect_wait": f"退避重连 · 第 {s.retry_attempt} 次",
            "stopping": "清理中",
            "error": "已停止",
            "stopped": "空闲",
            "starting": "准备中",
            "authenticating": "准备中",
            "binding": "准备中",
        }
        mode_text = mode_map.get(s.phase, s.mode)
        target_text = f"{s.target}\n保活协议 {s.protocol} · Java 1.20.4"

        self.card_values["state"].configure(text=state_text, fg=state_color)
        self.card_values["auth"].configure(text=self._auth_display_text(short=True))
        self.card_values["upstream"].configure(text=upstream_text)
        self.card_values["listener"].configure(text=listener_text)
        self.card_values["mode"].configure(text=mode_text)
        self.card_values["target"].configure(text=target_text)

        detail = s.detail or ""
        if s.phase == "error" and s.error:
            detail = f"连接错误：{s.error}"
        self.detail_label.configure(
            text=detail,
            fg="#fca5a5" if s.phase == "error" else ("#bae6fd" if s.phase in ("online_idle", "relay") else "#cbd5e1"),
        )
        last_keepalive = time.strftime("%H:%M:%S", time.localtime(s.last_keepalive_at)) if s.last_keepalive_at else "—"
        traffic = f"中继流量 ↑ {_format_bytes(s.bytes_client_to_server)}  ↓ {_format_bytes(s.bytes_server_to_client)}"
        self.metrics_var.set(
            f"KeepAlive 应答 {s.keepalives_answered} 次 · 最近 {last_keepalive} · {traffic} · 重试 {s.retry_attempt} 次"
        )
        self.account_value.configure(text=self._auth_display_text(short=False))

        self.start_btn.configure(state="normal" if (not s.running and not self.auth_flow_active) else "disabled")
        self.disconnect_btn.configure(
            state="normal" if (s.running and s.phase != "stopping") else "disabled"
        )
        self.login_btn.configure(
            state="normal" if (not s.running and not self.auth_flow_active) else "disabled",
            text="重新登录" if (self.has_saved or self.auth_logged_in) else "登录 Microsoft",
        )
        self.logout_btn.configure(
            state="normal"
            if (not s.running and (self.has_saved or self.auth_logged_in))
            else "disabled"
        )
        self.settings_btn.configure(state="normal")

    def _refresh_auth_state(self) -> bool:
        self.has_saved = self.auth.has_saved_login()
        self.saved_profile = (
            self.auth.saved_account(self.config.oauth_client_id) if self.has_saved else None
        )
        self.auth_logged_in = self.saved_profile is not None
        return self.auth_logged_in

    def _on_root_configure(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        self._set_wrap_lengths(event.width)

    def _set_wrap_lengths(self, window_width: int) -> None:
        width = max(360, window_width - 72)
        for label in (self.info_label, self.detail_label, self.metrics_label, self.hint_label):
            try:
                label.configure(wraplength=width)
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # Start / disconnect
    # ------------------------------------------------------------------
    def _on_start(self) -> None:
        if self.engine.running or self.auth_flow_active:
            return
        self._refresh_auth_state()
        if not self.auth_logged_in:
            reason = (
                "本机保存的 OAuth 登录与当前 Client ID 不匹配，请重新登录 Microsoft 账号。"
                if self.has_saved
                else "请先点击“登录 Microsoft”，完成正版账号设备代码授权后再开始连接。"
            )
            messagebox.showinfo("需要正版登录", reason, parent=self.root)
            self._render_status()
            return
        logging.getLogger("mc_relay").info("用户点击“开始连接”")
        if not self.engine.start():
            messagebox.showwarning("无法开始连接", "当前连接仍在运行或正在清理，请稍后再试。", parent=self.root)

    def _on_disconnect(self) -> None:
        if self.engine.running:
            logging.getLogger("mc_relay").info("用户点击“断开连接”")
            self.engine.stop(wait=False)
        if self.auth_flow_active:
            self._cancel_auth_flow(quiet=True)

    # ------------------------------------------------------------------
    # Microsoft device-code login
    # ------------------------------------------------------------------
    def _on_login(self) -> None:
        if self.engine.running or self.auth_flow_active:
            return
        if self.has_saved or self.auth_logged_in:
            if not messagebox.askyesno(
                "重新登录",
                "重新登录会在授权成功后替换本机当前保存的正版账号令牌。是否继续？",
                parent=self.root,
            ):
                return
        self.auth_attempt_id += 1
        attempt_id = self.auth_attempt_id
        self.auth_flow_active = True
        self.auth_cancel = threading.Event()
        self.device_code = None
        self.device_frame.grid_remove()
        self.device_code_var.set("")
        self.device_status_var.set("正在向 Microsoft 申请设备代码…")
        logging.getLogger("mc_relay").info("开始 Microsoft 设备代码登录流程")
        self._render_status()
        thread = threading.Thread(
            target=self._auth_worker,
            args=(attempt_id, self.config.oauth_client_id, self.auth_cancel),
            name="ms-device-login",
            daemon=True,
        )
        thread.start()

    def _auth_worker(self, attempt_id: int, client_id: str, cancel_event: threading.Event) -> None:
        try:
            device = self.auth.start_device_flow(client_id)
            self.queue.put(("device_code", attempt_id, device))
            session = self.auth.complete_device_login(device, client_id, cancel_event)
            self.queue.put(("auth_success", attempt_id, session))
        except AuthCancelled:
            self.queue.put(("auth_cancelled", attempt_id))
        except AuthError as exc:
            self.queue.put(("auth_error", attempt_id, str(exc), exc.requires_login))
        except Exception as exc:  # noqa: BLE001 - report unexpected login failures
            logging.getLogger("mc_relay").exception("Microsoft 登录出现未预期错误")
            self.queue.put(("auth_error", attempt_id, f"登录失败：{exc}", False))

    def _show_device_code(self, device: DeviceCode) -> None:
        self.device_code = device
        self.device_code_var.set(device.user_code)
        self.device_status_var.set(
            f"在浏览器打开 {device.verification_uri} 并输入上面的代码。"
            f"授权完成后会自动继续，无需刷新页面。"
        )
        self.account_buttons.grid_remove()
        self.account_note.grid_remove()
        self.device_frame.grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=12, pady=(8, 12)
        )
        try:
            webbrowser.open(device.verification_uri)
        except Exception:
            pass
        logging.getLogger("mc_relay").info(
            "请打开 %s 并输入一次性代码完成 Microsoft 授权（代码不会写入日志）",
            device.verification_uri,
        )

    def _open_device_uri(self) -> None:
        if self.device_code is None:
            return
        try:
            webbrowser.open(self.device_code.verification_uri)
        except Exception:
            pass

    def _copy_device_code(self) -> None:
        if self.device_code is None:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.device_code.user_code)
            self.root.update_idletasks()
            self.device_status_var.set("一次性代码已复制到剪贴板。")
        except tk.TclError:
            pass

    def _finish_auth_flow(self) -> None:
        self.auth_flow_active = False
        self.auth_cancel = None
        self.device_code = None
        try:
            self.device_frame.grid_remove()
            self.account_buttons.grid()
            self.account_note.grid()
        except tk.TclError:
            pass
        self._refresh_auth_state()
        self._render_status()

    def _cancel_auth_flow(self, *, quiet: bool = False) -> None:
        if not self.auth_flow_active:
            return
        self.auth_attempt_id += 1
        if self.auth_cancel is not None:
            self.auth_cancel.set()
        self._finish_auth_flow()
        if not quiet:
            logging.getLogger("mc_relay").info("已取消 Microsoft 登录")

    def _auth_login_succeeded(self, session: AuthSession) -> None:
        self._finish_auth_flow()
        logging.getLogger("mc_relay").info("正版账号已就绪：%s", session.profile.name)

    def _auth_login_failed(self, message: str) -> None:
        self._finish_auth_flow()
        logging.getLogger("mc_relay").error("Microsoft 登录失败：%s", message)
        messagebox.showerror("Microsoft 登录失败", message, parent=self.root)

    def _on_logout(self) -> None:
        if self.engine.running or self.auth_flow_active:
            return
        if not self.has_saved and not self.auth_logged_in:
            return
        if not messagebox.askyesno(
            "退出登录",
            "退出登录会删除本机保存的加密令牌（包括 Microsoft 刷新令牌）。是否继续？",
            parent=self.root,
        ):
            return
        try:
            self.auth.logout()
        except AuthError as exc:
            messagebox.showerror("退出登录失败", str(exc), parent=self.root)
            return
        self._refresh_auth_state()
        self._render_status()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def _on_settings(self) -> None:
        if self._settings_dialog is not None and not self._settings_dialog.closed:
            try:
                self._settings_dialog.top.lift()
                self._settings_dialog.top.focus_force()
            except tk.TclError:
                pass
            return
        if self.auth_flow_active:
            self._cancel_auth_flow(quiet=True)
        self._settings_dialog = SettingsDialog(
            self, self.config, self.store, self.auth, self._apply_config_from_settings
        )

    def _on_settings_closed(self, dialog: SettingsDialog) -> None:
        if self._settings_dialog is dialog:
            self._settings_dialog = None

    def _apply_config_from_settings(self, saved: AppConfig) -> None:
        try:
            setup_logging(saved.log_level, saved.log_file, gui_queue=self.queue)
        except Exception as exc:
            raise ConfigError(f"日志文件无法初始化：{exc}") from exc
        self.config = saved
        self.engine.apply_config(saved)
        self._refresh_auth_state()
        self._update_static_texts()
        if not self.engine.running:
            self.status.target = f"{saved.target_host}:{saved.target_port}"
            self.status.protocol = saved.protocol_version
        self._render_status()
        logging.getLogger("mc_relay").info(
            "配置已保存：目标 %s:%d；本地监听 %s:%d；自动重连=%s；重连间隔 %.1f–%.1f 秒；保活超时 %d 秒；日志级别 %s；日志文件 %s",
            saved.target_host,
            saved.target_port,
            saved.listen_host,
            saved.listen_port,
            "开启" if saved.auto_reconnect else "关闭",
            saved.reconnect_initial_seconds,
            saved.reconnect_max_seconds,
            saved.keepalive_timeout_seconds,
            saved.log_level,
            saved.log_file,
        )

    # ------------------------------------------------------------------
    # Log tools and window close
    # ------------------------------------------------------------------
    def _clear_log_display(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", END)
        self.log_text.configure(state="disabled")
        self._append_log(logging.INFO, "（窗口显示已清空，磁盘日志文件不受影响）")

    def _open_log_file(self) -> None:
        logger = logging.getLogger("mc_relay")
        logger.debug("用户打开日志文件")
        path = Path(self.config.log_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            else:
                webbrowser.open(path.resolve().as_uri())
        except Exception as exc:
            messagebox.showerror("无法打开日志文件", f"{path}\n{exc}", parent=self.root)

    def _on_close(self) -> None:
        if self.engine.running:
            if not messagebox.askyesno(
                "退出程序",
                "连接仍在运行。退出将断开上游、关闭本地监听并清理会话。是否继续？",
                parent=self.root,
            ):
                return
        if self.auth_flow_active:
            self._cancel_auth_flow(quiet=True)
        if self.engine.running:
            logging.getLogger("mc_relay").info("用户关闭程序：正在断开连接并清理资源")
            self.engine.stop(wait=True, timeout=4.0)
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def run_gui() -> None:
    _enable_dpi_awareness()
    root = Tk()
    root.withdraw()
    data_dir = default_data_dir()
    store = ConfigStore(data_dir)
    startup_warnings: list[str] = []
    try:
        config = store.load()
    except ConfigError as exc:
        config = default_config(data_dir)
        startup_warnings.append(
            f"{exc}\n\n已临时使用默认配置启动；原配置文件未被覆盖，请在设置页检查并保存。"
        )

    log_queue: "queue.Queue[tuple]" = queue.Queue()
    try:
        setup_logging(config.log_level, config.log_file, gui_queue=log_queue)
    except OSError as exc:
        fallback = default_log_file(data_dir)
        startup_warnings.append(
            f"配置的日志文件无法打开：{config.log_file}\n{exc}\n\n已改用默认日志路径：{fallback}"
        )
        config = replace(config, log_file=fallback, log_level="INFO")
        try:
            setup_logging(config.log_level, config.log_file, gui_queue=log_queue)
        except OSError as fatal:
            root.destroy()
            raise RuntimeError(f"无法初始化日志系统：{fatal}") from fatal

    auth = AuthManager(TokenStore(data_dir / "auth.dat"))
    root.deiconify()
    RelayApp(root, config, store, auth, log_queue)
    if startup_warnings:
        warning_text = "\n\n".join(startup_warnings)
        root.after(
            250,
            lambda: messagebox.showwarning("启动提示", warning_text, parent=root),
        )
    root.mainloop()


def main() -> None:
    run_gui()


if __name__ == "__main__":
    main()
