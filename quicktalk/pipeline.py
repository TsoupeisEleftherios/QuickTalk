"""Turns utterances into subtitles.

Per utterance: pick the language (per-friend setting, single language, or
detection limited to your friends' languages, remembered per speaker), then
the fastest path to the target language:
  same language as target -> just transcribe
  into English            -> Whisper translates directly (one pass)
  anything else           -> transcribe + translation engine

Finished sentences always beat live previews in the queue, and stale previews
are dropped, so subtitles never fall behind.
"""

from __future__ import annotations

import collections
import itertools
import logging
import queue
import threading
import time
from collections import defaultdict

from .config import resolved_engine

log = logging.getLogger(__name__)

PRIO_FINAL, PRIO_PARTIAL = 0, 1
LINE_MAX_CHARS = 150     # a growing line starts fresh after this many characters
LINE_OPEN_S = 8.0        # a piece joins the speaker's line only if the line is this fresh
SILENT_RMS = 0.003       # quieter than this (about -50 dB): nobody is really talking


def apply_fixes(text: str, fixes: dict) -> str:
    """Your own corrections (Settings > Advanced > Word fixes): whole words or phrases,
    any capitalisation. "water" -> "Wasser" also turns "Water" into "Wasser"."""
    import re

    for wrong, right in fixes.items():
        wrong = wrong.strip()
        if not wrong:
            continue
        pattern = re.compile(r"(?<!\w)" + re.escape(wrong) + r"(?!\w)", re.IGNORECASE)
        text = pattern.sub(lambda m, r=right: r[:1].upper() + r[1:] if m.group(0)[:1].isupper() and r else r, text)
    return re.sub(r"\s{2,}", " ", text).strip()


def loudness(audio) -> float:
    """How loud the loudest tenth of the audio is (RMS of 20 ms frames)."""
    import numpy as np

    n = 320
    frames = audio.size // n
    if frames == 0:
        return 0.0
    rms = np.sqrt(np.mean(audio[: frames * n].reshape(frames, n) ** 2, axis=1))
    return float(np.percentile(rms, 90))
STICKY_AFTER = 2        # same language detected this many times in a row -> trust it
RECHECK_EVERY = 8       # but double check every Nth utterance


class LanguagePicker:
    def __init__(self, cfg):
        self.allowed = [c for c in cfg.languages.friends if c != "auto"]
        self.auto_any = "auto" in cfg.languages.friends
        self.overrides = {k.lower(): v for k, v in dict(cfg.friends).items() if v and v != "auto"}
        self._history: dict[str, list[str]] = defaultdict(list)
        self._count: dict[str, int] = defaultdict(int)
        self.last: str | None = None  # the language heard most recently (talk-back answers in it)

    def fixed(self) -> str | None:
        if len(self.allowed) == 1 and not self.auto_any:
            return self.allowed[0]
        return None

    def override_for(self, names: list[str]) -> str | None:
        for n in names:
            if n and n.lower() in self.overrides:
                return self.overrides[n.lower()]
        return None

    def sticky(self, key: str) -> str | None:
        hist = self._history.get(key, [])
        if len(hist) >= STICKY_AFTER and len(set(hist[-STICKY_AFTER:])) == 1:
            if self._count[key] % RECHECK_EVERY != 0:
                return hist[-1]
        return None

    def pick(self, key: str, names: list[str], audio, stt, allow_detect: bool = True,
             profile_lang: str | None = None) -> str | None:
        # a friend's own setting wins, then the old name-based setting, then the global one
        lang = profile_lang or self.override_for(names) or self.fixed()
        if lang:
            return lang
        self._count[key] += 1
        lang = self.sticky(key)
        if lang or not allow_detect:
            return lang or (self._history[key][-1] if self._history.get(key) else None)
        lang, prob = stt.detect(audio, None if self.auto_any else self.allowed)
        if prob >= 0.5 or not self._history.get(key):
            self._history[key] = (self._history[key] + [lang])[-4:]
        self.last = lang
        return lang


