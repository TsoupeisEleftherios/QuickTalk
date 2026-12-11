"""AMD and Intel graphics cards (experimental): Whisper through DirectML.

QuickTalk's main speech engine (faster-whisper / CTranslate2) only uses NVIDIA cards.
DirectML is Microsoft's DirectX 12 compute layer: it runs on any recent AMD, Intel or
NVIDIA graphics card. Here Whisper runs as ONNX models (the same OpenAI weights,
converted, from huggingface.co/Xenova) in ONNX Runtime with DirectML.

Opt-in: Settings > Basics > Runs on > AMD / Intel graphics card. If anything fails it
switches to the processor by itself and says so.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

# quality preset -> ONNX model (DirectML has no int8 speed-up, so fp16 weights)
DML_MODELS = {"base": "Xenova/whisper-base", "small": "Xenova/whisper-small", "medium": "Xenova/whisper-medium",
              "large-v3": "Xenova/whisper-medium"}  # large is too big for most cards without NVIDIA's int8
FILES = ["onnx/encoder_model_fp16.onnx", "onnx/decoder_model_merged_fp16.onnx", "config.json",
         "generation_config.json", "tokenizer.json", "preprocessor_config.json"]
VENDORS = {"10DE": "NVIDIA", "1002": "AMD", "1022": "AMD", "8086": "Intel"}
_GPU_CACHE: list | None = None


def graphics_cards() -> list[tuple[str, str]]:
    """[(name, vendor)] of the graphics cards Windows knows (asked once, about a second)."""
    global _GPU_CACHE
    if _GPU_CACHE is not None:
        return _GPU_CACHE
    cards: list[tuple[str, str]] = []
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name + '|' + $_.PNPDeviceID }"],
                capture_output=True, text=True, timeout=15, creationflags=0x08000000).stdout
            for line in out.splitlines():
                name, _, pnp = line.partition("|")
                ven = pnp.upper().split("VEN_")[1][:4] if "VEN_" in pnp.upper() else ""
                if name.strip() and "basic display" not in name.lower() and "remote" not in name.lower():
                    cards.append((name.strip(), VENDORS.get(ven, "other")))
        except Exception as exc:
            log.info("graphics card list unavailable: %s", exc)
    _GPU_CACHE = cards
    return cards


def available() -> bool:
    """Is DirectML in this build? (QuickTalk.exe has it, from source: pip install onnxruntime-directml)"""
    try:
        import onnxruntime as ort

        return "DmlExecutionProvider" in ort.get_available_providers()
    except Exception:
        return False


def _np_type(ort_type: str):
    return {"tensor(float16)": np.float16, "tensor(float)": np.float32, "tensor(int64)": np.int64,
            "tensor(int32)": np.int32, "tensor(bool)": np.bool_}.get(ort_type, np.float32)


class OnnxWhisper:
    """Just what QuickTalk needs from Whisper: transcribe / translate one clip, detect its language."""

    def __init__(self, folder: str | Path, providers: list[str] | None = None):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        folder = Path(folder)
        self.config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        self.gen = json.loads((folder / "generation_config.json").read_text(encoding="utf-8"))
        pre = json.loads((folder / "preprocessor_config.json").read_text(encoding="utf-8"))
        self.n_mels = int(pre.get("feature_size", 80))
        self.tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
        opts = ort.SessionOptions()
        opts.enable_mem_pattern = False  # DirectML needs these two
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.log_severity_level = 3
        providers = providers or (["DmlExecutionProvider", "CPUExecutionProvider"] if available() else ["CPUExecutionProvider"])
        self.enc = ort.InferenceSession(str(folder / FILES[0]), opts, providers=providers)
        self.dec = ort.InferenceSession(str(folder / FILES[1]), opts, providers=providers)
        self.on_gpu = "DmlExecutionProvider" in self.enc.get_providers() and "DmlExecutionProvider" in self.dec.get_providers()
        self._lock = threading.Lock()
        self.heads = int(self.config.get("decoder_attention_heads", 8))
        self.head_dim = int(self.config.get("d_model", 512)) // self.heads
        self.eos = int(self.gen.get("eos_token_id", 50257))
        self.sot = int(self.gen.get("decoder_start_token_id", 50258))
        self.no_ts = int(self.gen.get("no_timestamps_token_id", 50363))
        self.lang_to_id = {k.strip("<|>"): int(v) for k, v in (self.gen.get("lang_to_id") or {}).items()}
        if not self.lang_to_id:  # older configs: read them from the tokenizer
            from .languages import LANGUAGES

            for code in LANGUAGES:
                tid = self.tok.token_to_id(f"<|{code}|>")
                if tid is not None:
                    self.lang_to_id[code] = tid
        self.task_to_id = {k: int(v) for k, v in (self.gen.get("task_to_id") or {}).items()} or {
            t: self.tok.token_to_id(f"<|{t}|>") for t in ("transcribe", "translate") if self.tok.token_to_id(f"<|{t}|>")}
        self.no_speech = self.tok.token_to_id("<|nospeech|>") or self.tok.token_to_id("<|nocaptions|>")
        self.suppress = [int(t) for t in self.gen.get("suppress_tokens") or [] if int(t) >= 0]
        self.begin_suppress = [int(t) for t in self.gen.get("begin_suppress_tokens") or []]
        self.prev = self.tok.token_to_id("<|startofprev|>")
        self._enc_in = self.enc.get_inputs()[0]
        self._dec_inputs = {i.name: i for i in self.dec.get_inputs()}
        self._dec_outputs = [o.name for o in self.dec.get_outputs()]

    # ------------------------------------------------------------ pieces
    def features(self, audio16k: np.ndarray) -> np.ndarray:
        from faster_whisper.audio import pad_or_trim
        from faster_whisper.feature_extractor import FeatureExtractor

        if getattr(self, "_fe", None) is None:  # made once (its mel filters)
            self._fe = FeatureExtractor(feature_size=self.n_mels)
        return pad_or_trim(self._fe(audio16k[: 16000 * 30]), 3000).astype(np.float32)

    def encode(self, feats: np.ndarray) -> np.ndarray:
        x = feats[None].astype(_np_type(self._enc_in.type))
        return self.enc.run(None, {self._enc_in.name: x})[0]

    def _empty_past(self) -> dict:
        past = {}
        for name, meta in self._dec_inputs.items():
            if name.startswith("past_key_values."):
                shape = list(meta.shape) if meta.shape else []
                heads = shape[1] if len(shape) == 4 and isinstance(shape[1], int) else self.heads
                dim = shape[3] if len(shape) == 4 and isinstance(shape[3], int) else self.head_dim
                past[name] = np.zeros((1, heads, 0, dim), dtype=_np_type(meta.type))
        return past

    def _step(self, ids: list[int], hidden: np.ndarray, past: dict, use_cache: bool, all_positions=False):
        """One decoder pass. Without the cache: the whole prompt, everything comes back.
        With it: one new token, and the encoder part of the cache is kept from the first pass
        (the merged model returns placeholders for it), so only the small part is fetched."""
        feeds = {}
        for name, meta in self._dec_inputs.items():
            if name == "input_ids":
                feeds[name] = np.array([ids], dtype=_np_type(meta.type))
            elif name == "encoder_hidden_states":
                feeds[name] = hidden.astype(_np_type(meta.type))
            elif name == "use_cache_branch":
                feeds[name] = np.array([use_cache], dtype=np.bool_)
            elif name in past:
                feeds[name] = past[name]
        wanted = [n for n in self._dec_outputs if not (use_cache and ".encoder." in n)]
        outs = dict(zip(wanted, self.dec.run(wanted, feeds)))
        new_past = dict(past)
        for name, value in outs.items():
            if name.startswith("present."):
                new_past["past_key_values." + name[len("present."):]] = value
        logits = outs["logits"][0]
        return (logits if all_positions else logits[-1]).astype(np.float32), new_past

    def _prompt(self, language: str | None, task: str, prompt: str | None) -> list[int]:
        ids = []
        if prompt and self.prev is not None:
            ids = [self.prev] + self.tok.encode(" " + prompt.strip(), add_special_tokens=False).ids[-200:]
        ids.append(self.sot)
        if language and language in self.lang_to_id:
            ids.append(self.lang_to_id[language])
        if task in self.task_to_id:
            ids.append(self.task_to_id[task])
        ids.append(self.no_ts)
        return ids

    # ------------------------------------------------------------ what QuickTalk calls
    def detect(self, audio16k: np.ndarray, allowed: list[str] | None = None) -> tuple[str, float]:
        with self._lock:
            hidden = self.encode(self.features(audio16k))
            logits, _ = self._step([self.sot], hidden, self._empty_past(), False)
        codes = [c for c in self.lang_to_id if not allowed or c in allowed] or list(self.lang_to_id)
        scores = np.array([logits[self.lang_to_id[c]] for c in codes], dtype=np.float64)
        probs = np.exp(scores - scores.max())
        probs /= probs.sum()
        best = int(probs.argmax())
        return codes[best], float(probs[best])

    def generate(self, audio16k: np.ndarray, language: str | None, task: str = "transcribe",
                 max_new_tokens: int = 120, prompt: str | None = None) -> tuple[str, float, float]:
        """(text, average log probability, no-speech probability). Greedy, without timestamps."""
        with self._lock:
            hidden = self.encode(self.features(audio16k))
            ids = self._prompt(language, task, prompt)
            past = self._empty_past()
            every, past = self._step(ids, hidden, past, False, all_positions=True)
            no_speech = 0.0
            if self.no_speech is not None:
                at_sot = every[ids.index(self.sot)]
                p = np.exp(at_sot - at_sot.max())
                no_speech = float(p[self.no_speech] / p.sum())
            logits = every[-1]
            out, logps = [], []
            for n in range(max_new_tokens):
                logits = logits.copy()
                if self.suppress:
                    logits[self.suppress] = -np.inf
                logits[self.eos + 1:] = -np.inf  # no special tokens, no timestamps
                if n == 0 and self.begin_suppress:
                    logits[self.begin_suppress] = -np.inf
                token = int(np.argmax(logits))
                lse = logits.max() + np.log(np.exp(logits - logits.max()).sum())
                logps.append(float(logits[token] - lse))
                if token == self.eos:
                    break
                out.append(token)
                logits, past = self._step([token], hidden, past, True)
        text = self.tok.decode(out, skip_special_tokens=True).strip()
        return text, (sum(logps) / len(logps) if logps else 0.0), no_speech


def download(model: str, cache_dir: str, status=None, allow_download: bool = True) -> Path:
    """The ONNX files for a model size (one time, from huggingface.co). Returns their folder."""
    from huggingface_hub import hf_hub_download

    repo = DML_MODELS.get(model, DML_MODELS["small"])
    folder = None
    for i, name in enumerate(FILES):
        try:
            path = hf_hub_download(repo, name, cache_dir=cache_dir, local_files_only=True)
        except Exception:
            if not allow_download:
                raise RuntimeError(f"the {repo} model isn't downloaded and downloads are disabled")
            if status and i == 0:
                status(f"Downloading the {model} model for your graphics card (one time)...")
            path = hf_hub_download(repo, name, cache_dir=cache_dir)
        if name == "config.json":
            folder = Path(path).parent
    return folder


AUTO_NAMES = ("radeon", "arc")  # cards "auto" uses by itself, Intel UHD/Iris only when you pick it


def auto_card() -> str | None:
    """Name of an AMD or Intel Arc card that 'auto' should use, if DirectML is here."""
    if not available():
        return None
    for name, vendor in graphics_cards():
        if vendor in ("AMD", "Intel") and any(k in name.lower() for k in AUTO_NAMES):
            return name
    return None


class DmlTranscriber:
    """Same face as stt.Transcriber, for AMD / Intel cards. Greedy decoding (no beam search),
    the full 30 s window (these ONNX models can't take a shorter one)."""

    device = "dml"
    processing = "dml"
    decoder = None
    short_window = False

    def __init__(self, model: str, download_root: str, allow_download: bool = True, status=None):
        self.model_name = model if model in DML_MODELS else "small"
        self.download_root = download_root
        self.allow_download = allow_download
        self.status = status or (lambda s: None)
        self.stats = {"short": 0, "full_retry": 0}
        self.parked = False
        self._lock = threading.Lock()
        self._folder = download(self.model_name, download_root, self.status, allow_download)
        self.model = OnnxWhisper(self._folder)
        if not self.model.on_gpu:
            raise RuntimeError("DirectML isn't available on this PC")
        self._warmup()

    def _warmup(self) -> None:
        noise = (np.random.default_rng(0).standard_normal(16000) * 0.05).astype(np.float32)
        self.model.generate(noise, "en", max_new_tokens=4)

    def park(self, full: bool = True) -> bool:
        """Only the full rest (you left the voice channel): loading the model back onto an AMD /
        Intel card takes a few seconds, too slow for a short quiet moment in a call."""
        with self._lock:
            if self.parked or not full:
                return False
            self.model = None  # sessions closed: the graphics card memory is given back
            self.parked = True
            return True

    def wake(self) -> None:
        with self._lock:
            self._wake_locked()

    def _wake_locked(self) -> None:
        if self.parked:
            self.model = OnnxWhisper(self._folder)
            self.parked = False

    def switch(self, model_name: str) -> bool:
        return self.configure(model_name, "dml")

    def configure(self, model_name: str, processing: str) -> bool:
        if model_name == self.model_name or model_name not in DML_MODELS:
            return False
        with self._lock:
            folder = download(model_name, self.download_root, self.status, self.allow_download)
            model = OnnxWhisper(folder)
            self.model, self._folder, self.model_name, self.parked = model, folder, model_name, False
        return True

    def detect(self, audio16k: np.ndarray, allowed: list[str] | None = None) -> tuple[str, float]:
        with self._lock:
            self._wake_locked()
            return self.model.detect(audio16k, allowed)

    def transcribe(self, audio16k: np.ndarray, language: str | None, task: str = "transcribe",
                   hotwords: str | None = None, fast: bool = False, prompt: str | None = None) -> str:
        from .stt import collapse_repeats, is_hallucination, is_junk_tail, max_tokens

        with self._lock:
            self._wake_locked()
            seconds = min(30.0, audio16k.size / 16000)
            text, avg_logprob, no_speech = self.model.generate(audio16k, language or None, task,
                                                               max_tokens(seconds), prompt)
        if no_speech > 0.6 and avg_logprob < -0.8:
            return ""
        text = collapse_repeats(text)
        if not text or is_hallucination(text) or is_junk_tail(text, no_speech, avg_logprob):
            return ""
        return text
