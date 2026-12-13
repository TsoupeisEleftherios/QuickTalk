"""The engine: audio source + Discord names + segmenter + pipeline + outputs.

Start/stop is cheap to repeat, so the settings window can apply changes live.
Every subtitle update goes through emit(), which fans out to the overlay /
settings window (ui queue), the optional browser view and the console.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time

from . import languages
from .config import resolved_engine, resolved_model
from .discord_rpc import get_client_secret, has_client_secret
from .sources import AudioRing, open_source

log = logging.getLogger("quicktalk")


class Engine:
    def __init__(self, cfg, ui: queue.Queue | None = None, web=None, discord_paused: bool = False, profiles=None):
        self.cfg = cfg
        self.profiles = profiles  # remembered friends (shared with the settings window)
        self.paused = False       # Ctrl+Alt+P / tray: stop translating, frees the GPU
        self.discord_paused = discord_paused  # logged out on purpose: no login until Connect
        self.ui = ui or queue.Queue()
        self.web = web
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.source = None
        self.watcher = None
        self.pipeline = None
        self.voice = None
        self.members: dict[str, str] = {}
        self.mode = "starting"
        self.discord_text = ""
        self._suppress_until = 0.0
        self.running = False
        self.stt = None
        self.starting = False  # True while models load (Connect then waits for the end of it)
        # gaming: lighter model while a game is in front, GPU memory freed when idle
        from .gaming import GameMode

        self.game = GameMode()
        self.normal_model = self.game_model = ""
        self._last_speech = time.monotonic()
        self._in_call_since: float | None = None
        self._left_call_at = time.monotonic()
        self._paused_at: float | None = None
        self._gpu_busy = threading.Event()  # one park/wake/switch at a time, never blocks the loop
        self._last_gaming = 0.0
        self._switch_failed: dict[str, float] = {}

    # ------------------------------------------------------------ outputs
    def emit(self, ev: dict) -> None:
        self.ui.put(ev)
        if self.web is not None:
            self.web.publish(ev)
        if ev["type"] == "final":
            who = ", ".join(ev.get("speakers") or []) or "?"
            try:  # console only; never let output problems touch the subtitles
                print(f"[{who}] {ev['text']}" + (f"   ({ev['original']})" if ev.get("original") else ""), flush=True)
            except Exception:
                pass
        elif ev["type"] == "status" and ev.get("text"):
            log.info(ev["text"])

    def status(self, text: str | None) -> None:
        self.emit({"type": "status", "text": text})

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Blocking (loads models). Call from a background thread. If anything fails,
        whatever was already opened (audio capture, Discord connection) is closed again."""
        try:
            self._start()
        except Exception:
            self.stop()
            raise

    def _start(self) -> None:
        self._stop.clear()
        self.starting = True
        try:
            self._start_inner()
        finally:
            self.starting = False

    def _try_directml(self, cfg, proc):
        """AMD / Intel graphics card through DirectML, or None (then the processor is used)."""
        from . import dml

        card = dml.auto_card() if proc == "auto" else "your graphics card"
        if not card:
            return None
        if not dml.available():
            self.status("AMD / Intel graphics card support isn't in this copy (pip install onnxruntime-directml). "
                        "Using the processor.")
            return None
        model = resolved_model(cfg, True)  # Accurate (medium) like on NVIDIA, unless you picked a quality
        self.status(f"Loading speech model '{model}' for {card} (DirectML, experimental)...")
        try:
            return dml.DmlTranscriber(model, os.path.join(cfg.paths.models, "onnx"),
                                      allow_download=cfg.privacy.allow_model_downloads, status=self.status)
        except Exception as exc:
            log.warning("DirectML failed: %s", exc, exc_info=True)
            self.status(f"The AMD / Intel graphics card didn't work ({str(exc)[:80]}). Using the processor.")
            return None

    def _start_inner(self) -> None:
        cfg = self.cfg
        from .stt import Transcriber, has_cuda
        from .translate import make_translator

        gpu = has_cuda() if cfg.accuracy.device in ("auto", "cuda") else False
        model = resolved_model(cfg, gpu)
        self.status(f"Loading speech model '{model}'...")
        proc = cfg.accuracy.get("processing", "auto")
        self.stt = None
        if proc == "dml" or (proc == "auto" and not gpu and cfg.accuracy.device == "auto"):
            self.stt = self._try_directml(cfg, proc)  # AMD / Intel graphics card
        if self.stt is None:
            self.stt = Transcriber(
                model, "cpu" if proc == "dml" else cfg.accuracy.device, cfg.accuracy.compute_type, cfg.accuracy.cpu_threads,
                download_root=os.path.join(cfg.paths.models, "whisper"),
                allow_download=cfg.privacy.allow_model_downloads, status=self.status,
                cpu_model=resolved_model(cfg, False),  # if the GPU fails, use the CPU-sized model
                processing="split" if proc == "split" else ("cpu" if proc in ("cpu", "dml") else "gpu"),
                short_window=bool(cfg.accuracy.get("short_window", True)),
            )
        model = self.stt.model_name
        self.normal_model, self.normal_proc = model, self.stt.processing
        if self.stt.device == "cuda" and not cfg.accuracy.model:
            from .config import PRESET_MODELS

            self.game_model = PRESET_MODELS.get(cfg.gaming.game_quality, model)
        else:
            self.game_model = model  # CPU: already the light model, nothing to switch
        # graphics card only, also while gaming: sharing the work with the processor made games lag.
        # Split mode only when you pick it.
        self.game_proc = "split" if (self.stt.device == "cuda" and proc == "split") else self.normal_proc
        engine = resolved_engine(cfg)
        translator = make_translator(engine, cfg)
        if engine == "local":
            self._ensure_local_models(translator)

        preview = cfg.accuracy.live_preview
        preview_on = preview == "on" or (preview == "auto" and self.stt.device == "cuda")
        interval = cfg.accuracy.preview_interval if preview_on else None

        from .pipeline import Pipeline
        from .segmenter import SpeakerSegmenter, VadSegmenter

        self.pipeline = Pipeline(cfg, self.stt, translator, self.emit, profiles=self.profiles)
        self.pipeline.start()

        self.ring = AudioRing()
        t, v = cfg.timing, cfg.vad
        # without previews, long talk is cut sooner at natural pauses so text keeps coming
        soft = float(t.get("line_piece_s", 2.5)) if interval is None else 6.0
        self.seg_names = SpeakerSegmenter(self.ring, t.end_gap_s, t.pre_roll_s, t.post_roll_s, v.max_segment_s,
                                          t.min_speech_s, interval, soft_len=soft)
        self.seg_vad = VadSegmenter(self.ring, v.aggressiveness, v.min_speech_ms, v.end_silence_ms, v.max_segment_s, interval)

        self.source, warning = open_source(cfg, self.ring)
        self._retry_discord = bool(warning and "not running" in warning)
        if warning:
            self.status(warning)

        d = cfg.discord
        if d.names and d.client_id and not str(d.client_id).strip().isdigit():
            self._on_discord_status("Discord: the Client ID should be a long number. Tray icon > Settings > Discord names, step 2.")
        elif d.names and d.client_id and has_client_secret(cfg) and self.discord_paused:
            self._on_discord_status("Discord names: logged out. Tray icon > Settings > Discord names > Connect.")
        elif d.names and d.client_id and has_client_secret(cfg):
            if not (self.watcher and self.watcher.is_alive()):  # Connect may have been clicked while loading
                self._start_watcher()
        elif d.names:
            self._on_discord_status("Discord names: not set up yet. Tray icon > Settings > Discord names")

        if cfg.talkback.enabled:
            from .talkback import TalkBack

            self.voice = TalkBack(self)

        th = threading.Thread(target=self._loop, name="engine", daemon=True)
        th.start()
        self._threads.append(th)
        self.running = True
        src = languages.name(cfg.languages.translate_to)
        friends = ", ".join(languages.name(c) for c in cfg.languages.friends)
        self.status(f"Ready: {friends} -> {src}  |  {self.source.description}  |  {model} on {self.stt.device}"
                    + ("  |  live preview" if preview_on else ""))
        self.emit({"type": "running", "value": True})

    def _ensure_local_models(self, translator) -> None:
        target = self.cfg.languages.translate_to
        for src in self.cfg.languages.friends:
            if src in ("auto", target):
                continue
            try:
                translator.route(src, target)
            except RuntimeError:
                if not self.cfg.privacy.allow_model_downloads:
                    self.status(f"No offline translation model for {src}->{target} (downloads disabled)")
                    continue
                self.status(f"Downloading translation model {src}->{target} (one time)...")
                try:
                    translator.install(src, target)
                except Exception as exc:
                    self.status(f"Could not get a {src}->{target} model: {exc}")

    def stop(self) -> None:
        self._stop.set()
        for part in (self.watcher, self.pipeline, self.voice):
            try:
                if part:
                    part.stop()
            except Exception:
                pass
        try:
            if self.source:
                self.source.stop()
        except Exception:
            pass
        for th in self._threads:
            th.join(timeout=2)
        self._threads.clear()
        self.watcher = self.pipeline = self.source = self.voice = None
        self.running = False
        self.emit({"type": "running", "value": False})

    def _start_watcher(self) -> None:
        from .discord_rpc import DiscordVoiceWatcher, TokenStore

        d = self.cfg.discord
        self.watcher = DiscordVoiceWatcher(
            d.client_id, get_client_secret(self.cfg), d.redirect_uri, TokenStore(enabled=d.remember_login),
            on_speaking=self._on_speaking, on_members=self._on_members, on_status=self._on_discord_status,
            write_voice=bool(self.cfg.talkback.enabled and self.cfg.talkback.mute_discord),
        )
        self.watcher.start()

    def logout_discord(self) -> None:
        self.discord_paused = True
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
        self.members = {}
        self.emit({"type": "members", "members": {}, "self_id": None})

    def retry_discord(self) -> None:
        """Connect / Retry: one new attempt (so at most one popup)."""
        self.discord_paused = False
        d = self.cfg.discord
        if not (d.names and d.client_id and has_client_secret(self.cfg)):
            self._on_discord_status("Discord names: not set up yet. Tray icon > Settings > Discord names")
            return
        if self.watcher and self.watcher.is_alive() and not self.watcher.auth_problem:
            self._on_discord_status("Discord names: already connected or connecting")
            return
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
        if self.starting:
            # still loading the speech model: _start connects as soon as it's ready
            self._on_discord_status("Discord names: connecting as soon as the speech model is loaded...")
            return
        self._start_watcher()

    @property
    def discord_problem(self) -> str | None:
        return self.watcher.auth_problem if self.watcher else None

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        self._paused_at = time.monotonic() if paused else None
        if not paused:
            self._gpu_job(self._wake_quietly)
        if paused:
            for seg in (getattr(self, "seg_names", None), getattr(self, "seg_vad", None)):
                if seg:
                    seg.reset()
        self.emit({"type": "status", "text": "Subtitles paused (Ctrl+Alt+P to resume)" if paused else "Subtitles resumed",
                   "overlay": True, "seconds": 4 if not paused else 3600})
        self.emit({"type": "paused", "value": paused})

    def suppress(self, seconds: float) -> None:
        self._suppress_until = time.monotonic() + seconds

    # ------------------------------------------------------------ Discord callbacks
    def _on_speaking(self, uid, started, t) -> None:
        seg = getattr(self, "seg_names", None)
        if seg is None:  # not ready yet (still starting): nothing to cut
            return
        seg.on_speaking(uid, started, t)
        self.emit({"type": "speaking", "id": uid, "name": self.members.get(uid, ""), "on": started})

    def _on_members(self, members: dict) -> None:
        self.members = members
        self_id = self.watcher.self_id if self.watcher else None
        if self.pipeline:
            self.pipeline.set_names(members)
        if self.profiles is not None:
            try:
                if self.profiles.seen(members, self_id, dict(self.cfg.friends), dict(self.cfg.aliases)):
                    self.emit({"type": "friends_changed"})
            except Exception as exc:
                log.warning("could not update friends: %s", exc)
        self.emit({"type": "members", "members": members, "self_id": self_id})

    def _on_discord_status(self, text: str) -> None:
        self.discord_text = text
        self.emit({"type": "discord", "text": text})

    # ------------------------------------------------------------ main loop
    def _names_mode(self) -> bool:
        w = self.watcher
        return bool(w and w.connected.is_set() and w.channel_id)

    def _loop(self) -> None:
        """Feeds speech to the pipeline. An error in one round is logged and the loop
        goes on: if this thread died, subtitles would silently stop."""
        last_check = time.monotonic()
        last_error = 0.0
        while not self._stop.is_set():
            try:
                last_check = self._round(last_check)
            except Exception:
                now = time.monotonic()
                if now - last_error > 30:  # log it, but don't fill the log 25 times a second
                    log.exception("engine round failed, continuing")
                    last_error = now
            self._stop.wait(0.04)

    def _round(self, last_check: float) -> float:
        now = time.monotonic()
        mode = "names" if self._names_mode() else "vad"
        if mode != self.mode:
            (self.seg_vad if mode == "names" else self.seg_names).reset()
            self.mode = mode
            self.emit({"type": "mode", "value": mode})
        seg = self.seg_names if mode == "names" else self.seg_vad
        for kind, utt in seg.poll(now):
            if now < self._suppress_until or self.paused:
                continue
            self._last_speech = now
            if (self.profiles is not None and utt.speakers
                    and all(self.profiles.hidden(uid) for uid in utt.speakers)):
                continue  # hidden friend: skipped before any work, saves the GPU
            if kind == "partial" and self.pipeline.backlog() > 0:
                continue  # anything waiting: skip the preview, final text matters more
            self.pipeline.submit(kind, utt)

        if now - last_check > 3:
            last_check = now
            self._check_source()
        if now - self._last_gaming > 2:
            self._last_gaming = now
            self._gaming_tick(now)
        return last_check

    # ------------------------------------------------------------ gaming: GPU kept light
    def _gpu_job(self, fn) -> None:
        """Run a model move (park, wake, switch) in the background, one at a time."""
        if self._gpu_busy.is_set() or self.stt is None:
            return
        self._gpu_busy.set()

        def run():
            try:
                fn()
            except Exception:
                log.exception("GPU model change failed")
            finally:
                self._gpu_busy.clear()

        threading.Thread(target=run, name="gpu-job", daemon=True).start()

    def apply_live(self, cfg) -> None:
        """Changes that don't need a restart (word fixes, gaming): no gap in the subtitles,
        no Discord reconnect. Used when a game profile is loaded mid-game."""
        self.cfg = cfg
        if self.pipeline is not None:
            self.pipeline.fixes = {k: v for k, v in dict(cfg.get("fixes", {})).items() if k.strip()}
        if self.stt is not None and self.stt.device == "cuda" and not cfg.accuracy.model:
            from .config import PRESET_MODELS

            self.game_model = PRESET_MODELS.get(cfg.gaming.game_quality, self.normal_model)
            proc = cfg.accuracy.get("processing", "auto")
            self.game_proc = "split" if proc == "split" else self.normal_proc
        self._switch_failed.clear()

    def _wake_quietly(self) -> None:
        if self.stt is not None and self.stt.parked:
            self.stt.wake()

    def _switch_to(self, want: tuple, gaming: bool) -> None:
        name, proc = want
        try:
            changed = self.stt.configure(name, proc)
        except Exception as exc:
            # e.g. the model can't be downloaded right now: don't retry every 2 seconds
            self._switch_failed[want] = time.monotonic()
            log.warning("could not switch to '%s' (%s): %s", name, proc, exc)
            return
        if (self.stt.model_name, self.stt.processing) != want:
            self._switch_failed[want] = time.monotonic()  # e.g. split mode wasn't possible
        if changed:
            where = {"split": "graphics card listens, processor writes", "gpu": "graphics card"}.get(self.stt.processing, "")
            self.status(("Game mode: lighter on your GPU while you play" if gaming
                         else "Desktop: back to full speed and accuracy") + f" ('{name}', {where})")

    def _gaming_tick(self, now: float) -> None:
        g = self.cfg.gaming
        stt = self.stt
        if stt is None:
            return
        # 1. automatic game mode (graphics card only: on the processor there is nothing to move)
        normal, game = (self.normal_model, self.normal_proc), (self.game_model, self.game_proc)
        if stt.device == "cuda":
            if g.auto_game_mode and normal != game:
                from .gaming import game_in_front

                self.game.update(game_in_front(g.game_processes), now)
            else:
                self.game.active = False  # game mode turned off (or nothing to change): normal setup
            want = game if self.game.active else normal
            failed = self._switch_failed.get(want)
            if (stt.model_name, stt.processing) != want and not (failed and now - failed < 300):
                # checked every tick, so a busy moment just means "next time"
                self._gpu_job(lambda: self._switch_to(want, self.game.active))
        # 2. Discord voice channel: joined = get the model ready, left = free the GPU soon
        w = self.watcher
        in_call = bool(w and w.connected.is_set() and w.channel_id)
        if in_call and self._in_call_since is None:
            self._in_call_since = now
            if stt.parked and not self.paused:
                self._gpu_job(self._wake_quietly)  # before the first sentence, not during it
        elif not in_call and self._in_call_since is not None:
            self._in_call_since = None
            self._left_call_at = now
        # 3. park the model (free GPU memory) when it won't be needed for a while
        if g.park_when_idle and not stt.parked:
            names_known = bool(w and w.connected.is_set())
            reason, full = None, False
            if names_known and not in_call and now - self._left_call_at > 30:
                reason, full = "not in a voice channel", True
            elif stt.device == "cuda":
                pass  # short breaks: the model stays on the graphics card, ready, using no GPU time.
                # Moving it to RAM and back made the PC stutter when someone talked again.
            elif self.paused and self._paused_at and now - self._paused_at > 10:
                reason = "paused"
            elif now - self._last_speech > float(g.idle_minutes) * 60:
                reason = "nobody talked for a while"
            if reason:
                def park(reason=reason, full=full):
                    if stt.park(full=full):
                        what = "Memory freed" if full else "GPU memory freed"
                        self.status(f"{what} ({reason}). The model comes back by itself.")
                self._gpu_job(park)

    def _check_source(self) -> None:
        """Discord restarted? Re-attach to the new process."""
        try:
            if self.source is None:  # an earlier re-attach failed: keep trying
                self.source, warning = open_source(self.cfg, self.ring)
                self.status(warning or f"Audio back: {self.source.description}")
            elif not self.source.alive():
                self.source.stop()
                self.source = None
                self.source, warning = open_source(self.cfg, self.ring)
                self.status(warning or f"Audio re-attached: {self.source.description}")
            elif self.source and self.source.kind == "system" and self._retry_discord:
                from .sources import find_discord_pid

                if find_discord_pid(self.cfg.audio.discord_process):
                    self.source.stop()
                    self.source, warning = open_source(self.cfg, self.ring)
                    self._retry_discord = bool(warning and "not running" in warning)
                    if not warning:
                        self.status(f"Audio: {self.source.description}")
        except Exception as exc:
            if not getattr(self, "_said_no_audio", False):
                self.emit({"type": "error", "text": f"No audio right now ({exc}). Retrying every few seconds."})
                self._said_no_audio = True
            log.debug("source check failed: %s", exc)
            return
        self._said_no_audio = False
