"""QuickTalk.exe  (or, from source:  python -m quicktalk)

  (nothing)        start: subtitles on screen, tray icon next to the clock
  settings         only the settings window (normally: tray icon > Settings)
  setup            download the models now instead of on first use
  devices          list audio devices
  test-translate   translate a line of text, to test the translator
  forget-discord   log out of Discord and delete the saved login
  --uninstall      remove QuickTalk (asks first)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys


def _dpi_aware() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # sharp text, real pixel coordinates
        except Exception:
            pass


def _safe_streams() -> None:
    """Text output can never crash QuickTalk. Without a console (the normal case) output goes
    nowhere, and Windows' default charset can't write Greek letters or emoji in names:
    so UTF-8, and anything unwritable is replaced instead of raising an error."""
    if sys.stdout is None or sys.stderr is None:  # started with pythonw (no console)
        sink = open(os.devnull, "w", encoding="utf-8", errors="replace")
        sys.stdout = sys.stdout or sink
        sys.stderr = sys.stderr or sink
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def _error_log(config_path: str) -> None:
    """Errors only (never what anyone said) go to logs/errors.log in the program folder,
    so problems can be found even without a console. Small, rotates itself."""
    from logging.handlers import RotatingFileHandler
    from pathlib import Path

    try:
        folder = Path(config_path).resolve().parent / "logs"
        folder.mkdir(exist_ok=True)
        h = RotatingFileHandler(folder / "errors.log", maxBytes=200_000, backupCount=1, encoding="utf-8")
        h.setLevel(logging.WARNING)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(h)
    except OSError:
        pass
    import threading

    def thread_error(a):  # a crashed helper thread is written down, not lost
        if a.exc_type is not SystemExit:
            logging.getLogger("thread").error("thread %s stopped", getattr(a.thread, "name", "?"),
                                              exc_info=(a.exc_type, a.exc_value, a.exc_traceback))

    threading.excepthook = thread_error


def _ensure_config(config_path: str) -> None:
    """Your settings live in config.toml, which updates never overwrite.
    It is created from config.default.toml the first time."""
    import shutil
    from pathlib import Path

    from .paths import bundled

    cfg = Path(config_path)
    default = cfg.resolve().parent / "config.default.toml"
    if not default.exists():
        default = bundled("config.default.toml")  # inside QuickTalk.exe
    if not cfg.exists() and default.exists():
        shutil.copyfile(default, cfg)


def _keep_files_in_folder(config_path: str) -> None:
    """Model downloads (and their caches) stay inside the QuickTalk folder,
    so deleting the folder removes them. No telemetry from the model hub."""
    from pathlib import Path

    base = Path(config_path).resolve().parent
    os.environ.setdefault("HF_HOME", str(base / "models" / "hf"))
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ["DO_NOT_TRACK"] = "1"
    # Windows without Developer Mode can't make symlinks; the hub copes, just stop the warning
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"


def _quiet_libraries() -> None:
    """Our own messages only. Download libraries log every HTTP request at INFO."""
    import warnings

    for name in ("httpx", "httpx2", "httpcore", "httpcore2", "huggingface_hub", "urllib3", "filelock", "faster_whisper"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("huggingface_hub.utils._http").setLevel(logging.ERROR)
    warnings.filterwarnings("ignore", module="huggingface_hub")
    warnings.filterwarnings("ignore", message=".*unauthenticated requests.*")


def cmd_devices(cfg) -> None:
    from .sources import find_discord_pid

    pid = find_discord_pid(cfg.audio.discord_process)
    print(f"Discord process: {pid or 'not running'}")
    try:
        from .sources import list_loopback_devices

        print("\nWhat-you-hear devices (audio.loopback_device):")
        for name in list_loopback_devices():
            print(f"  {name}")
    except Exception as exc:
        print(f"(loopback list unavailable: {exc})")
    try:
        from .talkback import list_microphones

        print("\nMicrophones (for talk-back):")
        for name in list_microphones():
            print(f"  {name}")
    except Exception as exc:
        print(f"(microphone list unavailable: {exc})")


def cmd_setup(cfg) -> None:
    """Downloads models up front (the app also does this on first start)."""
    from .config import resolved_engine, resolved_model
    from .stt import Transcriber

    from .gpu import cuda_status

    gpu, why = cuda_status()
    print(f"GPU: {'yes, NVIDIA GPU support is working' if gpu else why}")
    model = resolved_model(cfg, gpu)
    print(f"1/2 Speech model '{model}'")
    Transcriber(model, "cpu", "int8", 2, download_root=os.path.join(cfg.paths.models, "whisper"), status=print)
    print("2/2 Translation models")
    if resolved_engine(cfg) == "local":
        from .translate import LocalTranslator

        lt = LocalTranslator(cfg.paths.models)
        for src in cfg.languages.friends:
            if src not in ("auto", cfg.languages.translate_to):
                lt.install(src, cfg.languages.translate_to)
    else:
        print("  not needed, Whisper translates into English itself")
    print("\nModels ready.")


def cmd_test_translate(cfg, text: str) -> None:
    from .config import resolved_engine
    from .translate import make_translator

    engine = resolved_engine(cfg)
    src = next((c for c in cfg.languages.friends if c != "auto"), "de")
    if engine == "whisper":
        print("Engine 'whisper' translates audio, not text. Testing the offline model instead.")
        engine = "local"
    print(make_translator(engine, cfg).translate(text, src, cfg.languages.translate_to))


def selftest() -> int:
    """For the build: is everything inside the exe? Writes nothing, changes nothing."""
    import importlib

    problems = []
    mods = ["tkinter", "numpy", "ctranslate2", "faster_whisper", "sentencepiece", "webrtcvad", "pystray", "PIL",
            "psutil", "sv_ttk", "quicktalk.runner", "quicktalk.gui", "quicktalk.app", "quicktalk.pipeline",
            "quicktalk.game_profiles", "quicktalk.autostart", "quicktalk.updater", "quicktalk.gpu_install",
            "quicktalk.uninstall", "quicktalk.gaming", "quicktalk.talkback", "quicktalk.romanize", "quicktalk.dml",
            "onnxruntime", "tokenizers", "tkinterdnd2"]
    if sys.platform == "win32":
        mods += ["proctap", "pyaudiowpatch", "pystray._win32"]
    for m in mods:
        try:
            importlib.import_module(m)
        except Exception as exc:
            problems.append(f"{m}: {exc}")
    try:
        from pathlib import Path

        import faster_whisper

        assets = Path(faster_whisper.__file__).parent / "assets"
        if not any(assets.glob("*.onnx")):
            problems.append("faster_whisper speech detector model missing")
        from .paths import bundled

        if not bundled("config.default.toml").exists():
            problems.append("config.default.toml missing")
        import tkinterdnd2

        if not any((Path(tkinterdnd2.__file__).parent / "tkdnd").iterdir()):
            problems.append("drag and drop files missing")
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
        except Exception:
            root = None  # no screen to open a window on: skip this one
        if root is not None:
            try:
                from tkinterdnd2 import TkinterDnD

                TkinterDnD._require(root)
            except Exception as exc:
                problems.append(f"drag and drop doesn't load: {exc}")
            finally:
                root.destroy()
        if sys.platform == "win32" and os.environ.get("QUICKTALK_EXPECT_DML") == "1":
            import onnxruntime

            if "DmlExecutionProvider" not in onnxruntime.get_available_providers():
                problems.append("DirectML (AMD / Intel graphics cards) missing: " + ", ".join(onnxruntime.get_available_providers()))
    except Exception as exc:
        problems.append(str(exc))
    report = "selftest ok" if not problems else "selftest FAILED:\n" + "\n".join(problems)
    try:
        print(report)
    except Exception:
        pass
    return 1 if problems else 0


def main() -> None:
    _safe_streams()
    ap = argparse.ArgumentParser(prog="quicktalk", description="Live voice chat subtitles for Discord")
    ap.add_argument("command", nargs="?", default="run",
                    choices=["run", "settings", "setup", "devices", "test-translate", "forget-discord", "selftest"])
    ap.add_argument("text", nargs="*")
    ap.add_argument("-c", "--config", default=None, help="settings file (default: config.toml next to QuickTalk)")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--uninstall", action="store_true", help="remove QuickTalk from this PC (asks first)")
    ap.add_argument("--after", type=int, default=None, help=argparse.SUPPRESS)  # restart: wait for this process
    args = ap.parse_args()
    if args.command == "selftest":
        sys.exit(selftest())
    if args.config is None:
        from .paths import app_dir

        # always the QuickTalk folder, also when started from a shortcut with another start folder
        args.config = str(app_dir() / "config.toml")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    _dpi_aware()
    _ensure_config(args.config)
    _error_log(args.config)
    _keep_files_in_folder(args.config)
    if not args.verbose:
        _quiet_libraries()
    from .gpu import register_nvidia_dlls

    register_nvidia_dlls()  # before anything loads CTranslate2

    from .config import load_config

    if args.uninstall:
        import tkinter as tk

        from .config import load_config_safe
        from .uninstall import interactive

        root = tk.Tk()
        root.withdraw()
        interactive(load_config_safe(args.config)[0], parent=root)
        root.destroy()
        return
    if args.command == "run":
        from .runner import main as run_subtitles

        run_subtitles(args.config, after_pid=args.after)
        return
    if args.command == "settings":
        from .gui import App

        App(args.config).run()
        return
    cfg = load_config(args.config)
    if args.command == "setup":
        cmd_setup(cfg)
    elif args.command == "devices":
        cmd_devices(cfg)
    elif args.command == "forget-discord":
        from .discord_rpc import forget_discord

        print(forget_discord(cfg))
    elif args.command == "test-translate":
        cmd_test_translate(cfg, " ".join(args.text) or "Wo bist du? Ich brauche Hilfe hinten links!")


if __name__ == "__main__":
    main()
