"""Settings: defaults, loading, validation and saving (config.toml)."""

from __future__ import annotations

import copy
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    "languages": {
        "friends": ["de"],          # one or more Whisper codes, or ["auto"]
        "translate_to": "en",
        "engine": "auto",           # auto, whisper, local, deepl, ollama
        "show_original": False,     # adds a second pass, a bit slower
        "vocabulary": "",           # names / game words that help recognition
    },
    "accuracy": {
        "preset": "auto",           # auto, fast, balanced, accurate, max
        "model": "",                # set to override the preset
        "device": "auto",           # auto, cuda, cpu
        "compute_type": "auto",
        "cpu_threads": 4,
        "processing": "auto",       # auto (graphics card only) | gpu | split (GPU listens, CPU writes) | cpu | dml (AMD / Intel)
        "short_window": True,       # let the model look at ~10 s instead of always 30 s (3-4x less work, same text)
        "live_preview": "off",      # grey text while they talk: off (only finished sentences, least GPU), on, auto (GPU only)
        "preview_interval": 0.9,
    },
    "audio": {
        "source": "discord",        # discord (only Discord's sound) or system (everything you hear)
        "discord_process": "auto",
        "loopback_device": "",
    },
    "discord": {
        "names": True,
        "client_id": "",
        "client_secret": "",
        "redirect_uri": "http://localhost",
        "remember_login": True,
    },
    "friends": {},                  # "Display name" = "de"  (language override)
    "aliases": {},                  # "xX_Sniper_Xx" = "Max"
    "overlay": {
        "enabled": True,
        "position": "bottom",       # bottom, top, bottom-left, bottom-right, top-left, top-right
        "text_size": 24,            # subtitle text
        "name_size": 22,            # speaker names
        "original_size": 15,        # their own words (when show_original is on)
        "max_lines": 3,
        "seconds_visible": 0,       # 0 = automatic: short lines go sooner, long ones stay to be read
        "follow_game_monitor": True,
        "background": False,        # False = just outlined text, nothing else
        "outline": 2,               # black outline thickness in pixels (0 = none)
        "opacity": 1.0,
        "show_names": True,
        "show_status": True,        # short notices like "Ready" or errors, then they vanish
        "color_text": True,         # the whole subtitle in the friend's color (False = only the name)
    },
    "hotkeys": {
        "toggle": "ctrl+alt+h",     # Ctrl+Alt combos: games never need them, so nothing is taken away
        "pause": "ctrl+alt+p",
        "text_bigger": "ctrl+alt+page up",
        "text_smaller": "ctrl+alt+page down",
        "names_bigger": "ctrl+alt+home",
        "names_smaller": "ctrl+alt+end",
        "quit": "ctrl+alt+q",
        "replay": "ctrl+alt+r",     # show the last 3 lines again (missed one?)
        "mute_last": "ctrl+alt+m",  # stop translating whoever spoke last
        "unmute_all": "ctrl+alt+u",
    },
    "gaming": {
        "auto_game_mode": True,     # a game in front: switch to game_quality, back on the desktop
        "game_quality": "accurate", # accurate = same medium model as the desktop (balanced = small, lighter but worse)
        "game_processes": [],       # windowed games to treat as games, e.g. ["League of Legends.exe"]
        "park_when_idle": True,     # free GPU memory when nobody talks / you're not in a voice channel
        "idle_minutes": 3,
    },
    "fixes": {},                    # "wrong words" = "right words", fixed in every subtitle
    "web": {
        "enabled": False,           # subtitles in a browser (second screen / phone)
        "lan": False,               # False = this PC only
        "port": 8765,
    },
    "vad": {
        "aggressiveness": 2,
        "min_speech_ms": 350,
        "end_silence_ms": 450,
        "max_segment_s": 8,
    },
    "timing": {
        "end_gap_s": 0.3,           # pause that ends a sentence (with Discord names)
        "pre_roll_s": 0.3,
        "post_roll_s": 0.2,
        "min_speech_s": 0.35,
        "line_piece_s": 2.5,        # long talk shows up in pieces of about this length (cut at pauses)
    },
    "talkback": {
        "enabled": False,           # say something in your friends' language (hotkey, see README)
        "hotkey": "ctrl+alt+t",
        "my_language": "en",        # what you speak into the microphone ("auto" = detect)
        "to_language": "auto",      # auto = what your friends speak (first language on Basics)
        "show_seconds": 15,         # how long the line to say stays on screen
        "mute_discord": True,       # mute your mic in Discord while you record (needs one extra Discord OK)
        "end_silence_ms": 900,      # this much quiet after you spoke = you're done
        "max_seconds": 15,
        "mic": "",                  # part of the microphone's name, empty = Windows' default
    },
    "app": {
        "welcome_shown": False,     # settings open once on the very first start
        "low_priority": True,       # Windows gives your game the CPU first
        "remember_friends": True,   # profiles/friends.json in this folder: color, language, short name
        "check_updates": True,      # ask GitHub once a day if there is a newer version (nothing is sent about you)
        "config_version": 0,        # set below to the newest version
    },
    "privacy": {
        "allow_model_downloads": True,   # only model files, only when one is missing
    },
    "deepl": {"api_key": ""},
    "ollama": {"url": "http://localhost:11434", "model": "qwen2.5:7b"},
    "paths": {"models": "models", "voices": "voices"},
}

