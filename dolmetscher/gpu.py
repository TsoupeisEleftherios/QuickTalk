"""NVIDIA GPU support on Windows.

faster-whisper (CTranslate2) needs NVIDIA's cuBLAS 12 and cuDNN 9 libraries,
which Windows doesn't ship. Settings > Basics > Add GPU support puts them into
the gpu folder next to Dolmetscher (see gpu_install.py). Developers running from
source can also pip-install them (nvidia-cublas-cu12, nvidia-cudnn-cu12), which
lands them in site-packages/nvidia/<lib>/bin. Nobody looks in either place by
default, so we register those folders before CTranslate2 needs them.
"""

from __future__ import annotations

import logging
import os
import site
import sys
from pathlib import Path

log = logging.getLogger(__name__)

# loaded first, in this order, so later lookups by name find them in memory
PRELOAD = ["cudart64_12.dll", "cublasLt64_12.dll", "cublas64_12.dll", "cudnn64_9.dll"]
REQUIRED = ["cublas64_12.dll", "cublasLt64_12.dll", "cudnn64_9.dll"]

_registered: list[str] = []
_dll_handles = []  # keep add_dll_directory handles and loaded DLLs alive


def nvidia_bin_dirs() -> list[Path]:
    roots = []
    for p in list(site.getsitepackages()) + [site.getusersitepackages()] + sys.path:
        if p and Path(p).is_dir() and Path(p) not in roots:
            roots.append(Path(p))
    found = []
    from .paths import gpu_dir

    if gpu_dir().is_dir():
        found.append(gpu_dir())
    for root in roots:
        base = root / "nvidia"
        if base.is_dir():
            for lib in sorted(base.iterdir()):
                b = lib / "bin"
                if b.is_dir() and b not in found:
                    found.append(b)
    return found


def register_nvidia_dlls() -> list[str]:
    """Make the pip-installed NVIDIA DLLs findable. Safe to call many times."""
    if sys.platform != "win32" or _registered:
        return _registered
    dirs = nvidia_bin_dirs()
    for d in dirs:
        try:
            _dll_handles.append(os.add_dll_directory(str(d)))
        except OSError:
            pass
    if dirs:
        os.environ["PATH"] = os.pathsep.join(str(d) for d in dirs) + os.pathsep + os.environ.get("PATH", "")
    import ctypes

    for name in PRELOAD:
        for d in dirs:
            f = d / name
            if f.exists():
                try:
                    _dll_handles.append(ctypes.WinDLL(str(f)))
                except OSError as exc:
                    log.debug("could not preload %s: %s", f, exc)
                break
    _registered.extend(str(d) for d in dirs)
    return _registered


def cuda_status() -> tuple[bool, str]:
    """(usable, reason). Usable = NVIDIA GPU present AND the libraries load."""
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() <= 0:
            return False, "no NVIDIA GPU"
    except Exception as exc:
        return False, f"CUDA not available ({exc})"
    if sys.platform != "win32":
        return True, "ok"
    register_nvidia_dlls()
    import ctypes

    missing = []
    for name in REQUIRED:
        try:
            ctypes.WinDLL(name)
        except OSError:
            missing.append(name)
    if missing:
        return False, ("NVIDIA GPU found, but GPU support isn't installed "
                       f"({', '.join(missing)} missing). Settings > Basics > Add GPU support makes subtitles much faster.")
    return True, "ok"


def is_cuda_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(k in text for k in ("cublas", "cudnn", "cuda", "cudart", "out of memory", "gpu"))
