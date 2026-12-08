"""API key storage: keychain first, private file as the fallback."""

import os
import stat

import keyring.errors
import pytest

from ship_computer import auth


@pytest.fixture
def no_keyring(monkeypatch, tmp_path):
    def broken(*a, **k):
        raise keyring.errors.NoKeyringError("no backend")

    monkeypatch.setattr(auth.keyring, "get_password", broken)
    monkeypatch.setattr(auth.keyring, "set_password", broken)
    monkeypatch.setattr(auth.keyring, "delete_password", broken)
    monkeypatch.setattr(auth, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(auth, "KEY_FILE", tmp_path / "api-key")
    monkeypatch.setattr(auth, "check_link", lambda: 0)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return tmp_path / "api-key"


def test_falls_back_to_private_file_without_keychain(no_keyring, monkeypatch):
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt: "sk-ant-test-123\n")
    assert auth.link_with_api_key() == 0
    assert no_keyring.read_text().strip() == "sk-ant-test-123"
    assert stat.S_IMODE(os.stat(no_keyring).st_mode) == 0o600
    assert auth.stored_api_key() == "sk-ant-test-123"
    assert auth.make_client().api_key == "sk-ant-test-123"


def test_file_option_skips_keychain(no_keyring, monkeypatch):
    calls = []
    monkeypatch.setattr(auth.keyring, "set_password", lambda *a: calls.append(a))
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt: "sk-ant-file")
    assert auth.link_with_api_key(use_file=True) == 0
    assert not calls and no_keyring.exists()


def test_unlink_removes_file(no_keyring, monkeypatch):
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt: "sk-ant-x")
    auth.link_with_api_key(use_file=True)
    auth.unlink()
    assert not no_keyring.exists() and auth.stored_api_key() is None
