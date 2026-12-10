"""Where the audio comes from.

DiscordSource : only Discord's sound (Windows per-process loopback via ProcTap),
                so game audio never triggers subtitles.
SystemSource  : everything you hear (WASAPI loopback). Fallback.

Both push (mono float32 16 kHz block, monotonic end time) into AudioRing.
"""

from __future__ import annotations

import collections
import logging
import threading
import time

import numpy as np

from .audio_util import int16_bytes_to_float, resample, to_mono

log = logging.getLogger(__name__)

RATE = 16000
DISCORD_NAMES = ("discord.exe", "discordptb.exe", "discordcanary.exe", "discorddevelopment.exe")


class Downsampler:
    """Streams audio down to 16 kHz without losing samples between chunks
    (leftovers are kept for the next chunk instead of dropped)."""

    def __init__(self, src_rate: int, dst_rate: int = RATE):
        self.src, self.dst = src_rate, dst_rate
        self._rest = np.zeros(0, dtype=np.float32)

    def __call__(self, mono: np.ndarray) -> np.ndarray:
        if self.src == self.dst:
            return mono
        if self.src % self.dst == 0:
            f = self.src // self.dst
            data = np.concatenate([self._rest, mono]) if self._rest.size else mono
            usable = data.size - data.size % f
            self._rest = data[usable:].copy()
            return data[:usable].reshape(-1, f).mean(axis=1).astype(np.float32)
        return resample(mono, self.src, self.dst)


class AudioRing:
    """Last `keep_s` seconds of audio, with wall-clock (monotonic) timing,
    so we can cut out exactly what was said between two Discord events."""

    def __init__(self, keep_s: float = 45.0, rate: int = RATE):
        self.rate = rate
        self.keep_s = keep_s
        self._blocks: collections.deque = collections.deque()  # (t_start, array)
        self._lock = threading.Lock()
        self._end = None
        self.listeners: list = []  # called with (block, t_start) for VAD mode

    def push(self, block: np.ndarray, t_end: float | None = None) -> None:
        t_end = time.monotonic() if t_end is None else t_end
        dur = block.size / self.rate
        t0 = t_end - dur
        with self._lock:
            # callbacks jitter a bit: snap to the previous block when it's clearly continuous
            if self._end is not None and abs(t0 - self._end) < 0.08:
                t0 = self._end
            self._blocks.append((t0, block))
            self._end = t0 + dur
            while self._blocks and self._blocks[0][0] < self._end - self.keep_s:
                self._blocks.popleft()
        for fn in self.listeners:
            fn(block, t0)

    @property
    def end_time(self) -> float | None:
        return self._end

    def extract(self, t0: float, t1: float) -> np.ndarray:
        parts = []
        with self._lock:
            for start, arr in self._blocks:
                end = start + arr.size / self.rate
                if end <= t0 or start >= t1:
                    continue
                a = max(0, int(round((t0 - start) * self.rate)))
                b = min(arr.size, int(round((t1 - start) * self.rate)))
                if b > a:
                    parts.append(arr[a:b])
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)

    def clear(self) -> None:
        with self._lock:
            self._blocks.clear()
            self._end = None


# ------------------------------------------------------------------ Discord only

def find_discord_pid(process_name: str = "auto") -> int | None:
    """Root process of the Discord app (its children render the call audio)."""
    import psutil

    wanted = DISCORD_NAMES if process_name in ("", "auto") else (process_name.lower(),)
    candidates = []
    for p in psutil.process_iter(["pid", "name", "ppid"]):
        name = (p.info["name"] or "").lower()
        if name in wanted:
            candidates.append(p)
    for p in candidates:
        try:
            parent = psutil.Process(p.info["ppid"]).name().lower()
        except Exception:
            parent = ""
        if parent not in wanted:
            return p.info["pid"]
    return candidates[0].info["pid"] if candidates else None


