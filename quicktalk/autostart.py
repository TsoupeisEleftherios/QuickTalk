"""Start QuickTalk when you log in to Windows (off unless you turn it on).

Uses the normal per-user "Run" list in the registry (HKEY_CURRENT_USER), the same place
Discord and Steam use: no admin rights, nothing system-wide, and Uninstall removes it.
Only for QuickTalk.exe (when running from source there is no single program to start).
"""

from __future__ import annotations

import sys

from .paths import FROZEN

KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "QuickTalk"


def available() -> bool:
    return FROZEN and sys.platform == "win32"


def _command() -> str:
    return f'"{sys.executable}"'


def is_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as k:
            winreg.QueryValueEx(k, NAME)
            return True
    except OSError:
        return False


def set_enabled(on: bool) -> None:
    if sys.platform != "win32":
        return
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            if not available():
                raise RuntimeError("only QuickTalk.exe can start with Windows")
            winreg.SetValueEx(k, NAME, 0, winreg.REG_SZ, _command())
        else:
            try:
                winreg.DeleteValue(k, NAME)
            except FileNotFoundError:
                pass


def keep_path_current() -> None:
    """The folder was moved or updated: point the entry at this QuickTalk.exe."""
    if not (available() and is_enabled()):
        return
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as k:
            current = winreg.QueryValueEx(k, NAME)[0]
        if current != _command():
            set_enabled(True)
    except OSError:
        pass
