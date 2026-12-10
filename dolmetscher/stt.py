"""Speech to text with faster-whisper, running locally."""

from __future__ import annotations

import logging
import re
import threading

import numpy as np

log = logging.getLogger(__name__)

# Whisper was trained on subtitled video, so on noise or music it likes to
# "hear" subtitle credits. Known phrases, German ones first.
HALLUCINATIONS = [
    "untertitel im auftrag des zdf", "untertitel der amara.org-community", "untertitelung des zdf",
    "untertitel von stephanie geiges", "vielen dank fürs zuschauen", "danke fürs zuschauen",
    "bis zum nächsten mal", "copyright wdr", "swr 2020", "subtitles by the amara.org community",
    "thanks for watching", "thank you for watching", "please subscribe", "subtitles by",
    "sous-titres réalisés par", "sottotitoli creati dalla comunità amara.org", "продолжение следует",
    "ευχαριστώ που παρακολουθήσατε",
]


def is_hallucination(text: str) -> bool:
    t = re.sub(r"[^\w\s.-]", "", text.lower()).strip()
    if len(t) < 2:
        return True
    return any(h in t for h in HALLUCINATIONS) and len(t) < 80


def _norm(word: str) -> str:
    return re.sub(r"[^\w%]", "", word.lower())


def collapse_repeats(text: str, times: int = 3) -> str:
    """Whisper sometimes loops on noise: "100% 100% 100%", "the game the game the game".
    A number or a short phrase (2 to 4 words) said `times` or more in a row is kept once.
    Single words are what people really repeat ("go go go"), so those are only trimmed
    to three when they go on longer than that."""
    words = text.split()
    norm = [_norm(w) for w in words]
    out, i = [], 0
    while i < len(words):
        for n in range(1, 5):
            unit = norm[i:i + n]
            if len(unit) < n or not any(unit):
                continue
            k = 1
            while norm[i + k * n:i + (k + 1) * n] == unit:
                k += 1
            word_like = n == 1 and re.search(r"[^\W\d_]", unit[0])
            if word_like and k > 4:
                out.extend(words[i:i + 3])
                i += k
                break
            if not word_like and k >= times:
                out.extend(words[i:i + n])
                i += k * n
                break
        else:
            out.append(words[i])
            i += 1
    return " ".join(out)


def is_junk_tail(text: str, no_speech_prob: float, avg_logprob: float) -> bool:
    """A piece with no letters at all (only numbers or signs) that the model itself
    wasn't sure about: typical for noise after someone stopped talking."""
    if re.search(r"[^\W\d_]", text):
        return False
    return no_speech_prob > 0.2 or avg_logprob < -0.6


def has_cuda() -> bool:
    """GPU present AND its libraries load (a GPU alone isn't enough on Windows)."""
    from .gpu import cuda_status

    return cuda_status()[0]


_MODEL_CACHE: dict = {}


