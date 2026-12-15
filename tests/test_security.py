"""Credentials and the encrypted session."""

import json

import pytest

from signaltap import credentials
from signaltap.credentials import credential_source, get_passphrase, read_credential
from signaltap.errors import CredentialError, InsecurePermissions, SessionError
from signaltap.session import (
    check_private,
    decrypt,
    encrypt,
    ensure_private_dir,
    load_session,
    save_session,
)

SECRET = "1aBCdef:telethon-session-string-with-the-auth-key"
PASS = "correct horse battery staple"

# ---------------------------------------------------------------- credentials


def test_credential_sources_in_order(home, tmp_path, monkeypatch):
    assert read_credential("passphrase") is None
    monkeypatch.setenv("SIGNALTAP_PASSPHRASE", "from-env")
    assert read_credential("passphrase") == "from-env"

    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "passphrase").write_text("from-systemd\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    assert read_credential("passphrase") == "from-systemd"  # beats the plain variable

    secret = tmp_path / "secret"
    secret.write_text("from-file\r\n")
    monkeypatch.setenv("SIGNALTAP_PASSPHRASE_FILE", str(secret))
    assert read_credential("passphrase") == "from-file"  # most explicit wins
    assert "SIGNALTAP_PASSPHRASE_FILE" in credential_source("passphrase")


def test_unreadable_or_empty_credential_file_is_an_error(home, tmp_path, monkeypatch):
    monkeypatch.setenv("SIGNALTAP_BOT_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(CredentialError):
        read_credential("bot_token")
    (tmp_path / "empty").write_text("\n")
    monkeypatch.setenv("SIGNALTAP_BOT_TOKEN_FILE", str(tmp_path / "empty"))
    with pytest.raises(CredentialError):
        read_credential("bot_token")


def test_passphrase_without_terminal_or_source_fails_clearly(home, monkeypatch):
    monkeypatch.setattr(credentials, "_interactive", lambda: False)
    with pytest.raises(CredentialError, match="SIGNALTAP_PASSPHRASE_FILE"):
        get_passphrase()


def test_new_passphrase_must_be_long_enough(home, monkeypatch):
    monkeypatch.setenv("SIGNALTAP_PASSPHRASE", "short")
    with pytest.raises(CredentialError):
        get_passphrase(new=True)
    assert get_passphrase() == "short"  # an existing one is not judged


def test_typed_new_passphrase_must_be_repeated(home, monkeypatch):
    answers = iter(["a long enough passphrase", "a different passphrase!"])
    monkeypatch.setattr(credentials, "_interactive", lambda: True)
    monkeypatch.setattr(credentials.getpass, "getpass", lambda _prompt: next(answers))
    with pytest.raises(CredentialError, match="do not match"):
        get_passphrase(new=True)


# -------------------------------------------------------------------- crypto


def test_encrypt_roundtrip_and_no_plaintext_on_disk():
    blob = encrypt(SECRET, PASS)
    assert SECRET.encode() not in blob
    assert decrypt(blob, PASS) == SECRET


def test_each_encryption_is_unique():
    assert encrypt(SECRET, PASS) != encrypt(SECRET, PASS)  # fresh salt and nonce


def test_wrong_passphrase_is_refused():
    with pytest.raises(SessionError, match="wrong passphrase"):
        decrypt(encrypt(SECRET, PASS), "not the passphrase")


def test_tampering_is_detected():
    doc = json.loads(encrypt(SECRET, PASS))
    data = bytearray(doc["data"].encode())
    data[5] = ord("A") if data[5] != ord("A") else ord("B")
    doc["data"] = data.decode()
    with pytest.raises(SessionError):
        decrypt(json.dumps(doc).encode(), PASS)


@pytest.mark.parametrize("blob", [b"", b"not json", b'{"format": "other"}'])
def test_garbage_is_refused(blob):
    with pytest.raises(SessionError, match="not a SignalTap session"):
        decrypt(blob, PASS)


def test_absurd_kdf_parameters_are_refused():
    doc = json.loads(encrypt(SECRET, PASS))
    doc["kdf"]["n"] = 2**30
    with pytest.raises(SessionError):
        decrypt(json.dumps(doc).encode(), PASS)


# --------------------------------------------------------------- permissions


def test_save_and_load_session(tmp_path):
    folder = tmp_path / "home"
    path = folder / "session.enc"
    save_session(path, SECRET, PASS)
    assert folder.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_session(path, PASS) == SECRET


def test_loose_session_file_is_refused(tmp_path):
    path = tmp_path / "home" / "session.enc"
    save_session(path, SECRET, PASS)
    path.chmod(0o644)
    with pytest.raises(InsecurePermissions, match="chmod 600"):
        load_session(path, PASS)


def test_loose_folder_is_refused(tmp_path):
    path = tmp_path / "home" / "session.enc"
    save_session(path, SECRET, PASS)
    path.parent.chmod(0o755)
    with pytest.raises(InsecurePermissions, match="chmod 700"):
        load_session(path, PASS)


def test_existing_loose_folder_is_not_silently_chmodded(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(0o755)
    with pytest.raises(InsecurePermissions):
        ensure_private_dir(folder)
    assert folder.stat().st_mode & 0o777 == 0o755


def test_missing_session_says_to_login(tmp_path):
    with pytest.raises(SessionError, match="signaltap login"):
        load_session(tmp_path / "session.enc", PASS)


def test_check_private_accepts_private_file(tmp_path):
    path = tmp_path / "f"
    path.write_text("x")
    path.chmod(0o600)
    check_private(path)
