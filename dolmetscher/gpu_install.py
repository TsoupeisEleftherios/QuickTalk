"""Adds NVIDIA GPU support from inside the app (Settings > Basics > Add GPU support).

faster-whisper needs NVIDIA's cuBLAS 12 and cuDNN 9 DLLs, which Windows doesn't
ship. NVIDIA publishes them on PyPI as wheel files. We download exactly these
files over HTTPS, check every byte against the SHA-256 written below (a changed
or broken file is refused), and unpack only their DLLs into the gpu\\ folder next
to Dolmetscher. Nothing is installed into Windows, no admin rights, no drivers.
Deleting the gpu\\ folder removes it again.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import urllib.request
import zipfile
from pathlib import Path

from .paths import gpu_dir

log = logging.getLogger(__name__)

# (file, size in bytes, sha256, url) straight from pypi.org's file listing
WHEELS = [
    ("nvidia_cuda_runtime_cu12-12.9.79-py3-none-win_amd64.whl", 3591604,
     "8e018af8fa02363876860388bd10ccb89eb9ab8fb0aa749aaf58430a9f7c4891",
     "https://files.pythonhosted.org/packages/59/df/e7c3a360be4f7b93cee39271b792669baeb3846c58a4df6dfcf187a7ffab/"
     "nvidia_cuda_runtime_cu12-12.9.79-py3-none-win_amd64.whl"),
    ("nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-win_amd64.whl", 76408187,
     "72972ebdcf504d69462d3bcd67e7b81edd25d0fb85a2c46d3ea3517666636349",
     "https://files.pythonhosted.org/packages/52/de/823919be3b9d0ccbf1f784035423c5f18f4267fb0123558d58b813c6ec86/"
     "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-win_amd64.whl"),
    ("nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl", 553162896,
     "623f43027d40d44ceadf0043f002bd25cf353e8f13ce90b9a87057019f560661",
     "https://files.pythonhosted.org/packages/20/e2/fc9a0e985249d873150276d5afb02e39a66817fedbf1a385724393e505ed/"
     "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl"),
    ("nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl", 698319054,
     "69e3b98a4307d9981cdb9503e252a9c7d1d760ded838b5728db98b714ba97088",
     "https://files.pythonhosted.org/packages/3e/fe/ed733d2337cdde5af83f6520778c90d5fe6bd5e5cbca16e368e8392ae5f8/"
     "nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl"),
]
TOTAL = sum(w[1] for w in WHEELS)
DLL_RE = re.compile(r"^nvidia/[a-z_]+/bin/([A-Za-z0-9_.-]+\.dll)$")
DONE_MARK = "installed.txt"


class Cancelled(Exception):
    pass


def installed(folder: Path | None = None) -> bool:
    folder = folder or gpu_dir()
    return (folder / DONE_MARK).exists() and (folder / "cublas64_12.dll").exists()


def install(progress=None, cancel=None, folder: Path | None = None, wheels=WHEELS, opener=urllib.request.urlopen) -> Path:
    """Download, verify and unpack. progress(done_bytes, total_bytes, text). cancel() -> True stops.
    Safe to run again: a half-finished run is simply redone."""
    folder = folder or gpu_dir()
    folder.mkdir(parents=True, exist_ok=True)
    total = sum(w[1] for w in wheels)
    done = 0
    for name, size, sha, url in wheels:
        part = folder / (name + ".part")
        h = hashlib.sha256()
        got = 0
        try:
            with opener(url, timeout=60) as resp, open(part, "wb") as out:
                while True:
                    if cancel and cancel():
                        raise Cancelled()
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    if got > size:
                        raise ValueError(f"{name} is bigger than expected")
                    if progress:
                        progress(done + got, total, f"Downloading {name.split('-')[0]}")
            if got != size or h.hexdigest() != sha:
                raise ValueError(f"{name} failed the safety check (size or checksum differs), nothing was used")
            if progress:
                progress(done + got, total, "Unpacking")
            with zipfile.ZipFile(part) as z:
                for member in z.namelist():
                    m = DLL_RE.match(member)
                    if not m:
                        continue  # only DLLs, written by their plain file name into gpu\
                    target = folder / m.group(1)
                    with z.open(member) as src, open(target, "wb") as dst:
                        while True:
                            buf = src.read(1 << 20)
                            if not buf:
                                break
                            dst.write(buf)
        finally:
            try:
                part.unlink()
            except OSError:
                pass
        done += size
    (folder / DONE_MARK).write_text("NVIDIA cuBLAS/cuDNN DLLs from PyPI, checked with SHA-256.\n"
                                    "Delete this folder to remove GPU support.\n", encoding="utf-8")
    log.info("GPU support installed into %s", folder)
    return folder


def remove(folder: Path | None = None) -> None:
    folder = folder or gpu_dir()
    if not folder.is_dir():
        return
    for f in folder.iterdir():
        if f.suffix.lower() in (".dll", ".part", ".txt") and f.is_file():
            try:
                os.remove(f)
            except OSError:
                pass
    try:
        folder.rmdir()
    except OSError:
        pass
