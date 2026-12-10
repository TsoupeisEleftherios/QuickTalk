"""Cuts a continuous 16 kHz stream into speech segments (one per sentence or so).

Uses WebRTC VAD when available, otherwise a simple energy gate.
"""

from __future__ import annotations

import collections

import numpy as np

RATE = 16000

try:
    import webrtcvad  # provided by the webrtcvad-wheels package
except ImportError:  # pragma: no cover
    webrtcvad = None


class SpeechSegmenter:
    def __init__(
        self,
        aggressiveness: int = 2,
        min_speech_ms: int = 350,
        end_silence_ms: int = 650,
        max_segment_s: float = 12.0,
        pre_roll_ms: int = 300,
        start_voiced_ms: int = 90,
        frame_ms: int = 30,
        energy_threshold: float = 0.015,
        use_webrtc: bool = True,
    ):
        self.frame_ms = frame_ms
        self.frame_len = RATE * frame_ms // 1000
        self.min_speech_ms = min_speech_ms
        self.end_silence_ms = end_silence_ms
        self.max_segment_ms = int(max_segment_s * 1000)
        self.start_voiced_frames = max(1, start_voiced_ms // frame_ms)
        self.energy_threshold = energy_threshold
        self.vad = webrtcvad.Vad(aggressiveness) if (use_webrtc and webrtcvad) else None
        self._pre_roll = collections.deque(maxlen=max(1, pre_roll_ms // frame_ms))
        self._remainder = np.zeros(0, dtype=np.float32)
        self.reset()

    def reset(self) -> None:
        self._in_speech = False
        self._frames: list[np.ndarray] = []
        self._voiced_ms = 0
        self._silence_ms = 0
        self._run = 0
        self._pre_roll.clear()
        self._remainder = np.zeros(0, dtype=np.float32)

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def _is_speech(self, frame: np.ndarray) -> bool:
        if self.vad is not None:
            pcm = (np.clip(frame, -1, 1) * 32767).astype(np.int16).tobytes()
            return self.vad.is_speech(pcm, RATE)
        return float(np.sqrt(np.mean(frame * frame))) > self.energy_threshold

    def _emit(self) -> np.ndarray | None:
        seg = None
        if self._voiced_ms >= self.min_speech_ms and self._frames:
            seg = np.concatenate(self._frames)
        self._frames = []
        self._voiced_ms = 0
        self._silence_ms = 0
        return seg

    def feed(self, audio16k: np.ndarray) -> list[np.ndarray]:
        """Feed mono float32 audio at 16 kHz. Returns finished segments."""
        out: list[np.ndarray] = []
        data = np.concatenate([self._remainder, audio16k.astype(np.float32, copy=False)])
        n_frames = data.size // self.frame_len
        self._remainder = data[n_frames * self.frame_len :]
        for i in range(n_frames):
            frame = data[i * self.frame_len : (i + 1) * self.frame_len]
            voiced = self._is_speech(frame)
            if not self._in_speech:
                self._pre_roll.append(frame)
                self._run = self._run + 1 if voiced else 0
                if self._run >= self.start_voiced_frames:
                    self._in_speech = True
                    self._frames = list(self._pre_roll)
                    self._pre_roll.clear()
                    self._voiced_ms = self._run * self.frame_ms
                    self._silence_ms = 0
                continue

            self._frames.append(frame)
            if voiced:
                self._voiced_ms += self.frame_ms
                self._silence_ms = 0
            else:
                self._silence_ms += self.frame_ms

            total_ms = len(self._frames) * self.frame_ms
            if self._silence_ms >= self.end_silence_ms:
                seg = self._emit()
                self._in_speech = False
                self._run = 0
                if seg is not None:
                    out.append(seg)
            elif total_ms >= self.max_segment_ms:
                # long monologue: cut here and keep listening
                seg = self._emit()
                if seg is not None:
                    out.append(seg)
        return out

    def flush(self) -> np.ndarray | None:
        """Close an open segment (used when the audio stream goes quiet)."""
        if not self._in_speech:
            return None
        seg = self._emit()
        self._in_speech = False
        self._run = 0
        return seg
