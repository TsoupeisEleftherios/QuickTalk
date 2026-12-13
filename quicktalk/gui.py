"""Settings window, opened from the tray icon (Settings).

Three tabs:
  Basics         languages, sizes, names on/off, quality
  Discord names  5 guided steps with Copy/Paste buttons, Connect, live status
  Advanced       everything else

Opened from the tray it runs inside QuickTalk (live status, applies at once).
"QuickTalk.exe settings" still opens it on its own, as a fallback.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

from . import SPONSOR_URL
from . import languages as L
from .config import DEFAULTS, load_config_safe, parse_fixes, save_config
from .discord_rpc import TokenStore, forget_discord, has_client_secret, set_client_secret
from .profiles import PALETTE

BG, PANEL, FG, MUTED, ACCENT = "#15171c", "#1d2027", "#E8E8E8", "#9AA0A6", "#5865F2"
OK, BAD, WAIT = "#57F287", "#FF7B7B", "#FFC266"
log = logging.getLogger(__name__)
PORTAL = "https://discord.com/developers/applications"
REDIRECT = "http://localhost"

QUALITY = {
    "auto": "Automatic (Accurate on a graphics card, Light on the processor)",
    "fast": "Fastest (weak PCs, least accurate)",
    "balanced": "Light (small model: less work, noticeably less accurate)",
    "accurate": "Accurate (medium model, recommended)",
    "max": "Maximum (best German, about 2x the GPU work of Accurate)",
}
ENGINES = {
    "auto": "Automatic (recommended)",
    "whisper": "Whisper (into English only, best)",
    "local": "Offline models (any language)",
    "deepl": "DeepL (needs API key, sends text to DeepL)",
    "ollama": "Ollama (local AI model, uses your GPU)",
}
COLOR_MODES = {True: "Name and subtitle", False: "Name only"}
HOTKEYS = [("toggle", "Show / hide subtitles"), ("pause", "Pause / resume translating"),
           ("replay", "Show the last lines again"), ("mute_last", "Mute whoever spoke last"), ("unmute_all", "Undo hotkey mutes"),
           ("text_bigger", "Subtitles bigger"), ("text_smaller", "Subtitles smaller"),
           ("names_bigger", "Names bigger"), ("names_smaller", "Names smaller"), ("quit", "Quit QuickTalk")]
PROCESSING = {
    "auto": "Automatic: graphics card only (recommended)",
    "gpu": "NVIDIA graphics card only (fastest)",
    "split": "Split: NVIDIA card listens, processor writes (lightest on the GPU)",
    "dml": "AMD / Intel graphics card (experimental)",
    "cpu": "Processor only (no graphics card use)",
}
THEIR_LANGUAGE = "My friends' language (from Basics)"
POSITIONS = {"bottom": "Bottom middle", "top": "Top middle", "bottom-left": "Bottom left", "bottom-right": "Bottom right",
             "top-left": "Top left", "top-right": "Top right"}
NONE = "None"


class App:
    def __init__(self, config_path: str, master=None, live=None, start_tab: str = "basics", on_close=None):
        """master: the running QuickTalk's Tk root (window opens inside it), or None (stand-alone).
        live: the running QuickTalk, for Connect and the live Discord status."""
        self.config_path = config_path
        self.live = live
        self.on_close = on_close
        self.cfg, problem = load_config_safe(config_path)
        self.standalone = master is None
        if live is not None and getattr(live, "profiles", None) is not None:
            self.profiles = live.profiles  # the same friends the running QuickTalk uses
        else:
            from .profiles import FriendProfiles, profiles_path

            self.profiles = FriendProfiles(profiles_path(config_path))
        self._friends_seen = None
        self._selected_uid = None
        self.root = root = tk.Tk() if self.standalone else tk.Toplevel(master)
        root.title("QuickTalk settings")
        root.geometry("780x720")
        root.minsize(680, 520)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._icon()
        self._style()
        self._build()
        self._load_into_form(self.cfg)
        self.select_tab(start_tab)
        if problem:
            self._set_status(problem[:160], BAD)
        if self.live:
            root.after(300, self._poll_live)
        root.lift()
        root.focus_force()

    # ------------------------------------------------------------ look
    def _icon(self):
        try:
            from PIL import ImageTk

            from .tray import make_icon_image

            self._icon_img = ImageTk.PhotoImage(make_icon_image(True, 32))
            self.root.iconphoto(False, self._icon_img)
        except Exception:
            pass

    def _style(self):
        """Windows 11 look (Sun Valley theme) when it's installed, else our own dark style."""
        global BG, PANEL
        st = ttk.Style(self.root)
        self.modern = False
        try:
            import sv_ttk

            sv_ttk.set_theme("dark", self.root._root())  # needs the main Tk, also when we are a Toplevel
            BG, PANEL = "#1c1c1c", "#1c1c1c"  # the theme's cards have the window color plus a border
            self.modern = True
        except Exception:
            st.theme_use("clam")
        self.root.configure(bg=BG)
        body, bold = ("Segoe UI", 10), ("Segoe UI", 10, "bold")
        if not self.modern:
            st.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, bordercolor="#2a2e37", font=body)
            st.configure("TNotebook", background=BG, borderwidth=0)
            st.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(16, 7), font=bold)
            st.map("TNotebook.Tab", background=[("selected", "#2a2e37")], foreground=[("selected", FG)])
            st.configure("TFrame", background=BG)
            st.configure("Card.TFrame", background=PANEL)
            st.configure("TButton", background="#2a2e37", foreground=FG, padding=(10, 5), borderwidth=0)
            st.map("TButton", background=[("active", "#353a45")])
            st.configure("Accent.TButton", background=ACCENT, foreground="#fff", font=bold, padding=(14, 6))
            st.map("Accent.TButton", background=[("active", "#4752c4")])
            for w in ("TCheckbutton", "TRadiobutton"):
                st.configure(w, background=BG, foreground=FG)
                st.map(w, background=[("active", BG)])
            st.configure("TCombobox", fieldbackground=PANEL, background=PANEL, foreground=FG, arrowcolor=FG)
            st.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", FG)],
                   selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", FG)])
            st.configure("Vertical.TScrollbar", background="#2a2e37", troughcolor=PANEL, arrowcolor=FG, bordercolor=PANEL)
            st.configure("TEntry", fieldbackground="#262a33", foreground=FG, insertcolor=FG)
            st.configure("TSpinbox", fieldbackground=PANEL, foreground=FG, arrowcolor=FG)
            st.configure("Treeview.Heading", background="#2a2e37", foreground=FG)
            self.root.option_add("*TCombobox*Listbox.background", PANEL)
            self.root.option_add("*TCombobox*Listbox.foreground", FG)
        else:
            st.configure("TNotebook.Tab", padding=(14, 6))
        # our own text styles, on top of either theme
        st.configure("Row.TFrame", background=PANEL)  # a plain row inside a card (no second border)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Card.TLabel", background=PANEL, foreground=FG)
        st.configure("CardH.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 11, "bold"))
        st.configure("CardMuted.TLabel", background=PANEL, foreground=MUTED)
        st.configure("Muted.TLabel", background=BG, foreground=MUTED)
        st.configure("H.TLabel", background=BG, foreground=FG, font=("Segoe UI", 11, "bold"))
        st.configure("Big.TLabel", background=BG, foreground=FG, font=("Segoe UI", 13, "bold"))
        st.configure("Stat.TLabel", background=BG, foreground=OK, font=("Segoe UI", 10, "bold"))
        for w in ("TCheckbutton", "TRadiobutton"):
            st.configure("Card." + w, background=PANEL, foreground=FG)
            st.map("Card." + w, background=[("active", PANEL)])
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=28, borderwidth=0)

    def _row(self, parent, label, widget_fn, help_text=None, width=28):
        f = ttk.Frame(parent)
        f.pack(fill="x", pady=4)
        ttk.Label(f, text=label, width=width).pack(side="left", anchor="n")
        w = widget_fn(f)
        w.pack(side="left", fill="x", expand=True)
        if help_text:
            ttk.Label(parent, text=help_text, style="Muted.TLabel", wraplength=680).pack(fill="x", pady=(0, 4))
        return w

    # ------------------------------------------------------------ layout
    def _build(self):
        bottom = ttk.Frame(self.root, padding=(16, 8, 16, 14))
        bottom.pack(side="bottom", fill="x")
        ttk.Button(bottom, text="Save", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(bottom, text="Close", command=self.close).pack(side="right", padx=8)
        self.lbl_status = tk.Label(bottom, text="", bg=BG, fg=MUTED, font=("Segoe UI", 10), anchor="w",
                                   justify="left", wraplength=520)
        self.lbl_status.pack(side="left", fill="x", expand=True)

        # Tabs: all pages stay laid out on top of each other and the chosen one is raised.
        # (A Notebook unmaps and re-lays out a page on every switch, which you can see flicker.)
        bar = ttk.Frame(self.root, padding=(12, 12, 12, 0))
        bar.pack(side="top", fill="x")
        holder = ttk.Frame(self.root)
        holder.pack(fill="both", expand=True, padx=12, pady=(8, 0))
        holder.grid_rowconfigure(0, weight=1)
        holder.grid_columnconfigure(0, weight=1)
        self.tabs, self.tab_buttons, self.current_tab = {}, {}, None
        for key, title in (("basics", "Basics"), ("discord", "Discord names"), ("friends", "Friends"),
                           ("profiles", "Profiles"), ("advanced", "Advanced")):
            outer, inner = scrollable(holder)
            outer.fit_state["visible"] = lambda k=key: self.current_tab in (None, k)
            outer.grid(row=0, column=0, sticky="nsew")
            self.tabs[key] = (outer, inner)
            btn = ttk.Button(bar, text=title, command=lambda k=key: self.select_tab(k))
            btn.pack(side="left", padx=(0, 6))
            self.tab_buttons[key] = btn
        self._build_basics(self.tabs["basics"][1])
        self._build_discord(self.tabs["discord"][1])
        self._build_friends(self.tabs["friends"][1])
        self._build_profiles(self.tabs["profiles"][1])
        self._build_advanced(self.tabs["advanced"][1])

    def select_tab(self, key: str):
        if key not in self.tabs or key == self.current_tab:
            return
        self.current_tab = key
        self.tabs[key][0].tkraise()
        self.tabs[key][0].refit()  # it may have missed a resize while hidden
        for k, b in self.tab_buttons.items():
            b.configure(style="Accent.TButton" if k == key else "TButton")

    # ------------------------------------------------------------ Basics
    def _build_basics(self, p):
        ttk.Label(p, text="Languages", style="Big.TLabel").pack(anchor="w", pady=(0, 6))
        lang_labels = [L.label(c) for c in L.CHOICES]
        target_labels = [L.label(c) for c in L.CHOICES if c != "auto"]
        self.cb_lang1 = self._row(p, "My friends speak", lambda f: ttk.Combobox(f, values=lang_labels, state="readonly"))
        self.cb_lang2 = self._row(p, "Second language (optional)",
                                  lambda f: ttk.Combobox(f, values=[NONE] + target_labels, state="readonly"),
                                  "Only if your friends mix two languages, for example German and English.")
        self.cb_target = self._row(p, "Show subtitles in", lambda f: ttk.Combobox(f, values=target_labels, state="readonly"))

        ttk.Label(p, text="Subtitles", style="Big.TLabel").pack(anchor="w", pady=(16, 6))
        self.sp_text = self._row(p, "Subtitle size", lambda f: ttk.Spinbox(f, from_=10, to=72, width=6))
        self.sp_name = self._row(p, "Name size", lambda f: ttk.Spinbox(f, from_=10, to=72, width=6))
        self.cb_pos = self._row(p, "Position", lambda f: ttk.Combobox(f, values=list(POSITIONS.values()), state="readonly"),
                                "Move them away from your game's map, chat or health bar.")
        self.cb_colormode = self._row(p, "Friend colors on", lambda f: ttk.Combobox(f, values=list(COLOR_MODES.values()), state="readonly"),
                                      "Each friend has their own color, change it on the Friends tab.")
        self.var_names = tk.BooleanVar()
        ttk.Checkbutton(p, text="Show who is talking (Discord names, set up once on the Discord names tab)",
                        variable=self.var_names).pack(anchor="w", pady=4)
        test_row = ttk.Frame(p)
        test_row.pack(fill="x", pady=(2, 6))
        ttk.Button(test_row, text="Show test subtitles", command=self._sample).pack(side="left")
        ttk.Label(test_row, text="  Saves first, then shows 3 sample lines for a few seconds.",
                  style="Muted.TLabel").pack(side="left")
        ttk.Label(p, text="Sizes also change while you play: Ctrl+Alt+PageUp / PageDown (subtitles), "
                          "Ctrl+Alt+Home / End (names). Ctrl+Alt+H hides them, Ctrl+Alt+P pauses translating.",
                  style="Muted.TLabel", wraplength=680).pack(anchor="w")

        ttk.Label(p, text="Speed and accuracy", style="Big.TLabel").pack(anchor="w", pady=(16, 2))
        self.lbl_speed = ttk.Label(p, text="", style="Stat.TLabel", wraplength=680, justify="left")
        self.lbl_speed.pack(anchor="w", pady=(0, 6))
        self.cb_processing = self._row(p, "Runs on", lambda f: ttk.Combobox(f, values=list(PROCESSING.values()), state="readonly"),
                                       "Split: the graphics card only listens (one short burst per sentence) and the "
                                       "processor writes the text on 2 cores. Lightest on the GPU, nearly as fast.")
        self.cb_quality = self._row(p, "Quality", lambda f: ttk.Combobox(f, values=list(QUALITY.values()), state="readonly"),
                                    "Game stutters? Pick Light. Misheard words? Pick Maximum, or add names and game "
                                    "words on the Advanced tab.")
        # NVIDIA GPU support, downloaded and checked from inside the app
        gpu_row = ttk.Frame(p)
        gpu_row.pack(fill="x", pady=(8, 0))
        self.lbl_gpu = ttk.Label(gpu_row, text="Checking for an NVIDIA graphics card...", style="Muted.TLabel",
                                 wraplength=520, justify="left")
        self.lbl_gpu.pack(side="left", fill="x", expand=True)
        self.btn_gpu = ttk.Button(gpu_row, text="Add GPU support", command=self._gpu_install)
        self.gpu_bar = ttk.Progressbar(p, maximum=1000)
        self._gpu_cancel = False
        self.root.after(200, self._gpu_check)

    # ------------------------------------------------------------ GPU support
    def _gpu_check(self):
        from . import gpu_install
        from .gpu import cuda_status

        try:
            ok, why = cuda_status()
        except Exception as exc:
            ok, why = False, str(exc)
        if ok:
            self.lbl_gpu.configure(text="✓ NVIDIA GPU support is working.")
        elif why == "no NVIDIA GPU" or why.startswith("CUDA not available"):
            self.lbl_gpu.configure(text="No NVIDIA graphics card found. Looking for AMD / Intel...")
            self._other_gpu = None

            def look():
                from . import dml

                try:
                    cards = [c for c in dml.graphics_cards() if c[1] in ("AMD", "Intel")]
                    self._other_gpu = (cards, dml.available(), dml.auto_card())
                except Exception:
                    self._other_gpu = ([], False, None)

            threading.Thread(target=look, daemon=True, name="gpu-look").start()
            self.root.after(300, self._other_gpu_show)
        elif gpu_install.installed():
            self.lbl_gpu.configure(text="GPU support is installed. Quit and start QuickTalk again to use it.")
        else:
            self.lbl_gpu.configure(text="NVIDIA graphics card found. GPU support makes subtitles several times faster "
                                        "(one download of about 1.3 GB from NVIDIA's files on pypi.org, checked before use).")
            self.btn_gpu.pack(side="right")

    def _other_gpu_show(self):
        if self._other_gpu is None:
            self.root.after(300, self._other_gpu_show)
            return
        cards, has_dml, auto = self._other_gpu
        if auto:
            text = (f"✓ {auto} found. On Automatic QuickTalk uses it through DirectML (experimental). "
                    "Pick 'Processor only' if games stutter.")
        elif cards and has_dml:
            text = (f"{cards[0][0]} found. Pick 'AMD / Intel graphics card' in Runs on to try it (experimental), "
                    "otherwise QuickTalk uses the processor.")
        elif cards:
            text = (f"{cards[0][0]} found, but this copy has no DirectML (QuickTalk.exe has it, from source: "
                    "pip install onnxruntime-directml). QuickTalk uses the processor.")
        else:
            text = "No supported graphics card found: QuickTalk runs on the processor (Light quality)."
        self.lbl_gpu.configure(text=text)

    def _gpu_install(self):
        import queue as q
        import threading

        from . import gpu_install

        if getattr(self, "_gpu_busy", False):
            self._gpu_cancel = True
            self.btn_gpu.configure(text="Stopping...")
            return
        if not messagebox.askyesno("GPU support", "Download NVIDIA's GPU libraries now (about 1.3 GB)?\n\n"
                                   "They go into the gpu folder next to QuickTalk. Every file is checked "
                                   "against a known checksum before it's used. You can keep playing meanwhile.",
                                   parent=self.root):
            return
        self._gpu_busy, self._gpu_cancel = True, False
        self.btn_gpu.configure(text="Cancel")
        self.gpu_bar.pack(fill="x", pady=(4, 0))
        events: q.Queue = q.Queue()

        def work():
            try:
                gpu_install.install(progress=lambda d, t, s: events.put(("p", d, t, s)), cancel=lambda: self._gpu_cancel)
                events.put(("done",))
            except gpu_install.Cancelled:
                events.put(("cancelled",))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=work, name="gpu-install", daemon=True).start()

        def poll():
            last = None
            try:
                while True:
                    last = events.get_nowait()
                    if last[0] != "p":
                        break
            except q.Empty:
                pass
            try:
                if not self.root.winfo_exists():
                    return
            except tk.TclError:
                return
            if last is None or last[0] == "p":
                if last:
                    _p, d, t, s = last
                    self.gpu_bar.configure(value=int(1000 * d / max(1, t)))
                    self.lbl_gpu.configure(text=f"{s}... {d / 1e9:.2f} of {t / 1e9:.2f} GB")
                self.root.after(250, poll)
                return
            self._gpu_busy = False
            self.gpu_bar.pack_forget()
            self.btn_gpu.pack_forget()
            if last[0] == "done":
                self.lbl_gpu.configure(text="✓ GPU support installed.")
                if self.live and messagebox.askyesno("GPU support", "Installed. Restart QuickTalk now to use the GPU?",
                                                     parent=self.root):
                    self.live.restart()
            elif last[0] == "cancelled":
                self.lbl_gpu.configure(text="Cancelled, nothing was kept.")
                self.btn_gpu.configure(text="Add GPU support")
                self.btn_gpu.pack(side="right")
            else:
                self.lbl_gpu.configure(text=f"Didn't work: {last[1]}")
                self.btn_gpu.configure(text="Try again")
                self.btn_gpu.pack(side="right")

        self.root.after(250, poll)

    def _toggle_autostart(self):
        from . import autostart

        try:
            autostart.set_enabled(self.var_autostart.get())
            self._set_status("QuickTalk starts with Windows." if self.var_autostart.get()
                             else "QuickTalk no longer starts with Windows.", OK)
        except Exception as exc:
            self.var_autostart.set(autostart.is_enabled())
            self._set_status(f"Couldn't change that: {exc}", BAD)

    # ------------------------------------------------------------ updates
    def _show_update(self, info):
        from .paths import FROZEN

        self._update_info = info
        self.lbl_update.configure(text=f"Version {info['version']} is available." +
                                  ("" if FROZEN else " You run from source: update with git pull."))
        self.btn_update.configure(text="Update now" if FROZEN and info.get("zip_url") else "Open release page",
                                  command=self._update_install if FROZEN and info.get("zip_url") else
                                  lambda: webbrowser.open(info["page"]))

    def _update_check(self):
        import queue as q
        import threading

        from . import __version__
        from .updater import UpdateError, check

        self.btn_update.configure(state="disabled")
        self.lbl_update.configure(text="Checking...")
        out: q.Queue = q.Queue()

        def work():
            try:
                out.put(("ok", check()))
            except UpdateError as exc:
                out.put(("err", str(exc)))

        threading.Thread(target=work, daemon=True).start()

        def poll():
            try:
                kind, val = out.get_nowait()
            except q.Empty:
                self.root.after(200, poll)
                return
            self.btn_update.configure(state="normal")
            if kind == "err":
                self.lbl_update.configure(text=f"Couldn't check: {val}")
            elif val:
                self._show_update(val)
                if self.live:
                    self.live.ui.put({"type": "update_available", "info": val})
            else:
                self.lbl_update.configure(text=f"✓ Version {__version__} is the newest.")

        self.root.after(200, poll)

    def _update_install(self):
        import queue as q
        import threading

        from . import updater

        info = self._update_info
        notes = (info.get("notes") or "").strip()
        if not messagebox.askyesno("Update QuickTalk", f"Update to version {info['version']}?\n\n"
                                   + (notes[:600] + "\n\n" if notes else "")
                                   + "Your settings, friends and models stay. QuickTalk restarts by itself.",
                                   parent=self.root):
            return
        self.btn_update.configure(state="disabled")
        self.update_bar.pack(fill="x", pady=(4, 0))
        out: q.Queue = q.Queue()

        def work():
            try:
                new = updater.download(info, progress=lambda d, t: out.put(("p", d, t)))
                out.put(("ok", new))
            except Exception as exc:
                out.put(("err", str(exc)))

        threading.Thread(target=work, name="update", daemon=True).start()

        def poll():
            last = None
            try:
                while True:
                    last = out.get_nowait()
                    if last[0] != "p":
                        break
            except q.Empty:
                pass
            if last is None or last[0] == "p":
                if last:
                    self.update_bar.configure(value=int(1000 * last[1] / max(1, last[2])))
                    self.lbl_update.configure(text=f"Downloading {last[1] / 1e6:.0f} of {last[2] / 1e6:.0f} MB...")
                self.root.after(250, poll)
                return
            self.update_bar.pack_forget()
            self.btn_update.configure(state="normal")
            if last[0] == "err":
                self.lbl_update.configure(text=f"Update didn't work: {last[1]}. Nothing was changed.")
                return
            try:
                updater.apply_after_exit(last[1])
            except Exception as exc:
                self.lbl_update.configure(text=f"Update didn't work: {exc}")
                return
            self.lbl_update.configure(text="Installing: QuickTalk closes and starts again in a few seconds.")
            if self.live:
                self.live.ui.put({"type": "quit"})
            else:
                self.root.destroy()

        self.root.after(250, poll)

    def _uninstall(self):
        from . import uninstall

        if uninstall.interactive(self.cfg, parent=self.root):
            if self.live:
                self.live.ui.put({"type": "quit"})
            else:
                self.root.destroy()

    # ------------------------------------------------------------ Discord names
    def _card(self, parent, number, title, text):
        card = ttk.Frame(parent, style="Card.TFrame", padding=12)
        card.pack(fill="x", pady=5)
        head = ttk.Frame(card, style="Row.TFrame")
        head.pack(fill="x")
        tk.Label(head, text=str(number), bg=ACCENT, fg="#fff", font=("Segoe UI", 10, "bold"), width=2).pack(side="left")
        ttk.Label(head, text="  " + title, style="CardH.TLabel").pack(side="left")
        ttk.Label(card, text=text, style="CardMuted.TLabel", wraplength=660, justify="left").pack(anchor="w", pady=(6, 6))
        return card

    def _build_discord(self, p):
        ttk.Label(p, text="See who is talking", style="Big.TLabel").pack(anchor="w")
        ttk.Label(p, style="Muted.TLabel", wraplength=690, justify="left", text=(
            "Discord only shares who is speaking with apps you own. So you create a free, private app once "
            "(about 5 minutes). It is not a bot, never joins your calls and can't read messages. "
            "Only you do this, your friends don't need to do anything.")).pack(anchor="w", pady=(2, 8))

        c = self._card(p, 1, "Create your Discord app",
                       "Click the button and log in with your normal Discord account. Click New Application "
                       "(top right), type QuickTalk, tick the box, click Create.")
        ttk.Button(c, text="Open Discord Developer Portal", command=lambda: webbrowser.open(PORTAL)).pack(anchor="w")

        c = self._card(p, 2, "Copy the Client ID",
                       "In the menu on the left click OAuth2. Under Client information, click Copy below Client ID, "
                       "then click Paste here.")
        row = ttk.Frame(c, style="Row.TFrame")
        row.pack(fill="x")
        self.ent_cid = ttk.Entry(row, width=32)
        self.ent_cid.pack(side="left")
        ttk.Button(row, text="Paste", command=lambda: self._paste(self.ent_cid)).pack(side="left", padx=6)
        self.lbl_cid = tk.Label(c, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w", justify="left")
        self.lbl_cid.pack(fill="x", pady=(4, 0))
        self.ent_cid.bind("<KeyRelease>", lambda e: self._check_cid())

        c = self._card(p, 3, "Copy the Client Secret",
                       "On the same page click Reset Secret, then Yes, do it!, then Copy, then click Paste here. "
                       "It works like a password: QuickTalk keeps it encrypted on this PC only.")
        row = ttk.Frame(c, style="Row.TFrame")
        row.pack(fill="x")
        self.ent_secret = ttk.Entry(row, width=32, show="•")
        self.ent_secret.pack(side="left")
        ttk.Button(row, text="Paste", command=lambda: self._paste(self.ent_secret)).pack(side="left", padx=6)
        self.lbl_secret = tk.Label(c, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w", justify="left")
        self.lbl_secret.pack(fill="x", pady=(4, 0))

        c = self._card(p, 4, "Add the redirect",
                       "Scroll down to Redirects, click Add Redirect, click Copy below and paste it there. "
                       "Then click Save Changes at the bottom of Discord's page. Discord needs this field filled in, "
                       "it doesn't open anything on your PC or network.")
        row = ttk.Frame(c, style="Row.TFrame")
        row.pack(fill="x")
        red = ttk.Entry(row, width=24)
        red.insert(0, REDIRECT)
        red.configure(state="readonly")
        red.pack(side="left")
        ttk.Button(row, text="Copy", command=self._copy_redirect).pack(side="left", padx=6)
        self.lbl_copied = tk.Label(row, text="", bg=PANEL, fg=OK, font=("Segoe UI", 9))
        self.lbl_copied.pack(side="left", padx=6)

        c = self._card(p, 5, "Connect",
                       "Keep the Discord app open and click Connect. Discord shows a window once: click Authorize. "
                       "That's it.")
        row = ttk.Frame(c, style="Row.TFrame")
        row.pack(fill="x")
        self.btn_connect = ttk.Button(row, text="Connect", style="Accent.TButton", command=self.connect)
        self.btn_connect.pack(side="left")
        ttk.Button(row, text="Log out of Discord", command=self.forget_login).pack(side="left", padx=8)
        self.lbl_live = tk.Label(c, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 10, "bold"),
                                 wraplength=660, justify="left", anchor="w")
        self.lbl_live.pack(fill="x", pady=(10, 0))
        if self.standalone:
            self.lbl_live.configure(text="QuickTalk isn't running. Click Save, then start QuickTalk: it connects by itself.")

        # who is in the call right now: untick someone and they are not translated at all
        ttk.Label(p, text="In your voice channel now", style="Big.TLabel").pack(anchor="w", pady=(18, 2))
        ttk.Label(p, style="Muted.TLabel", wraplength=690, justify="left", text=(
            "Untick someone and QuickTalk doesn't translate them at all (a music bot, a friend who "
            "speaks your language). That also saves GPU work. Remembered on the Friends tab.")).pack(anchor="w")
        self.call_box = ttk.Frame(p)
        self.call_box.pack(fill="x", pady=(6, 0))
        self._call_seen = None
        self._call_vars: dict[str, tk.BooleanVar] = {}

    def _refresh_call(self):
        """Rebuild the 'In your voice channel now' ticks when people join or leave."""
        eng = getattr(self.live, "engine", None) if self.live else None
        members = dict(getattr(eng, "members", {}) or {})
        self_id = getattr(getattr(eng, "watcher", None), "self_id", None)
        members.pop(self_id, None)
        now = sorted((uid, self.profiles.display(uid, name) or name) for uid, name in members.items())
        hidden_now = tuple(self.profiles.hidden(uid) for uid, _ in now)
        if (now, hidden_now) == self._call_seen:
            return
        self._call_seen = (now, hidden_now)
        for w in self.call_box.winfo_children():
            w.destroy()
        self._call_vars = {}
        if not now:
            ttk.Label(self.call_box, style="Muted.TLabel", text=(
                "Nobody right now. Join a voice channel in Discord (with Discord names connected).")).pack(anchor="w")
            return
        for uid, name in now:
            var = tk.BooleanVar(value=not self.profiles.hidden(uid))
            self._call_vars[uid] = var
            ttk.Checkbutton(self.call_box, text=f"Translate {name}", variable=var,
                            command=lambda u=uid, v=var: self._set_translate(u, v.get())).pack(anchor="w", pady=1)

    def _set_translate(self, uid: str, on: bool):
        self.profiles.update(uid, hidden=not on)
        self._call_seen = None  # redraw with the new state
        self._set_status(("Translating " if on else "Not translating ") + self.profiles.display(uid, uid) + ".", OK)

    def _paste(self, entry):
        try:
            text = self.root.clipboard_get().strip()
        except tk.TclError:
            text = ""
        entry.delete(0, "end")
        entry.insert(0, text)
        self._check_cid()

    def _copy_redirect(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(REDIRECT)
        self.lbl_copied.configure(text="Copied")
        self.root.after(2500, lambda: self.lbl_copied.configure(text=""))

    def _check_cid(self) -> bool:
        cid = self.ent_cid.get().strip()
        if not cid:
            self.lbl_cid.configure(text="", fg=MUTED)
            return False
        if cid.isdigit() and 15 <= len(cid) <= 22:
            self.lbl_cid.configure(text="✓ looks right", fg=OK)
            return True
        self.lbl_cid.configure(text="✗ That isn't the Client ID. It is a long number (17 to 20 digits) under "
                                    "Client information, not the Public Key.", fg=BAD)
        return False

    def _show_secret_state(self):
        if has_client_secret(self.cfg):
            self.lbl_secret.configure(text="✓ saved (paste a new one to replace it)", fg=OK)
        else:
            self.lbl_secret.configure(text="", fg=MUTED)

    # ------------------------------------------------------------ Friends
    def _build_friends(self, p):
        ttk.Label(p, text="Your friends", style="Big.TLabel").pack(anchor="w")
        ttk.Label(p, style="Muted.TLabel", wraplength=690, justify="left", text=(
            "Everyone you talk with on Discord shows up here with their own color. Pick a color, a language "
            "or a shorter name per friend. Saved only in the QuickTalk folder (profiles/friends.json), "
            "never what anyone said. Changes apply at once.")).pack(anchor="w", pady=(2, 8))
        self.var_remember = tk.BooleanVar()
        ttk.Checkbutton(p, text="Remember friends I talk with", variable=self.var_remember,
                        command=self._remember_changed).pack(anchor="w")

        box = tk.Frame(p, bg=PANEL)
        box.pack(fill="x", pady=8)
        self.ftree = ttk.Treeview(box, columns=("show", "discord", "lang", "subs"), show="headings", height=7,
                                  selectmode="browse")
        for col, title, w in (("show", "Shown as", 170), ("discord", "Discord name", 190), ("lang", "Speaks", 150),
                              ("subs", "Subtitles", 120)):
            self.ftree.heading(col, text=title)
            self.ftree.column(col, width=w)
        self.ftree.pack(fill="x")
        self.ftree.bind("<<TreeviewSelect>>", lambda e: self._friend_selected())
        self.lbl_nofriends = ttk.Label(p, style="Muted.TLabel", wraplength=690, text=(
            "No friends yet. Join a Discord voice channel with Discord names connected, and they appear here."))

        card = ttk.Frame(p, style="Card.TFrame", padding=12)
        card.pack(fill="x", pady=4)
        self.lbl_fsel = tk.Label(card, text="Select a friend above", bg=PANEL, fg=MUTED, font=("Segoe UI", 12, "bold"),
                                 anchor="w")
        self.lbl_fsel.pack(fill="x")
        row = ttk.Frame(card, style="Row.TFrame")
        row.pack(fill="x", pady=(8, 2))
        ttk.Label(row, text="Show as", style="Card.TLabel", width=14).pack(side="left")
        self.ent_falias = ttk.Entry(row, width=24)
        self.ent_falias.pack(side="left")
        ttk.Label(row, text="  (empty = Discord name)", style="CardMuted.TLabel").pack(side="left")
        row = ttk.Frame(card, style="Row.TFrame")
        row.pack(fill="x", pady=2)
        ttk.Label(row, text="Speaks", style="Card.TLabel", width=14).pack(side="left")
        self.cb_flang = ttk.Combobox(row, values=[L.label(c) for c in L.CHOICES], state="readonly", width=22)
        self.cb_flang.pack(side="left")
        ttk.Label(row, text="  (setting it makes their subtitles faster)", style="CardMuted.TLabel").pack(side="left")
        row = ttk.Frame(card, style="Row.TFrame")
        row.pack(fill="x", pady=(6, 2))
        ttk.Label(row, text="Color", style="Card.TLabel", width=14).pack(side="left")
        self._fcolor = PALETTE[0]
        for color in PALETTE:
            sw = tk.Label(row, bg=color, width=2, height=1, cursor="hand2", relief="flat")
            sw.pack(side="left", padx=2)
            sw.bind("<Button-1>", lambda e, c=color: self._pick_color(c))
        ttk.Button(row, text="More...", command=self._custom_color).pack(side="left", padx=8)
        self.lbl_fpreview = tk.Label(card, text="", bg="#0b0c0f", font=("Segoe UI", 13, "bold"), anchor="w", padx=10, pady=6)
        self.lbl_fpreview.pack(fill="x", pady=(6, 2))
        self.var_fhidden = tk.BooleanVar()
        ttk.Checkbutton(card, text="Hide this friend's subtitles (for example a music bot). Saves your GPU too.",
                        variable=self.var_fhidden, style="Card.TCheckbutton",
                        command=self._update_preview).pack(anchor="w", pady=(4, 0))
        row = ttk.Frame(card, style="Row.TFrame")
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Apply", style="Accent.TButton", command=self._apply_friend).pack(side="left")
        ttk.Button(row, text="Forget this friend", command=self._forget_friend).pack(side="left", padx=8)
        ttk.Button(p, text="Forget all friends", command=self._forget_all).pack(anchor="w", pady=(10, 0))
        self.ent_falias.bind("<KeyRelease>", lambda e: self._update_preview())
        self._refresh_friends()
        self.root.after(2000, self._poll_friends)

    def _refresh_friends(self, keep_selection: bool = True):
        sel = self._selected_uid if keep_selection else None
        self.ftree.delete(*self.ftree.get_children())
        in_call = set(getattr(getattr(self.live, "engine", None), "members", {}) or {}) if self.live else set()
        friends = self.profiles.all()
        for uid, f in friends:
            tag = "c" + f["color"][1:]
            self.ftree.tag_configure(tag, foreground=f["color"])
            shown = (f["alias"] or f["name"]) + ("   ● in call" if uid in in_call else "")
            self.ftree.insert("", "end", iid=uid, tags=(tag,), values=(
                shown, f["name"], L.label(f["language"]), "Hidden" if f["hidden"] else "Shown"))
        self._friends_seen = [(u, f["name"], f["alias"], f["color"], f["language"], f["hidden"]) for u, f in friends]
        if friends:
            self.lbl_nofriends.pack_forget()
        else:
            self.lbl_nofriends.pack(anchor="w", before=self.ftree.master)
        if sel and self.ftree.exists(sel):
            self.ftree.selection_set(sel)

    def _poll_friends(self):
        """New friends joining the call show up while the window is open."""
        try:
            if not self.root.winfo_exists():
                return
            now = [(u, f["name"], f["alias"], f["color"], f["language"], f["hidden"]) for u, f in self.profiles.all()]
            if now != self._friends_seen:
                self._refresh_friends()
        except Exception:
            pass
        self.root.after(2000, self._poll_friends)

    def _friend_selected(self):
        sel = self.ftree.selection()
        if not sel:
            return
        uid = sel[0]
        if uid == self._selected_uid:
            return  # same friend re-selected by a list refresh: keep unsaved edits in the form
        f = self.profiles.get(uid)
        if not f:
            return
        self._selected_uid = uid
        self.lbl_fsel.configure(text=f"{f['name']}   (Discord ID {uid})", fg=FG)
        _set_entry(self.ent_falias, f["alias"])
        self.cb_flang.set(L.label(f["language"]))
        self._fcolor = f["color"]
        self.var_fhidden.set(f["hidden"])
        self._update_preview()

    def _pick_color(self, color: str):
        self._fcolor = color
        self._update_preview()

    def _custom_color(self):
        from tkinter import colorchooser

        res = colorchooser.askcolor(color=self._fcolor, parent=self.root, title="Friend color")
        if res and res[1]:
            self._fcolor = res[1].upper()
            self._update_preview()

    def _update_preview(self):
        if not self._selected_uid:
            return
        f = self.profiles.get(self._selected_uid) or {}
        name = self.ent_falias.get().strip() or f.get("name", "")
        hidden = self.var_fhidden.get()
        self.lbl_fpreview.configure(text=f"{name}   Where are you? I'm behind you!" if not hidden else f"{name}: subtitles hidden",
                                    fg=self._fcolor if not hidden else MUTED)

    def _apply_friend(self):
        if not self._selected_uid:
            self._set_status("Select a friend in the list first.", WAIT)
            return
        self.profiles.update(self._selected_uid, alias=self.ent_falias.get().strip(),
                             language=L.code_from_label(self.cb_flang.get()), color=self._fcolor,
                             hidden=self.var_fhidden.get())
        self._refresh_friends()
        self._set_status("Friend saved. Applies to the next subtitle.", OK)

    def _forget_friend(self):
        if not self._selected_uid:
            return
        f = self.profiles.get(self._selected_uid) or {}
        if messagebox.askyesno("QuickTalk", f"Forget {f.get('alias') or f.get('name', 'this friend')}?\n"
                               "Their color and settings are removed.", parent=self.root):
            self.profiles.remove(self._selected_uid)
            self._selected_uid = None
            self.lbl_fsel.configure(text="Select a friend above", fg=MUTED)
            self.lbl_fpreview.configure(text="")
            self._refresh_friends(keep_selection=False)

    def _forget_all(self):
        if messagebox.askyesno("QuickTalk", "Forget all friends and their colors and settings?", parent=self.root):
            self.profiles.clear()
            self._selected_uid = None
            self.lbl_fsel.configure(text="Select a friend above", fg=MUTED)
            self.lbl_fpreview.configure(text="")
            self._refresh_friends(keep_selection=False)
            self._set_status("All friends forgotten.", OK)

    def _remember_changed(self):
        self.profiles.remember = self.var_remember.get()
        self._set_status("Click Save to keep this choice.", WAIT)

    # ------------------------------------------------------------ Advanced
    # ------------------------------------------------------------ Profiles
    def _build_profiles(self, p):
        from .game_profiles import GameProfiles
        from .profiles import profiles_path

        self.gprofiles = self.live.game_profiles if self.live else GameProfiles(
            profiles_path(self.config_path).parent / "game_profiles.json")
        ttk.Label(p, text="Profiles", style="Big.TLabel").pack(anchor="w", pady=(0, 2))
        ttk.Label(p, style="Muted.TLabel", wraplength=690, justify="left", text=(
            "A profile is your setup for one game: where the subtitles are, their sizes and colors, each friend's "
            "color, the languages, the quality, words to recognise and word fixes. Load one by hand (here or in "
            "the tray menu), or add the game below and QuickTalk loads it by itself when that game is in front, "
            "and goes back to your previous profile when the game closes.")).pack(anchor="w")

        body = ttk.Frame(p)
        body.pack(fill="x", pady=(10, 0))
        left = ttk.Frame(body)
        left.pack(side="left", fill="y")
        self.lst_profiles = tk.Listbox(left, height=9, width=30, activestyle="none", exportselection=False,
                                       bg="#2b2b2b", fg=FG, selectbackground=ACCENT, selectforeground="#ffffff",
                                       highlightthickness=0, relief="flat", font=("Segoe UI", 11))
        self.lst_profiles.pack(fill="y")
        self.lst_profiles.bind("<<ListboxSelect>>", lambda e: self._profile_selected())
        self.lst_profiles.bind("<Double-Button-1>", lambda e: self._profile_load())

        right = ttk.Frame(body, padding=(14, 0, 0, 0))
        right.pack(side="left", fill="both", expand=True)
        for text, cmd, style in (
            ("New from my current settings", self._profile_new, "Accent.TButton"),
            ("Load", self._profile_load, "TButton"),
            ("Save my current settings into it", self._profile_update, "TButton"),
            ("Rename", self._profile_rename, "TButton"),
            ("Duplicate", self._profile_duplicate, "TButton"),
            ("Delete", self._profile_delete, "TButton"),
            ("Export to a file...", self._profile_export, "TButton"),
            ("Import from a file...", self._profile_import, "TButton"),
        ):
            ttk.Button(right, text=text, style=style, command=cmd).pack(fill="x", pady=2)

        ttk.Label(p, text="Load it by itself for these games", style="H.TLabel").pack(anchor="w", pady=(14, 2))
        games_row = ttk.Frame(p)
        games_row.pack(fill="x")
        self.ent_pgames = ttk.Entry(games_row)
        self.ent_pgames.pack(side="left", fill="x", expand=True)
        ttk.Button(games_row, text="Save games", command=self._profile_games).pack(side="left", padx=(6, 0))
        self.btn_lastgame = ttk.Button(games_row, text="Add the game I just played", command=self._profile_add_last)
        self.btn_lastgame.pack(side="left", padx=(6, 0))
        ttk.Label(p, style="Muted.TLabel", wraplength=690, justify="left", text=(
            "Program names, comma separated, for example Wardogs.exe. Easiest: start the game, come back "
            "here and click \"Add the game I just played\".")).pack(anchor="w", pady=(2, 0))
        self.lbl_pinfo = ttk.Label(p, text="", style="Muted.TLabel", wraplength=690, justify="left")
        self.lbl_pinfo.pack(anchor="w", pady=(10, 0))
        self.drop_zone = tk.Label(p, text="Drop profile files (.json) here to add them as new profiles",
                                  bg="#232323", fg=MUTED, font=("Segoe UI", 10), pady=16, relief="flat",
                                  highlightthickness=1, highlightbackground="#3a3a3a")
        self.drop_zone.pack(fill="x", pady=(14, 0))
        self._enable_drop([self.drop_zone, self.lst_profiles, self.tabs["profiles"][0]])
        self._profiles_refresh()

    def _enable_drop(self, widgets):
        """Drag and drop of exported profile files. Each one becomes a new profile, existing
        ones are never overwritten (a name that's taken gets "(2)")."""
        try:
            from tkinterdnd2 import DND_FILES, TkinterDnD

            TkinterDnD._require(self.root._root())
            for w in widgets:
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", self._on_drop)
                w.dnd_bind("<<DropEnter>>", lambda e: (self.drop_zone.configure(fg=FG, highlightbackground=ACCENT), e.action)[1])
                w.dnd_bind("<<DropLeave>>", lambda e: (self.drop_zone.configure(fg=MUTED, highlightbackground="#3a3a3a"), e.action)[1])
        except Exception as exc:  # drag and drop isn't available: the Import button still is
            log.info("drag and drop unavailable: %s", exc)
            self.drop_zone.configure(text="Use \"Import from a file...\" to add profile files")

    def _on_drop(self, event):
        self.drop_zone.configure(fg=MUTED, highlightbackground="#3a3a3a")
        try:
            paths = self.root.tk.splitlist(event.data)
        except Exception:
            paths = [event.data]
        self.import_profile_files(paths)
        return getattr(event, "action", "copy")

    def import_profile_files(self, paths) -> list[str]:
        added, problems = [], []
        for path in paths[:20]:
            if not str(path).lower().endswith(".json"):
                problems.append(f"{Path(path).name}: not a profile file")
                continue
            try:
                added.append(self.gprofiles.import_file(path, self.profiles))
            except Exception as exc:
                problems.append(f"{Path(path).name}: {exc}")
        if added:
            self._profiles_refresh(select=added[-1])
        if added and not problems:
            self._set_status(f"Added {', '.join(added)} as new profile{'s' if len(added) > 1 else ''}. Click Load to use it.", OK)
        elif problems:
            self._set_status(("Added " + ", ".join(added) + ". " if added else "") + "Not added: " + "; ".join(problems), BAD)
        return added

    def _profile_current(self) -> str | None:
        sel = self.lst_profiles.curselection()
        if not sel:
            return None
        return self.lst_profiles.get(sel[0]).replace("  (active)", "")

    def _profiles_refresh(self, select: str | None = None):
        if self.live and getattr(self.live, "tray", None):
            self.live.tray.refresh()  # the tray's Profile menu lists them too
        select = select or self._profile_current() or self.gprofiles.active
        self.lst_profiles.delete(0, "end")
        names = self.gprofiles.names()
        for n in names:
            self.lst_profiles.insert("end", n + ("  (active)" if n == self.gprofiles.active else ""))
        if select in names:
            i = names.index(select)
            self.lst_profiles.selection_set(i)
            self.lst_profiles.see(i)
        self._profile_selected()

    def _profile_selected(self):
        name = self._profile_current()
        p = self.gprofiles.get(name) if name else None
        _set_entry(self.ent_pgames, ", ".join(p["games"]) if p else "")
        last = getattr(getattr(self.live, "autoswitch", None), "last_game", None) if self.live else None
        self.btn_lastgame.configure(text=f"Add {last}" if last else "Add the game I just played")
        if not self.gprofiles.names():
            self.lbl_pinfo.configure(text="No profiles yet. Set things up the way you like them for a game, "
                                          "then click \"New from my current settings\".")
        elif p:
            s = p["settings"]
            o, lang = s.get("overlay", {}), s.get("languages", {})
            self.lbl_pinfo.configure(text=(
                f"{name}: subtitles {POSITIONS.get(o.get('position', 'bottom'), '').lower()}, size "
                f"{o.get('text_size', '?')}, {len(p['friend_colors'])} friend colors, "
                f"{len(s.get('fixes', {}))} word fix{'es' if len(s.get('fixes', {})) != 1 else ''}, friends speak {', '.join(lang.get('friends', [])) or '?'}."))
        else:
            self.lbl_pinfo.configure(text="Pick a profile on the left.")

    def _need_profile(self) -> str | None:
        name = self._profile_current()
        if not name:
            self._set_status("Pick a profile on the left first.", BAD)
        return name

    def _profile_new(self):
        from tkinter import simpledialog

        if not self.save(quiet=True):
            return
        name = simpledialog.askstring("New profile", "Name (for example the game):", parent=self.root)
        if not name:
            return
        try:
            name = self.gprofiles.create(name, self.cfg, self.profiles)
        except ValueError as exc:
            self._set_status(str(exc), BAD)
            return
        self.gprofiles.active = name
        self.gprofiles.save()
        self._profiles_refresh(select=name)
        self._set_status(f"Profile '{name}' made from your current settings.", OK)

    def _profile_load(self):
        name = self._need_profile()
        if not name:
            return
        if self.live:
            self.live.load_profile(name, "loaded in Settings")
        else:
            try:
                self.gprofiles.apply(name, self.config_path, self.profiles)
            except Exception as exc:
                self._set_status(f"Couldn't load it: {exc}", BAD)
                return
            self.reload_from_disk()
        self._profiles_refresh(select=name)
        self._set_status(f"Profile '{name}' loaded.", OK)

    def _profile_update(self):
        name = self._need_profile()
        if not name or not self.save(quiet=True):
            return
        if not messagebox.askyesno("Profiles", f"Replace what '{name}' keeps with your current settings?",
                                   parent=self.root):
            return
        self.gprofiles.update(name, self.cfg, self.profiles)
        self._profiles_refresh(select=name)
        self._set_status(f"Saved your current settings into '{name}'.", OK)

    def _profile_rename(self):
        from tkinter import simpledialog

        name = self._need_profile()
        if not name:
            return
        new = simpledialog.askstring("Rename profile", "New name:", initialvalue=name, parent=self.root)
        if not new or new == name:
            return
        try:
            new = self.gprofiles.rename(name, new)
        except ValueError as exc:
            self._set_status(str(exc), BAD)
            return
        self._profiles_refresh(select=new)
        if self.live and self.live.tray:
            self.live.tray.refresh()

    def _profile_duplicate(self):
        name = self._need_profile()
        if name:
            self._profiles_refresh(select=self.gprofiles.duplicate(name))

    def _profile_delete(self):
        name = self._need_profile()
        if name and messagebox.askyesno("Profiles", f"Delete the profile '{name}'? Your current settings stay as they are.",
                                        parent=self.root):
            self.gprofiles.delete(name)
            self._profiles_refresh()

    def _profile_games(self):
        name = self._need_profile()
        if not name:
            return
        games = self.gprofiles.set_games(name, self.ent_pgames.get().split(","))
        _set_entry(self.ent_pgames, ", ".join(games))
        self._set_status(f"'{name}' loads by itself for: {', '.join(games)}." if games
                         else f"'{name}' isn't tied to a game now.", OK)

    def _profile_add_last(self):
        name = self._need_profile()
        last = getattr(getattr(self.live, "autoswitch", None), "last_game", None) if self.live else None
        if not name:
            return
        if not last:
            self._set_status("No game seen yet: start the game, play a moment, then come back here.", BAD)
            return
        current = [g.strip() for g in self.ent_pgames.get().split(",") if g.strip()]
        _set_entry(self.ent_pgames, ", ".join(current + [last]))
        self._profile_games()

    def _profile_export(self):
        from tkinter import filedialog

        name = self._need_profile()
        if not name:
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Export profile", defaultextension=".json",
                                            initialfile=f"QuickTalk profile - {name}.json",
                                            filetypes=[("QuickTalk profile", "*.json")])
        if path:
            self.gprofiles.export(name, path, self.profiles)
            self._set_status(f"Exported '{name}'. The file has no Discord IDs or logins, safe to share.", OK)

    def _profile_import(self):
        from tkinter import filedialog

        paths = filedialog.askopenfilenames(parent=self.root, title="Import profiles",
                                            filetypes=[("QuickTalk profile", "*.json")])
        if paths:
            self.import_profile_files(list(paths))

    def reload_from_disk(self):
        """config.toml changed outside this window (a profile was loaded): show what's there now."""
        self.cfg, _ = load_config_safe(self.config_path)
        self._load_into_form(self.cfg)
        try:
            self._refresh_friends()
        except Exception:
            pass
        if hasattr(self, "lst_profiles"):
            self._profiles_refresh()

    def _sample(self):
        if not self.save(quiet=True):
            return
        if self.live:
            self.live.ui.put({"type": "sample"})
            self._set_status("Test subtitles are on your screen for a few seconds.", OK)
        else:
            self._set_status("Start QuickTalk to see test subtitles.", MUTED)

    def _build_advanced(self, p):
        ttk.Label(p, text="Translation", style="H.TLabel").pack(anchor="w", pady=(0, 6))
        self.cb_engine = self._row(p, "Translator", lambda f: ttk.Combobox(f, values=list(ENGINES.values()), state="readonly"))
        self.var_orig = tk.BooleanVar()
        ttk.Checkbutton(p, text="Also show their own words (a bit slower, nice for learning)", variable=self.var_orig).pack(anchor="w")
        self.ent_vocab = self._row(p, "Words to recognise", lambda f: ttk.Entry(f),
                                   "Names, maps, game words, comma separated. Helps spell them right.")
        self.cb_preview = self._row(p, "Grey text while they talk", lambda f: ttk.Combobox(f, values=["off", "on", "auto"], state="readonly"),
                                    "off = only finished sentences: no changing text, less GPU work, final text comes sooner.")
        self.ent_deepl = self._row(p, "DeepL API key", lambda f: ttk.Entry(f, show="•"))
        self.ent_ollama = self._row(p, "Ollama model", lambda f: ttk.Entry(f))

        ttk.Label(p, text="Word fixes", style="H.TLabel").pack(anchor="w", pady=(14, 2))
        ttk.Label(p, text='Words it keeps getting wrong, one per line:  wrong = right   (for example  change water = switch sides)',
                  style="Muted.TLabel", wraplength=680).pack(anchor="w")
        self.txt_fixes = tk.Text(p, height=4, bg="#2b2b2b", fg=FG, insertbackground=FG, relief="flat",
                                 font=("Segoe UI", 10), padx=8, pady=6, highlightthickness=0)
        self.txt_fixes.pack(fill="x", pady=(4, 0))

        ttk.Label(p, text="Talk-back: say something in their language", style="H.TLabel").pack(anchor="w", pady=(14, 2))
        ttk.Label(p, style="Muted.TLabel", wraplength=680, justify="left", text=(
            "Press the hotkey and say something in your language. QuickTalk mutes you in Discord (only mute, "
            "never deafen), listens to your microphone until you stop, then shows the sentence in your friends' "
            "language plus a plain-letter version to read out (Ich heiße Lefteris / Ich heisse Lefteris), and "
            "unmutes you so you can say it. Turning it on makes Discord ask once to allow muting.")).pack(anchor="w")
        self.var_tb = tk.BooleanVar()
        ttk.Checkbutton(p, text="Use talk-back", variable=self.var_tb).pack(anchor="w", pady=(4, 0))
        lang_all = [L.label(c) for c in L.CHOICES]
        self.ent_tb_key = self._row(p, "Talk-back hotkey", lambda f: ttk.Entry(f))
        self.cb_tb_my = self._row(p, "I speak", lambda f: ttk.Combobox(f, values=lang_all, state="readonly"))
        self.cb_tb_to = self._row(p, "Translate it into", lambda f: ttk.Combobox(
            f, values=[THEIR_LANGUAGE] + [L.label(c) for c in L.CHOICES if c != "auto"], state="readonly"))
        self.sp_tb_secs = self._row(p, "Show the line for (seconds)", lambda f: ttk.Spinbox(f, from_=3, to=120, width=6))
        self.var_tb_mute = tk.BooleanVar()
        ttk.Checkbutton(p, text="Mute me in Discord while I record", variable=self.var_tb_mute).pack(anchor="w")

        ttk.Label(p, text="Gaming", style="H.TLabel").pack(anchor="w", pady=(14, 6))
        self.var_lowprio = tk.BooleanVar()
        ttk.Checkbutton(p, text="Let my game go first (QuickTalk runs at lower priority)", variable=self.var_lowprio).pack(anchor="w")
        self.var_gamemode = tk.BooleanVar()
        ttk.Checkbutton(p, text="Game mode: use 'Quality while gaming' while a game is in front (Accurate = no change)",
                        variable=self.var_gamemode).pack(anchor="w")
        self.cb_gamequality = self._row(p, "Quality while gaming", lambda f: ttk.Combobox(
            f, values=[QUALITY[k] for k in ("fast", "balanced", "accurate", "max")], state="readonly"))
        self.ent_games = self._row(p, "Windowed games", lambda f: ttk.Entry(f),
                                   "Fullscreen and borderless games are found by themselves. Windowed ones: "
                                   "their .exe names, comma separated (for example League of Legends.exe).")
        self.var_short = tk.BooleanVar()
        ttk.Checkbutton(p, text="Short listening window: about 10 s of audio per sentence instead of 30 s "
                                "(3 to 4x less work, unsure sentences are redone with 30 s)",
                        variable=self.var_short).pack(anchor="w")
        self.var_park = tk.BooleanVar()
        ttk.Checkbutton(p, text="Free GPU memory when nobody talks, I'm not in a voice channel, or translating is paused",
                        variable=self.var_park).pack(anchor="w")

        ttk.Label(p, text="Audio", style="H.TLabel").pack(anchor="w", pady=(14, 6))
        self.var_source = tk.StringVar()
        ttk.Radiobutton(p, text="Only Discord (recommended, game sounds never become subtitles)", value="discord",
                        variable=self.var_source).pack(anchor="w")
        ttk.Radiobutton(p, text="Everything I hear (for other voice apps)", value="system", variable=self.var_source).pack(anchor="w")

        ttk.Label(p, text="Subtitle look", style="H.TLabel").pack(anchor="w", pady=(14, 6))
        self.sp_orig = self._row(p, "Their-words line size", lambda f: ttk.Spinbox(f, from_=10, to=72, width=6))
        self.sp_lines = self._row(p, "Lines on screen", lambda f: ttk.Spinbox(f, from_=1, to=8, width=6))
        self.sp_secs = self._row(p, "Seconds before a line fades", lambda f: ttk.Spinbox(f, from_=0, to=30, width=6),
                                 "0 = automatic: short lines go after about 3 seconds, long ones stay long enough to read.")
        self.sp_outline = self._row(p, "Outline thickness", lambda f: ttk.Spinbox(f, from_=0, to=4, width=6))
        self.var_status = tk.BooleanVar()
        self.var_bg = tk.BooleanVar()
        self.var_follow = tk.BooleanVar()
        ttk.Checkbutton(p, text="Show short notices (ready, problems)", variable=self.var_status).pack(anchor="w")
        ttk.Checkbutton(p, text="Dark box behind subtitles", variable=self.var_bg).pack(anchor="w")
        ttk.Checkbutton(p, text="Follow the monitor my game is on", variable=self.var_follow).pack(anchor="w")

        ttk.Label(p, text="Hotkeys", style="H.TLabel").pack(anchor="w", pady=(14, 6))
        self.ent_hotkeys = {}
        for key, label in HOTKEYS:
            self.ent_hotkeys[key] = self._row(p, label, lambda f: ttk.Entry(f, width=24))

        ttk.Label(p, text="Second screen or phone", style="H.TLabel").pack(anchor="w", pady=(14, 6))
        self.var_web = tk.BooleanVar()
        self.var_lan = tk.BooleanVar()
        ttk.Checkbutton(p, text="Also show subtitles in a browser page (for games in exclusive fullscreen)",
                        variable=self.var_web).pack(anchor="w")
        ttk.Checkbutton(p, text="Allow my phone/tablet on the same Wi-Fi (protected with a random key)",
                        variable=self.var_lan).pack(anchor="w")
        self.sp_port = self._row(p, "Port", lambda f: ttk.Spinbox(f, from_=1024, to=65000, width=8))
        url_row = ttk.Frame(p)
        url_row.pack(fill="x", pady=4)
        self.lbl_url = ttk.Label(url_row, text="", style="Muted.TLabel")
        self.lbl_url.pack(side="left")
        ttk.Button(url_row, text="Open page", command=self._open_web).pack(side="right")

        ttk.Label(p, text="Support QuickTalk", style="H.TLabel").pack(anchor="w", pady=(18, 2))
        ttk.Label(p, style="Muted.TLabel", wraplength=680, justify="left", text=(
            "QuickTalk is free and open source, and it stays that way: no ads, no account, no paid features. "
            "If it makes your game nights better, a sponsorship on GitHub helps keep it going.")).pack(anchor="w")
        ttk.Button(p, text="Sponsor on GitHub ♥", command=lambda: webbrowser.open(SPONSOR_URL)).pack(anchor="w", pady=(6, 0))

        ttk.Label(p, text="Updates", style="H.TLabel").pack(anchor="w", pady=(18, 4))
        from . import autostart

        self.var_autostart = tk.BooleanVar(value=autostart.is_enabled())
        cb = ttk.Checkbutton(p, text="Start QuickTalk when I log in to Windows" +
                             ("" if autostart.available() else " (only in QuickTalk.exe)"),
                             variable=self.var_autostart, command=self._toggle_autostart)
        cb.pack(anchor="w")
        if not autostart.available():
            cb.state(["disabled"])
        self.var_updates = tk.BooleanVar()
        ttk.Checkbutton(p, text="Check GitHub once a day for a new version (it asks before installing anything)",
                        variable=self.var_updates).pack(anchor="w")
        up_row = ttk.Frame(p)
        up_row.pack(fill="x", pady=(6, 0))
        from . import __version__

        self.lbl_update = ttk.Label(up_row, text=f"This is version {__version__}.", style="Muted.TLabel",
                                    wraplength=480, justify="left")
        self.lbl_update.pack(side="left", fill="x", expand=True)
        self.btn_update = ttk.Button(up_row, text="Check now", command=self._update_check)
        self.btn_update.pack(side="right")
        self.update_bar = ttk.Progressbar(p, maximum=1000)
        self._update_info = getattr(self.live, "update_info", None) if self.live else None
        if self._update_info:
            self._show_update(self._update_info)

        ttk.Label(p, text="Remove QuickTalk", style="H.TLabel").pack(anchor="w", pady=(18, 4))
        ttk.Label(p, style="Muted.TLabel", wraplength=680, justify="left", text=(
            "Cancels the Discord login, removes the tray entry and any firewall rule, then deletes the "
            "QuickTalk folder. It shows the list first and asks once.")).pack(anchor="w")
        ttk.Button(p, text="Uninstall QuickTalk...", command=self._uninstall).pack(anchor="w", pady=(6, 0))

    def _open_web(self):
        url = self.live.web_url() if self.live else None
        if url:
            webbrowser.open(url)
        else:
            self._set_status("Turn the browser page on and Save first.", WAIT)

    # ------------------------------------------------------------ form <-> config
    def _load_into_form(self, c):
        friends = [x for x in c.languages.friends if x]
        first = friends[0] if friends else "auto"
        self.cb_lang1.set(L.label(first))
        self.cb_lang2.set(L.label(friends[1]) if len(friends) > 1 and friends[1] != "auto" else NONE)
        self.cb_target.set(L.label(c.languages.translate_to))
        o = c.overlay
        _set_spin(self.sp_text, o.text_size)
        _set_spin(self.sp_name, o.name_size)
        self.cb_pos.set(POSITIONS.get(o.position, POSITIONS["bottom"]))
        self.var_names.set(c.discord.names)
        self.cb_quality.set(QUALITY.get(c.accuracy.preset, QUALITY["auto"]))
        self.cb_processing.set(PROCESSING.get(c.accuracy.get("processing", "auto"), PROCESSING["auto"]))
        self.var_short.set(bool(c.accuracy.get("short_window", True)))

        _set_entry(self.ent_cid, c.discord.client_id)
        self._check_cid()
        self.ent_secret.delete(0, "end")
        self._show_secret_state()

        self.cb_engine.set(ENGINES.get(c.languages.engine, ENGINES["auto"]))
        self.var_orig.set(c.languages.show_original)
        _set_entry(self.ent_vocab, c.languages.vocabulary)
        self.cb_preview.set(c.accuracy.live_preview)
        _set_entry(self.ent_deepl, c.deepl.api_key)
        _set_entry(self.ent_ollama, c.ollama.model)
        self.var_source.set(c.audio.source)
        self.var_remember.set(c.app.remember_friends)
        self.var_lowprio.set(c.app.low_priority)
        g = c.gaming
        self.var_gamemode.set(g.auto_game_mode)
        self.cb_gamequality.set(QUALITY.get(g.game_quality, QUALITY["accurate"]))
        _set_entry(self.ent_games, ", ".join(g.game_processes))
        self.var_park.set(g.park_when_idle)
        tb = c.talkback
        self.var_tb.set(bool(tb.enabled))
        _set_entry(self.ent_tb_key, tb.hotkey)
        self.cb_tb_my.set(L.label(tb.my_language or "auto"))
        self.cb_tb_to.set(THEIR_LANGUAGE if tb.to_language in ("", "auto") else L.label(tb.to_language))
        _set_spin(self.sp_tb_secs, tb.show_seconds)
        self.var_tb_mute.set(bool(tb.mute_discord))
        self.var_updates.set(bool(c.app.get("check_updates", True)))
        self.txt_fixes.delete("1.0", "end")
        self.txt_fixes.insert("1.0", "\n".join(f"{k} = {v}" for k, v in dict(c.fixes).items()))
        self.cb_colormode.set(COLOR_MODES[bool(c.overlay.get("color_text", True))])
        _set_spin(self.sp_orig, o.original_size)
        _set_spin(self.sp_lines, o.max_lines)
        _set_spin(self.sp_secs, o.seconds_visible)
        _set_spin(self.sp_outline, o.outline)
        self.var_status.set(o.show_status)
        self.var_bg.set(o.background)
        self.var_follow.set(o.follow_game_monitor)
        for key, entry in self.ent_hotkeys.items():
            _set_entry(entry, c.hotkeys[key])
        self.var_web.set(c.web.enabled)
        self.var_lan.set(c.web.lan)
        _set_spin(self.sp_port, c.web.port)
        url = self.live.web_url() if self.live else None
        self.lbl_url.configure(text=url or "")

    def _collect(self) -> dict:
        d = copy.deepcopy(_plain(self.cfg))
        first = L.code_from_label(self.cb_lang1.get()) or "auto"
        second = self.cb_lang2.get()
        friends = [first]
        if first != "auto" and second and second != NONE:
            code2 = L.code_from_label(second)
            if code2 != first:
                friends.append(code2)
        target = L.code_from_label(self.cb_target.get())
        engine = next((k for k, v in ENGINES.items() if v == self.cb_engine.get()), "auto")
        if engine == "whisper" and target != "en":
            engine = "auto"  # Whisper only translates into English: pick the right one quietly
        d["languages"].update(friends=friends, translate_to=target, engine=engine,
                              show_original=self.var_orig.get(), vocabulary=self.ent_vocab.get().strip())
        d["accuracy"]["processing"] = next((k for k, v in PROCESSING.items() if v == self.cb_processing.get()), "auto")
        d["accuracy"]["short_window"] = self.var_short.get()
        d["accuracy"].update(preset=next((k for k, v in QUALITY.items() if v == self.cb_quality.get()), "auto"),
                             live_preview=self.cb_preview.get())
        d["deepl"]["api_key"] = self.ent_deepl.get().strip()
        d["ollama"]["model"] = self.ent_ollama.get().strip() or DEFAULTS["ollama"]["model"]
        d["audio"]["source"] = self.var_source.get()
        d["discord"].update(names=self.var_names.get(), client_id=self.ent_cid.get().strip(), client_secret="")
        d["app"]["remember_friends"] = self.var_remember.get()
        d["app"]["low_priority"] = self.var_lowprio.get()
        d["app"]["check_updates"] = self.var_updates.get()
        d["gaming"].update(
            auto_game_mode=self.var_gamemode.get(), park_when_idle=self.var_park.get(),
            game_quality=next((k for k, v in QUALITY.items() if v == self.cb_gamequality.get() and k != "auto"), "accurate"),
            game_processes=[x.strip() for x in self.ent_games.get().split(",") if x.strip()][:30],
        )
        d["fixes"] = parse_fixes(self.txt_fixes.get("1.0", "end"))
        to = self.cb_tb_to.get()
        d["talkback"].update(
            enabled=self.var_tb.get(), hotkey=self.ent_tb_key.get().strip().lower() or "ctrl+alt+t",
            my_language=L.code_from_label(self.cb_tb_my.get()) or "en",
            to_language="auto" if to == THEIR_LANGUAGE else (L.code_from_label(to) or "auto"),
            show_seconds=_int(self.sp_tb_secs, 15, 3, 120), mute_discord=self.var_tb_mute.get(),
        )
        d["overlay"].update(
            text_size=_int(self.sp_text, 24, 10, 72), name_size=_int(self.sp_name, 22, 10, 72),
            original_size=_int(self.sp_orig, 15, 10, 72),
            position=next((k for k, v in POSITIONS.items() if v == self.cb_pos.get()), "bottom"),
            max_lines=_int(self.sp_lines, 3, 1, 8), seconds_visible=_int(self.sp_secs, 0, 0, 30),
            outline=_int(self.sp_outline, 2, 0, 4), show_names=True, show_status=self.var_status.get(),
            background=self.var_bg.get(), follow_game_monitor=self.var_follow.get(),
            color_text=self.cb_colormode.get() == COLOR_MODES[True],
        )
        d["hotkeys"] = {k: (e.get().strip().lower() or DEFAULTS["hotkeys"][k]) for k, e in self.ent_hotkeys.items()}
        d["web"].update(enabled=self.var_web.get(), lan=self.var_lan.get(), port=_int(self.sp_port, 8765, 1024, 65000))
        d["app"]["welcome_shown"] = True
        return d

    def save(self, quiet: bool = False) -> bool:
        cid = self.ent_cid.get().strip()
        if cid and not self._check_cid():
            self.select_tab("discord")
            self._set_status("Step 2: the Client ID should be a long number. Copy it from OAuth2 > Client ID.", BAD)
            return False
        try:
            secret = self.ent_secret.get().strip()
            if secret:
                set_client_secret(secret)  # encrypted, never in config.toml
            save_config(self._collect(), self.config_path)
            self.cfg, _ = load_config_safe(self.config_path)
        except Exception as exc:
            messagebox.showerror("QuickTalk", f"Could not save settings:\n{exc}", parent=self.root)
            return False
        self.ent_secret.delete(0, "end")
        self._show_secret_state()
        if self.live:
            self.live.reload_now()
        if not quiet:
            self._set_status("Saved." + (" Changes are applied now." if self.live else
                                         " Start QuickTalk to use them."), OK)
        return True

    # ------------------------------------------------------------ Discord actions
    def connect(self):
        cid = self.ent_cid.get().strip()
        if not cid:
            self._set_live("Step 2 is missing: paste the Client ID.", BAD)
            return
        if not self._check_cid():
            self._set_live("Step 2: that isn't a Client ID. It is a long number under OAuth2 > Client information.", BAD)
            return
        if not self.ent_secret.get().strip() and not has_client_secret(self.cfg):
            self._set_live("Step 3 is missing: paste the Client Secret.", BAD)
            return
        self.var_names.set(True)
        if not self.save(quiet=True):
            return
        if not self.live:
            self._set_live("Saved. Start QuickTalk now: it connects and Discord asks you to Authorize once.", OK)
            return
        self.live.connect_discord()
        self._set_live("Connecting... look for the Discord window and click Authorize.", WAIT)

    def forget_login(self):
        if self.live:
            self.live.logout_discord()  # stop first, so nothing asks to log in again
        msg = forget_discord(self.cfg, TokenStore())
        self._set_live(f"Logged out. {msg} Click Connect to log in again.", MUTED)

    def _poll_live(self):
        if not self.root.winfo_exists():
            return
        try:
            state, text = self.live.discord_state()
            color = {"ok": OK, "problem": BAD, "setup": MUTED, "off": MUTED}.get(state, WAIT)
            icon = {"ok": "✓ ", "problem": "✗ "}.get(state, "")
            self._set_live(icon + text, color)
        except Exception:
            pass
        try:
            self.lbl_speed.configure(text=self.live.speed_text())
        except Exception:
            pass
        try:
            self._refresh_call()
        except Exception:
            pass
        self.root.after(700, self._poll_live)

    def _set_live(self, text, color=MUTED):
        self.lbl_live.configure(text=text, fg=color)

    def _set_status(self, text, color=MUTED):
        self.lbl_status.configure(text=text, fg=color)

    # ------------------------------------------------------------ window
    def close(self):
        try:
            self.root.destroy()
        finally:
            if self.on_close:
                self.on_close()

    def run(self):
        self.root.mainloop()


def scrollable(parent):
    """A frame that scrolls with the mouse wheel when its content is taller than the window."""
    outer = ttk.Frame(parent)
    canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
    bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
    inner = ttk.Frame(canvas, padding=14)
    win = canvas.create_window((0, 0), window=inner, anchor="nw")
    inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    # Resizing: re-laying out a whole page (dozens of themed widgets) on every pixel of a drag
    # is what made the window freeze. So the page follows the new width once the drag pauses
    # (120 ms), and pages you can't see follow only when you open them.
    state = {"applied": None, "want": None, "job": None, "visible": lambda: True}

    def apply_width():
        state["job"] = None
        if state["want"] and state["want"] != state["applied"] and state["visible"]():
            state["applied"] = state["want"]
            canvas.itemconfigure(win, width=state["want"])

    def fit_width(e):
        state["want"] = e.width
        if state["applied"] is None:  # first layout: right away
            apply_width()
            return
        if state["job"]:
            canvas.after_cancel(state["job"])
        state["job"] = canvas.after(120, apply_width)

    canvas.bind("<Configure>", fit_width)
    outer.refit = apply_width          # called when the page is shown
    outer.fit_state = state
    canvas.configure(yscrollcommand=bar.set)
    bar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)

    def wheel(event):
        if inner.winfo_height() > canvas.winfo_height():
            canvas.yview_scroll(int(-event.delta / 120) if event.delta else (1 if event.num == 5 else -1), "units")

    def bind(_e):
        canvas.bind_all("<MouseWheel>", wheel)
        canvas.bind_all("<Button-4>", wheel)
        canvas.bind_all("<Button-5>", wheel)

    def unbind(_e):
        canvas.unbind_all("<MouseWheel>")
        canvas.unbind_all("<Button-4>")
        canvas.unbind_all("<Button-5>")

    outer.bind("<Enter>", bind)
    outer.bind("<Leave>", unbind)
    return outer, inner


