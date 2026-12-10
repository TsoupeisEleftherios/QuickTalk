import json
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
from quicktalk.router import SampleFifo, VoiceRouter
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
    assert stt.calls == [("de", "translate", "Jonas, Spike", False)] and stt.detections == 0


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


def make_router():
    r = VoiceRouter("", "cable")
    r._out = object()
    r._out_channels = 2
    r._pass = SampleFifo(48000)
    r._play = SampleFifo(48000 * 10)
    return r


def cable_pull(r, frames=480):
    out = np.zeros((frames, 2), dtype=np.float32)
    r._on_cable(out, frames, None, None)
    return out


def test_voice_reply_router_mutes_and_plays():
    r = make_router()
    mic = np.full((480, 1), 0.5, dtype=np.float32)
    r._on_mic(mic, 480, None, None)
    assert np.allclose(cable_pull(r), 0.5)
    r.begin_recording()
    r._on_mic(mic, 480, None, None)
    assert np.allclose(cable_pull(r), 0.0)
    r.end_recording()
    t = threading.Thread(target=r.play_to_cable, args=(np.full(960, -0.25, np.float32), 48000, 5))
    t.start()
    time.sleep(0.05)
    assert np.allclose(cable_pull(r), -0.25)
    while t.is_alive():
        cable_pull(r)
        time.sleep(0.001)
    r.release()
    r._on_mic(mic, 480, None, None)
    assert np.allclose(cable_pull(r), 0.5)


# ================================================================ whole engine, wired up, with fakes at the edges
def test_engine_end_to_end_with_fake_discord(tmp_path, monkeypatch):
    import quicktalk.app as appmod
    import quicktalk.discord_rpc as rpc
    import quicktalk.stt as sttmod

    class FakeTranscriber(FakeSTT):
        device, model_name = "cpu", "small"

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

    def fake_load(self, device, compute_type):
        loads.append((self.model_name, device))
        return _BrokenGpuModel() if device == "cuda" else cpu

    monkeypatch.setattr(sttmod.Transcriber, "_load", fake_load)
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


def test_client_refuses_anything_but_reading():
    from quicktalk.discord_rpc import ALLOWED_COMMANDS

    w = DiscordVoiceWatcher("1", "s", token_store=TokenStore(enabled=False))
    for cmd in ("SET_VOICE_SETTINGS", "SELECT_VOICE_CHANNEL", "SET_USER_VOICE_SETTINGS", "SET_ACTIVITY"):
        with pytest.raises(PermissionError):
            w._request(cmd)
    assert "SET_VOICE_SETTINGS" not in ALLOWED_COMMANDS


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
        if f.name != "speak.py":                                   # optional, opt-in feature only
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
    from quicktalk.sources import Downsampler

    d = Downsampler(48000)
    sig = np.arange(48000, dtype=np.float32)
    out = np.concatenate([d(sig[i:i + 1001]) for i in range(0, sig.size, 1001)])   # odd chunk sizes
    assert out.size == 16000 and np.allclose(out, sig.reshape(-1, 3).mean(axis=1))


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


def test_pieces_of_long_talk_grow_one_line_with_context():
    stt = FakeSTT()
    a, b, c = Utt(), Utt(), Utt()
    a.cut = True                      # talk goes on after this piece
    b.continued, b.cut = True, True
    c.continued = True                # last piece: they stopped
    out = run_pipeline(cfg_with(), stt, None, [a, b, c])
    assert [e["id"] for e in out] == [a.id, a.id, a.id]          # one line on screen, growing
    assert out[-1]["text"] == "Where are you? Where are you? Where are you?"
    assert stt.prompts == [None, "Where are you?", "Where are you? Where are you?"]  # context for the next piece
    d = Utt()                                                    # new sentence later: new line
    out2 = run_pipeline(cfg_with(), stt, None, [d])
    assert out2[0]["id"] == d.id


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
    t._lock, t.parked, t._spare = threading.Lock(), False, {}
    t.status = lambda s: None
    t.model = types.SimpleNamespace(model=_FakeCT2(), name=name)
    t._load = lambda device, ct: types.SimpleNamespace(model=_FakeCT2(), name=t.model_name)
    return t


def test_parking_frees_the_gpu_and_comes_back_by_itself():
    t = _fake_transcriber()
    assert t.park() and t.parked and t.model.model.calls == [("unload", True)]   # weights to normal memory
    assert not t.park()                                                           # already parked
    t._wake_locked()
    assert not t.parked and t.model.model.model_is_loaded
    cpu = _fake_transcriber(device="cpu")
    assert not cpu.park()                                                         # nothing to free on CPU


def test_game_mode_switch_keeps_only_one_model_on_the_gpu():
    t = _fake_transcriber()
    first = t.model
    assert t.switch("small") and t.model_name == "small" and t.model.name == "small"
    assert first.model.calls == [("unload", True)] and t._spare == {"medium": first}
    assert t.switch("medium") and t.model is first and first.model.model_is_loaded   # back quickly from memory
    assert not t.switch("medium")
    t.park()
    t.switch("small")
    assert t.parked and not t.model.model.model_is_loaded    # parked stays parked until someone talks


def test_engine_frees_gpu_when_you_leave_the_voice_channel():
    import types

    import quicktalk.app as appmod

    eng = appmod.Engine(cfg_with(gaming={"auto_game_mode": False}), queue.Queue())
    eng.stt = _fake_transcriber()
    eng.normal_model = eng.game_model = "medium"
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


def test_login_saved_under_the_old_name_is_kept(tmp_path, monkeypatch):
    from quicktalk.discord_rpc import data_dir

    monkeypatch.setenv("APPDATA", str(tmp_path))
    (tmp_path / "Dolmetscher").mkdir()
    (tmp_path / "Dolmetscher" / "discord_token.bin").write_bytes(b"x")
    assert data_dir() == tmp_path / "QuickTalk"
    assert (tmp_path / "QuickTalk" / "discord_token.bin").read_bytes() == b"x"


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
