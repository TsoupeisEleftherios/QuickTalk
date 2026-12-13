"""QuickTalk without any window: only the subtitles, controlled by hotkeys.

Tray icon (hidden icons, next to the clock): left-click shows/hides the
subtitles, right-click has sizes, settings and Quit.

Hotkeys (change them in config.toml [hotkeys]):
  F8                    show / hide subtitles
  Ctrl+Alt+PageUp/Down  subtitles bigger / smaller
  Ctrl+Alt+Home/End     names bigger / smaller
  Ctrl+Alt+Q            quit

Sizes you set with hotkeys are saved. Edits to config.toml (by hand or
by hand) are picked up within two seconds, no restart needed.
"""

from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

from .config import load_config, load_config_safe, set_values

log = logging.getLogger("quicktalk")

# settings that only change how subtitles look: no engine restart needed
LOOK_ONLY = {"overlay", "hotkeys", "app"}
LIVE = LOOK_ONLY | {"fixes", "gaming"}  # applied without restarting the speech engine


_MUTEX = None


def single_instance() -> bool:
    """Two copies would mean two overlays on top of each other."""
    if sys.platform != "win32":
        return True
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # reliable error code from Windows
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    global _MUTEX
    if _MUTEX:
        return True  # we already own it
    handle = k32.CreateMutexW(None, False, "Local\\QuickTalkSubtitles")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: someone else has it
        if handle:
            k32.CloseHandle(handle)  # don't keep it alive, or it never goes away when they quit
        return False
    _MUTEX = handle
    return True


