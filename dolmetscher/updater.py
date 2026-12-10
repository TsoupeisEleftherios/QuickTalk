"""Updates from GitHub Releases (Settings > Advanced > Updates, or tray > Update).

1. Asks api.github.com for the newest release of REPO (nothing about you is sent,
   it's an ordinary web request). Turn it off with [app] check_updates = false.
2. Downloads its Dolmetscher-<version>-windows.zip, only from that repo's own release
   downloads, and checks it against the SHA-256 file the build published next to it.
3. Unpacks it into _update\\, and after Dolmetscher closes a small helper swaps the
   program files (Dolmetscher.exe and _internal\\). Your settings, friends, models, GPU
   files and logs are never touched. The previous program goes to old-version\\, and if
   anything fails during the swap it is put back.
Only for Dolmetscher.exe. From source: git pull.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

from . import REPO, __version__
from .paths import FROZEN, app_dir

log = logging.getLogger(__name__)
API = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOADS = f"https://github.com/{REPO}/releases/download/"
MAX_ZIP = 1_500_000_000                 # bigger than this is not ours
KEEP = {"config.toml", "profiles", "models", "gpu", "logs", "old-version", "_update"}  # never replaced
HEADERS = {"User-Agent": f"Dolmetscher/{__version__}", "Accept": "application/vnd.github+json"}


class UpdateError(Exception):
    pass


def parse_version(text: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", (text or "").split("-")[0].split("+")[0])
    return tuple(int(n) for n in nums[:4]) or (0,)


def _get(url: str, opener=urllib.request.urlopen, timeout: float = 15):
    return opener(urllib.request.Request(url, headers=HEADERS), timeout=timeout)


def check(current: str = __version__, opener=urllib.request.urlopen) -> dict | None:
    """The newest release if it is newer than ours, else None. Raises UpdateError when offline."""
    try:
        with _get(API, opener) as resp:
            data = json.loads(resp.read(2_000_000).decode("utf-8"))
    except Exception as exc:
        raise UpdateError(f"could not reach GitHub ({exc})") from exc
    if data.get("draft") or data.get("prerelease"):
        return None
    version = str(data.get("tag_name") or "").lstrip("vV")
    if parse_version(version) <= parse_version(current):
        return None
    assets = {a.get("name", ""): a for a in data.get("assets") or []}
    zip_name = next((n for n in assets if re.fullmatch(r"Dolmetscher-[\w.]+-windows\.zip", n)), None)
    info = {"version": version, "notes": str(data.get("body") or "")[:2000],
            "page": str(data.get("html_url") or f"https://github.com/{REPO}/releases")}
    if zip_name:
        z, s = assets[zip_name], assets.get(zip_name + ".sha256")
        info.update(zip_url=z.get("browser_download_url", ""), size=int(z.get("size") or 0),
                    sha_url=(s or {}).get("browser_download_url", ""))
    return info


def _sha_from(text_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            m = re.search(r"\b[0-9a-fA-F]{64}\b", text_bytes.decode(enc))
            if m:
                return m.group(0).lower()
        except UnicodeDecodeError:
            continue
    raise UpdateError("the release's checksum file is unreadable")


def download(info: dict, progress=None, cancel=None, opener=urllib.request.urlopen, folder: Path | None = None) -> Path:
    """Download, verify and unpack. Returns the folder that holds the new Dolmetscher.exe."""
    url, sha_url = info.get("zip_url", ""), info.get("sha_url", "")
    for u in (url, sha_url):
        if not u.startswith(DOWNLOADS):  # only this repo's own release files
            raise UpdateError("this release has no Windows download with a checksum")
    if not 0 < info.get("size", 0) <= MAX_ZIP:
        raise UpdateError("unexpected download size")
    with _get(sha_url, opener) as resp:
        want = _sha_from(resp.read(10_000))
    folder = folder or (app_dir() / "_update")
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    part = folder / "download.zip"
    h, got = hashlib.sha256(), 0
    with _get(url, opener, timeout=60) as resp, open(part, "wb") as out:
        while True:
            if cancel and cancel():
                raise UpdateError("cancelled")
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            got += len(chunk)
            if got > MAX_ZIP:
                raise UpdateError("download is bigger than announced")
            h.update(chunk)
            out.write(chunk)
            if progress:
                progress(got, info["size"])
    if h.hexdigest() != want:
        shutil.rmtree(folder, ignore_errors=True)
        raise UpdateError("the download failed the checksum check, nothing was changed")
    unpacked = folder / "files"
    with zipfile.ZipFile(part) as z:
        for member in z.infolist():
            name = member.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/") or ":" in name:
                raise UpdateError("the zip contains unsafe paths, nothing was changed")
        z.extractall(unpacked)
    part.unlink()
    exes = list(unpacked.rglob("Dolmetscher.exe"))
    if len(exes) != 1 or not (exes[0].parent / "_internal").is_dir():
        shutil.rmtree(folder, ignore_errors=True)
        raise UpdateError("the download doesn't contain Dolmetscher.exe, nothing was changed")
    return exes[0].parent


def swap_script(pid: int, target: Path, new: Path) -> str:
    """PowerShell that waits for Dolmetscher to close, swaps the program files, starts it again."""
    q = lambda p: "'" + str(p).replace("'", "''") + "'"  # noqa: E731
    keep = ",".join(q(k) for k in sorted(KEEP))
    return f"""
$p={int(pid)}; while (Get-Process -Id $p -ErrorAction SilentlyContinue) {{ Start-Sleep -Milliseconds 300 }}
Start-Sleep -Seconds 1
$dir={q(target)}; $new={q(new)}; $old=Join-Path $dir 'old-version'; $keep=@({keep})
Remove-Item -LiteralPath $old -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Path $old -Force | Out-Null
$moved=@(); $added=@()
try {{
  foreach ($i in Get-ChildItem -LiteralPath $new -Force) {{
    if ($keep -contains $i.Name) {{ continue }}
    $t = Join-Path $dir $i.Name
    if (Test-Path -LiteralPath $t) {{ Move-Item -LiteralPath $t -Destination $old -Force -ErrorAction Stop; $moved += $i.Name }}
    Move-Item -LiteralPath $i.FullName -Destination $dir -Force -ErrorAction Stop; $added += $i.Name
  }}
}} catch {{
  foreach ($n in $added) {{ Remove-Item -LiteralPath (Join-Path $dir $n) -Recurse -Force -ErrorAction SilentlyContinue }}
  foreach ($n in $moved) {{ Move-Item -LiteralPath (Join-Path $old $n) -Destination $dir -Force -ErrorAction SilentlyContinue }}
}}
Remove-Item -LiteralPath (Join-Path $dir '_update') -Recurse -Force -ErrorAction SilentlyContinue
Start-Process -FilePath (Join-Path $dir 'Dolmetscher.exe') -WorkingDirectory $dir
"""


def apply_after_exit(new: Path) -> None:
    """Start the hidden swap helper. Dolmetscher must quit right after this."""
    if not (FROZEN and sys.platform == "win32"):
        raise UpdateError("updates install themselves only in Dolmetscher.exe (from source: git pull)")
    script = swap_script(os.getpid(), app_dir(), new)
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    subprocess.Popen(["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", enc],
                     cwd=os.environ.get("TEMP", "C:\\"), creationflags=0x08000000 | 0x00000008)
