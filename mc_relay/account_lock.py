"""Cross-process single-account session lock."""

from __future__ import annotations

import ctypes
import os
import re
from ctypes import wintypes
from pathlib import Path
from typing import Any


class AccountInUseError(Exception):
    """Another live MC 会话中继 instance already owns this Minecraft account."""


class AccountMutex:
    """Prevent two tool instances from logging in with the same account.

    On Windows this uses a session-local named mutex, which the kernel releases
    automatically if the process exits or crashes.
    """

    def __init__(self, account_id: str, data_dir: Path | str | None = None):
        cleaned = re.sub(r"[^0-9a-fA-F-]", "", str(account_id)).lower()
        if not cleaned:
            raise ValueError("账号标识不能为空")
        self.account_id = cleaned
        self.name = f"Local\\MCSessionRelay-Account-{cleaned}"
        self.data_dir = Path(data_dir) if data_dir else None
        self._handle: Any = None
        self._file: Any = None

    def acquire(self) -> None:
        if self._handle is not None or self._file is not None:
            return
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, self.name)
            last_error = ctypes.get_last_error()
            if not handle:
                raise OSError(f"无法创建账号会话互斥量：{ctypes.FormatError(last_error)}")
            if last_error == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                raise AccountInUseError(
                    "该正版账号已在另一个“MC 会话中继”实例中运行。"
                    "同一账号同一时间只能由一个实例持有，请先断开另一个实例。"
                )
            self._handle = handle
            self._kernel32 = kernel32
            return
        # Non-Windows fallback for development: advisory file lock.
        import fcntl  # type: ignore[import-not-found]

        base = self.data_dir or (Path.home() / ".local" / "share" / "MCSessionRelay")
        lock_dir = Path(base) / "account-locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_file = open(lock_dir / f"{self.account_id}.lock", "a+", encoding="ascii")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_file.close()
            raise AccountInUseError(
                "该正版账号已在另一个“MC 会话中继”实例中运行，请先断开另一个实例。"
            ) from exc
        self._file = lock_file

    def release(self) -> None:
        if self._handle is not None:
            try:
                self._kernel32.ReleaseMutex(self._handle)
            finally:
                self._kernel32.CloseHandle(self._handle)
                self._handle = None
        if self._file is not None:
            try:
                import fcntl  # type: ignore[import-not-found]

                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            finally:
                self._file.close()
                self._file = None

    def __enter__(self) -> "AccountMutex":
        self.acquire()
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()
