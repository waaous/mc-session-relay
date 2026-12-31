"""Application-wide constants."""

from __future__ import annotations

APP_NAME = "MC 会话中继"
APP_ID = "MCSessionRelay"
APP_VERSION = "1.0.0"

DEFAULT_TARGET_HOST = "3c3u.org"
DEFAULT_TARGET_PORT = 25565
DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 25565

SUPPORTED_PROTOCOL = 765
SUPPORTED_VERSION = "1.20.4"

AUTH_METHOD_DEVICE_CODE = "microsoft_device_code"
AUTH_METHOD_LABEL = "Microsoft 正版账号（OAuth 2.0 设备代码流）"

# Public OAuth client identifier published by the open-source Prism Launcher
# project. It is not a secret. A personal deployment may replace it in the
# settings page with its own Mojang-approved application client ID.
DEFAULT_OAUTH_CLIENT_ID = "c36a9fb6-4f2a-41ff-90bd-ae7cc92031eb"
OAUTH_SCOPE = "XboxLive.signin offline_access"

DEFAULT_RECONNECT_INITIAL = 3.0
DEFAULT_RECONNECT_MAX = 120.0
DEFAULT_RECONNECT_JITTER = 0.2
DEFAULT_KEEPALIVE_TIMEOUT = 90
DEFAULT_LOG_LEVEL = "INFO"

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