PRESET_MODELS = {"fast": "base", "balanced": "small", "accurate": "medium", "max": "large-v3"}
POSITIONS = ("bottom", "top", "bottom-left", "bottom-right", "top-left", "top-right")


class Section(dict):
    """dict with attribute access: cfg.languages.friends"""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key, value):
        self[key] = value


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _wrap(d: dict) -> Section:
    return Section({k: _wrap(v) if isinstance(v, dict) else v for k, v in d.items()})


def load_config(path: str | Path | None) -> Section:
    data: dict = {}
    if path and Path(path).exists():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    ov = data.get("overlay", {})
    if "font_size" in ov:  # older config files
        ov.setdefault("text_size", ov["font_size"])
        ov.setdefault("name_size", ov["font_size"])
        del ov["font_size"]
    if "toggle_hotkey" in ov:
        data.setdefault("hotkeys", {}).setdefault("toggle", ov.pop("toggle_hotkey"))
    cfg = _wrap(_merge(DEFAULTS, data))
    if isinstance(cfg.languages.friends, str):
        cfg.languages.friends = [cfg.languages.friends]
    validate(cfg)
    return cfg


def resolved_engine(cfg) -> str:
    eng = cfg.languages.engine
    if eng == "auto":
        return "whisper" if cfg.languages.translate_to == "en" else "local"
    return eng


def resolved_model(cfg, has_gpu: bool) -> str:
    a = cfg.accuracy
    if a.model:
        return a.model
    preset = a.preset
    if preset == "auto":
        preset = "accurate" if has_gpu else "balanced"
    return PRESET_MODELS[preset]


def parse_fixes(text: str) -> dict:
    """'wrong = right' lines -> {wrong: right}. Lines without '=' are ignored."""
    out = {}
    for line in text.splitlines()[:200]:
        if "=" not in line:
            continue
        wrong, right = line.split("=", 1)
        wrong, right = wrong.strip()[:80], right.strip()[:80]
        if wrong:
            out[wrong] = right
    return out


def validate(cfg) -> None:
    lang = cfg.languages
    if not lang.friends:
        raise ValueError("languages.friends needs at least one language (or 'auto')")
    if lang.engine not in ("auto", "whisper", "local", "deepl", "ollama"):
        raise ValueError("languages.engine must be auto, whisper, local, deepl or ollama")
    if resolved_engine(cfg) == "whisper" and lang.translate_to != "en":
        raise ValueError("The 'whisper' engine only translates into English. Pick 'local', 'deepl' or 'ollama'.")
    if cfg.accuracy.preset not in ("auto", *PRESET_MODELS):
        raise ValueError("accuracy.preset must be auto, fast, balanced, accurate or max")
    if not 1.5 <= float(cfg.timing.line_piece_s) <= 12:
        raise ValueError("timing.line_piece_s must be between 1.5 and 12 seconds")
    if cfg.accuracy.processing not in ("auto", "gpu", "split", "cpu", "dml"):
        raise ValueError("accuracy.processing must be auto, gpu, split, cpu or dml")
    if cfg.accuracy.live_preview not in ("auto", "on", "off"):
        raise ValueError("accuracy.live_preview must be off, on or auto")
    if cfg.gaming.game_quality not in PRESET_MODELS:
        raise ValueError("gaming.game_quality must be fast, balanced, accurate or max")
    if not isinstance(cfg.gaming.game_processes, list) or not all(isinstance(x, str) for x in cfg.gaming.game_processes):
        raise ValueError('gaming.game_processes must look like ["game.exe", "other game.exe"]')
    if not 1 <= float(cfg.gaming.idle_minutes) <= 120:
        raise ValueError("gaming.idle_minutes must be between 1 and 120")
    if not isinstance(cfg.fixes, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in cfg.fixes.items()):
        raise ValueError('fixes must look like:  "wrong words" = "right words"')
    if cfg.overlay.position not in POSITIONS:
        raise ValueError("overlay.position must be one of: " + ", ".join(POSITIONS))
    if cfg.audio.source not in ("discord", "system"):
        raise ValueError("audio.source must be 'discord' or 'system'")
    tb = cfg.talkback
    if not 3 <= float(tb.show_seconds) <= 120:
        raise ValueError("talkback.show_seconds must be between 3 and 120")
    if not 300 <= int(tb.end_silence_ms) <= 3000:
        raise ValueError("talkback.end_silence_ms must be between 300 and 3000")
    if not 3 <= float(tb.max_seconds) <= 60:
        raise ValueError("talkback.max_seconds must be between 3 and 60")


# ------------------------------------------------------------------ saving

def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(f"cannot write {type(v).__name__} to TOML")


