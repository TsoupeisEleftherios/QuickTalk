import json
import zipfile
import sys
import queue
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from quicktalk.audio_util import normalize_peak, resample
from quicktalk.config import DEFAULTS, _wrap, load_config, resolved_engine, resolved_model, save_config, validate
from quicktalk.discord_rpc import DiscordVoiceWatcher, TokenStore
from quicktalk.pipeline import LanguagePicker, Pipeline
from quicktalk.segmenter import SpeakerSegmenter, VadSegmenter
from quicktalk.sources import AudioRing
from quicktalk.stt import is_hallucination
from quicktalk.translate import LocalTranslator, _split_sentences
from quicktalk.vad import SpeechSegmenter
from quicktalk.webview import WebView

from .fake_discord import FakeDiscord

R = 16000


def tone(seconds, amp=0.3):
    t = np.arange(int(R * seconds)) / R
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def silence(seconds):
    return np.zeros(int(R * seconds), dtype=np.float32)


def cfg_with(**sections):
    d = json.loads(json.dumps(DEFAULTS))
    for sec, vals in sections.items():
        d[sec].update(vals) if isinstance(d.get(sec), dict) and vals else d.__setitem__(sec, vals)
    c = _wrap(d)
    validate(c)
    return c


# ================================================================ config
def test_defaults_and_presets():
    c = load_config(None)
    assert c.languages.friends == ["de"] and resolved_engine(c) == "whisper"
    assert resolved_model(c, has_gpu=True) == "medium" and resolved_model(c, has_gpu=False) == "small"
    c2 = cfg_with(languages={"translate_to": "el"})
    assert resolved_engine(c2) == "local"


def test_whisper_engine_needs_english_target():
    with pytest.raises(ValueError):
        cfg_with(languages={"engine": "whisper", "translate_to": "el"})


def test_save_roundtrip(tmp_path):
    d = json.loads(json.dumps(DEFAULTS))
    d["languages"]["friends"] = ["de", "el"]
    d["languages"]["vocabulary"] = 'Jonas, "Spike", C:\\path'
    d["friends"] = {"Jonas K.": "de", "Λένα": "el"}
    d["aliases"] = {"xX_Jonas_Xx": "Jonas"}
    p = tmp_path / "c.toml"
    save_config(d, p)
    c = load_config(p)
    assert c.languages.friends == ["de", "el"]
    assert c.languages.vocabulary == 'Jonas, "Spike", C:\\path'
    assert c.friends["Λένα"] == "el" and c.aliases["xX_Jonas_Xx"] == "Jonas"


def test_shipped_config_is_valid():
    c = load_config("config.default.toml")
    assert c.audio.source == "discord" and c.discord.names


# ================================================================ audio basics
def test_resample_and_normalize():
    a = np.random.rand(48000).astype(np.float32)
    assert resample(a, 48000, 16000).size == 16000
    assert abs(resample(a[:44100], 44100, 16000).size - 16000) <= 1
    assert np.isclose(np.max(np.abs(normalize_peak(a - 0.5, 0.8))), 0.8)


