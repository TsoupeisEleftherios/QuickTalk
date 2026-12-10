"""Text to speech. Piper (offline neural voices) or Windows SAPI voices."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import numpy as np

from .audio_util import read_wav_bytes


class PiperTTS:
    def __init__(self, voice_path: str):
        try:
            from piper_tts import PiperVoice
        except ImportError:  # piper-tts older than the rename
            from piper import PiperVoice
        if not Path(voice_path).exists():
            raise FileNotFoundError(f"Piper voice not found: {voice_path}. Run: python -m dolmetscher setup")
        self.voice = PiperVoice.load(voice_path)

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        chunks, rate = [], 22050
        for chunk in self.voice.synthesize(text):
            chunks.append(np.asarray(chunk.audio_float_array, dtype=np.float32))
            rate = chunk.sample_rate
        audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        return audio, rate


class SapiTTS:
    """Uses voices installed in Windows (Settings > Time & language > Speech)."""

    def __init__(self, voice_hint: str):
        self.voice_hint = voice_hint.lower()

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        import pyttsx3

        engine = pyttsx3.init()
        for v in engine.getProperty("voices"):
            if self.voice_hint and self.voice_hint in (v.name or "").lower():
                engine.setProperty("voice", v.id)
                break
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            engine.save_to_file(text, path)
            engine.runAndWait()
            audio, rate = read_wav_bytes(Path(path).read_bytes())
        finally:
            os.remove(path)  # nothing stays on disk
        return audio, rate


def make_tts(cfg):
    if cfg.speak.tts == "piper":
        return PiperTTS(cfg.speak.piper_voice)
    if cfg.speak.tts == "sapi":
        return SapiTTS(cfg.speak.sapi_voice)
    raise ValueError("speak.tts must be 'piper' or 'sapi'")
