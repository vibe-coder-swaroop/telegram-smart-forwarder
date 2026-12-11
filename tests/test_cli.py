import pytest

from source.smartforward.cli import _pick_credentials


def test_env_credentials_win(monkeypatch):
    monkeypatch.setenv("TG_API_ID", "123")
    monkeypatch.setenv("TG_API_HASH", "abc")
    monkeypatch.setenv("TG_PHONE", "+15550001")
    c = _pick_credentials(None)
    assert (c.api_id, c.api_hash, c.phone_number) == ("123", "abc", "+15550001")
    assert _pick_credentials("+15559999").phone_number == "+15559999"  # --phone overrides TG_PHONE


def test_missing_credentials_exit_with_hint(monkeypatch, tmp_path):
    for k in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)  # no resources/credentials.json here
    with pytest.raises(SystemExit) as e:
        _pick_credentials(None)
    assert "TG_API_ID" in str(e.value)
