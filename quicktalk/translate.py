"""Text translation backends.

local  : Argos Translate's open models run straight on CTranslate2 (offline,
         no PyTorch). Pairs without a direct model pivot through English.
deepl  : DeepL API (better quality, sends text to DeepL)
ollama : any local LLM served by Ollama (great quality, uses your GPU)
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path

log = logging.getLogger(__name__)

ARGOS_INDEX = "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json"
# The model server (argos-net.com) sits behind Cloudflare, which answers Python's default
# "Python-urllib/3.x" with 403 Forbidden. Model downloads introduce themselves the way
# Argos Translate's own app does, everything else as QuickTalk.
ARGOS_USER_AGENT = "ArgosTranslate"
USER_AGENT = "QuickTalk (+https://github.com/TsoupeisEleftherios/QuickTalk)"
MAX_MODEL_BYTES = 400 * 1024 * 1024


class DownloadError(RuntimeError):
    """A translation model couldn't be downloaded. The message says what to do."""


def model_file_name(pkg: dict) -> str:
    url = (pkg.get("links") or [""])[0]
    return url.rsplit("/", 1)[-1] or f"translate-{pkg['from_code']}_{pkg['to_code']}.argosmodel"

LANG_NAMES = {
    "en": "English", "de": "German", "el": "Greek", "fr": "French", "es": "Spanish",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish", "ru": "Russian",
    "tr": "Turkish", "uk": "Ukrainian", "ar": "Arabic", "ja": "Japanese", "ko": "Korean",
    "zh": "Chinese", "sv": "Swedish", "cs": "Czech", "ro": "Romanian", "hu": "Hungarian",
}


def lang_name(code: str) -> str:
    return LANG_NAMES.get(code, code)


class Translator:
    def translate(self, text: str, src: str, tgt: str) -> str:
        raise NotImplementedError


# --------------------------------------------------------------------- local

def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [p for p in parts if p]


class _Pair:
    def __init__(self, path: Path, device: str):
        import ctranslate2
        import sentencepiece as spm

        meta = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        self.target_prefix = meta.get("target_prefix", "")
        sp_path = path / "sentencepiece.model"
        if not sp_path.exists():
            raise RuntimeError(f"{path.name}: model uses BPE, which this lightweight runner does not support")
        self.sp = spm.SentencePieceProcessor(model_file=str(sp_path))
        self.model = ctranslate2.Translator(str(path / "model"), device=device, compute_type="int8", intra_threads=2)

    def translate(self, text: str) -> str:
        sentences = _split_sentences(text)
        if not sentences:
            return ""
        tokens = [self.sp.encode(s, out_type=str) for s in sentences]
        prefix = [[self.target_prefix]] * len(tokens) if self.target_prefix else None
        results = self.model.translate_batch(tokens, target_prefix=prefix, beam_size=4, replace_unknowns=True, length_penalty=0.2)
        out = []
        for res in results:
            value = self.sp.decode_pieces(res.hypotheses[0]).replace("▁", " ")
            if self.target_prefix and value.startswith(self.target_prefix):
                value = value[len(self.target_prefix):]
            out.append(value.strip())
        return " ".join(out)


class LocalTranslator(Translator):
    def __init__(self, models_dir: str | Path, device: str = "cpu"):
        self.root = Path(models_dir) / "mt"
        self.device = device
        self._pairs: dict[tuple[str, str], _Pair] = {}
        self._lock = threading.Lock()

    def _dir(self, src: str, tgt: str) -> Path:
        return self.root / f"{src}_{tgt}"

    def has_pair(self, src: str, tgt: str) -> bool:
        return (self._dir(src, tgt) / "model").exists()

    def route(self, src: str, tgt: str) -> list[tuple[str, str]]:
        """Which installed models to chain. Raises if nothing fits."""
        if self.has_pair(src, tgt):
            return [(src, tgt)]
        if src != "en" and tgt != "en" and self.has_pair(src, "en") and self.has_pair("en", tgt):
            return [(src, "en"), ("en", tgt)]
        raise RuntimeError(f"No offline model for {src}->{tgt}. Run: python -m quicktalk setup")

    def _get(self, src: str, tgt: str) -> _Pair:
        key = (src, tgt)
        if key not in self._pairs:
            self._pairs[key] = _Pair(self._dir(src, tgt), self.device)
        return self._pairs[key]

    def translate(self, text: str, src: str, tgt: str) -> str:
        if not text or src == tgt:
            return text
        with self._lock:
            for a, b in self.route(src, tgt):
                text = self._get(a, b).translate(text)
        return text

    # -- download (one time per language pair)
    def install(self, src: str, tgt: str) -> None:
        try:
            index = json.loads(_http_get(ARGOS_INDEX))
        except Exception as exc:
            raise DownloadError(f"couldn't reach the list of translation models ({_why(exc)})") from exc
        available = {(p["from_code"], p["to_code"]): p for p in index if p.get("type", "translate") == "translate"}
        if (src, tgt) in available:
            needed = [(src, tgt)]
        elif (src, "en") in available and ("en", tgt) in available:
            needed = [(src, "en"), ("en", tgt)]
        else:
            raise RuntimeError(f"Argos has no model path for {src}->{tgt}")
        for a, b in needed:
            if self.has_pair(a, b):
                print(f"  translation model {a}->{b} already installed")
                continue
            self._download(available[(a, b)], self._dir(a, b), self.root)

    @staticmethod
    def _download(pkg: dict, dest: Path, folder: Path | None = None) -> None:
        """From a file you put in models/mt yourself, else from each mirror in turn."""
        name = model_file_name(pkg)
        local = (folder / name) if folder else None
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "pkg.zip"
            if local is not None and local.is_file():
                shutil.copyfile(local, archive)  # downloaded by hand in the browser
            else:
                print(f"  downloading translation model {pkg['from_code']}->{pkg['to_code']} ...")
                errors = []
                for url in pkg.get("links") or []:
                    if not url.startswith("https://"):
                        continue
                    try:
                        _fetch_to(url, archive)
                        break
                    except Exception as exc:
                        errors.append(f"{url.split('/')[2]}: {_why(exc)}")
                else:
                    links = ", ".join(pkg.get("links") or []) or "?"
                    raise DownloadError(
                        f"couldn't download the {pkg['from_code']}->{pkg['to_code']} translation model "
                        f"({'; '.join(errors) or 'no link'}). Try again later, or download {links} in your "
                        f"browser and put the file into {folder or 'models/mt'}")
            with zipfile.ZipFile(archive) as zf:
                root = Path(tmp) / "x"
                base = root.resolve()
                for member in zf.namelist():  # refuse path traversal ("../") or absolute paths
                    target = (root / member).resolve()
                    if target != base and not target.is_relative_to(base):
                        raise RuntimeError("unsafe path in model archive")
                zf.extractall(root)
            inner = next((p for p in root.rglob("metadata.json")), None)
            if inner is None:
                raise RuntimeError("model archive has no metadata.json")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(inner.parent, dest)


