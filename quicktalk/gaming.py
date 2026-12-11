"""Game awareness: is a game in front right now?

Used for automatic game mode (a lighter speech model while you play, the more
accurate one on the desktop). Only asks Windows about the window in front:
nothing is read from or injected into any game.
"""

from __future__ import annotations

import sys
import time

WIN = sys.platform == "win32"
# windows that cover the screen but aren't games
SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow",
                 "ApplicationFrameWindow", "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland"}
NOT_GAMES = {"explorer.exe", "quicktalk.exe", "python.exe", "pythonw.exe", "discord.exe",
             "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vlc.exe", "mpc-hc64.exe",
             "code.exe", "devenv.exe", "powerpnt.exe", "taskmgr.exe", "searchhost.exe", "lockapp.exe"}


def _foreground_info() -> tuple[str, str, bool] | None:
    """(process name, window class, covers its whole monitor) of the window in front."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    name = ""
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION: no other rights needed
    if h:
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                name = buf.value.rsplit("\\", 1)[-1].lower()
        finally:
            k32.CloseHandle(h)

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

    r = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(info))
    m = info.rcMonitor
    full = r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom
    return name, cls.value, full


def looks_like_game(name: str, cls: str, full: bool, extra: list[str] | tuple = ()) -> bool:
    """Fullscreen or borderless window that isn't the desktop, a browser or a video player,
    or a program you listed yourself (for windowed games)."""
    name = (name or "").lower()
    if name and name in {e.lower() for e in extra}:
        return True
    if not full or cls in SHELL_CLASSES or name in NOT_GAMES:
        return False
    return True


def foreground_exe(extra: list[str] | tuple = ()) -> tuple[str | None, bool]:
    """(program name of the window in front, does it look like a game)."""
    if not WIN:
        return None, False
    try:
        info = _foreground_info()
    except Exception:
        return None, False
    if not info:
        return None, False
    return info[0] or None, looks_like_game(*info, extra=extra)


def game_in_front(extra: list[str] | tuple = ()) -> bool:
    if not WIN:
        return False
    try:
        info = _foreground_info()
    except Exception:
        return False
    return bool(info) and looks_like_game(*info, extra=extra)


class GameMode:
    """Decides when to switch, without flapping: a game must stay in front for a few
    seconds before game mode starts (alt-tab to check something doesn't count), and be
    gone for a while before it ends."""

    def __init__(self, enter_after: float = 6.0, leave_after: float = 20.0):
        self.enter_after = enter_after
        self.leave_after = leave_after
        self.active = False
        self._since: float | None = None

    def update(self, is_game: bool, now: float | None = None) -> bool | None:
        """Returns True (start game mode), False (end it) or None (no change)."""
        now = time.monotonic() if now is None else now
        if is_game == self.active:
            self._since = None
            return None
        if self._since is None:
            self._since = now
        if now - self._since >= (self.enter_after if is_game else self.leave_after):
            self.active = is_game
            self._since = None
            return is_game
        return None
