"""Your microphone path.

In "friends" mode Discord's input device is set to the virtual cable
(VB-Cable), and this router normally just passes your real mic through to it.
Muting = we stop passing audio through. That lets us record you, and then play
the translated voice into the same cable so your friends hear it, all without
touching Discord or your game.
"""

from __future__ import annotations

import logging
import threading
import time

import numpy as np

from .audio_util import resample

log = logging.getLogger(__name__)

HOSTAPI_PREFERENCE = ("Windows WASAPI", "MME", "Windows DirectSound")


def find_device(name_hint, kind: str):
    """kind = 'input' or 'output'. name_hint may be an int index, a name part, or ''."""
    import sounddevice as sd

    if name_hint in ("", None):
        return sd.default.device[0 if kind == "input" else 1]
    if isinstance(name_hint, int):
        return name_hint
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    hostapis = sd.query_hostapis()
    matches = [
        (i, d) for i, d in enumerate(sd.query_devices())
        if d[key] > 0 and name_hint.lower() in d["name"].lower()
    ]
    if not matches:
        raise RuntimeError(f"No {kind} device matching {name_hint!r}. Run: python -m dolmetscher devices")

    def rank(item):
        api = hostapis[item[1]["hostapi"]]["name"]
        return HOSTAPI_PREFERENCE.index(api) if api in HOSTAPI_PREFERENCE else 99

    return sorted(matches, key=rank)[0][0]


class SampleFifo:
    """Thread-safe FIFO of samples, bounded so latency can't creep up."""

    def __init__(self, max_samples: int):
        self.max = max_samples
        self._buf = np.zeros(0, dtype=np.float32)
        self._lock = threading.Lock()

    def push(self, audio: np.ndarray) -> None:
        with self._lock:
            self._buf = np.concatenate([self._buf, audio.astype(np.float32, copy=False)])
            if self._buf.size > self.max:
                self._buf = self._buf[-self.max:]

    def pop(self, n: int) -> np.ndarray:
        with self._lock:
            out = self._buf[:n]
            self._buf = self._buf[n:]
        if out.size < n:
            out = np.concatenate([out, np.zeros(n - out.size, dtype=np.float32)])
        return out

    def clear(self) -> None:
        with self._lock:
            self._buf = np.zeros(0, dtype=np.float32)

    def __len__(self) -> int:
        return self._buf.size


class VoiceRouter:
    def __init__(self, mic_device="", cable_device=None):
        self.mic_hint = mic_device
        self.cable_hint = cable_device  # None = no cable, record only
        self.in_rate = 48000
        self.out_rate = 48000
        self._in = None
        self._out = None
        self._recording = False
        self._rec: list[np.ndarray] = []
        self._rec_lock = threading.Lock()
        self.held = False  # True = mic muted towards Discord
        self._pass = SampleFifo(1)
        self._play = SampleFifo(1)
        self._play_done = threading.Event()
        self._play_done.set()

    @property
    def has_cable(self) -> bool:
        return self._out is not None

    @property
    def recording(self) -> bool:
        return self._recording

    def start(self) -> None:
        import sounddevice as sd

        mic = find_device(self.mic_hint, "input")
        self.in_rate = int(sd.query_devices(mic)["default_samplerate"])
        self._in = sd.InputStream(
            device=mic, channels=1, samplerate=self.in_rate, dtype="float32",
            blocksize=int(self.in_rate * 0.01), latency="low", callback=self._on_mic,
        )
        if self.cable_hint:
            cable = find_device(self.cable_hint, "output")
            info = sd.query_devices(cable)
            self.out_rate = int(info["default_samplerate"])
            self._out_channels = min(2, int(info["max_output_channels"]))
            self._pass = SampleFifo(int(self.out_rate * 0.25))  # at most 250 ms behind
            self._play = SampleFifo(int(self.out_rate * 120))
            self._out = sd.OutputStream(
                device=cable, channels=self._out_channels, samplerate=self.out_rate, dtype="float32",
                blocksize=int(self.out_rate * 0.01), latency="low", callback=self._on_cable,
            )
            self._out.start()
            log.info("Mic passthrough: %s -> %s", sd.query_devices(mic)["name"], info["name"])
        self._in.start()

    def stop(self) -> None:
        for s in (self._in, self._out):
            if s is not None:
                s.stop()
                s.close()
        self._in = self._out = None

    # -- audio callbacks (real-time threads, keep them light)
    def _on_mic(self, indata, frames, time_info, status):
        block = indata[:, 0].copy()
        if self._recording:
            with self._rec_lock:
                self._rec.append(block)
        if self._out is not None and not self.held:
            if self.in_rate != self.out_rate:
                block = resample(block, self.in_rate, self.out_rate)
            self._pass.push(block)

    def _on_cable(self, outdata, frames, time_info, status):
        if len(self._play):
            chunk = self._play.pop(frames)
            if not len(self._play):
                self._play_done.set()
        elif not self.held:
            chunk = self._pass.pop(frames)
        else:
            chunk = np.zeros(frames, dtype=np.float32)
        outdata[:] = np.repeat(chunk[:, None], self._out_channels, axis=1)

    # -- control (called from hotkey / worker threads)
    def begin_recording(self) -> None:
        self.held = True
        self._pass.clear()
        with self._rec_lock:
            self._rec = []
        self._recording = True

    def end_recording(self) -> tuple[np.ndarray, int]:
        self._recording = False
        with self._rec_lock:
            audio = np.concatenate(self._rec) if self._rec else np.zeros(0, dtype=np.float32)
            self._rec = []
        return audio, self.in_rate

    def release(self) -> None:
        """Unmute: your real mic goes to Discord again."""
        self._recording = False
        self._pass.clear()
        self.held = False

    def play_to_cable(self, audio: np.ndarray, rate: int, timeout: float = 120) -> None:
        """Blocks until the clip has been played into the cable."""
        if self._out is None:
            return
        audio = resample(audio, rate, self.out_rate)
        tail = np.zeros(int(self.out_rate * 0.25), dtype=np.float32)  # let Discord's gate close softly
        self._play_done.clear()
        self._play.push(np.concatenate([audio, tail]))
        self._play_done.wait(timeout=timeout)
        time.sleep(0.05)
