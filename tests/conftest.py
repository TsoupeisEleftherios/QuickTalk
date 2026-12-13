import pytest


@pytest.fixture(autouse=True)
def private_appdata(tmp_path, monkeypatch):
    """Tests never touch the real %APPDATA%\\QuickTalk (token, secret)."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


@pytest.fixture(autouse=True)
def no_talkback_downloads(monkeypatch, request):
    """Talk-back fetches its translation model in the background: never from tests
    (the one test of that step turns it back on with its own fake translator)."""
    if "prefetch" in request.node.name:
        return
    from quicktalk import talkback

    monkeypatch.setattr(talkback.TalkBack, "_prefetch", lambda self: None)
