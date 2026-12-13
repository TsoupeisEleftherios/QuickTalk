"""Talk-back: say something in your friends' language.

Press the hotkey (Ctrl+Alt+T):
  1. QuickTalk mutes your microphone in Discord (only mute, never deafen), so your
     friends don't hear you practising
  2. it records only your microphone until you stop talking (or you press the hotkey again)
  3. it turns what you said into text and translates it into your friends' language, and
     shows the line to say plus a plain-letter version ("Ich heiße Lefteris" /
     "Ich heisse Lefteris") for as long as you set in Settings
  4. it unmutes you, so you can say it

Your recording stays in memory only and is thrown away right after. If QuickTalk is closed
while you are muted, it unmutes you the next time it connects to Discord.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)
RATE = 16000
FRAME = 480  # 30 ms at 16 kHz, what webrtcvad wants
FLAG = Path("logs") / "talkback_muted"  # exists while QuickTalk has you muted


def list_microphones() -> list[str]:
    import pyaudiowpatch as pyaudio

    p = pyaudio.PyAudio()
    try:
        out = []
        for i in range(p.get_device_count()):
            d = p.get_device_info_by_index(i)
            if d.get("maxInputChannels", 0) > 0 and not d.get("isLoopbackDevice", False):
                out.append(d["name"])
        return out
    finally:
        p.terminate()


class EndOfSpeech:
    """Decides when you've finished: you spoke (at least 0.3 s) and then were quiet for
    `end_silence_ms`. Also gives up if you say nothing for a while, or talk too long."""

    def __init__(self, end_silence_ms: int = 900, max_seconds: float = 15, wait_seconds: float = 7,
                 aggressiveness: int = 2):
        import webrtcvad

        self.vad = webrtcvad.Vad(aggressiveness)
        self.end_frames = max(1, int(end_silence_ms / 30))
        self.max_frames = int(max_seconds * 1000 / 30)
        self.wait_frames = int(wait_seconds * 1000 / 30)
        self.frames = self.voiced = self.quiet = 0
        self.started = False
        self._rest = np.zeros(0, np.float32)

    def feed(self, audio16k: np.ndarray) -> str | None:
        """None = keep going, "done" = you finished, "nothing" = you said nothing."""
        data = np.concatenate([self._rest, audio16k]) if self._rest.size else audio16k
        n = data.size // FRAME
        self._rest = data[n * FRAME:].copy()
        for k in range(n):
            frame = data[k * FRAME:(k + 1) * FRAME]
            pcm = (np.clip(frame, -1, 1) * 32767).astype(np.int16).tobytes()
            speech = self.vad.is_speech(pcm, RATE)
            self.frames += 1
            if speech:
                self.voiced += 1
                self.quiet = 0
                if self.voiced >= 10:
                    self.started = True
            else:
                self.quiet += 1
            if self.started and self.quiet >= self.end_frames:
                return "done"
            if self.frames >= self.max_frames:
                return "done" if self.started else "nothing"
            if not self.started and self.frames >= self.wait_frames:
                return "nothing"
        return None


class MicRecorder:
    """Your microphone only (Windows' default, or one whose name contains `hint`)."""

    def __init__(self, hint: str = ""):
        self.hint = hint.lower().strip()
        self._chunks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._p = self._stream = None
        self.on_audio = None  # called with each 16 kHz block

    def start(self) -> None:
        import pyaudiowpatch as pyaudio

        from .sources import Downsampler

        self._p = pyaudio.PyAudio()
        dev = None
        if self.hint:
            for i in range(self._p.get_device_count()):
                d = self._p.get_device_info_by_index(i)
                if (d.get("maxInputChannels", 0) > 0 and not d.get("isLoopbackDevice", False)
                        and self.hint in d["name"].lower()):
                    dev = d
                    break
        if dev is None:
            dev = self._p.get_default_input_device_info()
        rate = int(dev["defaultSampleRate"])
        down = Downsampler(rate)
        layout = {"channels": 1}

        def cb(data, frames, time_info, status):
            block = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            ch = layout["channels"]
            if ch > 1:
                block = block[: block.size - block.size % ch].reshape(-1, ch).mean(axis=1)
            block = down(block)
            with self._lock:
                self._chunks.append(block)
            if self.on_audio:
                try:
                    self.on_audio(block)
                except Exception:
                    log.exception("talk-back audio callback")
            return (None, pyaudio.paContinue)

        # mono first (any microphone does it through Windows' MME), else the device's own layout
        tries = [1] + ([min(2, int(dev.get("maxInputChannels", 1)))] if int(dev.get("maxInputChannels", 1)) > 1 else [])
        last = None
        for ch in tries:
            layout["channels"] = ch
            try:
                self._stream = self._p.open(format=pyaudio.paInt16, channels=ch, rate=rate, input=True,
                                            input_device_index=dev["index"], frames_per_buffer=int(rate * 0.03),
                                            stream_callback=cb)
                break
            except Exception as exc:
                last = exc
        if self._stream is None:
            self._p.terminate()
            raise RuntimeError(f"couldn't open the microphone '{dev.get('name', '?')}': {last}")
        self._stream.start_stream()

    def stop(self) -> np.ndarray:
        for fn in (lambda: self._stream.stop_stream(), lambda: self._stream.close(), lambda: self._p.terminate()):
            try:
                fn()
            except Exception:
                pass
        with self._lock:
            audio = np.concatenate(self._chunks) if self._chunks else np.zeros(0, np.float32)
            self._chunks = []
        return audio


class TalkBack:
    def __init__(self, engine, recorder_factory=MicRecorder):
        self.engine = engine
        self.recorder_factory = recorder_factory
        self.busy = False
        self._finish = threading.Event()
        self._translator = None
        self._was_muted = False
        self._install_lock = threading.Lock()
        threading.Thread(target=self._recover, name="talkback-recover", daemon=True).start()
        # get the translation model now, not at the first press in the middle of a game
        threading.Thread(target=self._prefetch, name="talkback-prefetch", daemon=True).start()

    # ------------------------------------------------------------ hotkey
    def trigger(self) -> None:
        """First press: start. Press again while it listens: you're done talking."""
        if self.busy:
            self._finish.set()
            return
        self.busy = True
        self._finish.clear()
        threading.Thread(target=self._run_safe, name="talkback", daemon=True).start()

    def stop(self) -> None:
        self._finish.set()

    # ------------------------------------------------------------ the four steps
    def _run_safe(self) -> None:
        try:
            self._run()
        except Exception as exc:
            log.exception("talk-back failed")
            from .translate import DownloadError

            self._say(f"Talk-back didn't work: {exc}", 14 if isinstance(exc, DownloadError) else 6)
        finally:
            self.busy = False

    def _run(self) -> None:
        cfg = self.engine.cfg.talkback
        if getattr(self.engine, "stt", None) is None:
            self._say("Talk-back: the speech model is still loading, try again in a moment.", 4)
            return
        self._was_muted = False
        muted = self._mute(bool(cfg.mute_discord))
        try:
            heard = "your friends can't hear you" if muted or self._was_muted else "you are NOT muted in Discord"
            self._say(f"Talk-back: speak now ({heard}). "
                      f"Press {_pretty(cfg.hotkey)} again when you're done.", float(cfg.max_seconds) + 2)
            audio = self._record(cfg)
            if audio is None:
                self._say("Talk-back: didn't hear anything.", 4)
                return
            self._say("Talk-back: translating...", 10)
            said, src = self._understand(audio, cfg)
            if not said:
                self._say("Talk-back: couldn't make out what you said, try again.", 5)
                return
            target = self._target(cfg)
            line = self._translate(said, src, target, audio)
        finally:
            if muted:
                self._unmute()  # step 4: you can say it now
        from .romanize import romanize

        sounds = romanize(line, target)
        self.engine.emit({"type": "talkback", "say": line, "sounds": sounds, "said": said, "lang": target,
                          "seconds": float(cfg.show_seconds)})

    # step 1 / 4: Discord mute, only if we were the ones who muted
    def _mute(self, wanted: bool) -> bool:
        if not wanted:
            return False
        w = self.engine.watcher
        if not (w and w.connected.is_set()):
            self._say("Talk-back: Discord isn't connected, so you are NOT muted while recording.", 4)
            return False
        if not w.can_mute:
            self._say("Talk-back: Discord hasn't allowed muting yet. Settings > Discord names > Connect, "
                      "then click Authorize once.", 6)
            return False
        if w.is_muted():
            self._was_muted = True
            return False  # you were already muted: leave it exactly like that
        try:  # written first, so a crash right after muting still unmutes you on the next start
            FLAG.parent.mkdir(exist_ok=True)
            FLAG.write_text(str(time.time()), encoding="ascii")
        except OSError:
            pass
        try:
            w.set_mute(True)
        except Exception:
            # Discord may have muted you before the error reached us: never leave you muted
            try:
                if w.is_muted():
                    w.set_mute(False)
                FLAG.unlink(missing_ok=True)
            except Exception:
                pass
            raise
        return True

    def _unmute(self) -> None:
        for _ in range(3):  # a stuck mute would be the worst outcome: try hard
            try:
                self.engine.watcher.set_mute(False)
                break
            except Exception as exc:
                log.warning("unmute failed (%s), trying again", exc)
                time.sleep(0.3)
        else:
            self._say("Talk-back: couldn't unmute you in Discord, please unmute yourself.", 8)
            return
        try:
            FLAG.unlink()
        except OSError:
            pass

    def _recover(self) -> None:
        """QuickTalk was closed while you were muted: unmute you once Discord is back."""
        if not FLAG.exists():
            return
        for _ in range(120):
            w = getattr(self.engine, "watcher", None)
            if w and w.connected.is_set() and w.can_mute:
                try:
                    w.set_mute(False)
                    FLAG.unlink()
                    log.info("unmuted you after QuickTalk closed during talk-back")
                except Exception:
                    pass
                return
            time.sleep(1)

    # step 2: your microphone until you stop talking
    def _record(self, cfg) -> np.ndarray | None:
        end = EndOfSpeech(int(cfg.end_silence_ms), float(cfg.max_seconds))
        result = {"state": None}

        def on_audio(block):
            state = end.feed(block)
            if state:
                result["state"] = state
                self._finish.set()

        rec = self.recorder_factory(str(cfg.get("mic", "") or ""))
        rec.on_audio = on_audio
        rec.start()
        try:
            self._finish.wait(float(cfg.max_seconds) + 1)
        finally:
            audio = rec.stop()
        if result["state"] == "nothing" or audio.size < RATE * 0.4 or not (end.started or end.voiced >= 5):
            return None
        return audio

    # step 3: what you said, then into their language
    def _understand(self, audio: np.ndarray, cfg) -> tuple[str, str]:
        stt = self.engine.stt
        lang = cfg.my_language if cfg.my_language not in ("", "auto") else None
        if lang is None:
            lang, _p = stt.detect(audio)
        return stt.transcribe(audio, lang, "transcribe"), lang

    def _target(self, cfg) -> str:
        if cfg.to_language not in ("", "auto"):
            return cfg.to_language
        friends = [x for x in self.engine.cfg.languages.friends if x and x != "auto"]
        if friends:
            return friends[0]
        picker = getattr(getattr(self.engine, "pipeline", None), "langs", None)
        return getattr(picker, "last", None) or "en"

    def _get_translator(self):
        if self._translator is None:
            from .translate import make_translator

            engine = self.engine.cfg.languages.engine
            self._translator = make_translator(engine if engine in ("deepl", "ollama") else "local", self.engine.cfg)
        return self._translator

    def _ensure_pair(self, tr, src: str, tgt: str, quiet: bool = False) -> None:
        """Offline models: download the pair once if it's missing (one download at a time)."""
        if not hasattr(tr, "route"):
            return
        with self._install_lock:
            try:
                tr.route(src, tgt)
                return
            except RuntimeError:
                pass
            if not self.engine.cfg.privacy.allow_model_downloads:
                raise RuntimeError(f"no offline {src}->{tgt} translation model (downloads are off)")
            self._say(f"Talk-back: downloading the {src}->{tgt} translation model (one time, about 100 MB)...",
                      8 if quiet else 30)
            tr.install(src, tgt)
            if quiet:
                self._say(f"Talk-back is ready ({src}->{tgt}).", 4)

    def _prefetch(self) -> None:
        try:
            cfg = self.engine.cfg.talkback
            src, tgt = cfg.my_language, self._target(cfg)
            if src in ("", "auto") or tgt in ("en", src):
                return  # into English Whisper translates by itself, nothing to download
            self._ensure_pair(self._get_translator(), src, tgt, quiet=True)
        except Exception as exc:
            log.warning("talk-back model download failed: %s", exc)
            self._say(f"Talk-back: {exc}", 14)

    def _translate(self, text: str, src: str, tgt: str, audio: np.ndarray) -> str:
        if src == tgt:
            return text
        if tgt == "en":  # Whisper translates speech into English by itself
            return self.engine.stt.transcribe(audio, src, "translate") or text
        tr = self._get_translator()
        self._ensure_pair(tr, src, tgt)
        return tr.translate(text, src, tgt)

    def _say(self, text: str, seconds: float) -> None:
        self.engine.emit({"type": "status", "text": text, "overlay": True, "seconds": seconds})


def _pretty(hotkey: str) -> str:
    return "+".join(p.strip().capitalize() for p in str(hotkey).split("+"))