class DiscordSource:
    kind = "discord"

    def __init__(self, ring: AudioRing, process_name: str = "auto"):
        self.ring = ring
        self.process_name = process_name
        self._tap = None
        self.pid = None
        self.description = ""

    def start(self) -> None:
        from proctap import ProcessAudioCapture

        self.pid = find_discord_pid(self.process_name)
        if self.pid is None:
            raise RuntimeError("Discord is not running")

        down = Downsampler(48000)

        def on_data(pcm: bytes, _frames: int) -> None:
            # ProcTap always delivers 48 kHz, 2 channels, float32
            now = time.monotonic()
            usable = len(pcm) - len(pcm) % 8  # whole stereo frames only
            if usable <= 0:
                return
            stereo = np.frombuffer(pcm[:usable], dtype=np.float32).reshape(-1, 2)
            self.ring.push(down(to_mono(stereo)), now)

        self._tap = ProcessAudioCapture(self.pid, on_data=on_data, resample_quality="fast")
        self._tap.start()
        self.description = f"Discord only (pid {self.pid})"
        log.info("Audio source: %s", self.description)

    def alive(self) -> bool:
        import psutil

        return self.pid is not None and psutil.pid_exists(self.pid)

    def stop(self) -> None:
        if self._tap is not None:
            try:
                self._tap.close()
            finally:
                self._tap = None


# ------------------------------------------------------------------ everything you hear

def list_loopback_devices() -> list[str]:
    import pyaudiowpatch as pyaudio

    p = pyaudio.PyAudio()
    try:
        return [d["name"] for d in p.get_loopback_device_info_generator()]
    finally:
        p.terminate()


class SystemSource:
    kind = "system"

    def __init__(self, ring: AudioRing, name_hint: str = ""):
        self.ring = ring
        self.name_hint = name_hint
        self._p = self._stream = None
        self.description = ""

    def _find(self):
        import pyaudiowpatch as pyaudio

        loopbacks = list(self._p.get_loopback_device_info_generator())
        if not loopbacks:
            raise RuntimeError("No WASAPI loopback devices found")
        if self.name_hint:
            for dev in loopbacks:
                if self.name_hint.lower() in dev["name"].lower():
                    return dev
            raise RuntimeError(f"No loopback device matching {self.name_hint!r}")
        wasapi = self._p.get_host_api_info_by_type(pyaudio.paWASAPI)
        default_out = self._p.get_device_info_by_index(wasapi["defaultOutputDevice"])
        return next((d for d in loopbacks if default_out["name"] in d["name"]), loopbacks[0])

    def start(self) -> None:
        import pyaudiowpatch as pyaudio

        self._p = pyaudio.PyAudio()
        dev = self._find()
        rate, channels = int(dev["defaultSampleRate"]), int(dev["maxInputChannels"])
        down = Downsampler(rate)
        frame_bytes = 2 * channels

        def callback(in_data, frame_count, time_info, status):
            now = time.monotonic()
            usable = len(in_data) - len(in_data) % frame_bytes
            if usable > 0:
                self.ring.push(down(to_mono(int16_bytes_to_float(in_data[:usable], channels))), now)
            return (None, pyaudio.paContinue)

        self._stream = self._p.open(
            format=pyaudio.paInt16, channels=channels, rate=rate, input=True,
            input_device_index=dev["index"], frames_per_buffer=int(rate * 0.03), stream_callback=callback,
        )
        self._stream.start_stream()
        self.description = f"Everything you hear ({dev['name']})"
        log.info("Audio source: %s", self.description)

    def alive(self) -> bool:
        return self._stream is not None

    def stop(self) -> None:
        if self._stream is not None:
            self._stream.stop_stream()
            self._stream.close()
        if self._p is not None:
            self._p.terminate()
        self._stream = self._p = None


def open_source(cfg, ring: AudioRing):
    """Discord-only when asked and possible, otherwise everything you hear."""
    if cfg.audio.source == "discord":
        try:
            src = DiscordSource(ring, cfg.audio.discord_process)
            src.start()
            return src, None
        except Exception as exc:
            warning = f"Discord-only audio unavailable ({exc}), using everything you hear"
            log.warning(warning)
    else:
        warning = None
    src = SystemSource(ring, cfg.audio.loopback_device)
    src.start()
    return src, warning