class Transcriber:
    def __init__(self, model: str, device: str = "auto", compute_type: str = "auto", cpu_threads: int = 4,
                 download_root: str | None = None, allow_download: bool = True, status=None,
                 cpu_model: str | None = None):
        """cpu_model: smaller model to use if we end up on the CPU (None = same model)."""
        self.model_name = model
        self.cpu_model = cpu_model or model
        self.cpu_threads = cpu_threads
        self.download_root = download_root
        self.allow_download = allow_download
        self.status = status or (lambda s: None)
        self._lock = threading.Lock()
        self.parked = False             # weights moved off the GPU to free its memory
        self._spare: dict = {}          # other models kept in normal memory for quick switching
        self.device, self.compute_type = self._pick_device(device, compute_type)
        if self.device == "cpu":
            self.model_name = self.cpu_model
        self.model = self._load(self.device, self.compute_type)
        if self.device == "cuda":
            try:
                self._warmup()
            except Exception as exc:  # missing cuDNN/cuBLAS DLLs show up here
                self._to_cpu(exc)

    def _to_cpu(self, exc) -> None:
        log.warning("GPU failed (%s). Switching to CPU.", exc)
        self.status(f"GPU failed ({str(exc)[:80]}), switched to CPU. Settings > Basics > Add GPU support can fix it.")
        self.device, self.compute_type = "cpu", "int8"
        self.model_name = self.cpu_model
        self.model = self._load("cpu", "int8")

    def _pick_device(self, device: str, compute_type: str) -> tuple[str, str]:
        if device in ("auto", "cuda"):
            from .gpu import cuda_status

            ok, why = cuda_status()
            if not ok and why != "no NVIDIA GPU":
                self.status(why)
            device = "cuda" if ok else "cpu"
        if compute_type == "auto":
            # int8_float16 keeps VRAM low, which matters with a game running
            compute_type = "int8_float16" if device == "cuda" else "int8"
        return device, compute_type

    def _load(self, device: str, compute_type: str):
        from faster_whisper import WhisperModel

        key = (self.model_name, device, compute_type, self.cpu_threads)
        if key in _MODEL_CACHE:
            model = _MODEL_CACHE.pop(key)
            _MODEL_CACHE[key] = model  # most recently used last
            ct2 = getattr(model, "model", None)
            if ct2 is not None and hasattr(ct2, "model_is_loaded") and not ct2.model_is_loaded:
                ct2.load_model()  # it was parked by an earlier run
            return model
        kwargs = dict(device=device, compute_type=compute_type, cpu_threads=self.cpu_threads, download_root=self.download_root)
        try:
            model = WhisperModel(self.model_name, local_files_only=True, **kwargs)
        except Exception:
            if not self.allow_download:
                raise RuntimeError(f"Whisper model '{self.model_name}' is not downloaded and downloads are disabled")
            self.status(f"Downloading speech model '{self.model_name}' (one time)...")
            model = WhisperModel(self.model_name, **kwargs)
        log.info("Whisper '%s' ready on %s (%s)", self.model_name, device, compute_type)
        _MODEL_CACHE[key] = model
        while len(_MODEL_CACHE) > 2:  # e.g. the normal and the game mode model, never more
            _MODEL_CACHE.pop(next(iter(_MODEL_CACHE)))
        return model

    def _warmup(self) -> None:
        # Must really run the model: on silence the speech filter would skip it
        # and a missing GPU library would only show up later, mid-game.
        noise = (np.random.default_rng(0).standard_normal(16000) * 0.05).astype(np.float32)
        segments, _ = self.model.transcribe(noise, language="en", beam_size=1, vad_filter=False,
                                            without_timestamps=True, condition_on_previous_text=False)
        list(segments)

    def _guarded(self, fn):
        """Run fn(); if the GPU breaks at runtime, switch to CPU and run it again."""
        try:
            return fn()
        except Exception as exc:
            if self.device == "cuda":
                from .gpu import is_cuda_error

                if is_cuda_error(exc):
                    self._to_cpu(exc)
                    return fn()
            raise

    # ------------------------------------------------------------ GPU memory
    def _ct2(self, model=None):
        return getattr(model or self.model, "model", None)

    def park(self) -> bool:
        """Move the model off the GPU (into normal memory), freeing GPU memory for games.
        The next subtitle brings it back by itself in a fraction of a second."""
        with self._lock:
            if self.parked or self.device != "cuda":
                return False
            m = self._ct2()
            if m is None or not hasattr(m, "unload_model"):
                return False
            m.unload_model(to_cpu=True)
            self.parked = True
            log.info("model parked, GPU memory freed")
            return True

    def wake(self) -> None:
        with self._lock:
            self._wake_locked()

    def _wake_locked(self) -> None:
        if self.parked:
            m = self._ct2()
            if m is not None and not m.model_is_loaded:
                m.load_model()
            self.parked = False
            log.info("model back on the GPU")

    def switch(self, model_name: str) -> bool:
        """Use another model size (game mode). The one we leave is parked in normal memory,
        so switching back later is quick and the GPU only ever holds one model."""
        if model_name == self.model_name or self.device != "cuda":
            return False
        new = self._spare.pop(model_name, None)
        if new is None:
            old_name = self.model_name
            self.model_name = model_name  # _load caches under the current name
            try:
                new = self._load(self.device, self.compute_type)
            finally:
                self.model_name = old_name
        with self._lock:
            old, old_name, was_parked = self.model, self.model_name, self.parked
            m_new = self._ct2(new)
            if m_new is not None and hasattr(m_new, "model_is_loaded") and not m_new.model_is_loaded:
                m_new.load_model()
            m_old = self._ct2(old)
            if m_old is not None and hasattr(m_old, "unload_model") and (not hasattr(m_old, "model_is_loaded") or m_old.model_is_loaded):
                m_old.unload_model(to_cpu=True)
            self._spare = {old_name: old}  # at most one spare: memory stays bounded
            self.model, self.model_name, self.parked = new, model_name, False
            if was_parked and m_new is not None and hasattr(m_new, "unload_model"):
                m_new.unload_model(to_cpu=True)  # stay off the GPU until someone talks
                self.parked = True
        log.info("switched to '%s'", model_name)
        return True

    def detect(self, audio16k: np.ndarray, allowed: list[str] | None = None) -> tuple[str, float]:
        """Most likely language, limited to `allowed` (None = any)."""
        with self._lock:
            self._wake_locked()
            _lang, _prob, all_probs = self._guarded(lambda: self.model.detect_language(audio16k[: 16000 * 30]))
        for code, prob in all_probs:
            if not allowed or code in allowed:
                return code, prob
        return (allowed or ["en"])[0], 0.0

    def transcribe(self, audio16k: np.ndarray, language: str | None, task: str = "transcribe",
                   hotwords: str | None = None, fast: bool = False, prompt: str | None = None) -> str:
        """task = 'transcribe' (same language) or 'translate' (into English).
        prompt = what the same person said just before (context, helps a sentence that was
        cut at a pause come out right)."""
        with self._lock:
            self._wake_locked()
            return self._guarded(lambda: self._transcribe(audio16k, language, task, hotwords, fast, prompt))

    def _transcribe(self, audio16k, language, task, hotwords, fast, prompt=None) -> str:
        segments, _info = self.model.transcribe(
            audio16k,
            language=language or None,
            task=task,
            beam_size=1 if fast else 2,  # 2 is ~30% faster than 4 for nearly the same result
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=False,
            without_timestamps=True,
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
            # one retry at most when the first try looks wrong: each retry is GPU work again
            temperature=0.0 if fast else [0.0, 0.5],
            hotwords=hotwords or None,
            initial_prompt=prompt or None,
        )
        parts = []
        for seg in segments:
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -0.8:
                continue
            text = collapse_repeats(seg.text.strip())
            if not text or is_hallucination(text) or is_junk_tail(text, seg.no_speech_prob, seg.avg_logprob):
                continue
            if parts and _norm(text) == _norm(parts[-1]):
                continue  # same piece twice in a row
            parts.append(text)
        return collapse_repeats(" ".join(parts).strip())
