from datetime import UTC, datetime

import pytest

from signaltap.config import parse_config, write_raw
from signaltap.store import Store

NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
CHAT = -1001234567890
BASE = {"api_id": 12345, "api_hash": "abcdef0123456789"}


def make_config(**extra):
    raw = {
        **BASE,
        "channels": [str(CHAT)],
        "keywords": ["buy", "sell"],
        "stale_after": 600,
        **extra,
    }
    return parse_config(raw)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "q.db")
    yield s
    s.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private SIGNALTAP_HOME with a valid config and no secrets in the environment."""
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    monkeypatch.setenv("SIGNALTAP_HOME", str(path))
    for var in (
        "SIGNALTAP_DB",
        "SIGNALTAP_PASSPHRASE",
        "SIGNALTAP_PASSPHRASE_FILE",
        "SIGNALTAP_BOT_TOKEN",
        "SIGNALTAP_BOT_TOKEN_FILE",
        "SIGNALTAP_API_HASH",
        "SIGNALTAP_API_HASH_FILE",
        "CREDENTIALS_DIRECTORY",
        "NOTIFY_SOCKET",
    ):
        monkeypatch.delenv(var, raising=False)
    write_raw({**BASE, "channels": [], "keywords": ["buy"]}, path / "config.yaml")
    return path
