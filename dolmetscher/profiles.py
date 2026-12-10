"""Remembered friends, by Discord user ID.

Saved in the Dolmetscher folder (profiles/friends.json), so uninstalling removes it.
Holds only what you choose for each friend: their Discord ID and name, a color,
a language, a short name, and whether to hide their subtitles. Never anything
anyone said.

IDs are used because display names change; the ID never does.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# readable on dark and bright game scenes, clearly different from each other
PALETTE = ["#57F287", "#FEE75C", "#5BC0FF", "#FF8A65", "#EB80FF", "#4DE1C1",
           "#FFB347", "#FF6B9A", "#A3E635", "#C4B5FD", "#F9A8D4", "#7DD3FC"]
COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
ID_RE = re.compile(r"^\d{5,25}$")
MAX_TEXT = 40


def _clean_text(value, limit: int = MAX_TEXT) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isprintable()).strip()
    return text[:limit]


def _clean_lang(value) -> str:
    v = str(value or "auto").strip().lower()
    return v if re.fullmatch(r"[a-z]{2,3}|auto", v) else "auto"


class FriendProfiles:
    def __init__(self, path: str | Path, remember: bool = True):
        self.path = Path(path)
        self.remember = remember
        self._lock = threading.RLock()
        self.friends: dict[str, dict] = {}
        self.load()

    # ------------------------------------------------------------ storage
    def load(self) -> None:
        with self._lock:
            self.friends = {}
            if not self.path.exists():
                return
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                for uid, f in (data.get("friends") or {}).items():
                    clean = self._validated(uid, f)
                    if clean:
                        self.friends[str(uid)] = clean
            except Exception as exc:
                # keep the damaged file for the user, start fresh
                bad = self.path.with_suffix(".broken.json")
                try:
                    self.path.replace(bad)
                except OSError:
                    pass
                log.warning("friends.json was damaged (%s), saved as %s", exc, bad.name)

    def save(self) -> None:
        with self._lock:
            if not self.remember:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "friends": self.friends}, indent=2, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self.path)

    @staticmethod
    def _validated(uid, f) -> dict | None:
        if not ID_RE.match(str(uid)) or not isinstance(f, dict):
            return None
        color = str(f.get("color", ""))
        return {
            "name": _clean_text(f.get("name")) or "?",
            "alias": _clean_text(f.get("alias")),
            "color": color.upper() if COLOR_RE.match(color) else PALETTE[0],
            "language": _clean_lang(f.get("language")),
            "hidden": bool(f.get("hidden", False)),
            "last_seen": str(f.get("last_seen", ""))[:10],
        }

    # ------------------------------------------------------------ updates
    def _free_color(self) -> str:
        used = {f["color"] for f in self.friends.values()}
        for c in PALETTE:
            if c not in used:
                return c
        return PALETTE[len(self.friends) % len(PALETTE)]

    def seen(self, members: dict[str, str], self_id: str | None = None,
             legacy_lang: dict | None = None, legacy_alias: dict | None = None) -> bool:
        """People in the voice channel right now. New ones are remembered (if allowed)
        with their own color, names are kept up to date. Returns True if anything changed."""
        legacy_lang = {k.lower(): v for k, v in (legacy_lang or {}).items()}
        legacy_alias = {k.lower(): v for k, v in (legacy_alias or {}).items()}
        changed = False
        today = time.strftime("%Y-%m-%d")
        with self._lock:
            for uid, name in members.items():
                uid = str(uid)
                if uid == str(self_id) or not ID_RE.match(uid):
                    continue
                name = _clean_text(name) or "?"
                f = self.friends.get(uid)
                if f is None:
                    # with "remember friends" off they are known for this session only (colors,
                    # muting and the translate ticks still work), nothing is written to disk
                    f = self.friends[uid] = {
                        "name": name, "alias": _clean_text(legacy_alias.get(name.lower(), "")),
                        "color": self._free_color(), "language": _clean_lang(legacy_lang.get(name.lower(), "auto")),
                        "hidden": False, "last_seen": today,
                    }
                    changed = True
                    continue
                if f["name"] != name or f["last_seen"] != today:
                    f["name"], f["last_seen"] = name, today
                    changed = True
            if changed:
                self.save()
        return changed

    def update(self, uid: str, **fields) -> None:
        with self._lock:
            f = self.friends.get(str(uid))
            if f is None:
                return
            merged = self._validated(uid, {**f, **fields})
            if merged:
                self.friends[str(uid)] = merged
                self.save()

    def remove(self, uid: str) -> None:
        with self._lock:
            if self.friends.pop(str(uid), None) is not None:
                self.save()

    def clear(self) -> None:
        with self._lock:
            self.friends = {}
            if self.path.exists():
                self.path.unlink()

    # ------------------------------------------------------------ lookups (any thread)
    def get(self, uid) -> dict | None:
        with self._lock:
            f = self.friends.get(str(uid))
            return dict(f) if f else None

    def display(self, uid, fallback: str = "") -> str:
        f = self.get(uid)
        if not f:
            return fallback
        return f["alias"] or f["name"] or fallback

    def color(self, uid) -> str | None:
        f = self.get(uid)
        return f["color"] if f else None

    def language(self, uid) -> str | None:
        f = self.get(uid)
        return f["language"] if f and f["language"] != "auto" else None

    def hidden(self, uid) -> bool:
        f = self.get(uid)
        return bool(f and f["hidden"])

    def all(self) -> list[tuple[str, dict]]:
        with self._lock:
            return sorted(((u, dict(f)) for u, f in self.friends.items()),
                          key=lambda x: (x[1]["alias"] or x[1]["name"]).lower())


def profiles_path(config_path: str | Path) -> Path:
    return Path(config_path).resolve().parent / "profiles" / "friends.json"
