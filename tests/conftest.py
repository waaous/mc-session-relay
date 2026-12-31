"""Shared test fixtures.

Keep one hidden Tk interpreter alive for the whole pytest process. Several GUI
tests create and destroy their own Tk roots; repeatedly unloading and
reinitializing Tcl/Tk on Windows can intermittently fail with
``invalid command name "tcl_findLibrary"``. An anchor root avoids that
reinitialization race without changing how each test builds its window.
"""

from __future__ import annotations

import os
import tkinter as tk

import pytest


@pytest.fixture(scope="session", autouse=True)
def _keep_tcl_alive():
    anchor = None
    if os.name == "nt":
        try:
            anchor = tk.Tk()
            anchor.withdraw()
            try:
                anchor.attributes("-alpha", 0.0)
            except Exception:
                pass
        except Exception:
            anchor = None
    try:
        yield anchor
    finally:
        if anchor is not None:
            try:
                anchor.destroy()
            except Exception:
                pass