def _int(spin, default, lo, hi) -> int:
    try:
        return max(lo, min(hi, int(float(spin.get()))))
    except (ValueError, tk.TclError):
        return default


def _set_entry(entry, value):
    entry.delete(0, "end")
    entry.insert(0, str(value))


def _set_spin(spin, value):
    spin.delete(0, "end")
    spin.insert(0, str(value))


def _plain(section) -> dict:
    return {k: _plain(v) if isinstance(v, dict) else v for k, v in section.items()}


class RecentLines:
    """Tray > Recent subtitles: the last lines, in case you missed one mid-fight.
    Kept only in memory while QuickTalk runs, never written to disk."""

    def __init__(self, master, history, on_close=None):
        self.history = history
        self.on_close = on_close
        try:
            import sv_ttk

            sv_ttk.set_theme("dark", master._root())
        except Exception:
            pass
        self.root = root = tk.Toplevel(master)
        root.title("QuickTalk - recent subtitles")
        root.geometry("640x420")
        root.minsize(420, 240)
        root.configure(bg="#1c1c1c")
        root.attributes("-topmost", True)
        root.protocol("WM_DELETE_WINDOW", self.close)
        bar = tk.Frame(root, bg="#1c1c1c")
        bar.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(bar, text="Recent subtitles (only in memory, gone when QuickTalk closes)",
                 bg="#1c1c1c", fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        ttk.Button(bar, text="Copy all", command=self.copy).pack(side="right")
        self.text = tk.Text(root, bg="#202020", fg=FG, insertbackground=FG, relief="flat", wrap="word",
                            font=("Segoe UI", 11), padx=10, pady=8, highlightthickness=0)
        self.text.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self._shown = None
        self.refresh()

    def _lines(self):
        return [(t, who, text, color) for t, who, text, color in list(self.history.values())]

    def refresh(self):
        try:
            if not self.root.winfo_exists():
                return
            lines = self._lines()
            if lines != self._shown:
                self._shown = lines
                at_end = self.text.yview()[1] > 0.98
                self.text.configure(state="normal")
                self.text.delete("1.0", "end")
                if not lines:
                    self.text.insert("end", "Nothing yet.")
                for i, (t, who, text, color) in enumerate(lines):
                    tag = f"c{i}"
                    self.text.tag_configure(tag, foreground=color or "#7FD8FF", font=("Segoe UI", 11, "bold"))
                    self.text.insert("end", time.strftime("%H:%M ", time.localtime(t)), ("time",))
                    if who:
                        self.text.insert("end", who + "  ", (tag,))
                    self.text.insert("end", text + "\n")
                self.text.tag_configure("time", foreground=MUTED)
                self.text.configure(state="disabled")
                if at_end:
                    self.text.see("end")
        except Exception:
            pass
        else:
            self.root.after(1000, self.refresh)

    def copy(self):
        text = "\n".join(f"{time.strftime('%H:%M', time.localtime(t))} {who}: {line}" if who else line
                         for t, who, line, _c in self._lines())
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def close(self):
        try:
            self.root.destroy()
        finally:
            if self.on_close:
                self.on_close()

