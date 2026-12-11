"""Uninstall from inside the app (Settings > Advanced > Uninstall, or QuickTalk.exe --uninstall).

Removes everything QuickTalk put on this PC and changes nothing else:
  1. cancels the Discord login with Discord and deletes the saved login and app secret
     (%APPDATA%\\QuickTalk)
  2. removes the tray icon entry Windows remembers for it
  3. removes its firewall rules, only if there are any (Windows asks for admin for that step)
  4. deletes the QuickTalk folder (program, models, GPU files, friends, logs), right after
     QuickTalk has closed

It refuses to delete a folder that doesn't look like QuickTalk.
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .paths import FROZEN, app_dir

log = logging.getLogger(__name__)
WIN = sys.platform == "win32"
NO_WINDOW = 0x08000000


def looks_like_quicktalk(folder: Path) -> bool:
    """Only ever delete our own folder: never a drive, the user folder or Windows."""
    folder = folder.resolve()
    if len(folder.parts) <= 2:  # C:\ or C:\Something directly
        return False
    home = Path.home().resolve()
    if folder in (home, home / "Downloads", home / "Desktop", home / "Documents"):
        return False
    exe = folder / "QuickTalk.exe"
    src = folder / "quicktalk" / "runner.py"
    return exe.exists() or src.exists()


def token_dir() -> Path | None:
    if not os.environ.get("APPDATA"):
        return None
    from .discord_rpc import data_dir

    return data_dir()


def _under(path: str, folder: Path) -> bool:
    try:
        p = Path(os.path.expandvars(path)).resolve()
        return p == folder or folder in p.parents
    except (OSError, ValueError):
        return False


def tray_entries(folder: Path) -> list[str]:
    """Registry keys Windows keeps for tray icons it has seen, ours only."""
    if not WIN:
        return []
    import winreg

    keys = []
    root = r"Control Panel\NotifyIconSettings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root) as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(k, sub) as s:
                        def val(name):
                            try:
                                return str(winreg.QueryValueEx(s, name)[0])
                            except OSError:
                                return ""
                        exe, tip = val("ExecutablePath"), val("InitialTooltip")
                    if (exe and _under(exe, folder)) or tip.startswith("QuickTalk"):
                        keys.append(root + "\\" + sub)
                except OSError:
                    continue
    except OSError:
        pass
    return keys


def _ps(command: str) -> str:
    enc = base64.b64encode(command.encode("utf-16-le")).decode()
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                       capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    return r.stdout.strip()


def _firewall_filter(folder: Path) -> str:
    prefix = (str(folder) + "\\").replace("'", "''")
    return ("Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue | Where-Object { $_.Program -and "
            "[Environment]::ExpandEnvironmentVariables($_.Program).StartsWith('" + prefix +
            "', [StringComparison]::OrdinalIgnoreCase) }")


def firewall_rules(folder: Path) -> int:
    if not WIN:
        return 0
    try:
        return int(_ps("@(" + _firewall_filter(folder) + ").Count") or 0)
    except Exception:
        return 0


def plan(folder: Path | None = None) -> list[str]:
    folder = folder or app_dir()
    steps = []
    t = token_dir()
    if t and t.exists():
        steps.append(f"your Discord login and app secret (cancelled with Discord, then deleted): {t}")
    if tray_entries(folder):
        steps.append("the tray icon entry Windows remembers")
    from . import autostart

    if autostart.is_enabled():
        steps.append("starting with Windows")
    if firewall_rules(folder):
        steps.append("QuickTalk's firewall rules (Windows asks for admin for this one step)")
    steps.append(f"the QuickTalk folder with the program, models, GPU files, friends and logs: {folder}")
    return steps


def run(cfg, folder: Path | None = None) -> list[str]:
    """Do steps 1 to 3 now. The folder itself is deleted by delete_folder_after_exit()."""
    folder = folder or app_dir()
    done = []
    t = token_dir()
    if t and t.exists():
        try:
            from .discord_rpc import TokenStore, forget_discord

            done.append(forget_discord(cfg, TokenStore()))
        except Exception as exc:
            log.warning("could not cancel the Discord login: %s", exc)
        shutil.rmtree(t, ignore_errors=True)
        done.append("Deleted the saved Discord login." if not t.exists() else f"Please delete {t} by hand.")
    if WIN:
        import winreg

        from . import autostart

        if autostart.is_enabled():
            try:
                autostart.set_enabled(False)
                done.append("QuickTalk no longer starts with Windows.")
            except OSError:
                pass
        for key in tray_entries(folder):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
                done.append("Removed the tray icon entry.")
            except OSError:
                pass
        if firewall_rules(folder):
            cmd = _firewall_filter(folder) + " | Get-NetFirewallRule | Remove-NetFirewallRule"
            enc = base64.b64encode(cmd.encode("utf-16-le")).decode()
            import ctypes

            # the only step that needs admin: Windows shows its own prompt for it
            ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe",
                                                f"-NoProfile -WindowStyle Hidden -EncodedCommand {enc}", None, 0)
            done.append("Asked Windows to remove the firewall rules.")
    return done


def delete_folder_after_exit(folder: Path | None = None) -> bool:
    """A tiny hidden helper waits until QuickTalk has closed, then deletes the folder."""
    folder = folder or app_dir()
    if not WIN or not looks_like_quicktalk(folder):
        return False
    script = (f"$p={os.getpid()}; while (Get-Process -Id $p -ErrorAction SilentlyContinue) {{ Start-Sleep -Milliseconds 300 }}; "
              f"Start-Sleep -Seconds 1; Remove-Item -LiteralPath '{str(folder).replace(chr(39), chr(39) * 2)}' -Recurse -Force "
              "-ErrorAction SilentlyContinue")
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    subprocess.Popen(["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", enc],
                     cwd=os.environ.get("TEMP", "C:\\"), creationflags=NO_WINDOW | 0x00000008)  # DETACHED_PROCESS
    return True


def interactive(cfg, parent=None) -> bool:
    """Ask, then uninstall. Returns True if QuickTalk should now quit."""
    from tkinter import messagebox

    folder = app_dir()
    if not looks_like_quicktalk(folder):
        messagebox.showerror("QuickTalk", f"This doesn't look like a QuickTalk folder:\n{folder}\nNothing was changed.",
                             parent=parent)
        return False
    steps = plan(folder)
    text = ("This removes:\n\n" + "\n".join(f"  - {s}" for s in steps) +
            "\n\nNot touched: Discord, your games, Windows settings, any other program."
            + ("" if FROZEN else "\n(Python itself stays installed.)") + "\n\nUninstall QuickTalk?")
    if not messagebox.askyesno("Uninstall QuickTalk", text, icon="warning", parent=parent):
        return False
    try:  # started with --uninstall while QuickTalk runs: close it, or its files can't be deleted
        from .runner import _running_copy

        other = _running_copy()
        if other is not None:
            other.kill()
            other.wait(timeout=10)
    except Exception:
        pass
    done = run(cfg, folder)
    delete_folder_after_exit(folder)
    messagebox.showinfo("QuickTalk", "\n".join(done + [
        "QuickTalk closes now and its folder is deleted right after.",
        "",
        "Only you can do these (optional):",
        "  - delete your Discord app at discord.com/developers/applications",
        "  - Discord > User Settings > Authorized Apps: QuickTalk should be gone",
    ]), parent=parent)
    return True