class Pipeline:
    def __init__(self, cfg, stt, translator, emit, profiles=None):
        """emit(event: dict) receives every subtitle update."""
        self.cfg = cfg
        self.stt = stt
        self.mt = translator
        self.emit = emit
        self.engine = resolved_engine(cfg)
        self.target = cfg.languages.translate_to
        self.hotwords = cfg.languages.vocabulary.strip() or None
        self.fixes = {k: v for k, v in dict(cfg.get("fixes", {})).items() if k.strip()}
        self.langs = LanguagePicker(cfg)
        self.names: dict[str, str] = {}
        self.aliases = {k.lower(): v for k, v in dict(cfg.aliases).items()}
        self.profiles = profiles  # remembered friends (by Discord ID), optional
        self._q: queue.PriorityQueue = queue.PriorityQueue()
        self._seq = itertools.count()
        self._finalized: collections.OrderedDict = collections.OrderedDict()  # bounded, see submit()
        self._latest_partial: dict[int, float] = {}
        self._stop = threading.Event()
        self._missing_pairs: set = set()
        self._lines: dict[tuple, dict] = {}  # speaker(s) -> the line they are still adding to
        self.stats = {"delays": collections.deque(maxlen=20), "work": collections.deque(maxlen=20), "skipped": 0}
        self.thread = threading.Thread(target=self._run, name="pipeline", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put((-1, 0, None))

    def set_names(self, members: dict[str, str]) -> None:
        self.names = dict(members)

    def speaker_names(self, uids: list[str]) -> list[str]:
        out = []
        for uid in uids:
            name = self.names.get(uid, "")
            if name:
                name = self.aliases.get(name.lower(), name)
            if self.profiles is not None:
                name = self.profiles.display(uid, name)
            out.append(name)
        return out

    def speaker_color(self, uids: list[str]) -> str | None:
        if self.profiles is None or not uids:
            return None
        return self.profiles.color(uids[0])

    # -- queue
    def submit(self, kind: str, utt) -> None:
        if kind == "final":
            self._finalized[utt.id] = True
            while len(self._finalized) > 500:  # long sessions: don't grow forever
                self._finalized.popitem(last=False)
            self._q.put((PRIO_FINAL, next(self._seq), (kind, utt, utt.audio)))
        else:
            stamp = time.monotonic()
            self._latest_partial[utt.id] = stamp
            self._q.put((PRIO_PARTIAL, next(self._seq), (kind, utt, utt.audio, stamp)))

    def backlog(self) -> int:
        return self._q.qsize()

    def _run(self) -> None:
        while not self._stop.is_set():
            _p, _n, job = self._q.get()
            if job is None:
                break
            try:
                if job[0] == "partial":
                    _, utt, audio, stamp = job
                    if utt.id in self._finalized or self._latest_partial.get(utt.id) != stamp:
                        continue  # outdated preview
                    if self._q.qsize() > 0 and any(item[0] == PRIO_FINAL for item in list(self._q.queue)):
                        continue  # a finished sentence is waiting, it matters more
                    self._process(utt, audio, final=False)
                else:
                    _, utt, audio = job
                    self._process(utt, audio, final=True)
                    self._latest_partial.pop(utt.id, None)
            except Exception as exc:
                log.exception("subtitle job failed")
                self.emit({"type": "status", "text": f"Error: {exc}"})

    # -- the actual work
    def _translate_text(self, text: str, src: str) -> str:
        try:
            return self.mt.translate(text, src, self.target)
        except Exception as exc:
            if (src, self.target) not in self._missing_pairs:
                self._missing_pairs.add((src, self.target))
                self.emit({"type": "status", "text": f"No translation for {src}->{self.target}: {exc}"})
            return text

    def summary(self) -> dict:
        """Speed numbers for the settings window."""
        d, w = list(self.stats["delays"]), list(self.stats["work"])
        return {"delay": sum(d) / len(d) if d else None, "work": sum(w) / len(w) if w else None,
                "lines": len(d), "skipped": self.stats["skipped"]}

    def _process(self, utt, audio, final: bool) -> None:
        t_start = time.monotonic()
        line_key = tuple(utt.speakers) or ("_room",)
        if final and loudness(audio) < SILENT_RMS:
            # Discord said "talking" but nothing audible came (a cough cut by noise suppression,
            # a muted mic): skip it before it costs any GPU work
            self.stats["skipped"] += 1
            if not getattr(utt, "cut", False):
                self._lines.pop(line_key, None)
            return
        line = self._lines.get(line_key) if (final and getattr(utt, "continued", False)) else None
        if line and time.monotonic() - line["t"] > LINE_OPEN_S:
            line = None
        prompt = line["text"][-200:] if line else None
        names = self.speaker_names(utt.speakers)
        key = utt.speakers[0] if utt.speakers else "_room"
        profile_lang = self.profiles.language(key) if (self.profiles is not None and utt.speakers) else None
        lang = self.langs.pick(key, names, audio, self.stt, allow_detect=final or len(self.langs.allowed) > 1,
                               profile_lang=profile_lang)
        if lang is None:
            lang = self.langs.allowed[0] if self.langs.allowed else self.stt.detect(audio)[0]
        fast = not final
        original = None

        if lang == self.target:
            text = self.stt.transcribe(audio, lang, "transcribe", self.hotwords, fast, prompt)
        elif self.engine == "whisper":
            if final and self.cfg.languages.show_original:
                original = self.stt.transcribe(audio, lang, "transcribe", self.hotwords, fast)
                if not original:
                    if final:
                        self.emit({"type": "drop", "id": utt.id})  # remove its preview too
                    return
            text = self.stt.transcribe(audio, lang, "translate", self.hotwords, fast, prompt)
        else:
            original = self.stt.transcribe(audio, lang, "transcribe", self.hotwords, fast)
            text = self._translate_text(original, lang) if original else ""

        if text and self.fixes:
            text = apply_fixes(text, self.fixes)
        if not text:
            if final:
                self.emit({"type": "drop", "id": utt.id})
                if not getattr(utt, "cut", False):
                    self._lines.pop(line_key, None)
            return
        line_id = utt.id
        if final:
            # Long talk comes in pieces cut at pauses: they grow the speaker's current line
            # instead of each starting a new one, so it reads like one subtitle.
            if line and len(line["text"]) + len(text) < LINE_MAX_CHARS:
                line_id, text = line["id"], f"{line['text']} {text}"
                if original and line.get("original"):
                    original = f"{line['original']} {original}"
            if getattr(utt, "cut", False):
                self._lines[line_key] = {"id": line_id, "text": text, "original": original, "t": time.monotonic()}
            else:
                self._lines.pop(line_key, None)
            self.stats["work"].append(time.monotonic() - t_start)
            if utt.end is not None:
                self.stats["delays"].append(max(0.0, time.monotonic() - utt.end))
        self.emit({
            "type": "final" if final else "partial",
            "id": line_id,
            "speakers": [n for n in names if n],
            "speaker_ids": list(utt.speakers),
            "color": self.speaker_color(utt.speakers),
            "text": text,
            "original": original if self.cfg.languages.show_original else None,
            "lang": lang,
            "latency": round(time.monotonic() - t_start, 2),
        })
