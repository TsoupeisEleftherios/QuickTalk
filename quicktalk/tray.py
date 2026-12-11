"""Tray icon (the "hidden icons" area next to the clock).

Left-click: show / hide subtitles. Right-click: menu with sizes, settings, quit.
Everything goes through the runner's event queue, so it's thread-safe.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def make_icon_image(active: bool = True, size: int = 64):
    """A small speech bubble with two subtitle lines. Grey when subtitles are hidden."""
    from PIL import Image, ImageDraw

    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bg = (88, 101, 242, 255) if active else (110, 114, 125, 255)
    d.rounded_rectangle([2, 2, s - 3, s - 3], radius=s // 5, fill=bg)
    bubble = [s * 0.17, s * 0.22, s * 0.83, s * 0.66]
    d.rounded_rectangle(bubble, radius=s // 9, fill=(255, 255, 255, 255))
    d.polygon([(s * 0.30, s * 0.64), (s * 0.30, s * 0.82), (s * 0.48, s * 0.64)], fill=(255, 255, 255, 255))
    line = bg
    d.rounded_rectangle([s * 0.27, s * 0.33, s * 0.73, s * 0.40], radius=2, fill=line)
    d.rounded_rectangle([s * 0.27, s * 0.47, s * 0.60, s * 0.54], radius=2, fill=line)
    return img


class Tray:
    def __init__(self, runner):
        import pystray
        from pystray import Menu, MenuItem as Item

        self.runner = runner
        self._img_on = make_icon_image(True)
        self._img_off = make_icon_image(False)
        put = runner.ui.put

        def act(ev):
            return lambda icon, item: put(dict(ev))

        self.menu = Menu(
            Item(lambda item: self.status_line(), None, enabled=False),
            Menu.SEPARATOR,
            Item("Show subtitles", act({"type": "toggle"}), checked=lambda item: runner.overlay.visible, default=True),
            Item("Pause translating", act({"type": "pause_toggle"}), checked=lambda item: bool(getattr(runner, "paused", False))),
            Item("Subtitles bigger", act({"type": "resize", "what": "text", "step": 2})),
            Item("Subtitles smaller", act({"type": "resize", "what": "text", "step": -2})),
            Item("Names bigger", act({"type": "resize", "what": "name", "step": 2})),
            Item("Names smaller", act({"type": "resize", "what": "name", "step": -2})),
            Menu.SEPARATOR,
            Item("Profile", Menu(self._profile_items)),
            Item("Show test subtitles", act({"type": "sample"})),
            Menu.SEPARATOR,
            Item(lambda item: f"Update to {self._update_version()}", act({"type": "open_settings", "tab": "advanced"}),
                 visible=lambda item: bool(self._update_version())),
            Item("Recent subtitles", act({"type": "open_recent"})),
            Item("Settings", act({"type": "open_settings", "tab": "basics"})),
            Item("Set up Discord names", act({"type": "open_settings", "tab": "discord"}),
                 visible=lambda item: self._discord_needs_setup()),
            Menu.SEPARATOR,
            Item("Support QuickTalk ♥", lambda icon, item: self.open_sponsor()),
            Item("Quit QuickTalk", lambda icon, item: self.quit()),
        )
        self.icon = pystray.Icon("QuickTalk", self._img_on, "QuickTalk", self.menu)

    @staticmethod
    def open_sponsor() -> None:
        """QuickTalk is free. This only opens the GitHub Sponsors page in your browser."""
        import webbrowser

        from . import SPONSOR_URL

        webbrowser.open(SPONSOR_URL)

    def _profile_items(self):
        """Profile submenu: one tick per game profile, built fresh each time it opens."""
        from pystray import Menu, MenuItem as Item

        gp = getattr(self.runner, "game_profiles", None)
        names = gp.names() if gp else []
        put = self.runner.ui.put
        items = [Item(n, (lambda name: lambda icon, item: put({"type": "load_profile", "name": name}))(n),
                      checked=(lambda name: lambda item: gp.active == name)(n), radio=True) for n in names]
        if not items:
            items = [Item("No profiles yet", None, enabled=False)]
        return items + [Menu.SEPARATOR, Item("Edit profiles...", lambda icon, item: put({"type": "open_settings", "tab": "profiles"}))]

    def _update_version(self) -> str:
        info = getattr(self.runner, "update_info", None)
        return str(info.get("version", "")) if isinstance(info, dict) else ""

    def _discord_needs_setup(self) -> bool:
        try:
            state, _ = self.runner.discord_state()
            return state in ("setup", "problem")
        except Exception:
            return False

    def status_line(self) -> str:
        c = self.runner.cfg
        from . import languages as L

        friends = ", ".join(L.name(x) for x in c.languages.friends)
        eng = self.runner.engine
        if getattr(eng, "discord_problem", None):
            names = "names: login needs attention"
        else:
            names = "names on" if getattr(eng, "mode", "") == "names" else "names off"
        return f"{friends} → {L.name(c.languages.translate_to)}  ({names})"

    def start(self) -> None:
        self.icon.run_detached()
        self.refresh()

    def refresh(self) -> None:
        """Call after anything shown in the icon or menu changed."""
        try:
            visible = self.runner.overlay.visible
            self.icon.icon = self._img_on if (visible and not getattr(self.runner, "paused", False)) else self._img_off
            paused = bool(getattr(self.runner, "paused", False))
            title = "QuickTalk - " + self.status_line() + (" - paused" if paused else "") + ("" if visible else " - hidden")
            self.icon.title = title[:127]  # Windows tooltip limit
            self.icon.update_menu()
        except Exception as exc:
            log.debug("tray refresh: %s", exc)

    def stop(self) -> None:
        try:
            self.icon.stop()
        except Exception:
            pass

    quit_grace = 4.0  # seconds QuickTalk gets to close normally

    def quit(self) -> None:
        """Ask QuickTalk to close normally. If it hasn't closed 4 seconds later
        (something is stuck), close it anyway, so Quit always works."""
        import threading

        self.runner.ui.put({"type": "quit"})
        t = threading.Timer(self.quit_grace, self._force_exit)
        t.daemon = True
        t.start()

    def _force_exit(self) -> None:
        import os

        log.warning("QuickTalk did not close by itself, closing it now")
        for part in (getattr(self.runner, "hotkeys", None), self):
            try:
                part.stop()
            except Exception:
                pass
        logging.shutdown()
        os._exit(0)