def _toml_key(k: str) -> str:
    return k if k.replace("_", "").replace("-", "").isalnum() and k.isascii() else _toml_value(k)


def dumps(cfg: dict) -> str:
    lines = ["# QuickTalk settings. Written by the settings window, safe to edit by hand.", ""]
    for section, values in cfg.items():
        lines.append(f"[{section}]")
        for k, v in values.items():
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
        lines.append("")
    return "\n".join(lines)


def _backup(path: Path) -> None:
    """Keep the last version that loaded fine as config.toml.bak."""
    try:
        if path.exists():
            load_config(path)  # only back up a good file
            Path(str(path) + ".bak").write_bytes(path.read_bytes())
    except Exception:
        pass


def _atomic_write(path: Path, text: str) -> None:
    tomllib.loads(text)  # never write a file we can't read back
    validate(_wrap(_merge(DEFAULTS, tomllib.loads(text))))
    _backup(path)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_config(cfg: dict, path: str | Path) -> None:
    validate(_wrap(cfg))
    _atomic_write(Path(path), dumps(cfg))


def load_config_safe(path: str | Path) -> tuple["Section", str | None]:
    """Never fails: a broken config.toml falls back to the last good backup,
    then to defaults. The broken file is left alone for the user to fix."""
    path = Path(path)
    try:
        return load_config(path), None
    except Exception as exc:
        problem = f"config.toml has a problem ({exc})"
    bak = Path(str(path) + ".bak")
    try:
        if bak.exists():
            return load_config(bak), problem + ", using the last working settings until it's fixed"
    except Exception:
        pass
    return load_config(None), problem + ", using default settings until it's fixed"


def set_values(path: str | Path, section: str, values: dict) -> None:
    """Change a few keys in place, keeping the user's comments and layout."""
    path = Path(path)
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    tomllib.loads(current)  # a file with a typo is the user's to fix: never write over it
    lines = current.splitlines()
    todo = dict(values)
    start = next((i for i, ln in enumerate(lines) if ln.split("#", 1)[0].strip() == f"[{section}]"), None)
    if start is None:
        lines += ["", f"[{section}]"] + [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in todo.items()]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
        for i in range(start + 1, end):
            key = lines[i].split("=", 1)[0].strip().strip('"')
            if "=" in lines[i] and not lines[i].lstrip().startswith("#") and key in todo:
                comment = ""
                rest = lines[i].split("=", 1)[1]
                if "#" in rest and rest.count('"') % 2 == 0 and rest.rfind('"') < rest.find("#"):
                    comment = "  " + rest[rest.find("#"):]
                lines[i] = f"{lines[i].split('=', 1)[0].rstrip()} = {_toml_value(todo.pop(key))}{comment}"
        insert_at = end
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        for k, v in todo.items():
            lines.insert(insert_at, f"{_toml_key(k)} = {_toml_value(v)}")
            insert_at += 1
    _atomic_write(path, "\n".join(lines) + "\n")


# Defaults that changed between versions. A saved config.toml keeps old values,
# so on update we move each one forward, but only if it still has the old default
# (a value the user picked stays as they picked it).
MIGRATIONS = {
    2: [
        ("overlay", "seconds_visible", 8, 0),
        ("vad", "end_silence_ms", 600, 450),
        ("vad", "max_segment_s", 12, 8),
        ("timing", "end_gap_s", 0.35, 0.3),
        ("timing", "post_roll_s", 0.45, 0.3),
        ("accuracy", "preview_interval", 1.2, 0.9),
    ],
    3: [
        ("hotkeys", "toggle", "f8", "ctrl+alt+h"),
    ],
    4: [
        # previews ran the speech model again every second while someone talked: more GPU work,
        # and a finished sentence had to wait for a running preview. Finished sentences only now.
        ("accuracy", "live_preview", "auto", "off"),
    ],
    5: [
        ("timing", "post_roll_s", 0.3, 0.2),   # Discord's "stopped talking" already comes after the last word
    ],
    6: [
        # the small model while gaming cost too much accuracy: the medium one everywhere now
        ("gaming", "game_quality", "balanced", "accurate"),
    ],
}
CONFIG_VERSION = max(MIGRATIONS)
DEFAULTS["app"]["config_version"] = CONFIG_VERSION


def migrate_config(path: str | Path) -> list[str]:
    """Bring an older config.toml up to date. Returns what changed (for the log)."""
    path = Path(path)
    if not path.exists():
        return []
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    version = int(raw.get("app", {}).get("config_version", 1))
    if version >= CONFIG_VERSION:
        return []
    changes: dict[str, dict] = {}
    done = []
    for v in sorted(MIGRATIONS):
        if v <= version:
            continue
        for section, key, old, new in MIGRATIONS[v]:
            current = raw.get(section, {}).get(key, old)
            if current == old and key in raw.get(section, {}):
                changes.setdefault(section, {})[key] = new
                done.append(f"{section}.{key}: {old} -> {new}")
    for section, values in changes.items():
        set_values(path, section, values)
    set_values(path, "app", {"config_version": CONFIG_VERSION})
    return done
