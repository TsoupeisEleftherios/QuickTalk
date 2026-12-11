# PyInstaller recipe for QuickTalk.exe. Build with build.bat (or: pyinstaller packaging/quicktalk.spec).
#
# Result: dist/QuickTalk/ with QuickTalk.exe and an _internal folder next to it.
# A one-folder build on purpose: a single-file exe would unpack ~300 MB to a temp folder on
# every start (slow, and antivirus programs often flag that behaviour).
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
sys.path.insert(0, str(ROOT))

datas = [(str(ROOT / "config.default.toml"), "."), (str(ROOT / "LICENSE"), "."),
         (str(ROOT / "THIRD_PARTY_NOTICES.md"), ".")]
datas += collect_data_files("faster_whisper")   # the speech detector model (assets/*.onnx)
datas += collect_data_files("sv_ttk")           # the settings window theme
binaries = collect_dynamic_libs("ctranslate2")
binaries += collect_dynamic_libs("onnxruntime")  # with onnxruntime-directml this brings DirectML.dll
hidden = ["pystray._win32", "PIL._tkinter_finder", "webrtcvad", "sentencepiece", "psutil", "tkinterdnd2",
          "quicktalk.dml", "quicktalk.talkback", "quicktalk.romanize"]
for optional in ("proctap", "pyaudiowpatch"):    # Windows audio capture
    try:
        __import__(optional)
    except ImportError:
        continue
    hidden += collect_submodules(optional)
    binaries += collect_dynamic_libs(optional)
    datas += collect_data_files(optional)

icon = ROOT / "packaging" / "quicktalk.ico"
if not icon.exists():
    from quicktalk.tray import make_icon_image

    make_icon_image(True, 256).save(icon, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    # not used by the app: keep the download small
    excludes=["torch", "tensorflow", "matplotlib", "pandas", "IPython", "pytest", "notebook",
              "sounddevice", "piper", "pyttsx3"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="QuickTalk",
    console=False,          # no black window, only the subtitles and the tray icon
    icon=str(icon),
    upx=False,              # packed exes get flagged by antivirus programs more often
)
coll = COLLECT(exe, a.binaries, a.datas, name="QuickTalk", upx=False)
