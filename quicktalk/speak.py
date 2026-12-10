"""Experimental: F9 voice replies (record you, translate, speak into Discord
via VB-Cable). Off by default, enable with [speak] enabled = true."""

from __future__ import annotations

import logging
import threading
import time

from .audio_util import normalize_peak, resample

log = logging.getLogger(__name__)


class VoiceReplies:
    def __init__(self, cfg, stt, translator, emit, suppress_listening):
        self.cfg = cfg
        self.stt = stt
        self.mt = translator
        self.emit = emit
        self.suppress_listening = suppress_listening  # fn(seconds)
        self.router = None
        self.tts = None
        self._started = 0.0
        self._mute_active = False
        self._busy = threading.Lock()

    def start(self) -> None:
        # hotkeys are registered by the runner (Windows RegisterHotKey, no keyboard hook)
        from .router import VoiceRouter

        s = self.cfg.speak
        if s.output != "text":
            from .tts import make_tts

            self.tts = make_tts(self.cfg)
        self.router = VoiceRouter(s.mic_device, s.cable_device if s.output == "friends" else None)
        self.router.start()

    def stop(self) -> None:
        if self.router:
            self.router.stop()

    def _status(self, text):
        self.emit({"type": "status", "text": text, "overlay": True})

    def on_record_key(self) -> None:
        r = self.router
        if not r.recording:
            if r.held:
                return
            self._discord_mute(True)
            r.begin_recording()
            self._started = time.time()
            self._status(f"● REC   {self.cfg.speak.hotkey.upper()} = send   {self.cfg.speak.cancel_hotkey.upper()} = cancel")
            threading.Timer(self.cfg.speak.max_record_seconds, self._auto_stop, args=(self._started,)).start()
        else:
            audio, rate = r.end_recording()
            self._status("Translating...")
            threading.Thread(target=self._process, args=(audio, rate), daemon=True).start()

    def _auto_stop(self, started):
        if self.router.recording and self._started == started:
            self.on_record_key()

    def on_cancel_key(self) -> None:
        if self.router.recording:
            self.router.end_recording()
            self._finish("Cancelled")

    def _discord_mute(self, on: bool) -> None:
        kb = self.cfg.speak.discord_mute_keybind
        if not kb or self.router.has_cable or on == self._mute_active:
            return
        try:
            import keyboard  # only for this optional feature: pip install keyboard
        except ImportError:
            self._status("discord_mute_keybind needs the 'keyboard' package (pip install keyboard)")
            return
        keyboard.send(kb)
        self._mute_active = on

    def _finish(self, status=None) -> None:
        self.router.release()
        self._discord_mute(False)
        self._status(status)

    def _process(self, audio, rate) -> None:
        s = self.cfg.speak
        with self._busy:
            try:
                if audio.size < rate * 0.3:
                    return self._finish("Too short, nothing sent")
                said = self.stt.transcribe(resample(audio, rate, 16000), s.source_language)
                if not said:
                    return self._finish("Didn't catch that")
                out = self.mt.translate(said, s.source_language, s.target_language)
                self.emit({"type": "final", "id": -int(time.time() * 1000), "speakers": ["You"], "text": out,
                           "original": said, "lang": s.target_language, "mine": True})
                if s.copy_to_clipboard:
                    self.emit({"type": "clipboard", "text": out})
                if s.output == "text" or self.tts is None:
                    return self._finish(None)
                voice, vrate = self.tts.synth(out)
                voice = normalize_peak(voice, 0.8)
                if s.output == "me" or s.monitor:
                    import sounddevice as sd

                    self.suppress_listening(voice.size / vrate + 0.8)
                    sd.play(voice, vrate)
                if s.output == "friends" and self.router.has_cable:
                    self.router.play_to_cable(voice, vrate)
                elif s.output == "me":
                    time.sleep(voice.size / vrate)
                self._finish(None)
            except Exception as exc:
                log.exception("voice reply failed")
                self._finish(f"Error: {exc}")