# --------------------------------------------------------------------- remote

def _request(url: str, data: bytes | None = None, method: str | None = None, headers: dict | None = None,
             agent: str = USER_AGENT):
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", agent)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    return req


def _why(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if code == 403:
        return "the server refused the download (HTTP 403)"
    if code:
        return f"HTTP {code}"
    reason = getattr(exc, "reason", None)
    return str(reason or exc)[:120]


def _http_get(url: str) -> bytes:
    with urllib.request.urlopen(_request(url, agent=ARGOS_USER_AGENT), timeout=60) as resp:
        return resp.read(20 * 1024 * 1024)


def _fetch_to(url: str, path: Path) -> None:
    """Download with retries (a refused or dropped connection is often fine a second later)."""
    import time

    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(_request(url, agent=ARGOS_USER_AGENT), timeout=120) as resp, open(path, "wb") as fh:
                done = 0
                while chunk := resp.read(1 << 20):
                    done += len(chunk)
                    if done > MAX_MODEL_BYTES:
                        raise DownloadError("model file is unexpectedly large")
                    fh.write(chunk)
            if not zipfile.is_zipfile(path):
                raise DownloadError("what came back isn't a model file (a block page?)")
            return
        except DownloadError:
            raise
        except Exception as exc:
            last = exc
            if getattr(exc, "code", 0) in (404, 410):
                break
            time.sleep(1.5 * (attempt + 1))
    raise last


def _http_post_json(url: str, payload: dict, headers: dict | None = None, timeout: float = 30) -> dict:
    req = _request(url, json.dumps(payload).encode(), "POST", {"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


class DeepLTranslator(Translator):
    TARGET_FIX = {"en": "EN-US", "pt": "PT-PT", "zh": "ZH-HANS"}

    def __init__(self, api_key: str):
        if not api_key:
            raise ValueError("deepl.api_key is empty")
        self.key = api_key
        host = "api-free.deepl.com" if api_key.endswith(":fx") else "api.deepl.com"
        self.url = f"https://{host}/v2/translate"

    def translate(self, text: str, src: str, tgt: str) -> str:
        if not text:
            return text
        data = _http_post_json(
            self.url,
            {"text": [text], "source_lang": src.upper(), "target_lang": self.TARGET_FIX.get(tgt, tgt.upper())},
            {"Authorization": f"DeepL-Auth-Key {self.key}"},
        )
        return data["translations"][0]["text"]


class OllamaTranslator(Translator):
    def __init__(self, url: str, model: str):
        self.url = url.rstrip("/") + "/api/chat"
        self.model = model

    def translate(self, text: str, src: str, tgt: str) -> str:
        if not text:
            return text
        system = (
            f"You translate casual voice chat between gamers from {lang_name(src)} to {lang_name(tgt)}. "
            "Keep slang, tone and swearing natural. Output only the translation, no notes, no quotes."
        )
        data = _http_post_json(
            self.url,
            {
                "model": self.model,
                "stream": False,
                "keep_alive": "30m",
                "options": {"temperature": 0},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}],
            },
            timeout=60,
        )
        return data["message"]["content"].strip().strip('"')


def make_translator(engine: str, cfg) -> Translator | None:
    if engine == "whisper":
        return None
    if engine == "local":
        return LocalTranslator(cfg.paths.models)
    if engine == "deepl":
        return DeepLTranslator(cfg.deepl.api_key)
    if engine == "ollama":
        return OllamaTranslator(cfg.ollama.url, cfg.ollama.model)
    raise ValueError(f"unknown translation engine {engine!r}")
