"""Secrets: where SignalTap finds the passphrase, the bot token and the API hash.

Every secret `<name>` is looked up in this order, most explicit source first:

1. ``SIGNALTAP_<NAME>_FILE``: path of a file holding it (Docker secrets).
2. ``$CREDENTIALS_DIRECTORY/<name>``: a systemd credential
   (``LoadCredential=`` or ``LoadCredentialEncrypted=``).
3. ``SIGNALTAP_<NAME>``: the value itself. It works, but it is the weakest
   option: the environment of a process can be read by the same user and
   shows up in ``docker inspect``.
"""

from __future__ import annotations

import getpass
import logging
import os
import sys
from pathlib import Path

from .errors import CredentialError

log = logging.getLogger("signaltap.credentials")

MIN_PASSPHRASE = 12
_warned: set[str] = set()


def _read_file(path: Path, label: str) -> str:
    try:
        value = path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise CredentialError(f"cannot read {label} ({path}): {exc.strerror}") from None
    if not value:
        raise CredentialError(f"{label} ({path}) is empty")
    return value


def credential_source(name: str) -> str | None:
    """Describe where `name` would be read from, without reading it."""
    var = f"SIGNALTAP_{name.upper()}"
    if os.environ.get(var + "_FILE"):
        return f"file {os.environ[var + '_FILE']} ({var}_FILE)"
    creds = os.environ.get("CREDENTIALS_DIRECTORY")
    if creds and (Path(creds) / name).is_file():
        return f"systemd credential '{name}'"
    if os.environ.get(var):
        return f"environment variable {var}"
    return None


def read_credential(name: str) -> str | None:
    """Return the secret `name`, or None if no source provides it."""
    var = f"SIGNALTAP_{name.upper()}"
    file_name = os.environ.get(var + "_FILE")
    if file_name:
        return _read_file(Path(file_name), var + "_FILE")
    creds = os.environ.get("CREDENTIALS_DIRECTORY")
    if creds and (Path(creds) / name).is_file():
        return _read_file(Path(creds) / name, f"systemd credential '{name}'")
    value = os.environ.get(var)
    if value:
        if var not in _warned:
            _warned.add(var)
            log.warning("%s is set in the environment; %s_FILE is safer", var, var)
        return value
    return None


def _interactive() -> bool:
    return sys.stdin.isatty()


def get_passphrase(*, new: bool = False) -> str:
    """The session passphrase, from a credential source or the terminal.

    With new=True (first login), a typed passphrase is asked twice and must be
    at least MIN_PASSPHRASE characters long.
    """
    value = read_credential("passphrase")
    if value is not None:
        if new and len(value) < MIN_PASSPHRASE:
            raise CredentialError(f"the passphrase must be at least {MIN_PASSPHRASE} characters")
        return value
    if not _interactive():
        raise CredentialError(
            "no session passphrase: set SIGNALTAP_PASSPHRASE_FILE (Docker secret), "
            "provide a systemd credential named 'passphrase', or run in a terminal"
        )
    if new:
        return prompt_new_passphrase()
    value = getpass.getpass("Session passphrase: ")
    if not value:
        raise CredentialError("no passphrase entered")
    return value


def prompt_new_passphrase() -> str:
    """Ask for a new passphrase twice on the terminal."""
    if not _interactive():
        raise CredentialError("a new passphrase can only be chosen in a terminal")
    first = getpass.getpass(f"New session passphrase (at least {MIN_PASSPHRASE} characters): ")
    if len(first) < MIN_PASSPHRASE:
        raise CredentialError(f"the passphrase must be at least {MIN_PASSPHRASE} characters")
    if getpass.getpass("Repeat the passphrase: ") != first:
        raise CredentialError("the passphrases do not match")
    return first
