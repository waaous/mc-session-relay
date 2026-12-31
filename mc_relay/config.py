"""Configuration model, validation, and atomic JSON persistence."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from .constants import (
    AUTH_METHOD_DEVICE_CODE,
    DEFAULT_KEEPALIVE_TIMEOUT,
    DEFAULT_LISTEN_HOST,
    DEFAULT_LISTEN_PORT,
    DEFAULT_LOG_LEVEL,
    DEFAULT_OAUTH_CLIENT_ID,
    DEFAULT_RECONNECT_INITIAL,
    DEFAULT_RECONNECT_JITTER,
    DEFAULT_RECONNECT_MAX,
    DEFAULT_TARGET_HOST,
    DEFAULT_TARGET_PORT,
    LOG_LEVELS,
    SUPPORTED_PROTOCOL,
    SUPPORTED_VERSION,
)

APP_CONFIG_VERSION = 1


def default_data_dir() -> Path:
    """Return the per-user data directory, overridable for tests/portable use."""

    override = os.environ.get("MCSESSIONRELAY_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return (base / "MCSessionRelay").resolve()


def default_log_file(data_dir: Path | None = None) -> str:
    return str(((data_dir or default_data_dir()) / "logs" / "relay.log").resolve())


class ConfigError(Exception):
    """Base class for configuration failures."""


class ConfigValidationError(ConfigError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("；".join(errors))


@dataclass
class AppConfig:
    target_host: str = DEFAULT_TARGET_HOST
    target_port: int = DEFAULT_TARGET_PORT
    listen_host: str = DEFAULT_LISTEN_HOST
    listen_port: int = DEFAULT_LISTEN_PORT
    protocol_version: int = SUPPORTED_PROTOCOL
    auth_method: str = AUTH_METHOD_DEVICE_CODE
    oauth_client_id: str = DEFAULT_OAUTH_CLIENT_ID
    auto_reconnect: bool = True
    reconnect_initial_seconds: float = DEFAULT_RECONNECT_INITIAL
    reconnect_max_seconds: float = DEFAULT_RECONNECT_MAX
    reconnect_jitter: float = DEFAULT_RECONNECT_JITTER
    keepalive_auto_response: bool = True
    keepalive_timeout_seconds: int = DEFAULT_KEEPALIVE_TIMEOUT
    log_level: str = DEFAULT_LOG_LEVEL
    log_file: str = field(default_factory=default_log_file)
    config_version: int = APP_CONFIG_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, raw: Any) -> "AppConfig":
        if not isinstance(raw, dict):
            raise ConfigError("配置文件顶层必须是 JSON 对象")
        defaults = cls()
        values: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in raw:
                values[f.name] = raw[f.name]
            else:
                values[f.name] = getattr(defaults, f.name)
        return cls(**values)


def default_config(data_dir: Path | None = None) -> AppConfig:
    base = data_dir or default_data_dir()
    return AppConfig(log_file=default_log_file(base))


def _normalise_host(value: Any, label: str, *, errors: list[str], listen: bool = False) -> str:
    if not isinstance(value, str):
        errors.append(f"{label}必须是字符串")
        return ""
    host = value.strip()
    if not host:
        errors.append(f"{label}不能为空")
        return ""
    if any(ord(ch) < 0x21 for ch in host) or "/" in host or "://" in host:
        errors.append(f"{label}格式无效：请填写主机名或 IP，不要包含协议、路径或空格")
        return host
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ip = ipaddress.ip_address(bare)
        return str(ip)
    except ValueError:
        pass
    if listen:
        if host.lower() == "localhost":
            return "localhost"
        errors.append(f"{label}必须是 IP 地址或 localhost")
        return host
    candidate = host[:-1] if host.endswith(".") else host
    try:
        ascii_host = candidate.encode("idna").decode("ascii").lower()
    except UnicodeError:
        errors.append(f"{label}不是有效的域名")
        return host
    if len(ascii_host) > 253:
        errors.append(f"{label}过长（最多 253 个字符）")
        return ascii_host
    labels = ascii_host.split(".")
    label_re = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    if any(not label_re.match(part) for part in labels):
        errors.append(f"{label}不是有效的域名或 IP 地址")
    return ascii_host


def _check_port(value: Any, label: str, *, errors: list[str]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{label}必须是整数")
        return None
    if not 1 <= value <= 65535:
        errors.append(f"{label}必须在 1–65535 之间")
        return None
    return value


def _check_number(
    value: Any,
    label: str,
    *,
    low: float,
    high: float,
    errors: list[str],
) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"{label}必须是数字")
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        errors.append(f"{label}必须是有限数字")
        return None
    if not low <= number <= high:
        errors.append(f"{label}必须在 {low:g}–{high:g} 之间")
        return None
    return number


def _validate_log_file(value: Any, base_dir: Path | None, *, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append("日志保存路径不能为空")
        return ""
    expanded = os.path.expandvars(os.path.expanduser(value.strip()))
    path = Path(expanded)
    if not path.is_absolute():
        path = (Path(base_dir or default_data_dir()) / path).resolve()
    else:
        path = path.resolve()
    if path.exists() and path.is_dir():
        errors.append("日志保存路径不能是目录，请填写日志文件路径")
        return str(path)
    if os.name == "nt":
        bad = re.search(r'[<>"|?*\x00-\x1f]', path.name)
        if bad:
            errors.append('日志保存路径包含 Windows 不允许的字符（< > " | ? *）')
        if path.name.upper() in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "COM2",
            "COM3",
            "COM4",
            "COM5",
            "COM6",
            "COM7",
            "COM8",
            "COM9",
            "LPT1",
            "LPT2",
            "LPT3",
            "LPT4",
            "LPT5",
            "LPT6",
            "LPT7",
            "LPT8",
            "LPT9",
            ".CON",
            ".PRN",
            ".AUX",
            ".NUL",
        }:
            errors.append("日志文件名是 Windows 保留名称，请更换")
    return str(path)


def validate_config(
    config: AppConfig,
    *,
    base_dir: Path | None = None,
    check_log_writable: bool = False,
) -> AppConfig:
    """Validate and return a normalised copy, or raise ConfigValidationError."""

    errors: list[str] = []
    if not isinstance(config, AppConfig):
        raise ConfigValidationError(["配置对象类型无效"])
    if config.config_version != APP_CONFIG_VERSION:
        errors.append("配置文件版本不受支持")

    target = _normalise_host(config.target_host, "目标服务器地址", errors=errors)
    target_port = _check_port(config.target_port, "目标服务器端口", errors=errors)
    listen = _normalise_host(config.listen_host, "本地监听地址", errors=errors, listen=True)
    listen_port = _check_port(config.listen_port, "本地监听端口", errors=errors)

    if target_port is not None and listen_port is not None and target_port == listen_port:
        loop_names = {"localhost", "127.0.0.1", "::1"}
        if target in loop_names and (listen in loop_names or listen in {"0.0.0.0", "::"}):
            errors.append("目标服务器是环回地址且端口与本地监听相同，会形成代理回环")
        elif target == listen:
            errors.append("目标服务器地址与本地监听地址相同且端口相同，会形成代理回环")

    if config.protocol_version != SUPPORTED_PROTOCOL:
        errors.append(
            f"保活端当前仅支持 Minecraft Java {SUPPORTED_VERSION}（协议 {SUPPORTED_PROTOCOL}）；"
            "本地客户端版本不受此配置项限制"
        )
    if config.auth_method != AUTH_METHOD_DEVICE_CODE:
        errors.append("仅支持 Microsoft 正版账号设备代码流认证")

    client_id = str(config.oauth_client_id or "").strip().lower()
    try:
        if str(uuid.UUID(client_id)) != client_id:
            raise ValueError
    except (ValueError, AttributeError):
        errors.append("OAuth Client ID 必须是标准 UUID（例如 00000000-0000-0000-0000-000000000000）")
        client_id = str(config.oauth_client_id or "").strip()

    if not isinstance(config.auto_reconnect, bool):
        errors.append("自动重连开关必须是布尔值")
    if not isinstance(config.keepalive_auto_response, bool):
        errors.append("KeepAlive 自动应答开关必须是布尔值")
    elif not config.keepalive_auto_response:
        errors.append(
            "KeepAlive 自动应答不能关闭：Minecraft 协议只允许客户端原样应答服务端心跳，关闭后无法保活"
        )

    initial = _check_number(
        config.reconnect_initial_seconds,
        "重连初始间隔",
        low=0.2,
        high=600.0,
        errors=errors,
    )
    maximum = _check_number(
        config.reconnect_max_seconds,
        "重连最大间隔",
        low=0.2,
        high=3600.0,
        errors=errors,
    )
    if initial is not None and maximum is not None and maximum < initial:
        errors.append("重连最大间隔不能小于初始间隔")
    jitter = _check_number(
        config.reconnect_jitter,
        "重连随机抖动",
        low=0.0,
        high=0.5,
        errors=errors,
    )

    if isinstance(config.keepalive_timeout_seconds, bool) or not isinstance(
        config.keepalive_timeout_seconds, int
    ):
        errors.append("保活超时必须是整数秒")
    elif not 30 <= config.keepalive_timeout_seconds <= 600:
        errors.append("保活超时必须在 30–600 秒之间")

    log_level = str(config.log_level or "").strip().upper()
    if log_level not in LOG_LEVELS:
        errors.append("日志级别必须是 " + "、".join(LOG_LEVELS) + " 之一")

    log_file = _validate_log_file(config.log_file, base_dir, errors=errors)
    if check_log_writable and log_file:
        try:
            parent = Path(log_file).parent
            parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a", encoding="utf-8"):
                pass
        except OSError as exc:
            errors.append(f"日志文件无法写入：{exc}")

    if errors:
        raise ConfigValidationError(errors)

    return replace(
        config,
        target_host=target,
        target_port=int(target_port),  # type: ignore[arg-type]
        listen_host=listen,
        listen_port=int(listen_port),  # type: ignore[arg-type]
        oauth_client_id=client_id,
        auto_reconnect=bool(config.auto_reconnect),
        reconnect_initial_seconds=float(initial),  # type: ignore[arg-type]
        reconnect_max_seconds=float(maximum),  # type: ignore[arg-type]
        reconnect_jitter=float(jitter),  # type: ignore[arg-type]
        keepalive_timeout_seconds=int(config.keepalive_timeout_seconds),
        log_level=log_level,
        log_file=log_file,
    )


class ConfigStore:
    """Load/save config.json under the application data directory."""

    def __init__(self, data_dir: Path | str | None = None, filename: str = "config.json"):
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir else default_data_dir()
        self.path = self.data_dir / filename

    def load(self) -> AppConfig:
        if not self.path.exists():
            return default_config(self.data_dir)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            return validate_config(AppConfig.from_dict(raw), base_dir=self.data_dir)
        except ConfigValidationError as exc:
            raise ConfigError("配置文件校验失败：" + "；".join(exc.errors)) from exc
        except ConfigError:
            raise
        except Exception as exc:
            raise ConfigError(f"无法读取配置文件 {self.path}：{exc}") from exc

    def save(self, config: AppConfig) -> AppConfig:
        normalised = validate_config(
            config,
            base_dir=self.data_dir,
            check_log_writable=True,
        )
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(normalised.to_dict(), ensure_ascii=False, indent=2) + "\n"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.data_dir,
                prefix=".config-",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        except OSError as exc:
            raise ConfigError(f"无法保存配置文件 {self.path}：{exc}") from exc
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return normalised