class Runner:
    def __init__(self, config_path: str):
        import tkinter as tk

        from .overlay import Overlay

        self.path = Path(config_path)
        try:
            from .config import migrate_config

            for change in migrate_config(self.path):
                log.info("settings updated: %s", change)
        except Exception as exc:  # a broken file is handled by load_config_safe below
            log.debug("migration skipped: %s", exc)
        self.cfg, self._config_problem = load_config_safe(self.path)
        self.ui: queue.Queue = queue.Queue()
        self.root = tk.Tk()
        # errors inside screen callbacks go to logs\errors.log instead of an invisible console
        self.root.report_callback_exception = lambda *exc: log.error("screen callback failed", exc_info=exc)
        self.root.withdraw()  # no window, no taskbar entry
        self.overlay = Overlay(self.root, self.cfg)
        self.engine = None
        self.web = None
        self._mtime = self._stat()
        self._save_timer = None
        self._restarting = False
        self.tray = None
        self.settings = None
        self.recent_window = None
        self._last_speaker: tuple[list, list] = ([], [])
        self._muted_by_key: set[str] = set()
        self.update_info: dict | None = None  # a newer version on GitHub, if any
        self.history: "OrderedDict[int, tuple]" = OrderedDict()  # last subtitles, memory only
        self._quitting = False
        self._discord_logged_out = False
        self.paused = False
        from .hotkeys import Hotkeys
        from .profiles import FriendProfiles, profiles_path

        self.hotkeys = Hotkeys()
        set_low_priority(bool(self.cfg.app.low_priority))
        self.profiles = FriendProfiles(profiles_path(self.path), remember=bool(self.cfg.app.remember_friends))
        from .game_profiles import AutoSwitch, GameProfiles

        self.game_profiles = GameProfiles(profiles_path(self.path).parent / "game_profiles.json")
        self.autoswitch = AutoSwitch(self.game_profiles, lambda name, why: self.ui.put(
            {"type": "load_profile", "name": name, "why": why, "auto": True}))
        self._quiet_apply = False
        self._running_check = 0.0
        self._migrate_secret()
        try:
            from .autostart import keep_path_current

            keep_path_current()  # the folder may have been moved or updated
        except Exception:
            pass

    def _migrate_secret(self) -> None:
        """Older versions kept the Client Secret in config.toml. Move it to encrypted storage."""
        secret = str(self.cfg.discord.get("client_secret", "") or "").strip()
        if not secret or self._config_problem:
            return
        try:
            from .discord_rpc import set_client_secret

            set_client_secret(secret)
            set_values(self.path, "discord", {"client_secret": ""})
            self.cfg.discord["client_secret"] = ""
            self._mtime = self._stat()
            log.info("Client Secret moved out of config.toml into encrypted storage")
        except Exception as exc:
            log.warning("could not move the Client Secret: %s", exc)

    # ------------------------------------------------------------ for the settings window
    def open_settings(self, tab: str = "basics") -> None:
        from .gui import App as Settings

        try:
            if self.settings and self.settings.root.winfo_exists():
                self.settings.select_tab(tab)
                self.settings.root.deiconify()
                self.settings.root.lift()
                self.settings.root.focus_force()
                return
        except Exception:
            pass
        self.settings = Settings(str(self.path), master=self.root, live=self, start_tab=tab,
                                 on_close=lambda: setattr(self, "settings", None))

    def _update_check(self) -> None:
        """Once after start, then once a day: is there a newer version? Never installs by itself."""
        if self._quitting:
            return
        self.root.after(24 * 3600 * 1000, self._update_check)
        if not self.cfg.app.get("check_updates", True):
            return

        def run():
            from .updater import UpdateError, check

            try:
                info = check()
            except UpdateError as exc:
                log.info("update check: %s", exc)
                return
            if info:
                self.ui.put({"type": "update_available", "info": info})

        threading.Thread(target=run, name="update-check", daemon=True).start()

    def restart(self) -> None:
        """Start a fresh copy that waits for this one to close, then quit."""
        import subprocess

        from .paths import FROZEN

        args = [sys.executable] + ([] if FROZEN else ["-m", "quicktalk"]) + ["--after", str(os.getpid())]
        flags = 0x08000000 if sys.platform == "win32" else 0  # no console window
        subprocess.Popen(args, cwd=os.getcwd(), creationflags=flags, close_fds=True)
        self.ui.put({"type": "quit"})

    def open_recent(self) -> None:
        from .gui import RecentLines

        try:
            if self.recent_window and self.recent_window.root.winfo_exists():
                self.recent_window.root.deiconify()
                self.recent_window.root.lift()
                return
        except Exception:
            pass
        self.recent_window = RecentLines(self.root, self.history, on_close=lambda: setattr(self, "recent_window", None))

    def _mute_last(self) -> None:
        """Ctrl+Alt+M: stop translating whoever spoke last (saved on the Friends tab too)."""
        ids, names = self._last_speaker
        if not ids:
            self.overlay.show_status("Nobody to mute yet.", 3)
            return
        for uid in ids:
            self.profiles.update(uid, hidden=True)
            self._muted_by_key.add(uid)
        self.overlay.forget_speaker(names)
        self.overlay.show_status(f"Muted {' + '.join(names) or 'them'}: not translated anymore. "
                                 f"{_pretty(self.cfg.hotkeys.get('unmute_all', '')) or 'Settings > Friends'} to undo.", 5)

    def _unmute(self) -> None:
        if not self._muted_by_key:
            self.overlay.show_status("Nobody was muted with the hotkey. Settings > Friends shows everyone.", 4)
            return
        names = []
        for uid in self._muted_by_key:
            self.profiles.update(uid, hidden=False)
            names.append(self.profiles.display(uid, uid))
        self._muted_by_key.clear()
        self.overlay.show_status(f"Translating {', '.join(names)} again.", 4)

    def _remember_line(self, ev: dict) -> None:
        """Keep the last 40 lines in memory for Recent subtitles (never on disk)."""
        key = ev.get("id")
        if ev.get("speaker_ids"):
            self._last_speaker = (list(ev["speaker_ids"]), list(ev.get("speakers") or []))
        self.history.pop(key, None)  # a growing line moves to the end with its new text
        self.history[key] = (time.time(), " + ".join(ev.get("speakers") or []), ev.get("text", ""), ev.get("color"))
        while len(self.history) > 40:
            self.history.popitem(last=False)

    def speed_text(self) -> str:
        """One line for Settings > Basics: what runs and how fast subtitles come."""
        eng = self.engine
        stt = getattr(eng, "stt", None) if eng else None
        pipe = getattr(eng, "pipeline", None) if eng else None
        if stt is None or pipe is None:
            return "Starting..." if eng else ""
        where = {"split": "split: graphics card listens, processor writes", "gpu": "graphics card",
                 "cpu": "processor", "dml": "AMD / Intel graphics card (DirectML, experimental)"}.get(getattr(stt, "processing", ""), "CPU" if stt.device == "cpu" else "graphics card")
        text = f"Now: '{stt.model_name}' model, {where}."
        src = getattr(eng, "source", None)
        if src is not None:
            if getattr(src, "kind", "") == "discord":
                text += " Hearing: only Discord (game sounds can't get in)."
            else:
                text += (" Hearing: everything your PC plays, game sounds included (Discord-only capture "
                         "didn't start, restart QuickTalk with Discord open).")
        st = getattr(stt, "stats", None)
        if st and st.get("short"):
            text += f" Short window on ({st['full_retry']} of {st['short']} sentences needed the full one)."
        if getattr(getattr(eng, "game", None), "active", False):
            text += " Game mode is on."
        if getattr(stt, "parked", False):
            text += " Resting: GPU memory is free until someone talks."
        s = pipe.summary()
        if s["lines"]:
            text += (f" Subtitles appear {s['delay']:.1f} s after a pause in talking"
                     f" ({s['work']:.2f} s of that is the model working).")
        else:
            text += " Speed shows here after the first subtitles."
        if s["skipped"]:
            text += f" {s['skipped']} silent pieces skipped."
        return text

    def discord_state(self) -> tuple[str, str]:
        """(state, text) for the Discord names tab: off, setup, starting, waiting, problem, ok."""
        from .discord_rpc import has_client_secret

        d = self.cfg.discord
        if not d.names:
            return "off", "Discord names are turned off (Basics tab)."
        if not d.client_id or not has_client_secret(self.cfg):
            return "setup", "Not set up yet. Do steps 1 to 4, then click Connect."
        if self._discord_logged_out:
            return "setup", "Logged out. Click Connect to log in again."
        eng = self.engine
        w = eng.watcher if eng else None
        if w is None:
            return "starting", "Starting..."
        if w.auth_problem:
            return "problem", w.auth_problem
        if w.connected.is_set():
            names = [n for uid, n in w.members.items() if uid != w.self_id]
            if w.channel_id:
                return "ok", "Connected. In your call: " + (", ".join(names) if names else "nobody else yet")
            return "ok", "Connected. Join a voice channel and names appear next to the subtitles."
        return "waiting", eng.discord_text or "Connecting to the Discord app..."

    def logout_discord(self) -> None:
        self._discord_logged_out = True
        if self.engine:
            self.engine.logout_discord()

    def connect_discord(self) -> None:
        self._discord_logged_out = False
        if self.engine:
            self.engine.discord_paused = False
        changed = self.reload_now()
        if not (changed - LOOK_ONLY) and self.engine:
            self.engine.retry_discord()  # nothing else changed: just one new login attempt

    # ------------------------------------------------------------ game profiles
    def load_profile(self, name: str, why: str = "", auto: bool = False) -> bool:
        """Apply a game profile now (from the tray, the settings, or a game coming to the front)."""
        from .game_profiles import BEFORE

        label = "your previous settings" if name == BEFORE else f"'{name}'"
        try:
            self.game_profiles.apply(name, self.path, self.profiles,
                                     remember_before=auto and name != BEFORE and self.game_profiles.active is None)
        except Exception as exc:
            self.overlay.show_status(f"Profile {label} couldn't be loaded: {exc}", 8)
            log.warning("profile %s: %s", label, exc)
            return False
        self._quiet_apply = True
        changed = self.reload_now()
        note = ("Back to your previous settings" if name == BEFORE else f"Profile {label} loaded") + (f" ({why})" if why else "")
        if changed - LIVE:
            note += ", restarting the translator..."
        self.overlay.show_status(note, 5)
        if self.tray:
            self.tray.refresh()
        try:
            if self.settings and self.settings.root.winfo_exists():
                self.settings.reload_from_disk()
        except Exception:
            pass
        return True

    def _profiles_tick(self) -> None:
        """Every 3 s: is a game with its own profile in front? (Only asks Windows which
        program is in front, and every 15 s whether the auto-loaded game still runs.)"""
        if self._quitting:
            return
        try:
            from .gaming import foreground_exe

            exe, is_game = foreground_exe(self.cfg.gaming.get("game_processes", []))
            now = time.monotonic()
            running = None
            if self.autoswitch.auto_loaded and now - self._running_check > 15:
                self._running_check = now
                running = _running_exes()
            self.autoswitch.tick(exe, is_game, running, now)
        except Exception:
            log.exception("profile check failed")
        finally:
            if not self._quitting:
                self.root.after(3000, self._profiles_tick)

    def show_sample(self) -> None:
        """Test subtitles: see position, sizes and colors without anyone talking."""
        friends = [(f.get("alias") or f["name"], f["color"]) for _uid, f in self.profiles.all()[:3]]
        while len(friends) < 3:
            from .profiles import PALETTE

            friends.append((["Jonas", "Lena", "Mats"][len(friends)], PALETTE[len(friends) % len(PALETTE)]))
        lines = ["Push B, they are all on the roof!", "Wait for me, I'm reloading.", "Nice shot! One left, he's low."]
        self.overlay.replay([(("sample", i), (time.time(), who, text, color))
                             for i, ((who, color), text) in enumerate(zip(friends, lines))])

    def reload_now(self, force_restart: bool = False) -> set:
        changed = self._check_config(force=True)
        if force_restart and not (changed - LOOK_ONLY):
            self._restart_engine()
        return changed

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        if self.engine:
            self.engine.set_paused(paused)
        if self.tray:
            self.tray.refresh()

    def web_url(self) -> str | None:
        return self.web.url if self.web else None

    # ------------------------------------------------------------ engine
    def _start_engine(self) -> None:
        from .app import Engine

        if self.cfg.web.enabled and self.web is None:
            from .webview import WebView

            try:
                self.web = WebView(int(self.cfg.web.port), bool(self.cfg.web.lan))
                self.web.start()
                say(f"Browser view: {self.web.url}")
            except OSError as exc:
                self.web = None
                self.ui.put({"type": "error", "text": f"Browser view failed: {exc}"})
        self.engine = Engine(self.cfg, self.ui, self.web, discord_paused=self._discord_logged_out,
                             profiles=self.profiles)
        self.engine.paused = self.paused

        def run():
            try:
                self.engine.start()
                self.ui.put({"type": "status", "text": self._help_line(), "seconds": 10})
            except Exception as exc:
                log.exception("start failed")
                self.ui.put({"type": "error", "text": f"QuickTalk could not start: {exc}"})

        threading.Thread(target=run, daemon=True).start()

    def _help_line(self) -> str:
        h = self.cfg.hotkeys
        return (f"QuickTalk ready (icon in hidden icons).  {_pretty(h.toggle)} hide   {_pretty(h.get('pause', ''))} pause   "
                f"{_pretty(h.text_bigger)}/{_pretty(h.text_smaller).split('+')[-1]} subtitle size   "
                f"{_pretty(h.names_bigger)}/{_pretty(h.names_smaller).split('+')[-1]} name size   {_pretty(h.quit)} quit")

    def _restart_engine(self) -> None:
        if self._restarting:
            return
        self._restarting = True
        old, self.engine = self.engine, None
        if self.web and not self.cfg.web.enabled:
            self.web.stop()
            self.web = None

        def run():
            if old:
                old.stop()
            self.root.after(0, self._after_restart)

        threading.Thread(target=run, daemon=True).start()

    def _after_restart(self) -> None:
        self._restarting = False
        self._start_engine()

    # ------------------------------------------------------------ hotkeys
    def _hotkeys(self) -> None:
        """(Re)register hotkeys with Windows. No keyboard hook: Windows only tells us about these."""
        h = self.cfg.hotkeys
        put = self.ui.put
        pairs = [
            ("show / hide", h.toggle, lambda: put({"type": "toggle"})),
            ("pause", h.get("pause", ""), lambda: put({"type": "pause_toggle"})),
            ("subtitles bigger", h.text_bigger, lambda: put({"type": "resize", "what": "text", "step": 2})),
            ("subtitles smaller", h.text_smaller, lambda: put({"type": "resize", "what": "text", "step": -2})),
            ("names bigger", h.names_bigger, lambda: put({"type": "resize", "what": "name", "step": 2})),
            ("names smaller", h.names_smaller, lambda: put({"type": "resize", "what": "name", "step": -2})),
            ("show last lines again", h.get("replay", ""), lambda: put({"type": "replay"})),
            ("mute last speaker", h.get("mute_last", ""), lambda: put({"type": "mute_last"})),
            ("unmute", h.get("unmute_all", ""), lambda: put({"type": "unmute_all"})),
            ("quit", h.quit, lambda: put({"type": "quit"})),
        ]
        if self.cfg.talkback.enabled:  # say something in your friends' language
            pairs.append(("talk-back", self.cfg.talkback.hotkey, lambda: put({"type": "talkback"})))
        binds, problems = {}, []
        for what, combo, cb in pairs:
            key = (combo or "").strip().lower()
            if not key:
                continue
            if key in binds:  # two actions on one key: the second would silently win
                problems.append(f"{combo} is set for two things, '{what}' is ignored")
                continue
            binds[key] = cb
        for problem in problems + self.hotkeys.bind(binds):
            put({"type": "error", "text": f"Hotkey problem: {problem}"})

    def _resize(self, what: str, step: int) -> None:
        self.overlay.resize(what, step)
        # save shortly after the last key press (holding the key = many presses)
        if self._save_timer:
            self.root.after_cancel(self._save_timer)
        self._save_timer = self.root.after(800, self._save_sizes)

    def _save_sizes(self) -> None:
        self._save_timer = None
        ov = self.overlay.cfg
        try:
            set_values(self.path, "overlay", {"text_size": int(ov.text_size), "name_size": int(ov.name_size),
                                              "original_size": int(ov.original_size)})
            self._mtime = self._stat()  # our own write is not a "settings changed" event
        except Exception as exc:
            log.warning("could not save sizes: %s", exc)

    # ------------------------------------------------------------ config watching
    def _stat(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def _check_config(self, force: bool = False) -> set:
        """Apply config.toml if it changed. Returns the names of the changed sections."""
        m = self._stat()
        if m == self._mtime and not force:
            return set()
        self._mtime = m
        try:
            new = load_config(self.path)
        except Exception as exc:
            self.overlay.show_status(f"Settings not applied, config.toml has a problem: {exc}", 12)
            return set()
        changed = {k for k in new if new[k] != self.cfg.get(k)}
        live = LIVE
        if "talkback" in changed:
            # only turning it on/off or the Discord mute changes what Discord must allow (restart),
            # the hotkey, languages and times apply right away
            old_tb, new_tb = dict(self.cfg.get("talkback", {})), dict(new.get("talkback", {}))
            if all(old_tb.get(k) == new_tb.get(k) for k in ("enabled", "mute_discord")):
                live = LIVE | {"talkback"}
        self.cfg = new
        self.profiles.remember = bool(new.app.remember_friends)
        set_low_priority(bool(new.app.low_priority))
        self.overlay.apply_config(new)
        if changed & {"hotkeys", "talkback"}:
            self._hotkeys()
        if self.tray:
            self.tray.refresh()
        if changed - live:
            self.overlay.show_status("Settings changed, restarting...", 4)
            self._restart_engine()
        elif changed:
            if changed & {"fixes", "gaming", "talkback"} and self.engine:
                self.engine.apply_live(new)
            if not self._quiet_apply:
                self.overlay.show_status("Settings applied", 3)
        self._quiet_apply = False
        return changed

    def _watch(self) -> None:
        try:
            self._check_config()
        except Exception:
            log.exception("settings check failed")
        finally:
            if not self._quitting:
                self.root.after(2000, self._watch)

    # ------------------------------------------------------------ event pump
    def _pump(self) -> None:
        """Hands queued events to the screen. One bad event must never stop this loop:
        if it did, subtitles, Quit and Settings would all stop working."""
        try:
            for _ in range(200):
                try:
                    ev = self.ui.get_nowait()
                except queue.Empty:
                    break
                try:
                    if self._handle_event(ev) == "quit":
                        return
                except Exception:
                    log.exception("could not handle %s", ev.get("type") if isinstance(ev, dict) else ev)
        finally:
            if not self._quitting:
                self.root.after(40, self._pump)

    def _handle_event(self, ev: dict):
        t = ev["type"]
        if t == "resize":
            self._resize(ev["what"], ev["step"])
        elif t == "discord_retry":
            if self.engine:
                self.engine.retry_discord()
        elif t == "pause_toggle":
            self.set_paused(not self.paused)
        elif t == "update_available":
            new = self.update_info is None or self.update_info.get("version") != ev["info"].get("version")
            self.update_info = ev["info"]
            if new:
                self.overlay.show_status(f"QuickTalk {ev['info']['version']} is out: tray icon > Update.", 8)
            if self.tray:
                self.tray.refresh()
        elif t == "open_recent":
            self.open_recent()
        elif t == "talkback":
            voice = getattr(self.engine, "voice", None) if self.engine else None
            if voice is not None:
                voice.trigger()
            else:
                self.overlay.show_status("Talk-back is off: Settings > Advanced > Talk-back.", 5)
        elif t == "load_profile":
            self.load_profile(ev["name"], ev.get("why", ""), auto=bool(ev.get("auto")))
        elif t == "sample":
            self.show_sample()
        elif t == "replay":
            self.overlay.replay(list(self.history.items())[-3:])
        elif t == "mute_last":
            self._mute_last()
        elif t == "unmute_all":
            self._unmute()
        elif t == "open_settings":
            self.open_settings(ev.get("tab", "basics"))
        elif t == "quit":
            self.quit()
            return "quit"
        elif t == "clipboard":
            self.root.clipboard_clear()
            self.root.clipboard_append(ev["text"])
        else:
            self.overlay.handle(ev)
            if t == "final" and not ev.get("mine"):
                self._remember_line(ev)
            elif t == "talkback" and ev.get("say"):  # in Recent subtitles too, to say it again later
                self._remember_line({"id": ("talkback", time.time()), "text": ev["say"] + (
                    f"   ({ev['sounds']})" if ev.get("sounds") else ""), "speakers": ["You, to say"], "color": "#FFD166"})
            if t == "error":
                say(f"! {ev['text']}")
            elif t == "discord":
                say(f"[discord] {ev['text']}")
            if t in ("toggle", "mode", "running", "discord") and self.tray:
                self.tray.refresh()
        return None

    def _start_tray(self) -> None:
        try:
            from .tray import Tray

            self.tray = Tray(self)
            self.tray.start()
        except Exception as exc:  # no tray is not a reason to stop
            log.warning("tray icon unavailable: %s", exc)
            self.tray = None

    def run(self) -> None:
        self.overlay.show_status(self._config_problem or "QuickTalk starting...", 30)
        self._start_tray()
        self._start_engine()
        self._hotkeys()
        if not self.cfg.app.welcome_shown and not self._config_problem:
            # very first start: show where everything is
            self.root.after(1500, lambda: self.open_settings("basics"))
            try:
                set_values(self.path, "app", {"welcome_shown": True})
                self._mtime = self._stat()
                self.cfg.app["welcome_shown"] = True
            except Exception:
                pass
        self.root.after(40, self._pump)
        self.root.after(2000, self._watch)
        self.root.after(20_000, self._update_check)
        self.root.after(3000, self._profiles_tick)
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            pass
        finally:
            self._shutdown()

    def quit(self) -> None:
        self._quitting = True
        self.root.after(0, self.root.destroy)

    def _shutdown(self) -> None:
        """Each part is closed on its own, so one failing part can't keep the rest open."""
        for step in (lambda: self._save_timer and self._save_sizes(),
                     lambda: self.tray and self.tray.stop(),
                     lambda: self.hotkeys.stop(),
                     lambda: self.engine and self.engine.stop(),
                     lambda: self.web and self.web.stop()):
            try:
                step()
            except Exception:
                log.exception("while closing")


def _pretty(combo: str) -> str:
    return "+".join(p.strip().title().replace("Page Up", "PgUp").replace("Page Down", "PgDn") for p in combo.split("+"))


def _running_exes() -> set[str]:
    """Names of running programs (lowercase), to see if a game has closed."""
    try:
        import psutil

        return {(p.info.get("name") or "").lower() for p in psutil.process_iter(["name"])}
    except Exception:
        return set()


def say(text: str) -> None:
    """print() that can never raise (names with emoji or Greek letters, no console...)."""
    try:
        print(text, flush=True)
    except Exception:
        pass


def set_low_priority(on: bool) -> None:
    """Below-normal CPU priority for our own process only, so the game always wins.
    Needs no special rights: a program may always lower its own priority."""
    if sys.platform != "win32":
        return
    import ctypes

    BELOW_NORMAL, NORMAL = 0x4000, 0x20
    k32 = ctypes.windll.kernel32
    k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL if on else NORMAL)


