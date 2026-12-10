"""Global hotkeys with Windows' own RegisterHotKey.

Least privilege: unlike a keyboard hook (which sees every key you press, like a
keylogger would), RegisterHotKey only tells us when one of OUR combinations is
pressed. Windows does the matching. Works while a game has focus, also when the
game runs as administrator, and anti-cheat systems treat it as normal.

Combinations are pressed-together keys like "ctrl+alt+h". Windows hands that
combination to us instead of the game, which is why the defaults use Ctrl+Alt:
games practically never need those.
"""

from __future__ import annotations

import logging
import sys
import threading

log = logging.getLogger(__name__)

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
WM_HOTKEY, WM_QUIT = 0x0312, 0x0012

MODIFIERS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
             "win": MOD_WIN, "windows": MOD_WIN}
KEYS = {
    "page up": 0x21, "pageup": 0x21, "pgup": 0x21, "page down": 0x22, "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "ins": 0x2D, "delete": 0x2E, "del": 0x2E, "space": 0x20, "tab": 0x09,
    "enter": 0x0D, "return": 0x0D, "backspace": 0x08, "pause": 0x13, "scroll lock": 0x91,
    "plus": 0xBB, "=": 0xBB, "minus": 0xBD, "-": 0xBD, ",": 0xBC, ".": 0xBE,
}
KEYS.update({f"f{i}": 0x6F + i for i in range(1, 25)})
KEYS.update({chr(c): c for c in range(ord("0"), ord("9") + 1)})
KEYS.update({chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)})
KEYS.update({f"num {i}": 0x60 + i for i in range(10)})


class HotkeyError(ValueError):
    pass


def parse(combo: str) -> tuple[int, int]:
    """'ctrl+alt+page up' -> (modifiers, virtual key). Raises HotkeyError with a plain message."""
    text = (combo or "").strip().lower()
    if not text:
        raise HotkeyError("empty hotkey")
    parts = [p.strip() for p in text.replace(" + ", "+").split("+")]
    if text.endswith("++"):  # "ctrl++" means ctrl and the plus key
        parts = parts[:-2] + ["plus"]
    mods, key = 0, None
    for p in parts:
        if p in MODIFIERS:
            mods |= MODIFIERS[p]
        elif p in KEYS and key is None:
            key = KEYS[p]
        else:
            raise HotkeyError(f"'{combo}': unknown key '{p}'")
    if key is None:
        raise HotkeyError(f"'{combo}': needs a key besides Ctrl/Alt/Shift")
    return mods, key


class Hotkeys:
    """bind({combo: callback}) registers them (replacing earlier ones). Callbacks run on
    the hotkey thread, so keep them short (put an event in a queue)."""

    def __init__(self):
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self.errors: list[str] = []

    def bind(self, bindings: dict[str, object]) -> list[str]:
        self.stop()
        self.errors = []
        if sys.platform != "win32":
            return ["Hotkeys only work on Windows (use the tray icon)"]
        parsed = []
        for combo, cb in bindings.items():
            if not combo:
                continue
            try:
                parsed.append((combo, *parse(combo), cb))
            except HotkeyError as exc:
                self.errors.append(str(exc))
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(parsed, ready), name="hotkeys", daemon=True)
        self._thread.start()
        ready.wait(3)
        return list(self.errors)

    def _run(self, parsed, ready) -> None:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # creates this thread's message queue
        self._thread_id = kernel32.GetCurrentThreadId()
        callbacks = {}
        for i, (combo, mods, vk, cb) in enumerate(parsed, start=1):
            if user32.RegisterHotKey(None, i, mods | MOD_NOREPEAT, vk):
                callbacks[i] = cb
            else:
                self.errors.append(f"'{combo}' is already used by another program, pick another in Settings")
        ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam in callbacks:
                    try:
                        callbacks[msg.wParam]()
                    except Exception:
                        log.exception("hotkey action failed")
        finally:
            for i in callbacks:
                user32.UnregisterHotKey(None, i)

    def stop(self) -> None:
        if self._thread and self._thread.is_alive() and sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            self._thread.join(timeout=2)
        self._thread = None
