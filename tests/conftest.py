import pytest


@pytest.fixture(autouse=True)
def private_appdata(tmp_path, monkeypatch):
    """Tests never touch the real %APPDATA%\\QuickTalk (token, secret)."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