def show_error_box(text: str, icon: int = 0x10) -> None:
    """There is no console window, so say it in a normal Windows message box."""
    say(text)
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, "QuickTalk", icon | 0x40000)  # topmost


PID_FILE = Path("logs") / "running.pid"


def _write_pid() -> None:
    """So a second start can find (and, if you say so, close) a copy that hangs."""
    try:
        PID_FILE.parent.mkdir(exist_ok=True)
        PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass


def _remove_pid() -> None:
    try:
        if PID_FILE.read_text(encoding="ascii").strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass


def _running_copy():
    """The other QuickTalk process, checked to really be ours before anything is done to it."""
    try:
        import psutil

        pid = int(PID_FILE.read_text(encoding="ascii").strip())
        if pid == os.getpid():
            return None
        p = psutil.Process(pid)
        cmd = " ".join(p.cmdline()).lower()
        exe = (p.exe() or "").lower()
        if exe == sys.executable.lower() or "quicktalk" in cmd or exe.endswith("quicktalk.exe"):
            return p
    except Exception:
        return None
    return None


def _ask_yes_no(text: str) -> bool:
    say(text)
    if sys.platform != "win32":
        return False
    import ctypes

    return ctypes.windll.user32.MessageBoxW(None, text, "QuickTalk", 0x04 | 0x20 | 0x40000) == 6  # Yes