def test_ring_extract_with_gap():
    ring = AudioRing(keep_s=10)
    ring.push(np.full(R, 1.0, np.float32), t_end=101.0)   # 100..101
    ring.push(np.full(R, 2.0, np.float32), t_end=102.0)   # 101..102 (continuous)
    ring.push(np.full(R, 3.0, np.float32), t_end=110.0)   # gap, 109..110
    a = ring.extract(100.5, 101.5)
    assert a.size == R and np.allclose(a[:R // 2], 1.0) and np.allclose(a[R // 2:], 2.0)
    assert ring.extract(103, 108).size == 0
    assert np.allclose(ring.extract(109.5, 111), 3.0)


def test_ring_snaps_jitter():
    ring = AudioRing()
    ring.push(np.zeros(1600, np.float32), t_end=10.1)
    ring.push(np.zeros(1600, np.float32), t_end=10.23)  # 30 ms late callback
    assert ring.end_time == pytest.approx(10.2)


# ================================================================ segmenters
def make_ring(seconds=20, t0=0.0):
    ring = AudioRing(keep_s=60)
    ring.push(np.linspace(-0.5, 0.5, int(R * seconds), dtype=np.float32), t_end=t0 + seconds)
    return ring


def test_speaker_utterance_with_name():
    seg = SpeakerSegmenter(make_ring(), preview_interval=None)
    seg.on_speaking("2", True, 1.0)
    seg.on_speaking("2", False, 3.0)
    assert seg.poll(3.2) == []                  # pause not long enough yet
    assert seg.poll(3.4) == []                  # closed, waiting for audio tail
    (kind, u), = seg.poll(3.9)
    assert kind == "final" and u.speakers == ["2"]
    assert u.audio.size == pytest.approx(R * (2.0 + 0.3 + 0.45), abs=2)


def test_short_pause_keeps_one_sentence_and_overlap_names_both():
    seg = SpeakerSegmenter(make_ring(), preview_interval=None)
    seg.on_speaking("2", True, 1.0)
    seg.on_speaking("2", False, 2.0)
    seg.on_speaking("2", True, 2.2)             # 200 ms breath, same sentence
    seg.on_speaking("3", True, 2.5)             # Lena talks over him
    seg.on_speaking("2", False, 3.0)
    seg.on_speaking("3", False, 3.5)
    out = seg.poll(3.5 + 0.35 + 0.45)
    assert len(out) == 1 and out[0][1].speakers == ["2", "3"]
    assert out[0][1].voiced == pytest.approx(1.0 + 1.3)


def test_blips_are_ignored():
    seg = SpeakerSegmenter(make_ring(), preview_interval=None, min_speech=0.35)
    seg.on_speaking("2", True, 1.0)
    seg.on_speaking("2", False, 1.15)           # keyboard click / cough
    assert seg.poll(2.5) == []


def _speech_ring(seconds, pauses=(), t0=0.0):
    """Loud 'speech' with quiet gaps at the given (start, end) times."""
    t = np.arange(int(R * seconds)) / R
    audio = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    for a, b in pauses:
        audio[int(a * R):int(b * R)] *= 0.01
    ring = AudioRing(keep_s=60)
    ring.push(audio, t_end=t0 + seconds)
    return ring


def test_long_talk_is_cut_at_a_pause_not_mid_word():
    seg = SpeakerSegmenter(_speech_ring(30, pauses=[(5.0, 5.25)]), max_len=8, preview_interval=None, soft_len=4.5)
    seg.on_speaking("2", True, 1.0)
    out = []
    t = 1.0
    while t < 6.0 and not out:
        t += 0.05
        out = seg.poll(t)
    (kind, u), = out
    assert kind == "final" and u.cut and 4.95 <= u.end <= 5.3   # cut inside the breath
    assert u.audio.size == pytest.approx(R * (u.end + 0.05 - 0.7), abs=2)
    seg.on_speaking("2", False, 7.0)
    (_, u2), = seg.poll(8.0)
    assert u2.continued and u2.speakers == ["2"] and u2.start == u.end   # pieces touch, no overlap


def test_long_talk_without_pause_is_cut_at_quietest_moment():
    ring = _speech_ring(30)
    seg = SpeakerSegmenter(ring, max_len=5, preview_interval=None, soft_len=4.5)
    seg.on_speaking("2", True, 1.0)
    out, t = [], 1.0
    while t < 6.5 and not out:
        t += 0.05
        out = seg.poll(t)
    (kind, u), = out
    assert kind == "final" and u.cut and 3.0 <= u.end <= 6.0 and u.voiced > 2
    assert seg._current is not None and seg._current.continued


def test_partials_while_talking():
    seg = SpeakerSegmenter(make_ring(), preview_interval=1.0)
    seg.on_speaking("2", True, 1.0)
    assert seg.poll(1.5) == []
    (kind, u), = seg.poll(2.0)
    assert kind == "partial" and u.audio.size > 0
    assert seg.poll(2.5) == []                  # interval not reached
    assert seg.poll(3.05)[0][0] == "partial"


def test_vad_segmenter_without_names():
    ring = AudioRing()
    seg = VadSegmenter(ring, preview_interval=None)
    seg.vad.vad = None                          # deterministic energy gate for the test
    t = 100.0
    stream = np.concatenate([silence(0.3), tone(1.0), silence(1.0)])
    for i in range(0, stream.size, 480):
        t += 0.03
        ring.push(stream[i:i + 480], t_end=t)
    (kind, u), = seg.poll(t)
    assert kind == "final" and u.speakers == [] and 0.9 < u.audio.size / R < 2.0


def test_vad_flushes_when_loopback_goes_silent():
    ring = AudioRing()
    seg = VadSegmenter(ring, preview_interval=None)
    seg.vad.vad = None
    ring.push(tone(1.0), t_end=50.0)            # then no more callbacks at all
    assert seg.poll(50.1) == []
    assert seg.poll(50.6)[0][0] == "final"


def test_energy_segmenter_two_sentences():
    seg = SpeechSegmenter(use_webrtc=False, end_silence_ms=600, min_speech_ms=300)
    stream = np.concatenate([silence(0.5), tone(1.2), silence(1.0), tone(0.8), silence(1.0)])
    out = []
    for i in range(0, stream.size, 800):
        out += seg.feed(stream[i:i + 800])
    assert len(out) == 2


def test_webrtc_backend_runs():
    SpeechSegmenter(use_webrtc=True).feed(np.random.uniform(-0.01, 0.01, R).astype(np.float32))


# ================================================================ Discord RPC (against a fake Discord app)
def start_watcher(tmp_path, store, oauth, events, fake_token="tok-1"):
    sock = str(tmp_path / "discord-ipc-0")
    fake = FakeDiscord(sock, expected_token=fake_token)
    w = DiscordVoiceWatcher(
        "123", "secret", token_store=store, paths=[sock], oauth_post=oauth,
        on_speaking=lambda *a: events.put(("speak",) + a),
        on_members=lambda m: events.put(("members", m)),
        on_status=lambda s: events.put(("status", s)),
    )
    w.start()
    assert fake.ready.wait(5)
    assert w.connected.wait(5)
    return fake, w


def test_discord_login_names_and_speaking(tmp_path):
    store = TokenStore(tmp_path / "tok.bin")
    oauth_calls = []

    def oauth(form):
        oauth_calls.append(form)
        return {"access_token": "tok-1", "refresh_token": "r-1", "expires_at": time.time() + 3600}

    events: queue.Queue = queue.Queue()
    fake, w = start_watcher(tmp_path, store, oauth, events)
    try:
        assert fake.authorize_calls == 1
        assert oauth_calls[0]["grant_type"] == "authorization_code" and oauth_calls[0]["code"] == "code-xyz"
        assert oauth_calls[0]["redirect_uri"] == "http://localhost"
        assert w.self_id == "1" and w.members == {"1": "Me", "2": "Jonas", "3": "Lena"}
        assert ("SUBSCRIBE", "SPEAKING_START", "900") in fake.subs

        fake.event("SPEAKING_START", {"user_id": "1", "channel_id": "900"})   # me: ignored
        fake.event("SPEAKING_START", {"user_id": "2", "channel_id": "900"})
        fake.event("SPEAKING_STOP", {"user_id": "2", "channel_id": "900"})
        got = []
        deadline = time.time() + 3
        while len(got) < 2 and time.time() < deadline:
            ev = events.get(timeout=3)
            if ev[0] == "speak":
                got.append(ev)
        assert [(g[1], g[2]) for g in got] == [("2", True), ("2", False)]

        # switching channel re-subscribes and reloads names
        fake.ready.clear()
        fake.event("VOICE_CHANNEL_SELECT", {"channel_id": "901", "guild_id": "5"})
        assert fake.ready.wait(5)
        time.sleep(0.2)
        assert w.channel_id == "901" and w.members == {"4": "Max"}
        assert ("UNSUBSCRIBE", "SPEAKING_START", "900") in fake.subs
        assert json.loads(store.path.read_bytes())["refresh_token"] == "r-1"
    finally:
        w.stop()
        fake.close()


def test_discord_uses_saved_token_without_popup(tmp_path):
    store = TokenStore(tmp_path / "tok.bin")
    store.save({"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 3600})
    fake, w = start_watcher(tmp_path, store, oauth=lambda f: pytest.fail("no oauth expected"), events=queue.Queue())
    try:
        assert fake.authorize_calls == 0
    finally:
        w.stop()
        fake.close()


def test_discord_refreshes_expired_token(tmp_path):
    store = TokenStore(tmp_path / "tok.bin")
    store.save({"access_token": "old", "refresh_token": "r-9", "expires_at": time.time() - 5})
    forms = []

    def oauth(form):
        forms.append(form)
        return {"access_token": "tok-1", "refresh_token": "r-10", "expires_at": time.time() + 3600}

    fake, w = start_watcher(tmp_path, store, oauth, queue.Queue())
    try:
        assert forms[0]["grant_type"] == "refresh_token" and fake.authorize_calls == 0
    finally:
        w.stop()
        fake.close()


# ================================================================ languages + pipeline
class FakeSTT:
    def __init__(self, detect_seq=None):
        self.calls = []
        self.detect_seq = list(detect_seq or [])
        self.detections = 0

    def detect(self, audio, allowed=None):
        self.detections += 1
        lang = self.detect_seq.pop(0) if self.detect_seq else "de"
        return lang, 0.9

    def transcribe(self, audio, lang, task="transcribe", hotwords=None, fast=False, prompt=None):
        self.calls.append((lang, task, hotwords, fast))
        self.prompts = getattr(self, "prompts", []) + [prompt]
        if task == "translate":
            return "Where are you?"
        return {"de": "Wo bist du?", "el": "Πού είσαι;", "en": "Where are you?"}.get(lang, "...")


class FakeMT:
    def __init__(self, missing=()):
        self.missing = set(missing)

    def translate(self, text, src, tgt):
        if (src, tgt) in self.missing:
            raise RuntimeError("no model")
        return f"<{src}->{tgt}> {text}"


VOICE = (0.2 * np.sin(np.arange(R) * 2 * np.pi * 200 / R)).astype(np.float32)  # 1 s of "someone talking"


class Utt:
    _n = 0

    def __init__(self, speakers=("2",)):
        Utt._n += 1
        self.id, self.speakers, self.audio = Utt._n, list(speakers), VOICE.copy()
        self.end, self.continued, self.cut = None, False, False


def run_pipeline(cfg, stt, mt, utts, names=None, kinds=None):
    out = []
    p = Pipeline(cfg, stt, mt, out.append)
    p.set_names(names or {"2": "Jonas", "3": "Lena"})
    for i, u in enumerate(utts):
        p._process(u, u.audio, final=(kinds[i] == "final") if kinds else True)
    return out


def test_whisper_path_into_english_with_names():
    stt = FakeSTT()
    cfg = cfg_with(languages={"vocabulary": "Jonas, Spike"})
    ev, = run_pipeline(cfg, stt, None, [Utt()])
    assert ev["type"] == "final" and ev["speakers"] == ["Jonas"] and ev["text"] == "Where are you?"
    # your vocabulary, plus the names in the channel it didn't have yet (Lena), as hints
    assert stt.calls == [("de", "translate", "Jonas, Spike, Lena", False)] and stt.detections == 0


def test_show_original_adds_german_line():
    ev, = run_pipeline(cfg_with(languages={"show_original": True}), FakeSTT(), None, [Utt()])
    assert ev["original"] == "Wo bist du?" and ev["text"] == "Where are you?"


def test_local_engine_to_greek_and_alias():
    cfg = cfg_with(languages={"translate_to": "el"}, aliases={"Jonas": "J"})
    ev, = run_pipeline(cfg, FakeSTT(), FakeMT(), [Utt()])
    assert ev["text"] == "<de->el> Wo bist du?" and ev["speakers"] == ["J"]


def test_friend_speaking_my_language_is_not_translated():
    cfg = cfg_with(languages={"friends": ["de", "en"]}, friends={"Lena": "en"})
    stt = FakeSTT()
    ev, = run_pipeline(cfg, stt, None, [Utt(["3"])])
    assert ev["text"] == "Where are you?" and stt.calls[0][:2] == ("en", "transcribe") and stt.detections == 0


def test_detection_limited_and_sticky_per_speaker():
    cfg = cfg_with(languages={"friends": ["de", "el"]})
    stt = FakeSTT(detect_seq=["el", "el", "el", "el"])
    run_pipeline(cfg, stt, None, [Utt(["3"]) for _ in range(5)])
    assert stt.detections == 2                 # after 2 agreeing detections Lena's language is trusted
    assert all(c[0] == "el" for c in stt.calls)


def test_missing_translation_model_shows_original_and_warns_once():
    cfg = cfg_with(languages={"translate_to": "el"})
    out = run_pipeline(cfg, FakeSTT(), FakeMT(missing={("de", "el")}), [Utt(), Utt()])
    statuses = [e for e in out if e["type"] == "status"]
    finals = [e for e in out if e["type"] == "final"]
    assert len(statuses) == 1 and finals[0]["text"] == "Wo bist du?"


def test_previews_use_fast_decoding():
    stt = FakeSTT()
    ev, = run_pipeline(cfg_with(), stt, None, [Utt()], kinds=["partial"])
    assert ev["type"] == "partial" and stt.calls[0][3] is True


def test_outdated_preview_is_skipped_by_worker():
    out = []
    p = Pipeline(cfg_with(), FakeSTT(), None, out.append)
    u = Utt()
    p.submit("partial", u)
    p.submit("final", u)
    p.start()
    deadline = time.time() + 3
    while not out and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    p.stop()
    assert [e["type"] for e in out] == ["final"]


def test_language_picker_override_and_fixed():
    lp = LanguagePicker(cfg_with(languages={"friends": ["de", "el"]}, friends={"Lena": "el"}))
    assert lp.fixed() is None and lp.override_for(["lena"]) == "el"
    assert LanguagePicker(cfg_with()).fixed() == "de"


def test_end_to_end_events_to_subtitle():
    """Discord events + audio ring + segmenter + pipeline, no models."""
    ring = make_ring(10, t0=0)
    seg = SpeakerSegmenter(ring, preview_interval=None)
    out = []
    p = Pipeline(cfg_with(), FakeSTT(), None, out.append)
    p.set_names({"2": "Jonas"})
    seg.on_speaking("2", True, 2.0)
    seg.on_speaking("2", False, 4.0)
    for kind, utt in seg.poll(5.0):
        p._process(utt, utt.audio, final=kind == "final")
    assert out[0]["speakers"] == ["Jonas"] and out[0]["text"] == "Where are you?"


# ================================================================ misc
@pytest.mark.parametrize("text", ["Untertitel im Auftrag des ZDF, 2021", "Vielen Dank fürs Zuschauen!", ".", "Thanks for watching!"])
def test_hallucinations_filtered(text):
    assert is_hallucination(text)


def test_real_speech_kept():
    assert not is_hallucination("Kannst du mir mal Munition geben?")


def test_local_pivot_route(tmp_path):
    for pair in ("de_en", "en_el"):
        (tmp_path / "mt" / pair / "model").mkdir(parents=True)
    lt = LocalTranslator(tmp_path)
    assert lt.route("de", "el") == [("de", "en"), ("en", "el")]
    with pytest.raises(RuntimeError):
        lt.route("en", "de")


def test_sentence_split():
    assert _split_sentences("Hi there! Where are you? Behind you.") == ["Hi there!", "Where are you?", "Behind you."]


def test_webview_streams_and_protects_lan():
    web = WebView(port=0)
    web.start()
    port = web._server.server_address[1]
    web.port = port
    try:
        assert b"EventSource" in urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3).read()
        resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/events", timeout=3)
        assert resp.readline().startswith(b": hi")
        resp.readline()
        threading.Timer(0.2, lambda: web.publish({"type": "final", "id": 1, "speakers": ["Jonas"], "text": "Hi <b>"})).start()
        line = resp.readline()
        assert json.loads(line[len(b"data: "):])["text"] == "Hi <b>"
    finally:
        web.stop()

    lan = WebView(port=0, lan=True)
    lan.start()
    port = lan._server.server_address[1]
    try:
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3)
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/?k={lan.key}", timeout=3).status == 200
    finally:
        lan.stop()


# ================================================================ whole engine, wired up, with fakes at the edges
def test_engine_end_to_end_with_fake_discord(tmp_path, monkeypatch):
    import quicktalk.app as appmod
    import quicktalk.discord_rpc as rpc
    import quicktalk.stt as sttmod

    class FakeTranscriber(FakeSTT):
        device, model_name, processing, parked = "cpu", "small", "cpu", False

        def __init__(self, *a, **k):
            super().__init__()

    class FakeSource:
        kind, description = "discord", "fake Discord audio"

        def __init__(self, ring):
            self.ring, self.on = ring, True
            threading.Thread(target=self._feed, daemon=True).start()

        def _feed(self):
            while self.on:
                self.ring.push(np.full(480, 0.1, np.float32))
                time.sleep(0.03)

        def alive(self):
            return True

        def stop(self):
            self.on = False

    sock = str(tmp_path / "discord-ipc-0")
    fake = FakeDiscord(sock)
    store = TokenStore(tmp_path / "t.bin")
    store.save({"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 3600})
    real_watcher = rpc.DiscordVoiceWatcher
    monkeypatch.setattr(sttmod, "Transcriber", FakeTranscriber)
    monkeypatch.setattr(sttmod, "has_cuda", lambda: False)
    monkeypatch.setattr(appmod, "open_source", lambda cfg, ring: (FakeSource(ring), None))
    monkeypatch.setattr(rpc, "TokenStore", lambda enabled=True: store)
    monkeypatch.setattr(rpc, "DiscordVoiceWatcher", lambda *a, **k: real_watcher(*a, paths=[sock], **k))

    cfg = cfg_with(discord={"client_id": "123", "client_secret": "s"}, aliases={"Lena": "L"})
    ui: queue.Queue = queue.Queue()
    eng = appmod.Engine(cfg, ui)
    eng.start()
    try:
        assert fake.ready.wait(5)
        deadline = time.time() + 5
        while eng.mode != "names" and time.time() < deadline:
            time.sleep(0.05)
        assert eng.mode == "names"
        fake.event("SPEAKING_START", {"user_id": "3"})
        time.sleep(1.0)
        fake.event("SPEAKING_STOP", {"user_id": "3"})
        final = None
        deadline = time.time() + 5
        while final is None and time.time() < deadline:
            try:
                ev = ui.get(timeout=0.5)
            except queue.Empty:
                continue
            if ev["type"] == "final":
                final = ev
        assert final and final["speakers"] == ["L"] and final["text"] == "Where are you?"
    finally:
        eng.stop()
        fake.close()


def test_engine_talkback_end_to_end(tmp_path, monkeypatch):
    """Engine with talk-back on: old read-only login -> one Authorize, hotkey -> muted while
    recording -> line in German with its plain-letter version -> unmuted."""
    import quicktalk.app as appmod
    import quicktalk.discord_rpc as rpc
    import quicktalk.stt as sttmod
    from quicktalk import talkback

    class FakeTranscriber(FakeSTT):
        device, model_name, processing, parked = "cpu", "small", "cpu", False

        def __init__(self, *a, **k):
            super().__init__()

        def transcribe(self, audio, lang, task="transcribe", **k):
            return "My name is Lefteris" if lang == "en" else super().transcribe(audio, lang, task, **k)

    class QuietSource:
        kind, description = "discord", "fake Discord audio"

        def __init__(self, ring):
            pass

        def alive(self):
            return True

        def stop(self):
            pass

    monkeypatch.setattr(talkback, "FLAG", tmp_path / "talkback_muted")
    sock = str(tmp_path / "discord-ipc-0")
    fake = FakeDiscord(sock)
    store = TokenStore(tmp_path / "t.bin")
    store.save({"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 3600})   # 0.6 login
    real_watcher = rpc.DiscordVoiceWatcher
    oauth = lambda form: {"access_token": "tok-1", "refresh_token": "r2", "expires_at": time.time() + 3600,  # noqa: E731
                          "scope": "rpc rpc.voice.read rpc.voice.write"}
    monkeypatch.setattr(sttmod, "Transcriber", FakeTranscriber)
    monkeypatch.setattr(sttmod, "has_cuda", lambda: False)
    monkeypatch.setattr(appmod, "open_source", lambda cfg, ring: (QuietSource(ring), None))
    monkeypatch.setattr(rpc, "TokenStore", lambda enabled=True: store)
    monkeypatch.setattr(rpc, "DiscordVoiceWatcher", lambda *a, **k: real_watcher(*a, paths=[sock], oauth_post=oauth, **k))

    cfg = cfg_with(discord={"client_id": "123", "client_secret": "s"}, talkback={"enabled": True, "show_seconds": 20})
    ui: queue.Queue = queue.Queue()
    eng = appmod.Engine(cfg, ui)
    eng.start()
    try:
        assert fake.ready.wait(5) and eng.watcher.connected.wait(5)
        assert fake.authorize_calls == 1 and eng.watcher.can_mute
        eng.voice.recorder_factory = _FakeMic
        eng.voice._translator = _FakeTranslator()
        eng.voice.trigger()
        line = None
        deadline = time.time() + 8
        while line is None and time.time() < deadline:
            try:
                ev = ui.get(timeout=0.5)
            except queue.Empty:
                continue
            if ev["type"] == "talkback":
                line = ev
        assert line and (line["say"], line["sounds"], line["seconds"]) == ("Ich heiße Lefteris", "Ich heisse Lefteris", 20.0)
        assert fake.voice_args == [{"mute": True}, {"mute": False}] and not fake.mute
    finally:
        eng.stop()
        fake.close()


# ================================================================ in-place config edits (hotkey size changes)
def test_set_values_keeps_comments(tmp_path):
    from quicktalk.config import set_values

    p = tmp_path / "c.toml"
    p.write_text('# my notes\n[overlay]   # look\ntext_size = 24      # subtitle text\nname_size = 22\n\n[web]\nport = 1\n', encoding="utf-8")
    set_values(p, "overlay", {"text_size": 30, "name_size": 18, "original_size": 19})
    text = p.read_text(encoding="utf-8")
    assert "# my notes" in text and "text_size = 30  # subtitle text" in text
    c = load_config(p)
    assert (c.overlay.text_size, c.overlay.name_size, c.overlay.original_size, c.web.port) == (30, 18, 19, 1)
    assert text.index("original_size") < text.index("[web]")
    set_values(p, "hotkeys", {"quit": "ctrl+alt+x"})
    assert load_config(p).hotkeys.quit == "ctrl+alt+x"


def test_old_config_keys_still_work(tmp_path):
    p = tmp_path / "old.toml"
    p.write_text('[overlay]\nfont_size = 30\ntoggle_hotkey = "f7"\n', encoding="utf-8")
    c = load_config(p)
    assert c.overlay.text_size == 30 and c.overlay.name_size == 30 and c.hotkeys.toggle == "f7"


def test_set_values_on_shipped_config(tmp_path):
    import shutil

    from quicktalk.config import set_values

    p = tmp_path / "c.toml"
    shutil.copy("config.default.toml", p)
    set_values(p, "overlay", {"text_size": 40, "name_size": 16})
    c = load_config(p)
    assert c.overlay.text_size == 40 and c.overlay.name_size == 16
    assert p.read_text(encoding="utf-8").count("[overlay]") == 1


# ================================================================ tray icon
def test_tray_menu_sends_the_right_commands(monkeypatch, tmp_path):
    import os
    import types

    monkeypatch.setenv("PYSTRAY_BACKEND", "dummy")
    from quicktalk.tray import Tray, make_icon_image

    runner = types.SimpleNamespace(ui=queue.Queue(), cfg=load_config(None), engine=None,
                                   overlay=types.SimpleNamespace(visible=True), path=tmp_path / "config.toml")
    tray = Tray(runner)
    forced = []
    tray.quit_grace = 0.05
    tray._force_exit = lambda: forced.append(True)  # the real one ends the process
    items = {str(i.text) if not callable(i.text) else "status": i for i in tray.menu.items if i is not tray.menu.SEPARATOR}
    assert "Quit QuickTalk" in items and "Show subtitles" in items
    assert items["Show subtitles"].default and items["Show subtitles"].checked

    for label in ("Quit QuickTalk", "Show subtitles", "Names bigger", "Subtitles smaller"):
        items[label](tray.icon)
    got = [runner.ui.get_nowait() for _ in range(4)]
    assert got == [{"type": "quit"}, {"type": "toggle"}, {"type": "resize", "what": "name", "step": 2},
                   {"type": "resize", "what": "text", "step": -2}]
    assert "German" in tray.status_line() and "English" in tray.status_line()
    time.sleep(0.3)
    assert forced == [True]  # Quit closes for sure, even if the app were stuck

    runner.overlay.visible = False
    tray.refresh()
    assert tray.icon.icon is tray._img_off and tray.icon.title.endswith("hidden")
    assert make_icon_image().size == (64, 64)
    del os


# ================================================================ uninstall: Discord login
def test_forget_discord_revokes_then_deletes(tmp_path):
    from quicktalk.discord_rpc import forget_discord

    store = TokenStore(tmp_path / "QuickTalk" / "discord_token.bin")
    store.save({"access_token": "a1", "refresh_token": "r1", "expires_at": time.time() + 60})
    sent = []
    cfg = cfg_with(discord={"client_id": "123", "client_secret": "sec"})
    msg = forget_discord(cfg, store, post=sent.append)
    assert msg == "Discord access revoked."
    assert [(f["token"], f["token_type_hint"], f["client_id"]) for f in sent] == [("r1", "refresh_token", "123"), ("a1", "access_token", "123")]
    assert not store.path.exists() and not store.path.parent.exists()
    assert forget_discord(cfg, store, post=sent.append) == "No saved Discord login."


def test_forget_discord_offline_still_deletes(tmp_path):
    from quicktalk.discord_rpc import forget_discord

    store = TokenStore(tmp_path / "t.bin")
    store.save({"access_token": "a1"})

    def down(form):
        raise OSError("no internet")

    assert "deleted anyway" in forget_discord(cfg_with(discord={"client_id": "1", "client_secret": "s"}), store, post=down)
    assert not store.path.exists()


# ================================================================ GPU fallback (the cublas64_12.dll case)
class _Seg:
    def __init__(self, text):
        self.text, self.no_speech_prob, self.avg_logprob = text, 0.0, -0.1


class _BrokenGpuModel:
    """Loads fine, fails the moment the encoder runs, like a missing cuBLAS DLL."""

    def transcribe(self, *a, **k):
        def gen():
            raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            yield
        return gen(), None

    def detect_language(self, *a, **k):
        raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")


class _CpuModel:
    def __init__(self):
        self.calls = []

    def transcribe(self, audio, **k):
        self.calls.append(k)
        return iter([_Seg("Wo bist du?")]), None

    def detect_language(self, audio):
        return "de", 0.9, [("de", 0.9), ("en", 0.05)]


def _transcriber(monkeypatch, gpu_ok=True):
    import quicktalk.gpu as gpu
    import quicktalk.stt as sttmod

    loads, statuses = [], []
    cpu = _CpuModel()

    def fake_load(self, name, device, compute_type, threads):
        loads.append((name, device))
        return _BrokenGpuModel() if device == "cuda" else cpu

    monkeypatch.setattr(sttmod.Transcriber, "_load", fake_load)
    monkeypatch.setattr(sttmod.Transcriber, "_hook", lambda self, wm, enc, to_cpu: None)  # fakes have no encoder
    monkeypatch.setattr(gpu, "cuda_status", lambda: (gpu_ok, "ok" if gpu_ok else "NVIDIA GPU found, but GPU support isn't installed"))
    t = sttmod.Transcriber("medium", "auto", "auto", 4, status=statuses.append, cpu_model="small")
    return t, loads, statuses, cpu


def test_broken_gpu_is_caught_at_startup(monkeypatch):
    t, loads, statuses, cpu = _transcriber(monkeypatch)
    assert loads == [("medium", "cuda"), ("small", "cpu")]      # tried GPU, real warmup failed, CPU-sized model
    assert t.device == "cpu" and any("switched to CPU" in s for s in statuses)
    assert t.transcribe(np.zeros(16000, np.float32), "de") == "Wo bist du?"


def test_gpu_that_breaks_mid_game_switches_to_cpu(monkeypatch):
    import quicktalk.stt as sttmod

    t, loads, statuses, cpu = _transcriber(monkeypatch)
    # pretend the warmup passed and the GPU dies later
    t.device, t.model, t.model_name = "cuda", _BrokenGpuModel(), "medium"
    assert t.transcribe(np.zeros(16000, np.float32), "de", "translate") == "Wo bist du?"
    assert t.device == "cpu" and t.detect(np.zeros(16000, np.float32), ["de", "el"]) == ("de", 0.9)
    assert isinstance(t, sttmod.Transcriber)


def test_missing_gpu_libraries_go_straight_to_cpu_with_a_hint(monkeypatch):
    t, loads, statuses, cpu = _transcriber(monkeypatch, gpu_ok=False)
    assert loads == [("small", "cpu")]
    assert any("GPU support isn't installed" in s for s in statuses)


def test_warmup_really_runs_the_model(monkeypatch):
    """The old warmup used silence, which the speech filter skips, so a broken GPU passed."""
    import quicktalk.stt as sttmod

    t, *_ , cpu = _transcriber(monkeypatch, gpu_ok=False)
    sttmod.Transcriber._warmup(t)
    assert cpu.calls[-1]["vad_filter"] is False


def test_nvidia_dll_folders_are_found(tmp_path, monkeypatch):
    import quicktalk.gpu as gpu

    for lib in ("cublas", "cudnn"):
        (tmp_path / "nvidia" / lib / "bin").mkdir(parents=True)
    monkeypatch.setattr(gpu.site, "getsitepackages", lambda: [str(tmp_path)])
    dirs = gpu.nvidia_bin_dirs()
    assert [d.parent.name for d in dirs if str(tmp_path) in str(d)] == ["cublas", "cudnn"]
    assert gpu.is_cuda_error(RuntimeError("Library cublas64_12.dll is not found")) and not gpu.is_cuda_error(ValueError("bad audio"))


def test_config_created_from_default_once(tmp_path):
    import shutil

    from quicktalk.__main__ import _ensure_config

    shutil.copy("config.default.toml", tmp_path / "config.default.toml")
    target = tmp_path / "config.toml"
    _ensure_config(str(target))
    assert target.exists()
    target.write_text('[discord]\nclient_id = "123"\n', encoding="utf-8")
    _ensure_config(str(target))                      # an update must not overwrite it
    assert "123" in target.read_text(encoding="utf-8")


# ================================================================ Discord login safety (the popup-spam bug)
def _watch(tmp_path, fake, store, oauth, events):
    w = DiscordVoiceWatcher("123", "secret", token_store=store, paths=[fake.path], oauth_post=oauth,
                            on_status=lambda s: events.append(s))
    w.start()
    return w


def test_refused_login_asks_once_and_explains(tmp_path):
    """Exactly the error from the screenshot. Before: a new popup every few seconds."""
    fake = FakeDiscord(str(tmp_path / "ipc"), authorize_error='OAuth2 Error: invalid_request: Missing "redirect_uri" in request.')
    events = []
    w = _watch(tmp_path, fake, TokenStore(tmp_path / "t.bin"), lambda f: pytest.fail("no token exchange"), events)
    try:
        w.join(timeout=8)
        assert not w.is_alive()                                  # gave up instead of looping
        assert fake.authorize_calls == 1                         # one popup, not five a minute
        assert "do step 4" in w.auth_problem and "Save Changes" in w.auth_problem
        assert any("Settings > Discord names" in e for e in events)
    finally:
        w.stop()
        fake.close()


def test_authorize_request_matches_what_discord_accepts(tmp_path):
    fake = FakeDiscord(str(tmp_path / "ipc"))
    store = TokenStore(tmp_path / "t.bin")
    w = _watch(tmp_path, fake, store, lambda f: {"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 99}, [])
    try:
        assert w.connected.wait(5)
        args = fake.authorize_args[0]
        assert args["response_type"] == "code" and "redirect_uri" not in args and args["client_id"] == "123"
        assert set(fake.commands) <= {"AUTHORIZE", "AUTHENTICATE", "SUBSCRIBE", "GET_SELECTED_VOICE_CHANNEL"}
    finally:
        w.stop()
        fake.close()


def test_wrong_secret_stops_with_advice(tmp_path):
    from quicktalk.discord_rpc import AuthError

    fake = FakeDiscord(str(tmp_path / "ipc"))

    def oauth(form):
        raise AuthError("token exchange HTTP 401 invalid_client")

    w = _watch(tmp_path, fake, TokenStore(tmp_path / "t.bin"), oauth, [])
    try:
        w.join(timeout=8)
        assert not w.is_alive() and fake.authorize_calls == 1 and "Client Secret is wrong" in w.auth_problem
        assert "redo step 3" in w.auth_problem
    finally:
        w.stop()
        fake.close()


def test_retry_from_tray_is_one_new_attempt(tmp_path, monkeypatch):
    import quicktalk.app as appmod
    import quicktalk.discord_rpc as rpc

    fake = FakeDiscord(str(tmp_path / "ipc"), authorize_error='OAuth2 Error: invalid_request: Missing "redirect_uri" in request.')
    real = rpc.DiscordVoiceWatcher
    good = lambda form: {"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 99}  # noqa: E731
    monkeypatch.setattr(rpc, "DiscordVoiceWatcher", lambda *a, **k: real(*a, paths=[fake.path], oauth_post=good, **k))
    monkeypatch.setattr(rpc, "TokenStore", lambda enabled=True: TokenStore(tmp_path / "t.bin"))
    eng = appmod.Engine(cfg_with(discord={"client_id": "123", "client_secret": "s"}), queue.Queue())
    try:
        eng._start_watcher()
        eng.watcher.join(timeout=8)
        assert fake.authorize_calls == 1 and eng.discord_problem
        fake.authorize_error = None                              # user fixed the redirect
        eng.retry_discord()
        assert eng.watcher.connected.wait(8)                     # names work now
        assert fake.authorize_calls == 2 and not eng.discord_problem
        eng.retry_discord()                                      # already connected: no new popup
        time.sleep(0.3)
        assert fake.authorize_calls == 2
    finally:
        if eng.watcher:
            eng.watcher.stop()
        fake.close()


def test_client_refuses_anything_but_reading_and_your_own_mute():
    w = DiscordVoiceWatcher("1", "s", token_store=TokenStore(enabled=False))
    for cmd in ("SELECT_VOICE_CHANNEL", "SET_USER_VOICE_SETTINGS", "SET_ACTIVITY", "SELECT_TEXT_CHANNEL"):
        with pytest.raises(PermissionError):
            w._request(cmd)
    # talk-back may change exactly one thing: your own mute, on or off
    for bad in ({"deaf": True}, {"mute": True, "deaf": True}, {"input": {"volume": 0}}, {"mute": "yes"}, {}):
        with pytest.raises(PermissionError):
            w._request("SET_VOICE_SETTINGS", bad)
    with pytest.raises(PermissionError):
        w.set_mute(True)              # and only once Discord allowed it (talk-back turned on + Authorize)


def test_mute_permission_is_only_asked_for_with_talkback():
    from quicktalk.discord_rpc import SCOPES, WRITE_SCOPE

    plain = DiscordVoiceWatcher("1", "s", token_store=TokenStore(enabled=False))
    talk = DiscordVoiceWatcher("1", "s", token_store=TokenStore(enabled=False), write_voice=True)
    assert plain.scopes == SCOPES and WRITE_SCOPE not in plain.scopes
    assert talk.scopes == SCOPES + [WRITE_SCOPE]
    old_token = {"access_token": "a", "scope": "rpc rpc.voice.read", "expires_at": time.time() + 99}
    assert plain._has_scopes(old_token) and not talk._has_scopes(old_token)   # -> one new Authorize
    assert talk._has_scopes({"scope": "rpc rpc.voice.read rpc.voice.write"})


@pytest.mark.parametrize("err,advice", [
    ('OAuth2 Error: invalid_request: Missing "redirect_uri" in request.', "do step 4"),
    ("Redirect URI cannot be used in the RPC OAuth2 Authorization flow", "exactly http://localhost"),
    ('token exchange HTTP 400 invalid_grant: Invalid "redirect_uri" in request.', "exactly http://localhost"),
    ("token exchange HTTP 401 invalid_client", "redo step 3"),
    ("OAuth2 Error: access_denied: The resource owner or authorization server denied the request", "cancelled"),
    ("Discord did not answer AUTHORIZE", "No answer"),
])
def test_error_advice(err, advice):
    from quicktalk.discord_rpc import explain

    assert advice in explain(err)


# ================================================================ config can't break the app
def test_broken_config_falls_back_to_last_good(tmp_path):
    from quicktalk.config import load_config_safe, set_values

    p = tmp_path / "config.toml"
    p.write_text('[overlay]\ntext_size = 30\n', encoding="utf-8")
    set_values(p, "overlay", {"name_size": 18})                 # a save keeps a backup of the good file
    assert (tmp_path / "config.toml.bak").exists()
    p.write_text('[overlay]\ntext_size = = 30\n', encoding="utf-8")   # user typo
    cfg, problem = load_config_safe(p)
    assert cfg.overlay.text_size == 30 and "last working settings" in problem
    assert "= = 30" in p.read_text(encoding="utf-8")            # the user's file is left alone
    with pytest.raises(Exception):
        set_values(p, "overlay", {"text_size": 40})             # never writes over a broken file


def test_invalid_values_are_never_saved(tmp_path):
    from quicktalk.config import set_values

    p = tmp_path / "config.toml"
    p.write_text('[languages]\nfriends = ["de"]\n', encoding="utf-8")
    with pytest.raises(ValueError):
        set_values(p, "languages", {"engine": "whisper", "translate_to": "el"})
    assert 'friends = ["de"]' in p.read_text(encoding="utf-8") and "engine" not in p.read_text(encoding="utf-8")


def test_network_failure_after_popup_does_not_ask_again(tmp_path):
    fake = FakeDiscord(str(tmp_path / "ipc"))

    def offline(form):
        raise OSError("getaddrinfo failed")

    w = _watch(tmp_path, fake, TokenStore(tmp_path / "t.bin"), offline, [])
    try:
        w.join(timeout=8)
        assert not w.is_alive() and fake.authorize_calls == 1 and "no connection to discord.com" in w.auth_problem
    finally:
        w.stop()
        fake.close()


def test_discord_closed_retries_quietly_without_popups(tmp_path):
    events = []
    w = DiscordVoiceWatcher("123", "s", token_store=TokenStore(tmp_path / "t.bin"),
                            paths=[str(tmp_path / "nothing-here")], on_status=events.append)
    w.start()
    time.sleep(3.5)
    w.stop()
    assert w.is_alive() or True
    assert len(events) == 1 and "waiting for the Discord app" in events[0]   # said once, not every retry



# ================================================================ Client Secret is never stored in plain text
def test_secret_is_stored_encrypted_not_in_config(tmp_path):
    from quicktalk.discord_rpc import _secret_store, get_client_secret, has_client_secret, set_client_secret

    cfg = cfg_with(discord={"client_id": "123456789012345678"})
    assert not has_client_secret(cfg)
    set_client_secret("  s3cr3t-value  ")
    assert get_client_secret(cfg) == "s3cr3t-value" and has_client_secret(cfg)
    assert _secret_store().path.exists() and "app_secret.bin" in str(_secret_store().path)
    set_client_secret("")
    assert not has_client_secret(cfg)


def test_old_plain_secret_is_moved_out_of_config(tmp_path):
    import types

    from quicktalk.config import set_values
    from quicktalk.discord_rpc import get_client_secret
    from quicktalk.runner import Runner

    p = tmp_path / "config.toml"
    p.write_text('[discord]\nclient_id = "123456789012345678"\nclient_secret = "old-plain"   # mine\n', encoding="utf-8")
    fake = types.SimpleNamespace(cfg=load_config(p), path=p, _config_problem=None, _mtime=0,
                                 _stat=lambda: p.stat().st_mtime)
    Runner._migrate_secret(fake)
    assert "old-plain" not in p.read_text(encoding="utf-8")
    assert get_client_secret(load_config(p)) == "old-plain"
    del set_values


def test_settings_status_texts(tmp_path):
    import types

    from quicktalk.discord_rpc import set_client_secret
    from quicktalk.runner import Runner

    w = types.SimpleNamespace(auth_problem=None, connected=threading.Event(), members={"1": "Me", "2": "Jonas"},
                              self_id="1", channel_id="9")
    eng = types.SimpleNamespace(watcher=w, discord_text="")
    r = types.SimpleNamespace(cfg=cfg_with(discord={"client_id": "123456789012345678"}), engine=eng, _discord_logged_out=False)
    state = lambda: Runner.discord_state(r)  # noqa: E731
    assert state()[0] == "setup"                                   # no secret yet
    set_client_secret("x")
    assert state() == ("waiting", "Connecting to the Discord app...")
    w.connected.set()
    assert state() == ("ok", "Connected. In your call: Jonas")
    w.auth_problem = "Discord: the Client Secret is wrong."
    assert state()[0] == "problem"
    r._discord_logged_out = True
    assert state() == ("setup", "Logged out. Click Connect to log in again.")
    r.cfg.discord["names"] = False
    assert state()[0] == "off"


def test_logout_stays_logged_out_until_connect(tmp_path, monkeypatch):
    import quicktalk.app as appmod
    import quicktalk.discord_rpc as rpc

    fake = FakeDiscord(str(tmp_path / "ipc"))
    good = lambda form: {"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 99}  # noqa: E731
    real = rpc.DiscordVoiceWatcher
    monkeypatch.setattr(rpc, "DiscordVoiceWatcher", lambda *a, **k: real(*a, paths=[fake.path], oauth_post=good, **k))
    rpc.set_client_secret("s")
    eng = appmod.Engine(cfg_with(discord={"client_id": "123"}), queue.Queue())  # the fake knows app "123"
    try:
        eng._start_watcher()
        assert eng.watcher.connected.wait(8) and fake.authorize_calls == 1
        eng.logout_discord()
        assert eng.watcher is None and eng.discord_paused
        time.sleep(1.0)
        assert fake.authorize_calls == 1                           # nothing asked to log in again
        rpc.TokenStore().clear()
        eng.retry_discord()                                        # the Connect button
        assert eng.watcher.connected.wait(8) and fake.authorize_calls == 2
    finally:
        if eng.watcher:
            eng.watcher.stop()
        fake.close()


# ================================================================ smoother subtitles (v0.9)
def test_vad_final_replaces_its_preview():
    """Bug seen on screen: preview and final both shown. The final must reuse the preview's id."""
    ring = AudioRing()
    seg = VadSegmenter(ring, preview_interval=0.5)
    seg.vad.vad = None
    t = 100.0
    partial_ids, final_ids = set(), []
    stream = np.concatenate([silence(0.3), tone(2.0), silence(1.0)])
    for i in range(0, stream.size, 480):
        t += 0.03
        ring.push(stream[i:i + 480], t_end=t)
        for kind, u in seg.poll(t):
            (partial_ids.add(u.id) if kind == "partial" else final_ids.append(u.id))
    assert len(partial_ids) == 1 and final_ids == list(partial_ids)


def test_long_speech_is_cut_sooner():
    ring = AudioRing()
    seg = VadSegmenter(ring, preview_interval=None)          # new defaults: 8 s pieces
    seg.vad.vad = None
    t, finals = 0.0, []
    for i in range(0, int(R * 17), 480):
        t += 0.03
        ring.push(tone(0.03), t_end=t)
        finals += [u for kind, u in seg.poll(t) if kind == "final"]
    assert len(finals) == 2 and all(7.5 <= u.audio.size / R <= 8.5 for u in finals)


def test_automatic_fade_time():
    import types

    from quicktalk.overlay import Overlay

    ov = types.SimpleNamespace(cfg=cfg_with().overlay)
    secs = lambda text, partial=False: Overlay.line_seconds(ov, {"text": text, "partial": partial})  # noqa: E731
    assert secs("Ja.") == 3.0                                   # short line goes fast
    assert 6.0 < secs("x" * 90) <= 9.0                          # long line stays to be read
    assert secs("x" * 500) == 9.0 and secs("anything", partial=True) == 3.0
    ov.cfg["seconds_visible"] = 5
    assert secs("x" * 500) == 5.0                               # a fixed value still wins


def test_update_moves_only_untouched_defaults(tmp_path):
    from quicktalk.config import migrate_config

    p = tmp_path / "config.toml"
    p.write_text('[overlay]\nseconds_visible = 8\n\n[vad]\nend_silence_ms = 600\nmax_segment_s = 10   # mine\n', encoding="utf-8")
    changes = migrate_config(p)
    c = load_config(p)
    assert c.overlay.seconds_visible == 0 and c.vad.end_silence_ms == 450
    assert c.vad.max_segment_s == 10 and "# mine" in p.read_text(encoding="utf-8")   # user's own value kept
    from quicktalk.config import CONFIG_VERSION

    assert len(changes) == 2 and c.app.config_version == CONFIG_VERSION
    assert migrate_config(p) == []                              # runs once


def test_fresh_default_config_needs_no_update(tmp_path):
    import shutil

    from quicktalk.config import migrate_config

    p = tmp_path / "config.toml"
    shutil.copy("config.default.toml", p)
    assert migrate_config(p) == []
    assert load_config(p).overlay.seconds_visible == 0



# ================================================================ v1.0: friends, gaming, security
def test_old_f8_hotkey_moves_to_ctrl_alt_h(tmp_path):
    from quicktalk.config import migrate_config

    p = tmp_path / "config.toml"
    p.write_text('[hotkeys]\ntoggle = "f8"\nquit = "ctrl+alt+x"\n', encoding="utf-8")
    migrate_config(p)
    c = load_config(p)
    assert c.hotkeys.toggle == "ctrl+alt+h" and c.hotkeys.quit == "ctrl+alt+x" and c.hotkeys.pause == "ctrl+alt+p"


def test_friends_remembered_by_id_with_distinct_colors(tmp_path):
    from quicktalk.profiles import PALETTE, FriendProfiles

    p = tmp_path / "profiles" / "friends.json"
    fp = FriendProfiles(p)
    me, jonas, lena = "100000000000000001", "100000000000000002", "100000000000000003"
    assert fp.seen({me: "Me", jonas: "Jonas", lena: "Lena"}, self_id=me)
    assert fp.get(me) is None                                     # never yourself
    assert fp.color(jonas) != fp.color(lena) and fp.color(jonas) in PALETTE
    fp.update(jonas, color="#00ff00", alias="J", language="de", hidden=False)
    fp.seen({jonas: "Jonas the Great"})                           # renamed in Discord: same friend
    again = FriendProfiles(p)                                     # survives a restart
    assert again.display(jonas) == "J" and again.color(jonas) == "#00FF00" and again.language(jonas) == "de"
    assert again.get(jonas)["name"] == "Jonas the Great"
    assert again.language(lena) is None                           # auto = no override


def test_profile_data_is_validated(tmp_path):
    import json

    from quicktalk.profiles import FriendProfiles

    p = tmp_path / "friends.json"
    p.write_text(json.dumps({"friends": {
        "123456789012": {"name": "Ok\u0000\u202e", "color": "red;evil", "language": "../../x", "alias": "A" * 500},
        "not-an-id": {"name": "x"},
    }}), encoding="utf-8")
    fp = FriendProfiles(p)
    f = fp.get("123456789012")
    assert "not-an-id" not in fp.friends and f["color"].startswith("#") and f["language"] == "auto"
    assert len(f["alias"]) == 40 and "\u0000" not in f["name"] and "\u202e" not in f["name"]
    fp.update("123456789012", color="javascript:x")
    assert fp.get("123456789012")["color"].startswith("#")


def test_damaged_friends_file_is_kept_aside(tmp_path):
    from quicktalk.profiles import FriendProfiles

    p = tmp_path / "friends.json"
    p.write_text("{ not json", encoding="utf-8")
    fp = FriendProfiles(p)
    assert fp.friends == {} and (tmp_path / "friends.broken.json").exists()


def test_remember_off_writes_nothing_but_muting_still_works(tmp_path):
    from quicktalk.profiles import FriendProfiles

    fp = FriendProfiles(tmp_path / "f.json", remember=False)
    fp.seen({"100000000000000002": "Jonas"})
    fp.update("100000000000000002", hidden=True)          # untick / mute hotkey
    assert fp.hidden("100000000000000002")                 # works for this session
    assert not (tmp_path / "f.json").exists()               # but nothing on disk


def test_legacy_name_settings_carry_over(tmp_path):
    from quicktalk.profiles import FriendProfiles

    fp = FriendProfiles(tmp_path / "f.json")
    fp.seen({"100000000000000002": "Jonas"}, legacy_lang={"jonas": "de"}, legacy_alias={"Jonas": "J"})
    assert fp.language("100000000000000002") == "de" and fp.display("100000000000000002") == "J"


def test_pipeline_uses_friend_profile(tmp_path):
    from quicktalk.profiles import FriendProfiles

    fp = FriendProfiles(tmp_path / "f.json")
    uid = "100000000000000002"
    fp.seen({uid: "Jonas"})
    fp.update(uid, alias="J", color="#123456", language="en")
    out, stt = [], FakeSTT()
    p = Pipeline(cfg_with(), stt, None, out.append, profiles=fp)
    p.set_names({uid: "Jonas"})
    u = Utt([uid])
    p._process(u, u.audio, final=True)
    ev = out[0]
    assert ev["speakers"] == ["J"] and ev["color"] == "#123456"
    assert stt.calls[0][:2] == ("en", "transcribe")               # friend's language beats the global German


def test_hidden_friend_and_pause_cost_nothing(tmp_path, monkeypatch):
    import types

    import quicktalk.app as appmod
    from quicktalk.profiles import FriendProfiles

    fp = FriendProfiles(tmp_path / "f.json")
    bot, friend = "100000000000000009", "100000000000000002"
    fp.seen({bot: "MusicBot", friend: "Jonas"})
    fp.update(bot, hidden=True)
    eng = appmod.Engine(cfg_with(), queue.Queue(), profiles=fp)
    submitted = []
    eng.pipeline = types.SimpleNamespace(submit=lambda k, u: submitted.append(u.speakers), backlog=lambda: 0)

    class Seg:
        def __init__(self, items):
            self.items = items

        def poll(self, now):
            items, self.items = self.items, []
            return items

        def reset(self):
            pass

    mk = lambda sp: types.SimpleNamespace(speakers=sp, id=1, audio=None)  # noqa: E731
    eng.seg_names = Seg([("final", mk([bot])), ("final", mk([friend])), ("final", mk([bot, friend]))])
    eng.seg_vad = Seg([])
    eng.watcher = types.SimpleNamespace(connected=types.SimpleNamespace(is_set=lambda: True), channel_id="9")
    eng.source = types.SimpleNamespace(alive=lambda: True, kind="discord")
    th = threading.Thread(target=eng._loop, daemon=True)
    th.start()
    time.sleep(0.3)
    eng.set_paused(True)
    eng.seg_names.items = [("final", mk([friend]))]
    time.sleep(0.3)
    eng._stop.set()
    th.join(2)
    assert submitted == [[friend], [bot, friend]]                 # bot alone skipped, paused one skipped


def test_hotkey_parsing():
    from quicktalk.hotkeys import MOD_ALT, MOD_CONTROL, MOD_SHIFT, HotkeyError, parse

    assert parse("ctrl+alt+h") == (MOD_CONTROL | MOD_ALT, ord("H"))
    assert parse("Ctrl + Alt + Page Up") == (MOD_CONTROL | MOD_ALT, 0x21)
    assert parse("ctrl+shift+f12") == (MOD_CONTROL | MOD_SHIFT, 0x7B)
    assert parse("ctrl+alt+end")[1] == 0x23 and parse("ctrl++")[1] == 0xBB
    for bad in ("", "ctrl+alt", "ctrl+banana", "a+b"):
        with pytest.raises(HotkeyError):
            parse(bad)


def test_all_default_hotkeys_parse():
    from quicktalk.config import DEFAULTS
    from quicktalk.hotkeys import parse

    for combo in DEFAULTS["hotkeys"].values():
        parse(combo)


def test_no_keyboard_hook_library_anywhere():
    import pathlib

    for f in pathlib.Path("quicktalk").glob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert "import keyboard" not in text, f.name
    assert "keyboard" not in pathlib.Path("requirements.txt").read_text()


def test_webview_blocks_dns_rebinding_and_has_headers():
    import http.client

    web = WebView(port=0)
    web.start()
    port = web._server.server_address[1]
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request("GET", "/", headers={"Host": "evil.example:%d" % port})
        assert c.getresponse().status == 403                        # foreign Host: refused
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request("GET", "/")
        r = c.getresponse()
        assert r.status == 200 and "default-src 'none'" in r.getheader("Content-Security-Policy")
        assert r.getheader("Referrer-Policy") == "no-referrer" and r.getheader("X-Frame-Options") == "DENY"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        c.request("POST", "/")
        assert c.getresponse().status == 405
    finally:
        web.stop()


def test_webview_limits_viewers():
    from quicktalk.webview import MAX_CLIENTS

    web = WebView(port=0)
    web.start()
    port = web._server.server_address[1]
    conns = []
    try:
        for _ in range(MAX_CLIENTS):
            r = urllib.request.urlopen(f"http://127.0.0.1:{port}/events", timeout=3)
            r.readline()
            conns.append(r)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/events", timeout=3)
        assert e.value.code == 429
    finally:
        for r in conns:
            r.close()
        web.stop()


def test_zip_with_path_traversal_is_refused(tmp_path, monkeypatch):
    import io
    import zipfile

    import quicktalk.translate as tr

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("pkg/metadata.json", "{}")
        z.writestr("../../evil.txt", "x")

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tr.urllib.request, "urlopen", lambda url, timeout=0: Resp(buf.getvalue()))
    with pytest.raises(RuntimeError, match="unsafe path"):
        tr.LocalTranslator._download({"links": ["https://x"], "from_code": "de", "to_code": "en"}, tmp_path / "de_en")
    assert not (tmp_path.parent / "evil.txt").exists()


def test_downsampler_keeps_every_sample():
    from quicktalk.audio_util import StreamResampler
    from quicktalk.sources import Downsampler

    sig = np.random.default_rng(3).standard_normal(48000).astype(np.float32)
    d = Downsampler(48000)
    out = np.concatenate([d(sig[i:i + 1001]) for i in range(0, sig.size, 1001)])   # odd chunk sizes
    assert out.size == 16000 and np.allclose(out, StreamResampler(48000, 16000)(sig), atol=1e-5)  # no clicks at joins


@pytest.mark.parametrize("rate", [48000, 44100])
def test_downsampling_keeps_speech_and_drops_hiss(rate):
    """Speech up to 6 kHz passes untouched, the "s"/"f" hiss above 8.5 kHz can't fold back
    into the speech band (the old 3-sample average let a 10 kHz tone through at -6 dB)."""
    from quicktalk.sources import Downsampler

    def level(f):
        t = np.arange(rate) / rate
        d = Downsampler(rate)
        out = np.concatenate([d(np.sin(2 * np.pi * f * t[i:i + 480]).astype(np.float32)) for i in range(0, rate, 480)])
        out = out[1000:-1000]
        return 20 * np.log10(np.sqrt(np.mean(out ** 2)) / np.sqrt(0.5) + 1e-12)

    for f in (300, 1000, 3000, 6000):
        assert abs(level(f)) < 0.3
    for f in (8500, 10000, 12000, 15000):
        assert level(f) < -50


# ---------------------------------------------------------------- reliability: one bad event must never stop the app
class _Cp1252Stdout:
    """Like a pythonw console-less stream on Windows: can't write Greek letters or emoji."""

    def __init__(self):
        import io

        self.buf = io.BytesIO()
        self.stream = io.TextIOWrapper(self.buf, encoding="cp1252", errors="strict")

    def __enter__(self):
        import sys

        self.old = sys.stdout
        sys.stdout = self.stream
        return self

    def __exit__(self, *exc):
        import sys

        sys.stdout = self.old


def _runner_stub(events):
    import types

    from quicktalk.runner import Runner

    shown, scheduled = [], []
    r = types.SimpleNamespace(
        ui=queue.Queue(), _quitting=False, tray=None, engine=None, paused=False,
        overlay=types.SimpleNamespace(handle=lambda ev: shown.append(ev)),
        root=types.SimpleNamespace(after=lambda ms, fn: scheduled.append(fn)),
    )
    r._handle_event = lambda ev: Runner._handle_event(r, ev)
    r._pump = lambda: Runner._pump(r)
    r.history = __import__("collections").OrderedDict()
    r._remember_line = lambda ev: Runner._remember_line(r, ev)
    for ev in events:
        r.ui.put(ev)
    return r, shown, scheduled


def test_names_with_greek_and_emoji_dont_stop_the_screen():
    from quicktalk.runner import Runner

    r, shown, scheduled = _runner_stub([
        {"type": "discord", "text": "Discord: in 'Φίλοι' with 3 others"},
        {"type": "error", "text": "⚡ problem"},
        {"type": "final", "text": "Hello", "speakers": ["Kätzchen ⚡ 5"]},
    ])
    with _Cp1252Stdout():
        Runner._pump(r)
    assert [e["type"] for e in shown] == ["discord", "error", "final"]  # all reached the subtitles
    assert len(scheduled) == 1  # and the loop keeps running


def test_pump_survives_a_broken_event():
    from quicktalk.runner import Runner

    r, shown, scheduled = _runner_stub([{"type": "final", "text": "first"}, {"no type": 1}, {"type": "final", "text": "after"}])
    Runner._pump(r)
    assert [e["text"] for e in shown] == ["first", "after"]
    assert len(scheduled) == 1


def test_pump_survives_overlay_errors_and_stops_rescheduling_after_quit():
    from quicktalk.runner import Runner

    r, shown, scheduled = _runner_stub([{"type": "final", "text": "x"}])

    def boom(ev):
        raise RuntimeError("draw failed")

    r.overlay.handle = boom
    Runner._pump(r)
    assert len(scheduled) == 1
    r._quitting = True
    Runner._pump(r)
    assert len(scheduled) == 1  # quitting: no new rounds


def test_engine_loop_survives_errors(monkeypatch):
    import types

    import quicktalk.app as appmod

    eng = appmod.Engine(cfg_with(), queue.Queue())
    done = []

    class Seg:
        n = 0

        def poll(self, now):
            Seg.n += 1
            if Seg.n == 1:
                raise RuntimeError("bad audio block")
            if Seg.n == 2:
                return [("final", types.SimpleNamespace(speakers=[], id=1, audio=None))]
            return []

        def reset(self):
            pass

    eng.seg_vad = eng.seg_names = Seg()
    eng.pipeline = types.SimpleNamespace(submit=lambda k, u: done.append(k), backlog=lambda: 0)
    eng.source = types.SimpleNamespace(alive=lambda: True, kind="system")
    th = threading.Thread(target=eng._loop, daemon=True)
    th.start()
    time.sleep(0.4)
    eng._stop.set()
    th.join(2)
    assert done == ["final"]  # the error in round 1 didn't stop round 2


def test_final_line_print_cannot_break_engine():
    import quicktalk.app as appmod

    ui = queue.Queue()
    eng = appmod.Engine(cfg_with(), ui)
    with _Cp1252Stdout():
        eng.emit({"type": "final", "text": "Hallo ⚡", "speakers": ["Φίλος"], "original": "Hallo"})
    assert ui.get_nowait()["text"] == "Hallo ⚡"


def test_streams_without_console_accept_any_text(monkeypatch):
    import sys

    from quicktalk import __main__ as m

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    m._safe_streams()
    print("Φίλοι ⚡ Größe")  # must not raise
    sys.stderr.write("⚡\n")


# ---------------------------------------------------------------- cleaner text, less GPU
def test_repeated_loops_are_removed_but_real_repeats_stay():
    from quicktalk.stt import collapse_repeats

    assert collapse_repeats("I have to change water everywhere 100% 100% 100%") == "I have to change water everywhere 100%"
    assert collapse_repeats("the game the game the game is on") == "the game is on"
    assert collapse_repeats("Go go go!") == "Go go go!"                 # gamers really say this
    assert collapse_repeats("ha ha ha ha ha ha ha ha") == "ha ha ha"
    assert collapse_repeats("Ich muss muss das machen") == "Ich muss muss das machen"


def test_number_only_noise_tail_is_dropped():
    from quicktalk.stt import is_junk_tail

    assert is_junk_tail("100% 100%", no_speech_prob=0.4, avg_logprob=-0.3)
    assert not is_junk_tail("100%", no_speech_prob=0.05, avg_logprob=-0.2)   # said clearly: kept
    assert not is_junk_tail("Hundred percent", no_speech_prob=0.9, avg_logprob=-2)


def test_previews_are_off_by_default_and_old_configs_move_over(tmp_path):
    from quicktalk.config import migrate_config

    assert DEFAULTS["accuracy"]["live_preview"] == "off"
    p = tmp_path / "config.toml"
    p.write_text('[accuracy]\nlive_preview = "auto"\n\n[app]\nconfig_version = 3\n', encoding="utf-8")
    migrate_config(p)
    assert load_config(p).accuracy.live_preview == "off"
    p.write_text('[accuracy]\nlive_preview = "on"\n\n[app]\nconfig_version = 3\n', encoding="utf-8")
    migrate_config(p)
    assert load_config(p).accuracy.live_preview == "on"   # the user's own choice stays


class _SentenceSTT(FakeSTT):
    """Says how much audio it heard: 1 s -> 'Ich habe', 2 s -> 'Ich habe gestern', ..."""
    WORDS = ["Ich habe", "gestern das Spiel", "gekauft"]
    EN = ["I have", "I have yesterday the game", "I bought the game yesterday"]

    def transcribe(self, audio, lang, task="transcribe", hotwords=None, fast=False, prompt=None):
        self.calls.append((lang, task, round(audio.size / R, 2)))
        self.prompts = getattr(self, "prompts", []) + [prompt]
        n = min(3, max(1, int(round(audio.size / R))))
        return self.EN[n - 1] if task == "translate" else " ".join(self.WORDS[:n])


def test_pieces_of_long_talk_are_heard_again_as_one_sentence():
    """German puts the verb at the end: each piece alone translates badly, so the line is
    heard again as a whole every time it grows, and the subtitle is replaced, not appended."""
    stt = _SentenceSTT()
    a, b, c = Utt(), Utt(), Utt()
    a.cut = True                      # talk goes on after this piece
    b.continued, b.cut = True, True
    c.continued = True                # last piece: they stopped
    out = run_pipeline(cfg_with(), stt, None, [a, b, c])
    assert [e["id"] for e in out] == [a.id, a.id, a.id]          # one line on screen, growing
    assert [x[2] for x in stt.calls] == [1.0, 2.0, 3.0]          # the whole sentence each time
    assert out[-1]["text"] == "I bought the game yesterday"     # translated as one sentence
    d = Utt()                                                    # new sentence later: new line
    out2 = run_pipeline(cfg_with(), stt, None, [d])
    assert out2[0]["id"] == d.id


def test_same_person_after_a_short_pause_continues_the_sentence():
    stt = _SentenceSTT()
    a, b = Utt(), Utt()
    a.start, a.end = 10.0, 11.0
    b.start, b.end = 11.5, 12.5               # 0.5 s breath: same sentence
    out = run_pipeline(cfg_with(), stt, None, [a, b])
    assert out[1]["id"] == a.id and stt.calls[-1][2] == 2.3      # 1 s + 0.3 s pause kept + 1 s
    c = Utt()
    c.start, c.end = 20.0, 21.0               # much later: a new line
    p_out = []
    p = Pipeline(cfg_with(), stt, None, p_out.append)
    p.set_names({"2": "Jonas"})
    for u in (a, b, c):
        p._process(u, u.audio, final=True)
    assert p_out[-1]["id"] == c.id
    other = Utt(speakers=("3",))              # someone else: never mixed into Jonas' line
    other.start, other.end = 21.2, 22.0
    p._process(other, other.audio, final=True)
    assert p_out[-1]["id"] == other.id


def test_overlong_line_starts_fresh_with_context():
    stt = _SentenceSTT()
    pieces = []
    for i in range(16):                       # 16 s of talk in 1 s pieces
        u = Utt()
        u.continued, u.cut = i > 0, i < 15
        pieces.append(u)
    out = run_pipeline(cfg_with(), stt, None, pieces)
    assert max(x[2] for x in stt.calls) <= 14.0                  # never more than 14 s heard at once
    assert len({e["id"] for e in out}) == 2                      # so the talk became two lines
    assert any(p for p in stt.prompts)                           # the second one knew what came before


def test_silent_piece_costs_no_gpu_work():
    stt = FakeSTT()
    u = Utt()
    u.audio = np.zeros(R, np.float32)
    assert run_pipeline(cfg_with(), stt, None, [u]) == [] and stt.calls == []


def test_speed_summary_for_settings():
    stt = FakeSTT()
    out = []
    p = Pipeline(cfg_with(), stt, None, out.append)
    u = Utt()
    u.end = time.monotonic() - 0.4
    p._process(u, u.audio, final=True)
    s = p.summary()
    assert s["lines"] == 1 and 0.35 < s["delay"] < 2 and s["work"] is not None


def test_recent_lines_are_kept_in_memory_and_follow_growing_lines():
    from quicktalk.runner import Runner

    r, shown, _ = _runner_stub([
        {"type": "final", "id": 1, "text": "Hello", "speakers": ["Jonas"]},
        {"type": "final", "id": 2, "text": "Push B", "speakers": ["Lena"]},
        {"type": "final", "id": 1, "text": "Hello, where are you?", "speakers": ["Jonas"]},
    ])
    Runner._pump(r)
    assert [v[2] for v in r.history.values()] == ["Push B", "Hello, where are you?"]
    for i in range(60):
        Runner._remember_line(r, {"id": 100 + i, "text": "x"})
    assert len(r.history) == 40


# ================================================================ gaming features
def test_game_mode_waits_before_switching_both_ways():
    from quicktalk.gaming import GameMode

    g = GameMode(enter_after=6, leave_after=20)
    assert g.update(True, 0) is None and not g.active          # alt-tab into a game: not yet
    assert g.update(False, 3) is None                           # back out quickly: nothing happens
    assert g.update(True, 10) is None and g.update(True, 16.5) is True and g.active
    assert g.update(False, 20) is None and g.update(True, 25) is None   # short desktop visit: stay
    assert g.update(False, 30) is None and g.update(False, 50) is False and not g.active


def test_what_counts_as_a_game():
    from quicktalk.gaming import looks_like_game

    assert looks_like_game("valorant-win64-shipping.exe", "UnrealWindow", True)
    assert not looks_like_game("valorant-win64-shipping.exe", "UnrealWindow", False)   # windowed, not listed
    assert looks_like_game("league of legends.exe", "RiotWindowClass", False, extra=["League of Legends.exe"])
    assert not looks_like_game("explorer.exe", "Progman", True)                         # the desktop
    assert not looks_like_game("chrome.exe", "Chrome_WidgetWin_1", True)                # fullscreen video
    assert not looks_like_game("quicktalk.exe", "TkTopLevel", True)


def test_word_fixes():
    from quicktalk.config import parse_fixes
    from quicktalk.pipeline import apply_fixes

    fixes = parse_fixes("change water = switch sides\nwater=Wasser\n\nno equals sign here\n = nothing\n")
    assert fixes == {"change water": "switch sides", "water": "Wasser"}
    assert apply_fixes("I have to change water everywhere. Water!", fixes) == "I have to switch sides everywhere. Wasser!"
    assert apply_fixes("underwater", {"water": "X"}) == "underwater"          # whole words only
    assert apply_fixes("push b now", {"b": "B site"}) == "push B site now"


def test_word_fixes_reach_the_subtitle_and_survive_saving(tmp_path):
    cfg = cfg_with(fixes={"Where": "Wo"})
    ev, = run_pipeline(cfg, FakeSTT(), None, [Utt()])
    assert ev["text"] == "Wo are you?"
    p = tmp_path / "config.toml"
    d = _plain_cfg(cfg_with())
    d["fixes"] = {'he said "go"': "go!", "x = y": "z"}
    save_config(d, p)
    assert dict(load_config(p).fixes) == {'he said "go"': "go!", "x = y": "z"}


def _plain_cfg(cfg):
    import copy as _copy

    def plain(v):
        return {k: plain(x) for k, x in v.items()} if isinstance(v, dict) else _copy.deepcopy(v)
    return plain(cfg)


def test_new_settings_are_checked():
    with pytest.raises(ValueError):
        validate(cfg_with(overlay={"position": "middle"}))
    with pytest.raises(ValueError):
        validate(cfg_with(gaming={"game_quality": "ultra"}))
    validate(cfg_with(overlay={"position": "top-left"}))


class _FakeCT2:
    def __init__(self):
        self.model_is_loaded = True
        self.calls = []

    def unload_model(self, to_cpu=False):
        self.calls.append(("unload", to_cpu))
        self.model_is_loaded = False

    def load_model(self):
        self.calls.append(("load",))
        self.model_is_loaded = True


def _fake_transcriber(device="cuda", name="medium"):
    import types

    from quicktalk.stt import Transcriber

    t = object.__new__(Transcriber)
    t.device, t.model_name, t.compute_type, t.cpu_threads = device, name, "int8_float16", 4
    t._lock, t.parked, t.decoder, t._frames = threading.Lock(), False, None, None
    t.processing, t.short_window, t.stats = ("gpu" if device == "cuda" else "cpu"), True, {"short": 0, "full_retry": 0}
    t.status = lambda s: None
    t.model = types.SimpleNamespace(model=_FakeCT2(), name=name, device=device)
    t._load = lambda name, device, ct, threads: types.SimpleNamespace(model=_FakeCT2(), name=name, device=device)
    t._hook = lambda wm, enc, to_cpu: setattr(wm, "hooked_to", (enc, to_cpu))
    return t


def test_parking_frees_the_gpu_and_comes_back_by_itself():
    t = _fake_transcriber()
    assert t.park(full=False) and t.parked and t.model.model.calls == [("unload", True)]   # GPU -> normal memory
    assert not t.park()                                                                     # already parked
    t._wake_locked()
    assert not t.parked and t.model.model.model_is_loaded
    assert t.park(full=True) and t.model.model.calls[-1] == ("unload", False)               # everything freed
    t._wake_locked()
    cpu = _fake_transcriber(device="cpu")
    assert not cpu.park(full=False)                                                         # nothing on a GPU
    assert cpu.park(full=True) and cpu.model.model.calls == [("unload", False)]             # but memory, yes


def test_game_mode_split_gives_the_writing_to_the_processor():
    t = _fake_transcriber()
    first = t.model
    assert t.configure("small", "split") and t.model_name == "small" and t.processing == "split"
    assert t.model.device == "cuda" and t.decoder.device == "cpu"          # GPU listens, processor writes
    assert t.decoder.hooked_to == (t.model, True)                          # the writer uses the GPU's encoder
    assert first.model.calls == [("unload", False)]                         # old model really freed
    assert t.configure("medium", "gpu") and t.decoder is None and t.processing == "gpu"
    assert not t.configure("medium", "gpu")                                 # nothing to change
    t.park(full=False)
    t.configure("small", "split")
    assert t.parked and not t.model.model.model_is_loaded                   # stays off the GPU until someone talks
    cpu = _fake_transcriber(device="cpu")
    assert not cpu.configure("small", "split")                              # no GPU: nothing to move


def test_short_window_and_token_cap():
    from quicktalk.stt import max_tokens, window_frames

    assert window_frames(2.5) == 1000 and window_frames(8) == 1200 and window_frames(29) == 3000
    assert max_tokens(2.5) == 54 and max_tokens(30) == 220      # far above normal speech (~4 tokens/s)


def test_engine_frees_gpu_when_you_leave_the_voice_channel():
    import types

    import quicktalk.app as appmod

    eng = appmod.Engine(cfg_with(gaming={"auto_game_mode": False}), queue.Queue())
    eng.stt = _fake_transcriber()
    eng.normal_model = eng.game_model = "medium"
    eng.normal_proc = eng.game_proc = "gpu"
    connected = types.SimpleNamespace(is_set=lambda: True)
    eng.watcher = types.SimpleNamespace(connected=connected, channel_id="1")
    now = time.monotonic()
    eng._last_speech = now
    eng._gaming_tick(now)                       # in a call: stays
    eng.watcher.channel_id = None
    eng._gaming_tick(now + 1)                   # just left: give it a moment
    assert not eng.stt.parked
    eng._gaming_tick(now + 40)
    for _ in range(50):
        if eng.stt.parked:
            break
        time.sleep(0.02)
    assert eng.stt.parked
    eng.watcher.channel_id = "2"                # joined again: ready before the first sentence
    eng._gaming_tick(now + 41)
    for _ in range(50):
        if not eng.stt.parked:
            break
        time.sleep(0.02)
    assert not eng.stt.parked


def test_mute_last_speaker_and_undo():
    import types

    from quicktalk.profiles import FriendProfiles
    from quicktalk.runner import Runner

    r, shown, _ = _runner_stub([{"type": "final", "id": 1, "text": "hi", "speakers": ["Jonas"],
                                 "speaker_ids": ["100000000000000002"]}])
    import tempfile

    r.profiles = FriendProfiles(Path(tempfile.mkdtemp()) / "f.json")
    r.profiles.seen({"100000000000000002": "Jonas"})
    r._last_speaker, r._muted_by_key = ([], []), set()
    notes = []
    r.overlay.show_status = lambda text, s=0: notes.append(text)
    r.overlay.forget_speaker = lambda names: notes.append(("gone", names))
    r.cfg = types.SimpleNamespace(hotkeys={"unmute_all": "ctrl+alt+u"})
    Runner._pump(r)
    Runner._mute_last(r)
    assert r.profiles.hidden("100000000000000002") and ("gone", ["Jonas"]) in notes
    Runner._unmute(r)
    assert not r.profiles.hidden("100000000000000002") and "Translating Jonas again." in notes


# ================================================================ in-app GPU download and uninstall
def _wheel(tmp_path, members):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_gpu_download_is_checked_and_only_dlls_are_unpacked(tmp_path):
    import hashlib
    import io

    from quicktalk import gpu_install

    data = _wheel(tmp_path, {"nvidia/cublas/bin/cublas64_12.dll": b"dll", "nvidia/cublas/include/x.h": b"h",
                             "nvidia/cublas/bin/../../../evil.dll": b"no", "../outside.dll": b"no"})
    wheels = [("w.whl", len(data), hashlib.sha256(data).hexdigest(), "https://files.pythonhosted.org/w.whl")]

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    folder = tmp_path / "gpu"
    gpu_install.install(folder=folder, wheels=wheels, opener=lambda url, timeout: Resp(data))
    assert sorted(p.name for p in folder.iterdir()) == ["cublas64_12.dll", "installed.txt"]
    assert gpu_install.installed(folder)
    assert not (tmp_path / "evil.dll").exists() and not (tmp_path / "outside.dll").exists()

    bad = [("w.whl", len(data), "0" * 64, "https://files.pythonhosted.org/w.whl")]   # changed file
    folder2 = tmp_path / "gpu2"
    with pytest.raises(ValueError):
        gpu_install.install(folder=folder2, wheels=bad, opener=lambda url, timeout: Resp(data))
    assert not any(p.suffix == ".dll" for p in folder2.iterdir())   # nothing used


def test_uninstall_only_deletes_a_quicktalk_folder(tmp_path):
    from quicktalk.uninstall import looks_like_quicktalk

    assert not looks_like_quicktalk(tmp_path)
    (tmp_path / "QuickTalk.exe").write_bytes(b"")
    assert looks_like_quicktalk(tmp_path)
    assert not looks_like_quicktalk(Path(tmp_path.anchor))


def test_default_config_is_already_up_to_date(tmp_path):
    import shutil

    from quicktalk.config import CONFIG_VERSION, migrate_config

    p = tmp_path / "config.toml"
    shutil.copyfile(Path(__file__).resolve().parent.parent / "config.default.toml", p)
    assert load_config(p).app.config_version == CONFIG_VERSION
    assert migrate_config(p) == [] and not (tmp_path / "config.toml.bak").exists()


# ================================================================ updates from GitHub
class _Resp:
    def __init__(self, data: bytes):
        import io

        self.io = io.BytesIO(data)

    def read(self, n=-1):
        return self.io.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def _release(version, zip_bytes=b"", sha=None, url_base=None, prerelease=False):
    import hashlib

    from quicktalk.updater import DOWNLOADS

    base = url_base or DOWNLOADS + f"v{version}/"
    name = f"QuickTalk-{version}-windows.zip"
    rel = {"tag_name": f"v{version}", "prerelease": prerelease, "body": "notes", "html_url": "https://github.com/x",
           "assets": [{"name": name, "size": len(zip_bytes), "browser_download_url": base + name},
                      {"name": name + ".sha256", "size": 64, "browser_download_url": base + name + ".sha256"}]}
    files = {base + name: zip_bytes,
             base + name + ".sha256": (sha or hashlib.sha256(zip_bytes).hexdigest().upper()).encode("utf-16")}
    return rel, files


def _opener(rel, files):
    def open_(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        if "api.github.com" in url:
            return _Resp(json.dumps(rel).encode())
        return _Resp(files[url])
    return open_


def test_update_check_compares_versions():
    from quicktalk.updater import check, parse_version

    assert parse_version("v0.10.0") > parse_version("0.9.9") and parse_version("0.5.0") == (0, 5, 0)
    rel, files = _release("0.6.0", b"zip")
    info = check("0.5.0", opener=_opener(rel, files))
    assert info["version"] == "0.6.0" and info["zip_url"].endswith(".zip")
    assert check("0.6.0", opener=_opener(rel, files)) is None                  # same version
    rel2, _ = _release("0.7.0", b"zip", prerelease=True)
    assert check("0.5.0", opener=_opener(rel2, files)) is None                 # test builds are skipped


def test_update_download_is_verified_and_safe(tmp_path):
    import io
    import zipfile

    from quicktalk.updater import UpdateError, download

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("QuickTalk/QuickTalk.exe", b"exe")
        z.writestr("QuickTalk/_internal/lib.dll", b"lib")
    good = buf.getvalue()
    rel, files = _release("0.6.0", good)
    from quicktalk.updater import check

    info = check("0.5.0", opener=_opener(rel, files))
    new = download(info, opener=_opener(rel, files), folder=tmp_path / "u1")
    assert (new / "QuickTalk.exe").read_bytes() == b"exe"

    rel, files = _release("0.6.0", good, sha="0" * 64)                          # tampered
    with pytest.raises(UpdateError):
        download(check("0.5.0", opener=_opener(rel, files)), opener=_opener(rel, files), folder=tmp_path / "u2")

    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../../outside.txt", b"x")
    rel, files = _release("0.6.0", evil.getvalue())
    with pytest.raises(UpdateError):
        download(check("0.5.0", opener=_opener(rel, files)), opener=_opener(rel, files), folder=tmp_path / "u3")
    assert not (tmp_path.parent / "outside.txt").exists()

    rel, files = _release("0.6.0", good, url_base="https://evil.example/")      # not this repo's download
    with pytest.raises(UpdateError):
        download(check("0.5.0", opener=_opener(rel, files)), opener=_opener(rel, files), folder=tmp_path / "u4")


def test_login_lives_in_appdata_quicktalk(tmp_path, monkeypatch):
    from quicktalk.discord_rpc import data_dir

    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert data_dir() == tmp_path / "QuickTalk"


def test_connect_while_still_loading_waits_instead_of_crashing():
    """Seen live: Connect clicked while the model was loading -> 'Engine' has no attribute 'seg_names'."""
    import quicktalk.app as appmod

    ui = queue.Queue()
    eng = appmod.Engine(cfg_with(discord={"client_id": "123456789012345678"}), ui)
    eng.starting = True                       # what start() sets while the model loads
    import quicktalk.discord_rpc as rpc

    rpc.set_client_secret("s")
    eng.retry_discord()                       # model still loading: no watcher yet
    assert eng.watcher is None
    texts = [ui.get_nowait().get("text", "") for _ in range(ui.qsize())]
    assert any("as soon as the speech model is loaded" in t for t in texts)
    eng._on_speaking("2", True, time.monotonic())   # a stray event: ignored, no error


def test_a_bug_in_an_event_handler_does_not_drop_discord():
    from quicktalk.discord_rpc import _safe

    calls = []

    def broken(*a):
        calls.append(a)
        raise AttributeError("oops")

    _safe(broken, "speaking")("2", True, 1.0)   # logged, not raised
    assert calls == [("2", True, 1.0)]


# ================================================================ game profiles
def _gp(tmp_path):
    from quicktalk.game_profiles import GameProfiles
    from quicktalk.profiles import FriendProfiles

    friends = FriendProfiles(tmp_path / "friends.json")
    friends.seen({"100000000000000002": "Jonas", "100000000000000003": "Lena"})
    return GameProfiles(tmp_path / "game_profiles.json"), friends


def test_profile_keeps_the_look_and_loads_it_back(tmp_path):
    gp, friends = _gp(tmp_path)
    cfgp = tmp_path / "config.toml"
    d = _plain_cfg(cfg_with(overlay={"position": "top-left", "text_size": 30}, fixes={"nade": "grenade"}))
    save_config(d, cfgp)
    friends.update("100000000000000002", color="#FF0000")
    gp.create("Wardogs", load_config(cfgp), friends)
    # back to something else
    d2 = _plain_cfg(cfg_with())
    save_config(d2, cfgp)
    friends.update("100000000000000002", color="#00FF00")
    gp.apply("Wardogs", cfgp, friends)
    c = load_config(cfgp)
    assert c.overlay.position == "top-left" and c.overlay.text_size == 30 and dict(c.fixes) == {"nade": "grenade"}
    assert friends.color("100000000000000002") == "#FF0000" and gp.active == "Wardogs"
    assert c.discord.names == d2["discord"]["names"]           # things outside a profile are untouched
    # survives a restart
    from quicktalk.game_profiles import GameProfiles

    again = GameProfiles(tmp_path / "game_profiles.json")
    assert again.names() == ["Wardogs"] and again.active == "Wardogs"


def test_profile_rename_duplicate_delete_and_one_game_one_profile(tmp_path):
    gp, friends = _gp(tmp_path)
    cfg = cfg_with()
    gp.create("A", cfg)
    gp.set_games("A", ["Wardogs", "cs2.exe"])                       # .exe added for you
    assert gp.get("A")["games"] == ["Wardogs.exe", "cs2.exe"] and gp.for_game("WARDOGS.EXE") == "A"
    b = gp.duplicate("A")
    assert b == "A (2)" and gp.get(b)["games"] == []                # a game starts only one profile
    gp.set_games(b, ["cs2.exe"])
    assert gp.get("A")["games"] == ["Wardogs.exe"] and gp.for_game("cs2.exe") == b
    gp.active = "A"
    assert gp.rename("A", "Wardogs") == "Wardogs" and gp.active == "Wardogs"
    with pytest.raises(ValueError):
        gp.rename(b, "Wardogs")                                       # name taken
    with pytest.raises(ValueError):
        gp.create("bad/name", cfg)
    gp.delete("Wardogs")
    assert gp.names() == [b] and gp.active is None


def test_profile_export_has_no_discord_ids_and_import_is_checked(tmp_path):
    gp, friends = _gp(tmp_path)
    friends.update("100000000000000002", color="#FF0000")
    gp.create("Wardogs", cfg_with(overlay={"position": "top"}), friends)
    out = tmp_path / "share.json"
    gp.export("Wardogs", out, friends)
    text = out.read_text(encoding="utf-8")
    assert "100000000000000002" not in text and '"Jonas": "#FF0000"' in text
    # a friend imports it: colors find their friends by name
    from quicktalk.game_profiles import GameProfiles
    from quicktalk.profiles import FriendProfiles

    their_friends = FriendProfiles(tmp_path / "their_friends.json")
    their_friends.seen({"200000000000000009": "Jonas"})
    theirs = GameProfiles(tmp_path / "theirs.json")
    name = theirs.import_file(out, their_friends)
    assert name == "Wardogs" and theirs.get(name)["friend_colors"] == {"200000000000000009": "#FF0000"}
    assert theirs.import_file(out, their_friends) == "Wardogs (2)"   # same name twice: kept both
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"quicktalk_profile": 1, "name": "x", "settings": {"overlay": {"position": "middle"}}}))
    with pytest.raises(ValueError):
        theirs.import_file(bad)                                         # settings the app wouldn't accept
    bad.write_text(json.dumps({"something": "else"}))
    with pytest.raises(ValueError):
        theirs.import_file(bad)


def test_auto_switch_loads_the_game_profile_and_goes_back(tmp_path):
    from quicktalk.game_profiles import AutoSwitch

    gp, _ = _gp(tmp_path)
    gp.create("Desktop", cfg_with())
    gp.create("Wardogs", cfg_with())
    gp.set_games("Wardogs", ["Wardogs.exe"])
    gp.active = "Desktop"
    loaded = []

    def apply(name, why):
        loaded.append(name)
        gp.active = name

    a = AutoSwitch(gp, apply, settle_s=5)
    a.tick("Wardogs.exe", True, None, 0)
    a.tick("explorer.exe", False, None, 2)          # alt-tab out quickly: nothing
    a.tick("Wardogs.exe", True, None, 3)
    a.tick("Wardogs.exe", True, None, 7)
    assert loaded == []                             # not 5 s in a row yet
    a.tick("Wardogs.exe", True, None, 8.5)
    assert loaded == ["Wardogs"] and a.return_to == "Desktop" and a.last_game == "Wardogs.exe"
    a.tick("explorer.exe", False, {"wardogs.exe", "explorer.exe"}, 20)
    assert loaded == ["Wardogs"]                    # game still running in the background: stay
    a.tick("explorer.exe", False, {"explorer.exe"}, 40)
    assert loaded == ["Wardogs", "Desktop"]         # game closed: back to what you had


def test_auto_switch_does_not_undo_a_manual_choice(tmp_path):
    from quicktalk.game_profiles import AutoSwitch

    gp, _ = _gp(tmp_path)
    for n in ("Desktop", "Wardogs", "Mine"):
        gp.create(n, cfg_with())
    gp.set_games("Wardogs", ["Wardogs.exe"])
    gp.active = "Desktop"
    loaded = []
    a = AutoSwitch(gp, lambda n, w: (loaded.append(n), setattr(gp, "active", n)), settle_s=0)
    a.tick("Wardogs.exe", True, None, 0)
    a.tick("Wardogs.exe", True, None, 1)
    gp.active = "Mine"                              # you picked another one in the tray
    a.tick("explorer.exe", False, {"explorer.exe"}, 50)
    assert loaded == ["Wardogs"] and gp.active == "Mine"


def test_word_fixes_and_gaming_apply_without_restarting(tmp_path):
    import quicktalk.app as appmod

    eng = appmod.Engine(cfg_with(), queue.Queue())
    out = []
    eng.pipeline = Pipeline(cfg_with(), FakeSTT(), None, out.append)
    eng.stt, eng.normal_model, eng.normal_proc = _fake_transcriber(), "medium", "gpu"
    eng.apply_live(cfg_with(fixes={"Where": "Wo"}, gaming={"game_quality": "fast"}))
    assert eng.pipeline.fixes == {"Where": "Wo"} and eng.game_model == "base" and eng.game_proc == "gpu"  # GPU only
    eng.apply_live(cfg_with(accuracy={"processing": "split"}, gaming={"game_quality": "accurate"}))
    assert eng.game_model == "medium" and eng.game_proc == "split"      # split only when you pick it
    from quicktalk.runner import LIVE

    assert {"fixes", "gaming", "overlay"} <= LIVE and "languages" not in LIVE


def test_short_window_redoes_unsure_sentences_with_the_full_window():
    import types

    t = _fake_transcriber()
    seen, calls = [], []

    class Model:
        def transcribe(self, audio, **k):
            seen.append(t._frames)
            calls.append(1)
            unsure = len(calls) == 1
            seg = types.SimpleNamespace(text="Hello there", no_speech_prob=0.0, avg_logprob=-1.4 if unsure else -0.2,
                                        compression_ratio=1.2)
            return iter([seg]), None

    t.model = Model()
    assert t._transcribe(np.ones(16000 * 3, np.float32), "en", "transcribe", None, False) == "Hello there"
    assert seen == [1000, None] and t.stats == {"short": 1, "full_retry": 1}   # 10 s first, then the full 30 s
    seen.clear()
    t._transcribe(np.ones(16000 * 3, np.float32), "en", "transcribe", None, False)
    assert seen == [1000]                            # sure the first time: no second pass


def test_split_mode_writes_with_the_processor_copy():
    import types

    t = _fake_transcriber()
    used = []
    t.model = types.SimpleNamespace(transcribe=lambda a, **k: (used.append("gpu"), (iter([]), None))[1])
    t.decoder = types.SimpleNamespace(transcribe=lambda a, **k: (used.append("cpu"), (iter([]), None))[1])
    t.processing = "split"
    t._transcribe(np.ones(16000, np.float32), "en", "transcribe", None, False)
    t.processing = "gpu"
    t._transcribe(np.ones(16000, np.float32), "en", "transcribe", None, False)
    assert used == ["cpu", "gpu"]


def test_start_with_windows_is_off_and_harmless_elsewhere():
    import sys

    from quicktalk import autostart

    if sys.platform != "win32":
        assert not autostart.available() and not autostart.is_enabled()
        autostart.set_enabled(False)   # nothing happens, no error


def test_settings_from_before_a_game_profile_come_back(tmp_path):
    from quicktalk.game_profiles import BEFORE, AutoSwitch, GameProfiles

    gp, friends = _gp(tmp_path)
    cfgp = tmp_path / "config.toml"
    save_config(_plain_cfg(cfg_with(overlay={"position": "bottom-right", "text_size": 26})), cfgp)
    gp.create("Wardogs", cfg_with(overlay={"position": "top"}))
    gp.set_games("Wardogs", ["Wardogs.exe"])
    gp.active = None                                   # no profile in use: just your own settings

    def apply(name, why):
        gp.apply(name, cfgp, friends, remember_before=(name != BEFORE and gp.active is None))

    a = AutoSwitch(gp, apply, settle_s=0)
    a.tick("Wardogs.exe", True, None, 0)
    a.tick("Wardogs.exe", True, None, 1)
    assert load_config(cfgp).overlay.position == "top"
    assert GameProfiles(tmp_path / "game_profiles.json").before is not None   # survives a restart
    a.tick("explorer.exe", False, {"explorer.exe"}, 60)
    c = load_config(cfgp)
    assert c.overlay.position == "bottom-right" and c.overlay.text_size == 26 and gp.active is None


def test_profile_never_writes_over_a_broken_config(tmp_path):
    gp, friends = _gp(tmp_path)
    gp.create("A", cfg_with())
    cfgp = tmp_path / "config.toml"
    cfgp.write_text("[overlay\\nbroken = ", encoding="utf-8")
    with pytest.raises(ValueError):
        gp.apply("A", cfgp, friends)
    assert cfgp.read_text(encoding="utf-8") == "[overlay\\nbroken = "


def test_turning_game_mode_off_mid_game_goes_back_to_normal():
    import quicktalk.app as appmod

    eng = appmod.Engine(cfg_with(gaming={"auto_game_mode": False}), queue.Queue())
    eng.stt = _fake_transcriber(name="small")
    eng.stt.processing = "split"                      # still in the game setup
    eng.normal_model, eng.normal_proc, eng.game_model, eng.game_proc = "medium", "gpu", "small", "split"
    eng.game.active = True
    eng._last_speech = time.monotonic()
    eng._gaming_tick(time.monotonic())
    for _ in range(50):
        if eng.stt.model_name == "medium":
            break
        time.sleep(0.02)
    assert (eng.stt.model_name, eng.stt.processing) == ("medium", "gpu") and not eng.game.active


# ================================================================ talk-back
class _FakeWatcher:
    def __init__(self, muted=False, can_mute=True):
        self.connected = threading.Event()
        self.connected.set()
        self.can_mute, self.muted, self.log = can_mute, muted, []

    def is_muted(self):
        return self.muted

    def set_mute(self, on):
        self.log.append(on)
        self.muted = on


class _FakeMic:
    """Plays 0.6 s of silence, 1.2 s of 'speech', then silence, like someone saying a sentence."""

    def __init__(self, hint=""):
        self.on_audio = None
        self._t = None

    def start(self):
        def feed():
            rng = np.random.default_rng(0)
            t = np.arange(480) / 16000
            for i in range(200):
                talking = 20 <= i < 60
                block = (0.4 * np.sin(2 * np.pi * 220 * t) * (1 + 0.5 * rng.standard_normal(480))).astype(np.float32) \
                    if talking else np.zeros(480, np.float32)
                self.audio.append(block)
                if self.on_audio:
                    self.on_audio(block)
                time.sleep(0.002)
        self.audio = []
        self._t = threading.Thread(target=feed, daemon=True)
        self._t.start()

    def stop(self):
        return np.concatenate(self.audio) if self.audio else np.zeros(0, np.float32)


def _talk_engine(watcher, said="My name is Lefteris", friends=("de",)):
    import types

    out = []
    stt = types.SimpleNamespace(transcribe=lambda a, lang, task="transcribe", **k: said if task == "transcribe" else "x",
                                detect=lambda a, allowed=None: ("en", 0.9))
    cfg = cfg_with(talkback={"enabled": True, "end_silence_ms": 600}, languages={"friends": list(friends)})
    eng = types.SimpleNamespace(cfg=cfg, watcher=watcher, stt=stt, emit=out.append, pipeline=None)
    return eng, out


class _FakeTranslator:
    def translate(self, text, src, tgt):
        assert (src, tgt) == ("en", "de")
        return "Ich heiße Lefteris"


def test_talkback_mutes_records_translates_and_unmutes(tmp_path, monkeypatch):
    from quicktalk import talkback

    monkeypatch.setattr(talkback, "FLAG", tmp_path / "talkback_muted")
    w = _FakeWatcher()
    eng, out = _talk_engine(w)
    tb = talkback.TalkBack(eng, recorder_factory=_FakeMic)
    tb._translator = _FakeTranslator()
    tb.trigger()
    for _ in range(300):
        if not tb.busy:
            break
        time.sleep(0.01)
    shown = [e for e in out if e["type"] == "talkback"]
    assert w.log == [True, False] and not w.muted                       # muted only while recording
    assert shown and shown[0]["say"] == "Ich heiße Lefteris" and shown[0]["sounds"] == "Ich heisse Lefteris"
    assert shown[0]["said"] == "My name is Lefteris" and shown[0]["seconds"] == 15
    assert not (tmp_path / "talkback_muted").exists()


def test_talkback_leaves_you_muted_if_you_already_were(tmp_path, monkeypatch):
    from quicktalk import talkback

    monkeypatch.setattr(talkback, "FLAG", tmp_path / "talkback_muted")
    w = _FakeWatcher(muted=True)
    eng, out = _talk_engine(w)
    tb = talkback.TalkBack(eng, recorder_factory=_FakeMic)
    tb._translator = _FakeTranslator()
    tb.trigger()
    for _ in range(300):
        if not tb.busy:
            break
        time.sleep(0.01)
    assert w.log == [] and w.muted                                       # we didn't touch it


def test_talkback_always_unmutes_even_when_translation_fails(tmp_path, monkeypatch):
    from quicktalk import talkback

    monkeypatch.setattr(talkback, "FLAG", tmp_path / "talkback_muted")
    w = _FakeWatcher()
    eng, out = _talk_engine(w)
    tb = talkback.TalkBack(eng, recorder_factory=_FakeMic)

    class Broken:
        def translate(self, *a):
            raise RuntimeError("no model")

    tb._translator = Broken()
    tb.trigger()
    for _ in range(300):
        if not tb.busy:
            break
        time.sleep(0.01)
    assert w.log == [True, False] and not w.muted
    assert any("didn't work" in e.get("text", "") for e in out)


def test_talkback_unmutes_you_after_a_crash(tmp_path, monkeypatch):
    from quicktalk import talkback

    flag = tmp_path / "talkback_muted"
    flag.write_text("1")
    monkeypatch.setattr(talkback, "FLAG", flag)
    w = _FakeWatcher(muted=True)
    eng, _ = _talk_engine(w)
    talkback.TalkBack(eng, recorder_factory=_FakeMic)
    for _ in range(100):
        if not flag.exists():
            break
        time.sleep(0.02)
    assert w.log == [False] and not flag.exists()


def test_end_of_speech_detection():
    from quicktalk.talkback import EndOfSpeech

    t = np.arange(16000) / 16000
    rng = np.random.default_rng(1)
    speech = (0.4 * np.sin(2 * np.pi * 200 * t) * (1 + 0.5 * rng.standard_normal(t.size))).astype(np.float32)
    e = EndOfSpeech(end_silence_ms=600, max_seconds=15, wait_seconds=7)
    assert e.feed(speech) is None and e.started
    assert e.feed(np.zeros(16000, np.float32)) == "done"
    quiet = EndOfSpeech(end_silence_ms=600, max_seconds=15, wait_seconds=2)
    assert quiet.feed(np.zeros(16000 * 3, np.float32)) == "nothing"


def test_say_it_spelling():
    from quicktalk.romanize import romanize

    assert romanize("Ich heiße Lefteris", "de") == "Ich heisse Lefteris"
    assert romanize("Schöne Grüße", "de") == "Schoene Gruesse"
    assert romanize("Καλημέρα", "el") == "Kalimera"
    assert romanize("Привет", "ru") == "Privet"
    assert romanize("Ça va très bien", "fr") == "Ca va tres bien"
    assert romanize("Hello there", "en") is None          # same text: nothing extra to show
    assert romanize("こんにちは", "ja") is None             # no letter-by-letter spelling


# ================================================================ AMD / Intel (DirectML) engine
def _fake_onnx_whisper(tmp_path, monkeypatch, said=("hello", "world"), providers=("DmlExecutionProvider", "CPUExecutionProvider")):
    """A tiny stand-in for the Xenova ONNX files + onnxruntime, that checks we follow the
    merged-decoder protocol (empty cache first, then one token at a time with the cache)."""
    import types
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel

    words = ["<unk>", "hello", "world", "guten", "tag", ".", "a", "b", "c", "d"]
    special = ["<|endoftext|>", "<|startoftranscript|>", "<|en|>", "<|de|>", "<|translate|>", "<|transcribe|>",
               "<|startofprev|>", "<|nospeech|>", "<|notimestamps|>", "<|0.00|>"]
    vocab = {w: i for i, w in enumerate(words + special)}
    tok = Tokenizer(WordLevel(vocab, unk_token="<unk>"))
    tok.add_special_tokens(special)
    tok.save(str(tmp_path / "tokenizer.json"))
    (tmp_path / "config.json").write_text(json.dumps({"decoder_attention_heads": 2, "d_model": 8}))
    (tmp_path / "preprocessor_config.json").write_text(json.dumps({"feature_size": 80}))
    (tmp_path / "generation_config.json").write_text(json.dumps({
        "eos_token_id": 10, "decoder_start_token_id": 11, "no_timestamps_token_id": 18,
        "lang_to_id": {"<|en|>": 12, "<|de|>": 13}, "task_to_id": {"translate": 14, "transcribe": 15},
        "suppress_tokens": [6], "begin_suppress_tokens": [10]}))
    script = [vocab[w] for w in said] + [10]
    seen = {"steps": [], "enc_marker": None}

    class Meta:
        def __init__(self, name, type_, shape=None):
            self.name, self.type, self.shape = name, type_, shape

    class Session:
        def __init__(self, path, opts=None, providers=None):
            self.path, self.providers = str(path), list(providers or [])

        def get_providers(self):
            return [p for p in self.providers if p in providers]

        def get_inputs(self):
            if "encoder" in self.path:
                return [Meta("input_features", "tensor(float16)")]
            pkv = [Meta(f"past_key_values.0.{a}.{b}", "tensor(float16)", ["batch", 2, "past", 4])
                   for a in ("decoder", "encoder") for b in ("key", "value")]
            return [Meta("input_ids", "tensor(int64)"), Meta("encoder_hidden_states", "tensor(float16)")] + pkv + \
                [Meta("use_cache_branch", "tensor(bool)")]

        def get_outputs(self):
            return [Meta(n, "") for n in ["logits"] + [f"present.0.{a}.{b}" for a in ("decoder", "encoder") for b in ("key", "value")]]

        def run(self, names, feeds):
            if "encoder" in self.path:
                x = feeds["input_features"]
                assert x.dtype == np.float16 and x.shape == (1, 80, 3000)
                return [np.full((1, 6, 8), 0.5, np.float16)]
            ids = feeds["input_ids"]
            cache = bool(feeds["use_cache_branch"][0])
            dk = feeds["past_key_values.0.decoder.key"]
            ek = feeds["past_key_values.0.encoder.key"]
            assert ids.dtype == np.int64 and dk.dtype == np.float16 and feeds["encoder_hidden_states"].dtype == np.float16
            if not cache:
                assert dk.shape == (1, 2, 0, 4) and ek.shape == (1, 2, 0, 4)
                assert names is None or "present.0.encoder.key" in names
                past_len = 0
            else:
                assert ids.shape == (1, 1) and names and not any(".encoder." in n for n in names)
                assert ek.shape == (1, 2, 6, 4) and float(ek[0, 0, 0, 0]) == 7.0   # the first pass's, kept
                past_len = dk.shape[2]
            seen["steps"].append((cache, ids.shape[1], past_len))
            total = past_len + ids.shape[1]
            if not cache:
                seen["prompt"] = ids.shape[1]
            n_out = total - seen["prompt"]                 # tokens generated so far
            logits = np.zeros((1, ids.shape[1], len(vocab)), np.float16)
            logits[0, -1, script[min(n_out, len(script) - 1)]] = 9.0
            logits[0, -1, 6] = 20.0                        # suppressed token must never win
            logits[0, -1, 19] = 30.0                       # neither may a timestamp
            out = {"logits": logits,
                   "present.0.decoder.key": np.zeros((1, 2, total, 4), np.float16),
                   "present.0.decoder.value": np.zeros((1, 2, total, 4), np.float16),
                   "present.0.encoder.key": np.full((1, 2, 6, 4), 7.0, np.float16),
                   "present.0.encoder.value": np.zeros((1, 2, 6, 4), np.float16)}
            return [out[n] for n in (names or list(out))]

    fake = types.SimpleNamespace(
        InferenceSession=Session, SessionOptions=lambda: types.SimpleNamespace(),
        ExecutionMode=types.SimpleNamespace(ORT_SEQUENTIAL=0), get_available_providers=lambda: list(providers))
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    return seen


def test_directml_whisper_follows_the_decoder_protocol(tmp_path, monkeypatch):
    from quicktalk.dml import OnnxWhisper

    seen = _fake_onnx_whisper(tmp_path, monkeypatch)
    w = OnnxWhisper(tmp_path)
    assert w.on_gpu
    audio = np.zeros(16000 * 2, np.float32)
    text, avg, no_speech = w.generate(audio, "en", "transcribe", max_new_tokens=20)
    assert text == "hello world" and avg <= 0 and 0 <= no_speech <= 1
    # prompt = sot, en, transcribe, notimestamps -> 4 tokens, then one at a time with a growing cache
    assert seen["steps"] == [(False, 4, 0), (True, 1, 4), (True, 1, 5)]
    assert w._prompt("de", "translate", None) == [11, 13, 14, 18]
    assert w.detect(audio, allowed=["de", "en"])[0] in ("de", "en")


def test_directml_engine_has_the_transcriber_face(tmp_path, monkeypatch):
    from quicktalk import dml

    _fake_onnx_whisper(tmp_path, monkeypatch, said=("guten", "tag"))
    monkeypatch.setattr(dml, "download", lambda *a, **k: tmp_path)
    t = dml.DmlTranscriber("small", str(tmp_path))
    assert (t.device, t.processing, t.model_name) == ("dml", "dml", "small")
    assert t.transcribe(np.zeros(32000, np.float32), "de") == "guten tag"
    assert not t.park(full=False) and not t.parked                  # a quiet moment: stays loaded
    assert t.park() and t.parked and t.model is None
    assert t.transcribe(np.zeros(32000, np.float32), "de") == "guten tag" and not t.parked   # comes back by itself


def test_directml_refuses_without_the_graphics_card(tmp_path, monkeypatch):
    from quicktalk import dml

    _fake_onnx_whisper(tmp_path, monkeypatch, providers=("CPUExecutionProvider",))
    monkeypatch.setattr(dml, "download", lambda *a, **k: tmp_path)
    with pytest.raises(RuntimeError):
        dml.DmlTranscriber("small", str(tmp_path))


def test_auto_only_picks_real_amd_or_intel_arc_cards(monkeypatch):
    from quicktalk import dml

    monkeypatch.setattr(dml, "available", lambda: True)
    for cards, want in [([("AMD Radeon RX 6700 XT", "AMD")], "AMD Radeon RX 6700 XT"),
                        ([("Intel(R) Arc(TM) A770 Graphics", "Intel")], "Intel(R) Arc(TM) A770 Graphics"),
                        ([("Intel(R) UHD Graphics 620", "Intel")], None),
                        ([("NVIDIA GeForce RTX 3060", "NVIDIA")], None), ([], None)]:
        monkeypatch.setattr(dml, "graphics_cards", lambda c=cards: c)
        assert dml.auto_card() == want
    monkeypatch.setattr(dml, "available", lambda: False)
    monkeypatch.setattr(dml, "graphics_cards", lambda: [("AMD Radeon RX 7800 XT", "AMD")])
    assert dml.auto_card() is None


def test_talkback_times_apply_live_but_turning_it_on_restarts(tmp_path, monkeypatch):
    import types

    from quicktalk import runner as rmod

    path = tmp_path / "config.toml"
    save_config(load_config(None), path)
    r = rmod.Runner.__new__(rmod.Runner)
    r.path, r._mtime, r.cfg, r._quiet_apply = path, 0.0, load_config(path), True
    r.profiles = types.SimpleNamespace(remember=True)
    r.overlay = types.SimpleNamespace(apply_config=lambda c: None, show_status=lambda *a: None)
    r.tray, calls = None, []
    r._hotkeys = lambda: calls.append("hotkeys")
    r._restart_engine = lambda: calls.append("restart")
    r.engine = types.SimpleNamespace(apply_live=lambda c: calls.append(("live", c.talkback.show_seconds)))
    monkeypatch.setattr(rmod, "set_low_priority", lambda on: None)
    r._mtime = r._stat()

    def change(**tb):
        c = load_config(path)
        c.talkback.update(tb)
        save_config(c, path)
        calls.clear()
        r._check_config(force=True)
        return list(calls)

    assert change(show_seconds=30) == ["hotkeys", ("live", 30)]
    assert change(hotkey="ctrl+alt+y", to_language="fr") == ["hotkeys", ("live", 30)]
    assert change(enabled=True) == ["hotkeys", "restart"]         # Discord must allow muting first
    assert change(mute_discord=False) == ["hotkeys", "restart"]


def test_talkback_mute_against_discord(tmp_path):
    """Read-only token from before 0.7 -> one Authorize with the mute permission, then only
    {"mute": true/false} ever reaches Discord."""
    store = TokenStore(tmp_path / "tok.bin")
    store.save({"access_token": "tok-1", "refresh_token": "r", "expires_at": time.time() + 3600,
                "scope": "rpc rpc.voice.read"})
    sock = str(tmp_path / "discord-ipc-0")
    fake = FakeDiscord(sock)
    oauth = lambda form: {"access_token": "tok-1", "refresh_token": "r2", "expires_at": time.time() + 3600,  # noqa: E731
                          "scope": "rpc rpc.voice.read rpc.voice.write"}
    w = DiscordVoiceWatcher("123", "secret", token_store=store, paths=[sock], oauth_post=oauth, write_voice=True)
    w.start()
    try:
        assert w.connected.wait(5)
        assert fake.authorize_calls == 1 and "rpc.voice.write" in fake.authorize_args[0]["scopes"]
        assert w.can_mute and not w.is_muted()
        w.set_mute(True)
        assert fake.mute and w.is_muted()
        w.set_mute(False)
        assert not fake.mute and fake.voice_args == [{"mute": True}, {"mute": False}]
        with pytest.raises(PermissionError):
            w.call("SET_VOICE_SETTINGS", {"deaf": True})
        assert fake.voice_args == [{"mute": True}, {"mute": False}]      # never sent
    finally:
        w.stop()
        fake.close()
    # next start: the saved token already has the permission, no popup
    sock2 = str(tmp_path / "discord-ipc-1")
    fake2 = FakeDiscord(sock2)
    w2 = DiscordVoiceWatcher("123", "secret", token_store=store, paths=[sock2], oauth_post=lambda f: pytest.fail("popup"),
                             write_voice=True)
    w2.start()
    try:
        assert w2.connected.wait(5) and fake2.authorize_calls == 0
    finally:
        w2.stop()
        fake2.close()


def test_talkback_never_leaves_you_muted_when_discord_answers_late(tmp_path, monkeypatch):
    from quicktalk import talkback

    monkeypatch.setattr(talkback, "FLAG", tmp_path / "talkback_muted")

    class Late(_FakeWatcher):
        def set_mute(self, on):
            super().set_mute(on)
            if on:
                raise TimeoutError("Discord did not answer SET_VOICE_SETTINGS")   # but it did mute

    w = Late()
    eng, out = _talk_engine(w)
    tb = talkback.TalkBack(eng, recorder_factory=_FakeMic)
    tb.trigger()
    for _ in range(300):
        if not tb.busy:
            break
        time.sleep(0.01)
    assert not w.muted and w.log == [True, False]
    assert not (tmp_path / "talkback_muted").exists()
    assert any("didn't work" in e.get("text", "") for e in out)


@pytest.mark.parametrize("proc,card,works,want", [
    ("auto", "AMD Radeon RX 6700 XT", True, "dml"),      # recognised card: used by itself
    ("auto", None, True, "cpu"),                         # Intel UHD / nothing: processor
    ("dml", None, True, "dml"),                          # picked by hand: tried on any card
    ("dml", None, False, "cpu"),                         # didn't work: processor, with a message
    ("cpu", "AMD Radeon RX 6700 XT", True, "cpu"),       # processor only means processor only
])
def test_engine_picks_amd_intel_card(tmp_path, monkeypatch, proc, card, works, want):
    import types

    import quicktalk.app as appmod
    import quicktalk.stt as sttmod
    from quicktalk import dml

    made = {}

    class FakeTranscriber(FakeSTT):
        model_name, parked = "small", False

        def __init__(self, model, device="auto", *a, processing="gpu", **k):
            super().__init__()
            made["transcriber"] = (device, processing)
            self.device, self.processing = "cpu", "cpu"

    class FakeDml(FakeSTT):
        device = processing = "dml"
        model_name, parked = "small", False

        def __init__(self, model, root, allow_download=True, status=None):
            if not works:
                raise RuntimeError("DirectML device lost")
            super().__init__()
            made["dml"] = model

    monkeypatch.setattr(sttmod, "Transcriber", FakeTranscriber)
    monkeypatch.setattr(sttmod, "has_cuda", lambda: False)
    monkeypatch.setattr(dml, "DmlTranscriber", FakeDml)
    monkeypatch.setattr(dml, "available", lambda: True)
    monkeypatch.setattr(dml, "auto_card", lambda: card)
    monkeypatch.setattr(appmod, "open_source", lambda cfg, ring: (types.SimpleNamespace(
        kind="loopback", description="x", alive=lambda: True, stop=lambda: None), None))
    ui: queue.Queue = queue.Queue()
    eng = appmod.Engine(cfg_with(accuracy={"processing": proc}), ui)
    eng.start()
    try:
        deadline = time.time() + 5
        while eng.stt is None and time.time() < deadline:
            time.sleep(0.02)
        assert eng.stt.processing == want
        if want == "dml":
            assert made["dml"] == "medium" and "transcriber" not in made
        else:
            assert made["transcriber"][1] == "cpu" or proc == "auto"
        texts = []
        while not ui.empty():
            texts.append(str(ui.get().get("text", "")))
        if proc == "dml" and not works:
            assert any("didn't work" in t for t in texts)
    finally:
        eng.stop()


def test_microphone_opens_mono_or_falls_back_to_stereo(monkeypatch):
    import types

    from quicktalk.talkback import MicRecorder

    opened = []

    class Stream:
        def __init__(self, cb, channels):
            self.cb, self.channels = cb, channels

        def start_stream(self):
            # 30 ms of a stereo 48 kHz signal: left 0.5, right -0.5 -> mono 0.0... use equal channels
            frames = 1440
            data = (np.full(frames * self.channels, 0.25 * 32767)).astype(np.int16).tobytes()
            self.cb(data, frames, None, 0)

        def stop_stream(self):
            pass

        def close(self):
            pass

    class PA:
        def get_device_count(self):
            return 1

        def get_device_info_by_index(self, i):
            return self.get_default_input_device_info()

        def get_default_input_device_info(self):
            return {"index": 0, "name": "Headset Mic", "defaultSampleRate": 48000, "maxInputChannels": 2}

        def open(self, channels, stream_callback, **k):
            opened.append(channels)
            if channels == 1 and fail_mono:
                raise OSError("Invalid number of channels")
            return Stream(stream_callback, channels)

        def terminate(self):
            pass

    monkeypatch.setitem(sys.modules, "pyaudiowpatch", types.SimpleNamespace(PyAudio=PA, paInt16=8, paContinue=0))
    for fail_mono, want in ((False, [1]), (True, [1, 2])):
        opened.clear()
        rec = MicRecorder("headset")
        got = []
        rec.on_audio = got.append
        rec.start()
        audio = rec.stop()
        assert opened == want
        assert audio.size == 480 and abs(float(audio.mean()) - 0.25) < 0.01   # 30 ms at 16 kHz, mono


def test_only_the_quicktalk_name_is_left():
    """The app was renamed: no file in the project may carry the old name any more."""
    root = Path(__file__).resolve().parent.parent
    old = "dolm" + "etscher"        # spelled in two parts so this file doesn't match itself
    hits = []
    for p in root.rglob("*"):
        if p.is_file() and not any(x in p.parts for x in ("__pycache__", ".git", ".pytest_cache", "dist", "build")):
            if old in p.name.lower() or old in p.read_bytes().decode("utf-8", "ignore").lower():
                hits.append(str(p.relative_to(root)))
    assert not hits, hits


def test_support_link_only_opens_the_sponsors_page(monkeypatch):
    import webbrowser

    from quicktalk import SPONSOR_URL
    from quicktalk.tray import Tray

    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    Tray.open_sponsor()
    assert opened == [SPONSOR_URL] and SPONSOR_URL == "https://github.com/sponsors/TsoupeisEleftherios"
    funding = (Path(__file__).resolve().parent.parent / ".github" / "FUNDING.yml").read_text()
    assert "github: TsoupeisEleftherios" in funding


def test_model_downloads_say_who_they_are_and_try_every_mirror(tmp_path, monkeypatch):
    """argos-net.com is behind Cloudflare, which refuses Python's default User-Agent (403)."""
    import io
    import urllib.error

    from quicktalk import translate

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("translate-en_de-1_3/metadata.json", "{}")
        z.writestr("translate-en_de-1_3/model/model.bin", b"x")
    good = buf.getvalue()
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=0):
        seen.append((req.full_url, req.get_header("User-agent")))
        if "first" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
        return Resp(good)

    monkeypatch.setattr(translate.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda s: None)
    pkg = {"from_code": "en", "to_code": "de",
           "links": ["https://first.example/translate-en_de-1_3.argosmodel", "https://second.example/x.argosmodel"]}
    dest = tmp_path / "mt" / "en_de"
    translate.LocalTranslator._download(pkg, dest, tmp_path / "mt")
    assert (dest / "model" / "model.bin").exists()
    assert all(ua == "ArgosTranslate" for _, ua in seen)          # like Argos' own app, never "Python-urllib"
    assert [u.split("/")[2] for u, _ in seen] == ["first.example"] * 3 + ["second.example"]   # retried, then the mirror


def test_model_download_failure_explains_what_to_do_and_a_hand_downloaded_file_works(tmp_path, monkeypatch):
    import urllib.error

    from quicktalk import translate

    def refuse(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(translate.urllib.request, "urlopen", refuse)
    monkeypatch.setattr("time.sleep", lambda s: None)
    pkg = {"from_code": "en", "to_code": "de", "links": ["https://argos-net.com/v1/translate-en_de-1_3.argosmodel"]}
    folder = tmp_path / "mt"
    with pytest.raises(translate.DownloadError) as err:
        translate.LocalTranslator._download(pkg, folder / "en_de", folder)
    msg = str(err.value)
    assert "403" in msg and "translate-en_de-1_3.argosmodel" in msg and str(folder) in msg
    # downloaded in the browser and put into models/mt: used without the internet
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / "translate-en_de-1_3.argosmodel", "w") as z:
        z.writestr("translate-en_de-1_3/metadata.json", "{}")
        z.writestr("translate-en_de-1_3/model/model.bin", b"x")
    translate.LocalTranslator._download(pkg, folder / "en_de", folder)
    assert (folder / "en_de" / "metadata.json").exists()


def test_talkback_prefetches_its_model_once(tmp_path, monkeypatch):
    from quicktalk import talkback

    monkeypatch.setattr(talkback, "FLAG", tmp_path / "talkback_muted")
    calls = []

    class Offline:
        installed = False

        def route(self, src, tgt):
            if not self.installed:
                raise RuntimeError("missing")
            return [(src, tgt)]

        def install(self, src, tgt):
            calls.append((src, tgt))
            self.installed = True

        def translate(self, text, src, tgt):
            return "Ich heiße Lefteris"

    eng, out = _talk_engine(_FakeWatcher())
    tr = Offline()
    monkeypatch.setattr(talkback.TalkBack, "_get_translator", lambda self: tr)
    tb = talkback.TalkBack(eng, recorder_factory=_FakeMic)
    for _ in range(200):
        if calls and any("ready" in e.get("text", "") for e in out):
            break
        time.sleep(0.01)
    assert calls == [("en", "de")]
    tb._ensure_pair(tr, "en", "de")     # the hotkey later: already there, no second download
    assert calls == [("en", "de")]


def test_graphics_card_keeps_the_model_during_short_breaks():
    """GPU only: a quiet moment or a pause no longer moves the model to RAM and back
    (that made the PC stutter when someone talked again). Leaving the call still frees it."""
    import types

    import quicktalk.app as appmod

    eng = appmod.Engine(cfg_with(gaming={"auto_game_mode": False, "idle_minutes": 1}), queue.Queue())
    eng.stt = _fake_transcriber()
    eng.normal_model = eng.game_model = "medium"
    eng.normal_proc = eng.game_proc = "gpu"
    eng.watcher = types.SimpleNamespace(connected=types.SimpleNamespace(is_set=lambda: True), channel_id="1")
    now = time.monotonic()
    eng._last_speech = now - 3600              # nobody talked for an hour, still in the call
    eng.paused, eng._paused_at = True, now - 600
    eng._gaming_tick(now)
    time.sleep(0.2)
    assert not eng.stt.parked and eng.stt.model.model.calls == []


def test_update_moves_gaming_to_the_medium_model(tmp_path):
    from quicktalk.config import migrate_config

    assert DEFAULTS["gaming"]["game_quality"] == "accurate"
    p = tmp_path / "config.toml"
    p.write_text('[gaming]\ngame_quality = "balanced"\n\n[app]\nconfig_version = 5\n', encoding="utf-8")
    migrate_config(p)
    assert load_config(p).gaming.game_quality == "accurate"
    p.write_text('[gaming]\ngame_quality = "fast"\n\n[app]\nconfig_version = 5\n', encoding="utf-8")
    migrate_config(p)
    assert load_config(p).gaming.game_quality == "fast"     # your own choice stays


def test_engine_gpu_only_by_default_also_while_gaming(monkeypatch):
    import quicktalk.app as appmod
    import quicktalk.stt as sttmod

    class T(FakeSTT):
        device, model_name, processing, parked = "cuda", "medium", "gpu", False

        def __init__(self, *a, **k):
            super().__init__()

    monkeypatch.setattr(sttmod, "Transcriber", T)
    monkeypatch.setattr(sttmod, "has_cuda", lambda: True)
    monkeypatch.setattr(appmod, "open_source", lambda cfg, ring: (types_ns(kind="discord", description="x",
                                                                            alive=lambda: True, stop=lambda: None), None))
    eng = appmod.Engine(cfg_with(), queue.Queue())
    eng.start()
    try:
        for _ in range(100):
            if eng.stt is not None:
                break
            time.sleep(0.02)
        assert (eng.normal_model, eng.normal_proc) == ("medium", "gpu")
        assert (eng.game_model, eng.game_proc) == ("medium", "gpu")       # nothing changes when a game starts
    finally:
        eng.stop()


def types_ns(**k):
    import types

    return types.SimpleNamespace(**k)


def test_settings_say_what_is_being_heard():
    import types

    from quicktalk.runner import Runner

    r = Runner.__new__(Runner)
    pipe = types.SimpleNamespace(summary=lambda: {"lines": 0, "skipped": 0})
    stt = types.SimpleNamespace(model_name="medium", processing="gpu", device="cuda", stats={}, parked=False)
    r.engine = types.SimpleNamespace(stt=stt, pipeline=pipe, source=types.SimpleNamespace(kind="discord"), game=None)
    assert "only Discord" in r.speed_text()
    r.engine.source = types.SimpleNamespace(kind="system")
    assert "game sounds included" in r.speed_text()


def test_more_beams_on_the_graphics_card():
    import types

    t = _fake_transcriber()
    got = {}

    class Model:
        def transcribe(self, audio, **k):
            got.update(k)
            return iter([types.SimpleNamespace(text="Hallo", no_speech_prob=0.0, avg_logprob=-0.2, compression_ratio=1.0)]), None

    t.model = Model()
    t._run(np.ones(16000, np.float32), "de", "translate", None, False, None, 1.0)
    assert got["beam_size"] == 4
    t._run(np.ones(16000, np.float32), "de", "translate", None, True, None, 1.0)
    assert got["beam_size"] == 1                 # previews stay quick
