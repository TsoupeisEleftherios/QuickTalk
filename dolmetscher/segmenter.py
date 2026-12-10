"""Turns audio into utterances ("who said what").

SpeakerSegmenter : driven by Discord's own speaking events, so every
                   utterance has a name and game noise is ignored.
VadSegmenter     : fallback without Discord names (speech detector only).

Both produce events through poll(now):
  ("partial", utterance)  live preview of a sentence still being spoken
  ("final", utterance)    sentence is done
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field

import numpy as np

from .sources import AudioRing
from .vad import SpeechSegmenter

_ids = itertools.count(1)


@dataclass
class Utterance:
    start: float
    speakers: list = field(default_factory=list)  # user ids in speaking order
    end: float | None = None
    id: int = field(default_factory=lambda: next(_ids))
    audio: np.ndarray | None = None
    voiced: float = 0.0  # seconds at least one person was marked as speaking
    last_partial: float = 0.0
    continued: bool = False  # True when cut from a longer monologue (starts at a cut)
    cut: bool = False        # True when this piece ends at a cut (talk goes on)


def quietest_point(audio: np.ndarray, rate: int = 16000, frame_s: float = 0.02) -> tuple[float, float]:
    """Where in `audio` is it quietest (a breath, a pause between words)?
    Returns (seconds from the start, how quiet compared to the typical loudness, 0..1+)."""
    n = int(rate * frame_s)
    frames = audio.size // n
    if frames < 8:
        return audio.size / rate, 1.0
    rms = np.sqrt(np.mean(audio[: frames * n].reshape(frames, n).astype(np.float32) ** 2, axis=1) + 1e-12)
    smooth = np.convolve(rms, np.ones(5) / 5, mode="same")  # 100 ms: a real pause, not one quiet frame
    i = int(np.argmin(smooth[2:-2])) + 2
    typical = float(np.median(rms)) or 1e-6
    return (i + 0.5) * frame_s, float(smooth[i]) / typical


class SpeakerSegmenter:
    """Long talk is not cut blindly at a fixed length (which splits words and confuses
    the recogniser): after soft_len seconds it is cut at the next real pause, and at
    max_len at the quietest moment of the last two seconds."""

    def __init__(self, ring: AudioRing, end_gap: float = 0.35, pre_roll: float = 0.3,
                 post_roll: float = 0.45, max_len: float = 12.0, min_speech: float = 0.35,
                 preview_interval: float | None = 1.2, soft_len: float = 4.5):
        self.ring = ring
        self.soft_len = min(soft_len, max_len)
        self._last_look = 0.0
        self.end_gap = end_gap
        self.pre = pre_roll
        self.post = post_roll
        self.max_len = max_len
        self.min_speech = min_speech
        self.preview_interval = preview_interval
        self._lock = threading.Lock()
        self._active: dict[str, float] = {}
        self._current: Utterance | None = None
        self._quiet_since: float | None = None
        self._voiced_since = 0.0
        self._closing: list[Utterance] = []

    def on_speaking(self, uid: str, started: bool, t: float) -> None:
        with self._lock:
            if started:
                if uid in self._active:
                    return
                if not self._active:
                    self._voiced_since = t
                self._active[uid] = t
                if self._current is None:
                    self._current = Utterance(start=t)
                if uid not in self._current.speakers:
                    self._current.speakers.append(uid)
                self._quiet_since = None
            else:
                if self._active.pop(uid, None) is None or self._current is None:
                    return
                if not self._active:
                    self._current.voiced += t - max(self._voiced_since, self._current.start)
                    self._quiet_since = t

    def poll(self, now: float) -> list[tuple[str, Utterance]]:
        out = []
        with self._lock:
            cur = self._current
            if cur is not None:
                if not self._active and self._quiet_since is not None and now - self._quiet_since >= self.end_gap:
                    cur.end = self._quiet_since
                    self._closing.append(cur)
                    self._current = None
                    self._quiet_since = None
                elif (now - cur.start >= self.soft_len and now - self._last_look >= 0.25
                      and (at := self._pause_to_cut(cur, now)) is not None):
                    # long talk: finish this piece at a pause, keep going with the same people
                    cur.end = at
                    cur.cut = True
                    if self._active:
                        cur.voiced += at - max(self._voiced_since, cur.start)
                        self._voiced_since = at
                    self._closing.append(cur)
                    self._current = Utterance(start=at, speakers=list(self._active) or list(cur.speakers),
                                              continued=True)
                elif (self.preview_interval and now - cur.start >= 0.9
                      and now - cur.last_partial >= self.preview_interval):
                    cur.last_partial = now
                    cur.audio = self.ring.extract(cur.start - self.pre, now)
                    out.append(("partial", cur))

            # wait for the tail of the audio to arrive before cutting
            still = []
            for utt in self._closing:
                # at a cut the pieces only touch (no overlap = no word shown twice)
                post = 0.05 if utt.cut else self.post
                if now >= utt.end + post:
                    if utt.voiced >= self.min_speech:
                        pre = 0.05 if utt.continued else self.pre
                        utt.audio = self.ring.extract(utt.start - pre, utt.end + post)
                        if utt.audio.size:
                            out.append(("final", utt))
                else:
                    still.append(utt)
            self._closing = still
        return out

    def _pause_to_cut(self, cur: Utterance, now: float) -> float | None:
        """A time to cut the current piece, or None to keep listening."""
        self._last_look = now
        hard = now - cur.start >= self.max_len
        look = 2.0 if hard else 1.5
        # never cut a piece shorter than about 60% of the target (too short = less context, more errors)
        earliest = cur.start + max(1.0, 0.6 * self.soft_len)
        t0, t1 = max(earliest, now - look), now - 0.25  # the newest audio may still be arriving
        if t1 - t0 < 0.3:
            return now if hard else None
        audio = self.ring.extract(t0, t1)
        if audio.size < 0.8 * (t1 - t0) * 16000:
            # gaps in the audio mean Discord played nothing there: that is a pause
            return t1 if audio.size == 0 or hard else None
        offset, quiet = quietest_point(audio)
        if hard or quiet < 0.25:
            return t0 + offset
        return None

    def reset(self) -> None:
        with self._lock:
            self._active.clear()
            self._current = None
            self._quiet_since = None
            self._closing = []


class VadSegmenter:
    """No Discord names: cut on speech pauses. Fed by the ring's listener hook."""

    def __init__(self, ring: AudioRing, aggressiveness=2, min_speech_ms=350, end_silence_ms=450,
                 max_segment_s=8.0, preview_interval: float | None = 0.9):
        self.vad = SpeechSegmenter(aggressiveness, min_speech_ms, end_silence_ms, max_segment_s)
        self.preview_interval = preview_interval
        self._lock = threading.Lock()
        self._done: list[tuple[np.ndarray, int | None]] = []  # (audio, id of the preview it replaces)
        self._current: Utterance | None = None
        self._buf: list[np.ndarray] = []
        self._last_audio = 0.0
        ring.listeners.append(self._feed)

    def _feed(self, block: np.ndarray, t0: float) -> None:
        with self._lock:
            self._last_audio = t0 + block.size / 16000
            was = self.vad.in_speech
            cur = self._current
            done = self.vad.feed(block)
            for i, seg in enumerate(done):
                # the first finished piece is the sentence whose preview is on screen: same id,
                # so the final text replaces the preview instead of showing up twice
                self._done.append((seg, cur.id if (cur is not None and i == 0) else None))
            if self.vad.in_speech:
                if not was or done or self._current is None:
                    self._current = Utterance(start=t0)
                    self._buf = []
                self._buf.append(block)
            else:
                self._current = None
                self._buf = []

    def on_speaking(self, *args) -> None:  # interface parity
        pass

    def poll(self, now: float) -> list[tuple[str, Utterance]]:
        out = []
        with self._lock:
            # loopback goes silent (no callbacks at all) when nothing plays
            if self.vad.in_speech and now - self._last_audio > 0.4:
                seg = self.vad.flush()
                if seg is not None:
                    self._done.append((seg, self._current.id if self._current else None))
                self._current = None
                self._buf = []
            for seg, uid in self._done:
                u = Utterance(start=now - seg.size / 16000, end=now)
                if uid is not None:
                    u.id = uid
                u.audio, u.voiced = seg, seg.size / 16000
                out.append(("final", u))
            self._done = []
            cur = self._current
            if (cur is not None and self.preview_interval and self._buf
                    and now - cur.start >= 0.9 and now - cur.last_partial >= self.preview_interval):
                cur.last_partial = now
                cur.audio = np.concatenate(self._buf)
                out.append(("partial", cur))
        return out

    def reset(self) -> None:
        with self._lock:
            self.vad.reset()
            self._done, self._buf, self._current = [], [], None