def _wait_for_exit(pid: int, seconds: float = 15) -> None:
    try:
        import psutil

        psutil.Process(pid).wait(timeout=seconds)
    except Exception:
        pass


def main(config_path: str, after_pid: int | None = None) -> None:
    os.chdir(Path(config_path).resolve().parent)
    if after_pid:
        _wait_for_exit(after_pid)  # restarting: let the old copy finish closing first
    if not single_instance():
        other = _running_copy()
        if other is None:
            show_error_box("QuickTalk is already running: its icon is in the hidden icons next to the clock.",
                           icon=0x40)
            return
        if not _ask_yes_no("QuickTalk is already running (its icon is in the hidden icons next to the clock).\n\n"
                           "Close it and start again? Use this if it doesn't respond."):
            return
        try:
            other.kill()
            other.wait(timeout=10)
        except Exception:
            pass
        import time as _t

        for _ in range(20):  # Windows frees the old copy's lock as soon as it's gone
            if single_instance():
                break
            _t.sleep(0.25)
        else:
            show_error_box("Could not close the running QuickTalk. Restart Windows or end it in Task Manager.")
            return
    _write_pid()
    try:
        Runner(Path(config_path).name).run()
    except Exception as exc:
        log.exception("QuickTalk stopped")
        show_error_box(f"QuickTalk stopped because of an error:\n\n{exc}\n\n"
                       "Details are in logs\\errors.log in the QuickTalk folder.")
    finally:
        _remove_pid()
        logging.shutdown()
        # Some audio and tray libraries leave helper threads behind. A hidden process
        # that keeps running would block the next start, so end it for sure.
        os._exit(0)
