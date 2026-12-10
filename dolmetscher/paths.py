"""Where things are, for both the packaged app (Dolmetscher.exe) and running from source.

Everything Dolmetscher keeps lives next to the program, so deleting the folder
removes it all: config.toml, profiles\\, models\\, gpu\\, logs\\.
"""

from __future__ import annotations

import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """The Dolmetscher folder (where Dolmetscher.exe is, or the project folder from source)."""
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bundled(name: str) -> Path:
    """A file shipped with the program (inside the exe's bundle, or in the project folder)."""
    if FROZEN:
        return Path(getattr(sys, "_MEIPASS", app_dir())) / name
    return app_dir() / name


def gpu_dir() -> Path:
    return app_dir() / "gpu"
