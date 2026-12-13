"""Small numpy helpers for audio. No scipy needed."""

from __future__ import annotations

import io
import wave

import numpy as np


def to_mono(block: np.ndarray) -> np.ndarray:
    if block.ndim == 2:
        return block.mean(axis=1).astype(np.float32)
    return block.astype(np.float32, copy=False)


class StreamResampler:
    """Clean sample-rate conversion for a live stream (48 or 44.1 kHz down to 16 kHz).

    A windowed-sinc low-pass filter (polyphase, Kaiser window) removes everything above
    about 7.4 kHz before the rate drops. Averaging every 3 samples, as before, let the "s",
    "sch" and "f" sounds above 8 kHz fold back into the speech band as hiss, which made
    Whisper mishear words. State is kept between blocks, so blocks join without clicks.
    About 96 multiply-adds per output sample: well under 1% of one processor core.
    """

    def __init__(self, src_rate: int, dst_rate: int, taps: int = 96):
        from math import gcd

        g = gcd(int(src_rate), int(dst_rate))
        self.L, self.M = int(dst_rate) // g, int(src_rate) // g
        self.K = int(taps)
        n_taps = self.K * self.L
        cutoff = 0.5 / max(self.L, self.M) * 0.92  # of the up-sampled rate: just under the new Nyquist
        n = np.arange(n_taps) - (n_taps - 1) / 2
        h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.kaiser(n_taps, 8.0)
        h *= self.L / h.sum()
        # phase p, tap k  ->  h[k * L + p]
        self._phases = h.reshape(self.K, self.L).T.astype(np.float32).copy()
        self._hist = np.zeros(self.K - 1, dtype=np.float32)
        self._u = (self.K - 1) * self.L  # next output, in up-sampled steps from the buffer start

    def __call__(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        if self.L == self.M:
            return x
        buf = np.concatenate([self._hist, x]) if x.size else self._hist
        limit = buf.size * self.L
        if self._u >= limit:
            count = 0
        else:
            count = (limit - self._u + self.M - 1) // self.M
        if count:
            u = self._u + self.M * np.arange(count, dtype=np.int64)
            idx, ph = u // self.L, u % self.L
            win = buf[idx[:, None] - np.arange(self.K)[None, :]]
            out = np.einsum("nk,nk->n", win, self._phases[ph]).astype(np.float32)
            self._u += self.M * count
        else:
            out = np.zeros(0, dtype=np.float32)
        keep = self.K - 1
        self._u -= (buf.size - keep) * self.L
        self._hist = buf[-keep:].copy()
        return out


def resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Resample a whole mono clip (same clean filter as the live stream)."""
    if src_rate == dst_rate or audio.size == 0:
        return audio.astype(np.float32, copy=False)
    r = StreamResampler(src_rate, dst_rate)
    # push the filter's delay out with a little silence, then cut to the exact length
    delay = (r.K // 2) + 1
    out = r(np.concatenate([audio.astype(np.float32), np.zeros(delay, np.float32)]))
    n_out = int(round(audio.size * dst_rate / src_rate))
    skip = int(round((r.K - 1) / 2 * dst_rate / src_rate))
    return out[skip:skip + n_out] if out.size >= skip + n_out else np.pad(out[skip:], (0, max(0, n_out - out[skip:].size)))


def int16_bytes_to_float(data: bytes, channels: int) -> np.ndarray:
    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        arr = arr.reshape(-1, channels)
    return arr


def float_to_int16_bytes(audio: np.ndarray) -> bytes:
    return (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()


def read_wav_bytes(data: bytes) -> tuple[np.ndarray, int]:
    with wave.open(io.BytesIO(data), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError("only 16-bit WAV is supported")
    return to_mono(int16_bytes_to_float(frames, channels)), rate


def normalize_peak(audio: np.ndarray, peak: float = 0.9) -> np.ndarray:
    m = float(np.max(np.abs(audio))) if audio.size else 0.0
    if m < 1e-6:
        return audio
    return (audio * (peak / m)).astype(np.float32)
