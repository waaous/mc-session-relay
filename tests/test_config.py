from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from mc_relay.config import (
    APP_CONFIG_VERSION,
    AppConfig,
    ConfigError,
    ConfigStore,
    ConfigValidationError,
    default_config,
    validate_config,
)
from mc_relay.constants import DEFAULT_OAUTH_CLIENT_ID, DEFAULT_TARGET_HOST


def test_defaults_match_acceptance_requirements(tmp_path: Path) -> None:
    config = default_config(tmp_path)
    assert config.target_host == DEFAULT_TARGET_HOST == "3c3u.org"
    assert config.target_port == 25565
    assert config.listen_host == "127.0.0.1"
    assert config.listen_port == 25565
    assert config.protocol_version == 765
    assert config.auth_method == "microsoft_device_code"
    assert config.oauth_client_id == DEFAULT_OAUTH_CLIENT_ID
    assert config.auto_reconnect is True
    assert config.keepalive_auto_response is True
    assert config.keepalive_timeout_seconds == 90
    assert config.log_level == "INFO"
    assert Path(config.log_file).parent == (tmp_path / "logs").resolve()
    valid = validate_config(config, base_dir=tmp_path)
    assert valid == config


def _valid(tmp_path: Path, **changes) -> AppConfig:
    base = default_config(tmp_path)
    return validate_config(replace(base, **changes), base_dir=tmp_path)


@pytest.mark.parametrize(
    "changes, fragment",
    [
        ({"target_host": ""}, "不能为空"),
        ({"target_host": "https://3c3u.org"}, "格式无效"),
        ({"target_host": "bad host"}, "格式无效"),
        ({"target_port": 0}, "1–65535"),
        ({"target_port": 65536}, "1–65535"),
        ({"target_port": "25565"}, "必须是整数"),
        ({"target_port": True}, "必须是整数"),
        ({"listen_host": "example.com"}, "IP 地址或 localhost"),
        ({"listen_port": 70000}, "1–65535"),
        ({"protocol_version": 766}, "1.20.4"),
        ({"auth_method": "offline"}, "设备代码流"),
        ({"oauth_client_id": "not-a-uuid"}, "OAuth Client ID"),
        ({"auto_reconnect": "yes"}, "布尔值"),
        ({"keepalive_auto_response": False}, "不能关闭"),
        ({"reconnect_initial_seconds": 0}, "0.2–600"),
        ({"reconnect_max_seconds": 1, "reconnect_initial_seconds": 3}, "不能小于"),
        ({"reconnect_jitter": 0.9}, "0–0.5"),
        ({"keepalive_timeout_seconds": 5}, "30–600"),
        ({"keepalive_timeout_seconds": 90.0}, "整数秒"),
        ({"log_level": "TRACE"}, "日志级别"),
        ({"log_file": "  "}, "不能为空"),
    ],
)
def test_validation_rejects_invalid_values(tmp_path: Path, changes: dict, fragment: str) -> None:
    base = default_config(tmp_path)
    with pytest.raises(ConfigValidationError) as exc_info:
        validate_config(replace(base, **changes), base_dir=tmp_path)
    assert any(fragment in error for error in exc_info.value.errors)


def test_proxy_loop_detection(tmp_path: Path) -> None:
    base = default_config(tmp_path)
    with pytest.raises(ConfigValidationError, match="回环"):
        validate_config(
            replace(base, target_host="127.0.0.1", target_port=25565, listen_port=25565),
            base_dir=tmp_path,
        )
    with pytest.raises(ConfigValidationError, match="回环"):
        validate_config(
            replace(base, target_host="localhost", listen_host="0.0.0.0", target_port=25565, listen_port=25565),
            base_dir=tmp_path,
        )
    # Same port is fine when target is remote and listener is local.
    assert _valid(tmp_path, target_host="3c3u.org", listen_host="127.0.0.1", target_port=25565, listen_port=25565)


def test_log_path_must_be_a_file_path(tmp_path: Path) -> None:
    base = default_config(tmp_path)
    directory = tmp_path / "a-directory"
    directory.mkdir()
    with pytest.raises(ConfigValidationError, match="不能是目录"):
        validate_config(replace(base, log_file=str(directory)), base_dir=tmp_path)


def test_normalisation_and_relative_log_path(tmp_path: Path) -> None:
    base = default_config(tmp_path)
    normalized = validate_config(
        replace(
            base,
            target_host=" 3C3U.ORG ",
            oauth_client_id=" 11111111-1111-4111-8111-111111111111 ",
            log_level="debug",
            log_file="relative/relay.log",
        ),
        base_dir=tmp_path,
    )
    assert normalized.target_host == "3c3u.org"
    assert normalized.oauth_client_id == "11111111-1111-4111-8111-111111111111"
    assert normalized.log_level == "DEBUG"
    assert normalized.log_file == str((tmp_path / "relative" / "relay.log").resolve())


def test_store_save_load_roundtrip_and_atomic_file(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    original = replace(
        default_config(tmp_path),
        target_host="127.0.0.1",
        target_port=25566,
        listen_host="localhost",
        listen_port=25567,
        auto_reconnect=False,
        reconnect_initial_seconds=1.5,
        reconnect_max_seconds=30.0,
        reconnect_jitter=0.1,
        keepalive_timeout_seconds=60,
        log_level="DEBUG",
    )
    saved = store.save(original)
    assert store.path.exists()
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert raw["target_host"] == "127.0.0.1"
    assert raw["config_version"] == APP_CONFIG_VERSION
    loaded = store.load()
    assert loaded == saved
    assert loaded.listen_host == "localhost"
    assert loaded.keepalive_timeout_seconds == 60
    assert not list(tmp_path.glob(".config-*.tmp"))


def test_store_load_missing_returns_defaults(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "new-data-dir")
    loaded = store.load()
    assert loaded.target_host == "3c3u.org"
    assert loaded.listen_port == 25565
    assert Path(loaded.log_file).parent == (tmp_path / "new-data-dir" / "logs").resolve()


def test_store_load_partial_and_unknown_fields(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    store.data_dir.mkdir(parents=True, exist_ok=True)
    store.path.write_text(
        json.dumps({"target_host": "example.org", "target_port": 25566, "unknown": 1}),
        encoding="utf-8",
    )
    loaded = store.load()
    assert loaded.target_host == "example.org"
    assert loaded.target_port == 25566
    assert loaded.listen_port == 25565


@pytest.mark.parametrize("content", ["not json", "[]", '{"target_port": "bad"}', '{"target_port": 70000}'])
def test_store_load_corrupt_or_invalid_raises_config_error(tmp_path: Path, content: str) -> None:
    store = ConfigStore(tmp_path)
    store.data_dir.mkdir(parents=True, exist_ok=True)
    store.path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load()


def test_store_save_rejects_invalid_and_unwritable_log(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    base = default_config(tmp_path)
    with pytest.raises(ConfigValidationError, match="目标服务器端口"):
        store.save(replace(base, target_port=0))
    log_dir = tmp_path / "log-as-dir"
    log_dir.mkdir()
    with pytest.raises(ConfigValidationError):
        store.save(replace(base, log_file=str(log_dir)))


def test_validate_config_writes_nothing_when_save_not_called(tmp_path: Path) -> None:
    base = default_config(tmp_path)
    validate_config(base, base_dir=tmp_path)
    assert not (tmp_path / "logs").exists()
