"""The encrypted Telegram session.

Telethon's session holds the account's authorization key: whoever has it *is*
the account. SignalTap never writes it in clear. Telethon keeps the session as
a string in memory (``StringSession``), and on disk it is stored encrypted with
AES-256-GCM under a key derived from a passphrase with scrypt. A stolen file is
useless without the passphrase, and any change to the file is detected.

The file and its folder must also be private to the user running SignalTap
(no access for group or others); otherwise SignalTap refuses to use them.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .config import write_private
from .errors import InsecurePermissions, SessionError

FORMAT = "signaltap-session"
VERSION = 1
AAD = b"signaltap-session-v1"
SCRYPT_N = 2**15  # about 32 MiB of memory and a fraction of a second, once per start
SCRYPT_R = 8
SCRYPT_P = 1
MAX_SCRYPT_N = 2**20  # refuse files that would make us burn absurd memory


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _derive(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(passphrase.encode("utf-8"))


def encrypt(plaintext: str, passphrase: str, *, n: int = SCRYPT_N) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _derive(passphrase, salt, n, SCRYPT_R, SCRYPT_P)
    data = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), AAD)
    document = {
        "format": FORMAT,
        "version": VERSION,
        "kdf": {"name": "scrypt", "n": n, "r": SCRYPT_R, "p": SCRYPT_P, "salt": _b64(salt)},
        "cipher": "aes-256-gcm",
        "nonce": _b64(nonce),
        "data": _b64(data),
    }
    return (json.dumps(document, indent=2) + "\n").encode("ascii")


def decrypt(blob: bytes, passphrase: str) -> str:
    try:
        document = json.loads(blob)
        if document["format"] != FORMAT or document["version"] != VERSION:
            raise ValueError("unknown format")
        kdf = document["kdf"]
        n, r, p = int(kdf["n"]), int(kdf["r"]), int(kdf["p"])
        if kdf["name"] != "scrypt" or not 2 <= n <= MAX_SCRYPT_N or n & (n - 1):
            raise ValueError("bad kdf parameters")
        salt = base64.b64decode(kdf["salt"])
        nonce = base64.b64decode(document["nonce"])
        data = base64.b64decode(document["data"])
    except (ValueError, KeyError, TypeError):
        raise SessionError("not a SignalTap session file, or it is damaged") from None
    try:
        plain = AESGCM(_derive(passphrase, salt, n, r, p)).decrypt(nonce, data, AAD)
    except InvalidTag:
        raise SessionError("wrong passphrase, or the session file was modified") from None
    return plain.decode("utf-8")


# -------------------------------------------------------------- permissions


def check_private(path: Path, *, directory: bool = False) -> None:
    """Raise InsecurePermissions unless only the current user can access `path`."""
    st = path.stat()
    what = "folder" if directory else "file"
    if st.st_uid != os.getuid():
        raise InsecurePermissions(
            f"the {what} {path} belongs to uid {st.st_uid}, not to the user running "
            f"SignalTap (uid {os.getuid()})"
        )
    if st.st_mode & 0o077:
        wanted = "700" if directory else "600"
        raise InsecurePermissions(
            f"the {what} {path} can be accessed by other users (mode "
            f"{st.st_mode & 0o777:o}); fix it with: chmod {wanted} {path}"
        )


def ensure_private_dir(path: Path) -> None:
    """Create `path` with mode 700 if missing; refuse it if it is not private."""
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
        os.chmod(path, 0o700)  # mkdir's mode is filtered by the umask
    check_private(path, directory=True)


# ------------------------------------------------------------------ storage


def save_session(path: Path, session_string: str, passphrase: str) -> None:
    ensure_private_dir(path.parent)
    write_private(path, encrypt(session_string, passphrase))


def load_session(path: Path, passphrase: str) -> str:
    if not path.exists():
        raise SessionError(f"no session at {path}: run 'signaltap login' first")
    check_private(path.parent, directory=True)
    check_private(path)
    return decrypt(path.read_bytes(), passphrase)
