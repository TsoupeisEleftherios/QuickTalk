"""The subtitles. Nothing else is ever on screen.

- Plain outlined text on a fully transparent, click-through window.
  No box, no border, no taskbar entry, never steals focus.
- Names and subtitles have their own sizes, changeable live with hotkeys.
- Re-asserts "always on top" twice a second, so it stays above games in
  borderless, windowed, and "fullscreen" that Windows runs with Fullscreen
  Optimizations (the default for most DirectX 11/12 games).
- Follows the monitor your game is on.
- Notices true exclusive fullscreen, where Windows hides every other window.
"""

from __future__ import annotations

import sys
import time
import zlib
from collections import OrderedDict

KEY = "#010203"  # this colour becomes see-through
PALETTE = ["#7FD8FF", "#FFD166", "#A0E57B", "#FF9AA2", "#C3A6FF", "#FFB86B", "#6EE7C8", "#F4A7D7"]
WIN = sys.platform == "win32"
MIN_SIZE, MAX_SIZE = 10, 72


def speaker_color(key: str) -> str:
    return PALETTE[zlib.crc32(key.encode()) % len(PALETTE)] if key else "#FFFFFF"


# ------------------------------------------------------------------ Win32 helpers
if WIN:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

    def hwnd_of(widget) -> int:
        return user32.GetParent(widget.winfo_id())

    def make_click_through(hwnd: int) -> None:
        GWL_EXSTYLE = -20
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        # LAYERED | TRANSPARENT | TOOLWINDOW (no taskbar) | NOACTIVATE | TOPMOST
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | 0x80000 | 0x20 | 0x80 | 0x08000000 | 0x8)

    def force_topmost(hwnd: int) -> None:
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010 | 0x0040)

    def foreground_monitor(exclude: set[int]) -> tuple[int, int, int, int] | None:
        fg = user32.GetForegroundWindow()
        if not fg or fg in exclude:
            return None
        mon = user32.MonitorFromWindow(fg, 2)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(mon, ctypes.byref(info)):
            return None
        r = info.rcMonitor
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def exclusive_fullscreen() -> bool:
        state = ctypes.c_int(0)
        try:
            ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
        except Exception:
            return False
        return state.value == 3  # QUNS_RUNNING_D3D_FULL_SCREEN


