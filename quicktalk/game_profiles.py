"""Game profiles: a saved look and setup per game.

A profile keeps: where and how big the subtitles are, their colors and outline, each
friend's color, the languages, the quality, words to recognise and word fixes. Load one
by hand (Settings > Profiles, or the tray menu), or let QuickTalk load it by itself when
that game comes to the front, and go back to the previous one when the game closes.

Saved in profiles/game_profiles.json next to QuickTalk, so uninstalling removes them.
Files from Export are plain JSON, safe to share: they never contain Discord IDs,
logins or secrets (friend colors are matched by name when you import someone else's).
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
from pathlib import Path

log = logging.getLogger(__name__)

# what a profile keeps: section -> keys (None = the whole section)
PROFILE_KEYS = {
    "overlay": ["position", "text_size", "name_size", "original_size", "max_lines", "seconds_visible",
                "background", "outline", "opacity", "show_names", "color_text"],
    "languages": ["friends", "translate_to", "show_original", "vocabulary"],
    "accuracy": ["preset", "processing"],
    "gaming": ["auto_game_mode", "game_quality"],
    "fixes": None,
}
MAX_PROFILES = 50
BEFORE = "\x00before"  # "the settings you had before a game loaded its profile" (never a real profile name)
NAME_RE = re.compile(r"^[^\x00-\x1f<>:\"/\\|?*]{1,40}$")
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
EXE_RE = re.compile(r"^[^\x00-\x1f<>:\"/\\|?*]{1,80}\.exe$", re.IGNORECASE)


def clean_name(name: str) -> str:
    name = " ".join(str(name or "").split())[:40]
    if not NAME_RE.match(name):
        raise ValueError("Use 1 to 40 letters, numbers or spaces for the name (no < > : \" / \\ | ? *).")
    return name


def clean_games(games) -> list[str]:
    out = []
    for g in games or []:
        g = str(g).strip().strip('"')
        if g and not g.lower().endswith(".exe"):
            g += ".exe"
        if g and EXE_RE.match(g) and g.lower() not in {x.lower() for x in out}:
            out.append(g)
    return out[:20]


def snapshot(cfg) -> dict:
    """The profile part of a config (a loaded config Section or a plain dict)."""
    out = {}
    for section, keys in PROFILE_KEYS.items():
        src = cfg.get(section, {}) if isinstance(cfg, dict) else getattr(cfg, section, {})
        src = dict(src)
        out[section] = copy.deepcopy(src if keys is None else {k: src[k] for k in keys if k in src})
    return out


class GameProfiles:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.active: str | None = None
        self.profiles: dict[str, dict] = {}
        self.before: dict | None = None
        self.load()

    # ------------------------------------------------------------ storage
    def load(self) -> None:
        with self._lock:
            self.profiles, self.active = {}, None
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return
            except Exception as exc:  # a broken file is kept for the user, we start empty
                log.warning("game_profiles.json unreadable (%s), starting with no profiles", exc)
                return
            for p in (data.get("profiles") or [])[:MAX_PROFILES]:
                try:
                    name = clean_name(p.get("name"))
                    self.profiles[name] = {
                        "name": name,
                        "games": clean_games(p.get("games")),
                        "settings": self._clean_settings(p.get("settings") or {}),
                        "friend_colors": self._clean_colors(p.get("friend_colors") or {}),
                    }
                except Exception:
                    continue
            if data.get("active") in self.profiles:
                self.active = data["active"]
            b = data.get("before_auto")
            if isinstance(b, dict):
                try:
                    self.before = {"settings": self._clean_settings(b.get("settings") or {}),
                                   "friend_colors": self._clean_colors(b.get("friend_colors") or {})}
                except Exception:
                    self.before = None

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            data = {"version": 1, "active": self.active, "profiles": list(self.profiles.values()),
                    "before_auto": self.before}
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)

    @staticmethod
    def _clean_settings(settings: dict) -> dict:
        """Only the keys a profile may hold, checked against the real settings rules."""
        from .config import DEFAULTS, _merge, _wrap, validate

        out = {}
        for section, keys in PROFILE_KEYS.items():
            src = settings.get(section)
            if not isinstance(src, dict):
                continue
            if keys is None:  # fixes: text -> text
                out[section] = {str(k)[:80]: str(v)[:80] for k, v in list(src.items())[:200] if str(k).strip()}
            else:
                out[section] = {k: src[k] for k in keys if k in src}
        validate(_wrap(_merge(DEFAULTS, out)))  # raises on anything the app wouldn't accept
        return out

    @staticmethod
    def _clean_colors(colors: dict) -> dict:
        return {str(k)[:64]: v for k, v in list(colors.items())[:200] if isinstance(v, str) and HEX_RE.match(v)}

    # ------------------------------------------------------------ editing
    def names(self) -> list[str]:
        with self._lock:
            return sorted(self.profiles, key=str.lower)

    def get(self, name: str) -> dict | None:
        with self._lock:
            p = self.profiles.get(name)
            return copy.deepcopy(p) if p else None

    def create(self, name: str, cfg, friends=None) -> str:
        """A new profile from the current settings."""
        name = clean_name(name)
        with self._lock:
            if name in self.profiles:
                raise ValueError(f"There is already a profile called '{name}'.")
            if len(self.profiles) >= MAX_PROFILES:
                raise ValueError(f"That's {MAX_PROFILES} profiles already. Delete one first.")
            self.profiles[name] = {"name": name, "games": [], "settings": self._clean_settings(snapshot(cfg)),
                                   "friend_colors": _friend_colors(friends)}
            self.save()
        return name

    def update(self, name: str, cfg, friends=None) -> None:
        """Save the current settings into an existing profile (keeps its games)."""
        with self._lock:
            p = self.profiles[name]
            p["settings"] = self._clean_settings(snapshot(cfg))
            p["friend_colors"] = _friend_colors(friends)
            self.save()

    def rename(self, old: str, new: str) -> str:
        new = clean_name(new)
        with self._lock:
            if new != old and new in self.profiles:
                raise ValueError(f"There is already a profile called '{new}'.")
            p = self.profiles.pop(old)
            p["name"] = new
            self.profiles[new] = p
            if self.active == old:
                self.active = new
            self.save()
        return new

    def duplicate(self, name: str) -> str:
        with self._lock:
            base, n = name[:34], 2
            while f"{base} ({n})" in self.profiles:
                n += 1
            new = clean_name(f"{base} ({n})")
            p = copy.deepcopy(self.profiles[name])
            p["name"], p["games"] = new, []  # a game can only start one profile
            self.profiles[new] = p
            self.save()
        return new

    def delete(self, name: str) -> None:
        with self._lock:
            self.profiles.pop(name, None)
            if self.active == name:
                self.active = None
            self.save()

    def set_games(self, name: str, games) -> list[str]:
        games = clean_games(games)
        with self._lock:
            for other in self.profiles.values():  # one game -> one profile
                if other["name"] != name:
                    other["games"] = [g for g in other["games"] if g.lower() not in {x.lower() for x in games}]
            self.profiles[name]["games"] = games
            self.save()
        return games

    def for_game(self, exe: str) -> str | None:
        exe = (exe or "").lower()
        with self._lock:
            return next((p["name"] for p in self.profiles.values() if exe in {g.lower() for g in p["games"]}), None)

    # ------------------------------------------------------------ using
    def apply(self, name: str, config_path: str | Path, friends=None, remember_before: bool = False) -> None:
        """Load a profile: write its settings into config.toml and set the friend colors.
        The running app notices the changed config.toml and applies it.
        name=BEFORE puts back the settings from before a game loaded its profile."""
        from .config import load_config_safe, save_config

        with self._lock:
            current, problem = load_config_safe(config_path)
            if problem:  # never write over a config.toml the user has to fix first
                raise ValueError(problem)
            if name == BEFORE:
                if not self.before:
                    return
                p = copy.deepcopy(self.before)
            else:
                p = copy.deepcopy(self.profiles[name])
            if remember_before:
                self.before = {"settings": self._clean_settings(snapshot(current)),
                               "friend_colors": _friend_colors(friends)}
            data = _plain(current)
            for section, values in p["settings"].items():
                if PROFILE_KEYS.get(section) is None:
                    data[section] = dict(values)  # fixes: the profile's list replaces the old one
                else:
                    data.setdefault(section, {}).update(values)
            save_config(data, config_path)
            if friends is not None:
                for uid, color in p["friend_colors"].items():
                    if friends.get(uid):
                        friends.update(uid, color=color)
            if name == BEFORE:
                self.active, self.before = None, None
            else:
                self.active = name
            self.save()

    def export(self, name: str, path: str | Path, friends=None) -> None:
        """A file to share: no Discord IDs, friend colors are kept by friend name."""
        p = self.get(name)
        by_name = {}
        if friends is not None:
            for uid, color in p["friend_colors"].items():
                f = friends.get(uid)
                if f:
                    by_name[f.get("alias") or f.get("name") or uid] = color
        out = {"quicktalk_profile": 1, "name": p["name"], "games": p["games"], "settings": p["settings"],
               "friend_colors_by_name": by_name}
        Path(path).write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

    def import_file(self, path: str | Path, friends=None) -> str:
        """Add a profile from an exported file. Everything in it is checked, nothing runs."""
        raw = Path(path).read_bytes()
        if len(raw) > 200_000:
            raise ValueError("That file is too big to be a QuickTalk profile.")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("quicktalk_profile") != 1:
            raise ValueError("That file isn't a QuickTalk profile.")
        settings = self._clean_settings(data.get("settings") or {})
        name = clean_name(data.get("name") or Path(path).stem)
        with self._lock:
            base, n = name[:34], 2
            while name in self.profiles:
                name = clean_name(f"{base} ({n})")
                n += 1
            colors = {}
            by_name = data.get("friend_colors_by_name") or {}
            if friends is not None and isinstance(by_name, dict):
                for uid, f in friends.all():
                    for key in (f.get("alias"), f.get("name")):
                        c = by_name.get(key) if key else None
                        if isinstance(c, str) and HEX_RE.match(c):
                            colors[uid] = c
                            break
            self.profiles[name] = {"name": name, "games": clean_games(data.get("games")), "settings": settings,
                                   "friend_colors": colors}
            self.set_games(name, self.profiles[name]["games"])
        return name


def _friend_colors(friends) -> dict:
    if friends is None:
        return {}
    return {uid: f["color"] for uid, f in friends.all() if f.get("color")}


def _plain(section) -> dict:
    if isinstance(section, dict):
        return {k: _plain(v) for k, v in section.items()}
    return copy.deepcopy(section)


class AutoSwitch:
    """Loads a game's profile when that game comes to the front (and stays there a few
    seconds), and goes back to the profile you had before once the game has closed."""

    def __init__(self, profiles: GameProfiles, apply, settle_s: float = 5.0):
        self.profiles = profiles
        self.apply = apply             # apply(name, reason)
        self.settle_s = settle_s
        self._candidate: tuple[str, float] | None = None
        self.auto_loaded: str | None = None
        self.return_to: str | None = None
        self.last_game: str | None = None  # shown in Settings > Profiles ("add the game in front")

    def tick(self, front_exe: str | None, is_game: bool, running: set[str] | None, now: float) -> None:
        if front_exe and is_game:
            self.last_game = front_exe
        name = self.profiles.for_game(front_exe) if front_exe else None
        if name and name != self.profiles.active:
            if self._candidate and self._candidate[0] == name:
                if now - self._candidate[1] >= self.settle_s:
                    if self.auto_loaded is None:
                        # no profile active: keep the current settings to put back afterwards
                        self.return_to = self.profiles.active or BEFORE
                    self.auto_loaded = name
                    self._candidate = None
                    self.apply(name, f"{front_exe} is in front")
            else:
                self._candidate = (name, now)
        elif not name:
            self._candidate = None
        # the auto-loaded game has closed: back to what you had
        if self.auto_loaded and running is not None and self.profiles.active == self.auto_loaded:
            games = {g.lower() for g in (self.profiles.get(self.auto_loaded) or {}).get("games", [])}
            if games and not (games & running):
                back = self.return_to
                self.auto_loaded, self.return_to = None, None
                if back == BEFORE or (back and back in self.profiles.profiles):
                    self.apply(back, "the game closed")
