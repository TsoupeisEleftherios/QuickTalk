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
FULL_FRAMES = 3000                  # Whisper's normal 30 second window (100 frames a second)
SPLIT_THREADS = 2                   # processor threads for the writing part in split mode
PROCESSING = ("gpu", "split", "cpu")


def window_frames(seconds: float) -> int:
    """How much audio the model looks at for a clip of `seconds`.

    Whisper always pads to 30 seconds, so a 2 second sentence costs as much as a 30 second
    one. We give it the clip plus a few seconds of silence after it (it needs to "hear" the
    end), at least 10 seconds: about 3 to 4 times less work, with the same result."""
    import math

    window = max(10.0, min(30.0, math.ceil(seconds + max(3.0, seconds * 0.5))))
    return int(window * 100) // 2 * 2


def max_tokens(seconds: float) -> int:
    """A cap on how much text one clip can produce. Normal speech gives about 4 tokens a
    second, so this never cuts real speech, but it stops the rare endless loop
    ("100% 100% 100% ...") that would keep the GPU busy for a second or more."""
    return int(min(220, 24 + seconds * 12))


class Transcriber:
    """faster-whisper with three ways to share the work:

    gpu    everything on the graphics card (fastest)
    split  the graphics card "listens" (one short burst per sentence), the processor
           "writes" the text on 2 threads. The writing part is what keeps a graphics
           card busy (it makes many tiny steps), so this is the lightest on the GPU.
    cpu    everything on the processor (no graphics card use at all)
    """

    def __init__(self, model: str, device: str = "auto", compute_type: str = "auto", cpu_threads: int = 4,
                 download_root: str | None = None, allow_download: bool = True, status=None,
                 cpu_model: str | None = None, processing: str = "gpu", short_window: bool = True):
        """cpu_model: smaller model to use if we end up on the CPU (None = same model)."""
        self.model_name = model
        self.cpu_model = cpu_model or model
        self.cpu_threads = cpu_threads
        self.download_root = download_root
        self.allow_download = allow_download
        self.status = status or (lambda s: None)
        self.short_window = short_window
        self._lock = threading.Lock()
        self._frames: int | None = None  # window for the clip being worked on
        self.parked = False              # model unloaded to free memory, comes back by itself
        self.decoder = None              # the processor copy that writes the text (split mode)
        self.stats = {"short": 0, "full_retry": 0}
        if processing == "cpu":
            device = "cpu"
        self.device, self.compute_type = self._pick_device(device, compute_type)
        if self.device == "cpu":
            self.model_name = self.cpu_model
        self.processing = "cpu" if self.device == "cpu" else ("split" if processing == "split" else "gpu")
        self.model = self._load(self.model_name, self.device, self.compute_type, self.cpu_threads)
        self._hook(self.model, self.model, to_cpu=False)
        if self.device == "cuda":
            try:
                self._warmup()
            except Exception as exc:  # missing cuDNN/cuBLAS DLLs show up here
                self._to_cpu(exc)
                return
            if self.processing == "split":
                self._start_split()

    # ------------------------------------------------------------ loading
    def _to_cpu(self, exc) -> None:
        log.warning("GPU failed (%s). Switching to CPU.", exc)
        self.status(f"GPU failed ({str(exc)[:80]}), switched to CPU. Settings > Basics > Add GPU support can fix it.")
        self.device, self.compute_type, self.processing, self.decoder = "cpu", "int8", "cpu", None
        self.model_name = self.cpu_model
        self.model = self._load(self.model_name, "cpu", "int8", self.cpu_threads)
        self._hook(self.model, self.model, to_cpu=False)

    def _pick_device(self, device: str, compute_type: str) -> tuple[str, str]:
        if device in ("auto", "cuda"):
            from .gpu import cuda_status

            ok, why = cuda_status()
            if not ok and why != "no NVIDIA GPU":
                self.status(why)
            device = "cuda" if ok else "cpu"
        if compute_type == "auto" or (device == "cpu" and "float16" in compute_type):
            # int8_float16 keeps VRAM low, which matters with a game running
            compute_type = "int8_float16" if device == "cuda" else "int8"
        return device, compute_type

    def _load(self, name: str, device: str, compute_type: str, threads: int):
        from faster_whisper import WhisperModel

        key = (name, device, compute_type, threads)
        if key in _MODEL_CACHE:
            model = _MODEL_CACHE.pop(key)
            _MODEL_CACHE[key] = model  # most recently used last
            ct2 = getattr(model, "model", None)
            if ct2 is not None and hasattr(ct2, "model_is_loaded") and not ct2.model_is_loaded:
                ct2.load_model()  # it was unloaded by an earlier run
            return model
        kwargs = dict(device=device, compute_type=compute_type, cpu_threads=threads, download_root=self.download_root)
        try:
            model = WhisperModel(name, local_files_only=True, **kwargs)
        except Exception:
            if not self.allow_download:
                raise RuntimeError(f"Whisper model '{name}' is not downloaded and downloads are disabled")
            self.status(f"Downloading speech model '{name}' (one time)...")
            model = WhisperModel(name, **kwargs)
        log.info("Whisper '%s' ready on %s (%s, %d threads)", name, device, compute_type, threads)
        _MODEL_CACHE[key] = model
        in_use = {id(getattr(self, "model", None)), id(getattr(self, "decoder", None)), id(model)}
        for old_key in list(_MODEL_CACHE)[:-3]:  # keep at most 3 (main, processor copy, one more)
            if id(_MODEL_CACHE[old_key]) not in in_use:
                _free(_MODEL_CACHE.pop(old_key))
        return model

    def _hook(self, wm, encoder_wm, to_cpu: bool) -> None:
        """Make `wm` use our short window, and (split mode) the graphics card copy's encoder.
        faster-whisper always pads to 30 seconds before encoding: we cut that back here."""
        try:
            from faster_whisper.transcribe import get_ctranslate2_storage
        except Exception:  # very old faster-whisper: leave it as it is
            return

        def encode(features, _enc=encoder_wm, _to_cpu=to_cpu):
            if features.ndim == 2:
                features = np.expand_dims(features, 0)
            frames = self._frames
            if frames and features.shape[-1] > frames:
                features = np.ascontiguousarray(features[..., :frames])
            return _enc.model.encode(get_ctranslate2_storage(features), to_cpu=_to_cpu)

        wm.encode = encode

    def _start_split(self) -> None:
        """Load the processor copy (same model files, nothing to download) and test it."""
        try:
            self.decoder = self._load(self.model_name, "cpu", "int8", SPLIT_THREADS)
            self._hook(self.decoder, self.model, to_cpu=True)
            self._warmup(self.decoder)
            self.processing = "split"
        except Exception as exc:
            log.warning("split mode not possible (%s), using the graphics card only", exc)
            self.decoder, self.processing = None, "gpu"

    def _warmup(self, wm=None) -> None:
        # Must really run the model: on silence the speech filter would skip it
        # and a missing GPU library would only show up later, mid-game.
        noise = (np.random.default_rng(0).standard_normal(16000) * 0.05).astype(np.float32)
        self._frames = window_frames(1.0) if self.short_window else None
        try:
            segments, _ = (wm or self.model).transcribe(noise, language="en", beam_size=1, vad_filter=False,
                                                        without_timestamps=True, condition_on_previous_text=False,
                                                        max_new_tokens=8)
            list(segments)
        finally:
            self._frames = None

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

    # ------------------------------------------------------------ memory: park, wake, switch
    def _ct2(self, model=None):
        return getattr(model or self.model, "model", None)

    def park(self, full: bool = True) -> bool:
        """Free memory while nobody needs the model. The next subtitle brings it back by itself.

        full=False: only the graphics card memory (weights wait in normal memory, back in a
                    fraction of a second), for a quiet moment in a call or a pause
        full=True:  everything (GPU and normal memory), back in about a second, for when
                    you're not in a voice channel at all"""
        with self._lock:
            if self.parked:
                return False
            done = False
            for wm in (self.model, self.decoder):
                m = self._ct2(wm) if wm is not None else None
                on_gpu = wm is self.model and self.device == "cuda"
                if not full and not on_gpu:
                    continue  # light park: processor copies stay ready
                if m is not None and hasattr(m, "unload_model") and getattr(m, "model_is_loaded", True):
                    m.unload_model(to_cpu=not full)
                    done = True
            self.parked = done
            if done:
                log.info("model unloaded, memory freed")
            return done

    def wake(self) -> None:
        with self._lock:
            self._wake_locked()

    def _wake_locked(self) -> None:
        if self.parked:
            for wm in (self.model, self.decoder):
                m = self._ct2(wm) if wm is not None else None
                if m is not None and not getattr(m, "model_is_loaded", True):
                    m.load_model()
            self.parked = False
            log.info("model loaded again")

    def switch(self, model_name: str) -> bool:
        return self.configure(model_name, self.processing)

    def configure(self, model_name: str, processing: str) -> bool:
        """Change model size and/or where it runs (game mode). Loads the new setup first
        (the old one keeps working meanwhile), then swaps, then frees the old one."""
        if self.device != "cuda":
            return False  # processor only: nothing to move
        processing = "split" if processing == "split" else "gpu"
        if (model_name, processing) == (self.model_name, self.processing):
            return False
        new = self.model if model_name == self.model_name else self._load(model_name, "cuda", self.compute_type, self.cpu_threads)
        dec = None
        if processing == "split":
            try:
                dec = self._load(model_name, "cpu", "int8", SPLIT_THREADS)
            except Exception as exc:
                log.warning("split mode not possible (%s)", exc)
                processing = "gpu"
        with self._lock:
            was_parked = self.parked
            old, old_dec = self.model, self.decoder
            for wm in (new, dec):
                m = self._ct2(wm) if wm is not None else None
                if m is not None and not getattr(m, "model_is_loaded", True):
                    m.load_model()
            self._hook(new, new, to_cpu=False)
            if dec is not None:
                self._hook(dec, new, to_cpu=True)
            self.model, self.decoder, self.model_name, self.processing, self.parked = new, dec, model_name, processing, False
            for wm in (old, old_dec):  # free what isn't used anymore (not just moved elsewhere)
                if wm is not None and wm is not new and wm is not dec:
                    _free(wm)
        if was_parked:
            self.park(full=False)  # stay off the GPU until someone talks
        log.info("now: '%s', %s", model_name, processing)
        return True

    # ------------------------------------------------------------ work
    def detect(self, audio16k: np.ndarray, allowed: list[str] | None = None) -> tuple[str, float]:
        """Most likely language, limited to `allowed` (None = any)."""
        with self._lock:
            self._wake_locked()
            self._frames = window_frames(min(30.0, audio16k.size / 16000)) if self.short_window else None
            try:
                _lang, _prob, all_probs = self._guarded(lambda: self.model.detect_language(audio16k[: 16000 * 30]))
            finally:
                self._frames = None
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
        seconds = min(30.0, audio16k.size / 16000)
        if self.short_window:
            self._frames = window_frames(seconds)
            try:
                text, unsure = self._run(audio16k, language, task, hotwords, fast, prompt, seconds)
            finally:
                self._frames = None
            self.stats["short"] += 1
            if not unsure or fast:
                return text
            # the model wasn't sure with the short window: one more try with the full 30 seconds
            self.stats["full_retry"] += 1
        text, _unsure = self._run(audio16k, language, task, hotwords, fast, prompt, seconds)
        return text

    def _run(self, audio16k, language, task, hotwords, fast, prompt, seconds) -> tuple[str, bool]:
        wm = self.decoder if (self.processing == "split" and self.decoder is not None) else self.model
        segments, _info = wm.transcribe(
            audio16k,
            language=language or None,
            task=task,
            # on the graphics card more beams cost almost nothing (one batch) and pick better
            # words; on the processor every beam is real work, so 2 there
            beam_size=1 if fast else (4 if self.device == "cuda" and wm is self.model else 2),
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=False,
            without_timestamps=True,
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
            # one retry at most when the first try looks wrong: each retry is work again
            temperature=0.0 if fast else [0.0, 0.5],
            max_new_tokens=max_tokens(seconds),
            hotwords=hotwords or None,
            initial_prompt=prompt or None,
        )
        parts, unsure = [], False
        for seg in segments:
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -0.8:
                continue
            if seg.avg_logprob < -1.0 or getattr(seg, "compression_ratio", 0) > 2.4:
                unsure = True
            text = collapse_repeats(seg.text.strip())
            if not text or is_hallucination(text) or is_junk_tail(text, seg.no_speech_prob, seg.avg_logprob):
                continue
            if parts and _norm(text) == _norm(parts[-1]):
                continue  # same piece twice in a row
            parts.append(text)
        return collapse_repeats(" ".join(parts).strip()), unsure


def _free(wm) -> None:
    """Really give the memory back (GPU and normal), not just move it."""
    m = getattr(wm, "model", None)
    try:
        if m is not None and hasattr(m, "unload_model") and getattr(m, "model_is_loaded", True):
            m.unload_model(to_cpu=False)
    except Exception:
        pass
