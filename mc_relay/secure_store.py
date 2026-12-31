"""Windows DPAPI protected token storage. No plaintext token fallback."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import tempfile
from ctypes import wintypes
from pathlib import Path
from typing import Any


class SecureStoreError(Exception):
    """Token storage could not be read, decrypted, or written."""


if os.name == "nt":
    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    _ENTROPY = b"MCSessionRelay/dpapi-token-store/v1"

    def _blob(data: bytes) -> tuple[_DataBlob, Any]:
        buf = ctypes.create_string_buffer(data, max(1, len(data)))
        return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi_protect(data: bytes) -> bytes:
        in_blob, _in_buf = _blob(data)
        entropy_blob, _entropy_buf = _blob(_ENTROPY)
        out_blob = _DataBlob()
        ctypes.set_last_error(0)
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "MCSessionRelay OAuth token",
            ctypes.byref(entropy_blob),
            None,
            None,
            0,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise SecureStoreError(
                "Windows DPAPI 加密失败：" + ctypes.FormatError(ctypes.get_last_error())
            )
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)

    def _dpapi_unprotect(data: bytes) -> bytes:
        in_blob, _in_buf = _blob(data)
        entropy_blob, _entropy_buf = _blob(_ENTROPY)
        out_blob = _DataBlob()
        ctypes.set_last_error(0)
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(entropy_blob),
            None,
            None,
            0,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise SecureStoreError(
                "Windows DPAPI 解密失败（令牌可能属于其他 Windows 用户或已损坏）："
                + ctypes.FormatError(ctypes.get_last_error())
            )
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)

else:  # pragma: no cover - the deliverable targets Windows
    def _dpapi_protect(data: bytes) -> bytes:
        raise SecureStoreError("当前系统不支持 Windows DPAPI，无法安全保存令牌")

    def _dpapi_unprotect(data: bytes) -> bytes:
        raise SecureStoreError("当前系统不支持 Windows DPAPI，无法读取令牌")


class TokenStore:
    """Persist an auth record encrypted for the current Windows user."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def save(self, record: dict[str, Any]) -> None:
        if not isinstance(record, dict):
            raise SecureStoreError("令牌记录必须是对象")
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = _dpapi_protect(plaintext)
        envelope = {
            "version": 1,
            "protection": "windows-dpapi-current-user",
            "data": base64.b64encode(encrypted).decode("ascii"),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="ascii",
                dir=self.path.parent,
                prefix=".auth-",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(envelope, fh, ensure_ascii=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        except OSError as exc:
            raise SecureStoreError(f"无法写入令牌存储：{exc}") from exc
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            envelope = json.loads(self.path.read_text(encoding="ascii"))
            if (
                not isinstance(envelope, dict)
                or envelope.get("version") != 1
                or envelope.get("protection") != "windows-dpapi-current-user"
                or not isinstance(envelope.get("data"), str)
            ):
                raise SecureStoreError("令牌存储格式无效")
            encrypted = base64.b64decode(envelope["data"], validate=True)
            plaintext = _dpapi_unprotect(encrypted)
            record = json.loads(plaintext.decode("utf-8"))
        except SecureStoreError:
            raise
        except Exception as exc:
            raise SecureStoreError(f"无法读取令牌存储：{exc}") from exc
        if not isinstance(record, dict):
            raise SecureStoreError("令牌存储内容无效")
        return record

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SecureStoreError(f"无法删除令牌存储：{exc}") from exc