class Overlay:
    def __init__(self, master, cfg):
        import tkinter as tk
        from tkinter import font as tkfont

        self.cfg = cfg.overlay
        self.entries: OrderedDict = OrderedDict()
        self.status: tuple[str, float, float] | None = None  # text, shown at, seconds
        self.preview_until = 0.0
        self.visible = True
        self.dirty = True
        self._fse = False
        self._last_top = 0.0
        self._last_fse_check = 0.0
        self.exclude_hwnds: set[int] = set()

        self.win = win = tk.Toplevel(master)
        win.title("QuickTalk")
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=KEY)
        if WIN:
            win.attributes("-transparentcolor", KEY)
        win.attributes("-alpha", float(self.cfg.opacity))
        self.canvas = tk.Canvas(win, bg=KEY, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.f_name = tkfont.Font(family="Segoe UI", weight="bold")
        self.f_text = tkfont.Font(family="Segoe UI", weight="bold")
        self.f_partial = tkfont.Font(family="Segoe UI", weight="bold", slant="italic")
        self.f_small = tkfont.Font(family="Segoe UI", weight="bold")
        self.f_orig = tkfont.Font(family="Segoe UI")
        self._apply_sizes()
        self.monitor = (0, 0, win.winfo_screenwidth(), win.winfo_screenheight())
        self._geom = None
        self._place()
        self._fit(0, 0)
        win.update_idletasks()
        if WIN:
            self.hwnd = hwnd_of(win)
            make_click_through(self.hwnd)
            self.exclude_hwnds.add(self.hwnd)
        win.after(100, self._tick)

    # ------------------------------------------------------------ sizes
    def _apply_sizes(self) -> None:
        c = self.cfg
        self.f_name.configure(size=int(c.name_size))
        self.f_text.configure(size=int(c.text_size))
        self.f_partial.configure(size=int(c.text_size))
        self.f_orig.configure(size=int(c.original_size))
        self.f_small.configure(size=max(11, int(c.text_size * 0.6)))
        self.dirty = True

    def resize(self, what: str, step: int) -> int:
        """what = 'text' or 'name'. Returns the new size."""
        key = "text_size" if what == "text" else "name_size"
        new = max(MIN_SIZE, min(MAX_SIZE, int(self.cfg[key]) + step))
        self.cfg[key] = new
        if what == "text":
            self.cfg["original_size"] = max(MIN_SIZE, int(new * 0.62))
        self._apply_sizes()
        self.preview_until = time.time() + 2.5
        return new

    def apply_config(self, cfg) -> None:
        """Settings changed on disk: restyle without restarting."""
        self.cfg = cfg.overlay
        self.win.attributes("-alpha", float(self.cfg.opacity))
        self._apply_sizes()
        self._place()

    # ------------------------------------------------------------ placement
    def _place(self) -> None:
        """The window is only as big as the text on it (see _fit). Here: just the monitor."""
        _x, _y, w, h = self.monitor
        self.w = w
        self.h = int(h * 0.45)
        self._geom = None
        self.dirty = True

    def _fit(self, width: int, height: int) -> None:
        """Shrink the window to the text. Nothing to show = a 1x1 pixel window, so Windows
        doesn't have to blend a big see-through window over the game all the time."""
        mx, my, mw, mh = self.monitor
        if width <= 0 or height <= 0:
            geom = f"1x1+{mx}+{my}"
        else:
            height = min(height, self.h)
            pos = str(self.cfg.position)
            side = int(mw * 0.02)
            if pos.endswith("left"):
                left = mx + side
            elif pos.endswith("right"):
                left = mx + mw - width - side
            else:
                left = mx + (mw - width) // 2
            top = my + int(mh * 0.05) if pos.startswith("top") else my + mh - int(mh * 0.08) - height
            geom = f"{width}x{height}+{left}+{top}"
        if geom != self._geom:
            self._geom = geom
            self.win.geometry(geom)

    # ------------------------------------------------------------ events (main thread)
    def show_status(self, text: str | None, seconds: float = 6) -> None:
        self.status = (text, time.time(), seconds) if text else None
        self.dirty = True

    def replay(self, lines: list[tuple]) -> None:
        """Missed-line hotkey: show the last lines again for a few seconds."""
        now = time.time()
        for line_id, (_t, who, text, color) in lines:
            if line_id in self.entries:  # still on screen: just keep it there longer
                self.entries[line_id]["t"] = now
                self.entries.move_to_end(line_id)
                continue
            key = ("replay", line_id)
            self.entries.pop(key, None)
            self.entries[key] = {"speakers": [who] if who else [], "color_key": who or "", "color": color,
                                 "text": text, "original": None, "partial": False, "mine": False,
                                 "t": now, "replay": True}
        while len(self.entries) > max(int(self.cfg.max_lines), len(lines)):
            self.entries.popitem(last=False)
        if not lines:
            self.show_status("No subtitles yet.", 3)
        self.dirty = True

    def show_talkback(self, ev: dict) -> None:
        """Talk-back: the line to say, its plain-letter spelling, and what you said."""
        now = time.time()
        seconds = float(ev.get("seconds") or 15)
        rows = [("Say", ev.get("say"), "#FFD166")]
        if ev.get("sounds"):
            rows.append(("Sounds like", ev["sounds"], "#9AD0FF"))
        if ev.get("said"):
            rows.append(("You said", ev["said"], "#A0A6B0"))
        for key in [k for k in self.entries if isinstance(k, tuple) and k[:1] == ("talkback",)]:
            del self.entries[key]
        for i, (who, text, color) in enumerate(rows):
            if text:
                self.entries[("talkback", i)] = {"speakers": [who], "color_key": who, "color": color, "text": text,
                                                "original": None, "partial": False, "mine": False, "t": now,
                                                "seconds": seconds}
        while len(self.entries) > max(int(self.cfg.max_lines), len(rows)):
            self.entries.popitem(last=False)
        self.show_status(None)
        self.dirty = True

    def forget_speaker(self, names: list[str]) -> None:
        """Muted friend: take their lines off the screen right away."""
        for key in [k for k, e in self.entries.items() if set(e["speakers"]) & set(names)]:
            del self.entries[key]
        self.dirty = True

    def handle(self, ev: dict) -> None:
        kind = ev["type"]
        if kind in ("final", "partial"):
            key = ev["id"]
            if kind == "partial" and key in self.entries and not self.entries[key]["partial"]:
                return  # the final version is already on screen
            self.entries[key] = {
                "speakers": ev.get("speakers") or [],
                "color_key": (ev.get("speaker_ids") or ev.get("speakers") or [""])[0],
                "color": ev.get("color"),  # the friend's chosen color (Settings > Friends)
                "text": ev["text"],
                "original": ev.get("original"),
                "partial": kind == "partial",
                "mine": ev.get("mine", False),
                "t": time.time(),
            }
            self.entries.move_to_end(key)
            while len(self.entries) > int(self.cfg.max_lines):
                self.entries.popitem(last=False)
            self.dirty = True
        elif kind == "drop":
            if ev["id"] in self.entries and self.entries[ev["id"]]["partial"]:
                del self.entries[ev["id"]]
                self.dirty = True
        elif kind == "talkback":
            self.show_talkback(ev)
        elif kind in ("status", "discord", "hint", "error") and ev.get("text"):
            if self.cfg.show_status or kind == "error" or ev.get("overlay"):
                self.show_status(ev["text"], ev.get("seconds") or (12 if kind in ("error", "hint", "discord") else 6))
        elif kind == "toggle":
            self.visible = not self.visible
            self.win.deiconify() if self.visible else self.win.withdraw()
            self.dirty = True

    # ------------------------------------------------------------ loop
    def _tick(self) -> None:
        """Runs every 100 ms. An error drawing one frame must not stop the subtitles."""
        try:
            self._tick_once()
        except Exception:
            import logging

            logging.getLogger(__name__).exception("overlay frame failed")
            self.dirty = True
        try:
            self.win.after(100, self._tick)
        except Exception:
            pass  # window closed

    def _tick_once(self) -> None:
        now = time.time()
        for key in [k for k, e in self.entries.items() if now - e["t"] > self.line_seconds(e)]:
            del self.entries[key]
            self.dirty = True
        if self.status and now - self.status[1] > self.status[2] and not self.status[0].startswith("●"):
            self.status = None
            self.dirty = True
        if self.preview_until and now > self.preview_until:
            self.preview_until = 0.0
            self.dirty = True
        if self.dirty and self.visible:
            self._redraw()
            self.dirty = False

        if WIN and now - self._last_top > 0.5:
            self._last_top = now
            if self.cfg.follow_game_monitor:
                mon = foreground_monitor(self.exclude_hwnds)
                if mon and mon != self.monitor and mon[2] > 0:
                    self.monitor = mon
                    self._place()
            if self.visible:
                force_topmost(self.hwnd)
        if WIN and now - self._last_fse_check > 2:
            self._last_fse_check = now
            fse = exclusive_fullscreen()
            if fse != self._fse:
                self._fse = fse
                if fse:
                    self.show_status("Game is in exclusive fullscreen, Windows hides subtitles there. "
                                     "Switch the game to borderless.", 12)

    def line_seconds(self, e: dict) -> float:
        """How long a line stays. Previews go quickly (the final text replaces them).
        Automatic (seconds_visible = 0): about reading speed, 3 to 9 seconds."""
        if e["partial"]:
            return 3.0
        if e.get("seconds"):
            return float(e["seconds"])
        if e.get("replay"):
            return 6.0
        fixed = float(self.cfg.seconds_visible or 0)
        if fixed > 0:
            return fixed
        return max(3.0, min(9.0, 2.0 + 0.055 * len(e["text"])))

    # ------------------------------------------------------------ drawing
    def _text(self, x, y, text, font, color, width=None):
        kw = dict(text=text, font=font, anchor="nw")
        if width:
            kw["width"] = width
        o = int(self.cfg.outline)
        if o > 0 and not self.cfg.background:
            for dx in range(-o, o + 1):
                for dy in range(-o, o + 1):
                    if dx or dy:
                        self.canvas.create_text(x + dx, y + dy, fill="#000000", **kw)
        item = self.canvas.create_text(x, y, fill=color, **kw)
        x0, y0, x1, y1 = self.canvas.bbox(item)
        return x1 - x0, y1 - y0

    def _visible_entries(self):
        entries = list(self.entries.values())
        if self.preview_until and time.time() < self.preview_until:
            entries = entries[-(int(self.cfg.max_lines) - 1):] if len(entries) >= int(self.cfg.max_lines) else entries
            entries.append({
                "speakers": ["Name"], "color_key": "preview", "partial": False, "mine": False,
                "text": f"Subtitles size {self.cfg.text_size}, names size {self.cfg.name_size}",
                "original": None,
            })
        return entries

    def _redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        block_w = int(min(self.w * 0.7, 1600))
        pad = 16 + int(self.cfg.outline)
        x0 = pad
        drew = False
        gap = max(6, int(self.cfg.text_size * 0.35))
        y = 8
        if self.status:
            _w, h = self._text(x0, y, self.status[0], self.f_small, "#FFC266", block_w)
            y += h + gap
            drew = True
        for e in self._visible_entries():
            drew = True
            top = y
            text_x = x0
            line_h = 0
            font = self.f_partial if e["partial"] else self.f_text
            named = bool(self.cfg.show_names and e["speakers"])
            # names and text can have different sizes: share one baseline
            base = max(self.f_name.metrics("ascent"), font.metrics("ascent")) if named else font.metrics("ascent")
            if named:
                name = " + ".join(e["speakers"])
                color = "#7FD8FF" if e["mine"] else (e.get("color") or speaker_color(e["color_key"]))
                ny = base - self.f_name.metrics("ascent")
                nw, nh = self._text(text_x, y + ny, name, self.f_name, color)
                line_h = nh + ny
                text_x += nw + max(8, int(self.cfg.name_size * 0.45))
            width = max(200, x0 + block_w - text_x)
            fg = "#D0D0D0" if e["partial"] else "#FFFFFF"
            if not e["partial"] and named and self.cfg.get("color_text", True):
                fg = "#7FD8FF" if e["mine"] else (e.get("color") or speaker_color(e["color_key"]))
            ty = base - font.metrics("ascent")
            _tw, th = self._text(text_x, y + ty, e["text"], font, fg, width)
            y += max(line_h, th + ty)
            if e["original"]:
                _ow, oh = self._text(text_x, y + 2, e["original"], self.f_orig, "#C8C8C8", width)
                y += oh + 2
            if self.cfg.background:
                rect = c.create_rectangle(x0 - 12, top - 6, x0 + block_w + 12, y + 6, fill="#121212", outline="")
                c.tag_lower(rect)
            y += gap
        if drew:
            self._fit(block_w + 2 * pad, y + 4)
        else:
            self._fit(0, 0)
