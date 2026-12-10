"""Small numpy helpers for audio. No scipy needed."""

from __future__ import annotations

import io
import wave

import numpy as np


def to_mono(block: np.ndarray) -> np.ndarray:
    if block.ndim == 2:
        return block.mean(axis=1).astype(np.float32)
    return block.astype(np.float32, copy=False)


def resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Resample mono float audio. Integer down-ratios use block averaging
    (a cheap low-pass), anything else uses linear interpolation."""
    if src_rate == dst_rate or audio.size == 0:
        return audio.astype(np.float32, copy=False)
    if src_rate > dst_rate and src_rate % dst_rate == 0:
        factor = src_rate // dst_rate
        usable = audio.size - (audio.size % factor)
        return audio[:usable].reshape(-1, factor).mean(axis=1).astype(np.float32)
    duration = audio.size / src_rate
    n_out = max(1, int(round(duration * dst_rate)))
    x_old = np.linspace(0.0, duration, num=audio.size, endpoint=False)
    x_new = np.linspace(0.0, duration, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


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
