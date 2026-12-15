"""Configuration: file locations, validation, hot reload and safe writing."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError
from .matching import MODES, KeywordMatcher

log = logging.getLogger("signaltap.config")

# Telegram usernames: 4-32 characters, letters, digits and underscores, starting with a letter.
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
# A message link of a private channel or supergroup: https://t.me/c/<id>/<message>
PRIVATE_LINK_RE = re.compile(r"^(?:https?://)?t\.me/c/(\d+)(?:/\d+)*/?$")

MIN_STALE_AFTER = 10
TOP_LEVEL_KEYS = {
    "api_id",
    "api_hash",
    "channels",
    "keywords",
    "match_mode",
    "stale_after",
    "catchup_limit",
    "reconcile_interval",
    "reconcile_limit",
    "db_path",
    "bot",
}
BOT_KEYS = {"admin_ids", "notify_signals", "stuck_after", "in_listener"}

__all__ = ["BotConfig", "Config", "ConfigError", "ConfigWatcher"]


# ---------------------------------------------------------------- locations


def home_dir() -> Path:
    """Folder holding config.yaml, the encrypted session and the queue (SIGNALTAP_HOME)."""
    env = os.environ.get("SIGNALTAP_HOME")
    return Path(env).expanduser() if env else Path.home() / ".config" / "signaltap"


def config_path() -> Path:
    return home_dir() / "config.yaml"


def session_path() -> Path:
    return home_dir() / "session.enc"


# ------------------------------------------------------------------- config


@dataclass(frozen=True)
class BotConfig:
    admin_ids: tuple[int, ...] = ()
    notify_signals: bool = True  # also post each new signal, update and deletion
    stuck_after: int = 300  # seconds a claimed event may wait for ack/fail before an alert
    in_listener: bool = False  # run the bot inside 'signaltap run' instead of 'signaltap bot'


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str = ""  # empty: read from the 'api_hash' credential instead
    channels: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    match_mode: str = "word"
    stale_after: int = 900  # seconds a new signal may wait before it expires
    catchup_limit: int = 100  # messages per chat re-read at start-up
    reconcile_interval: int = 300  # seconds between safety re-checks (0 = off)
    reconcile_limit: int = 30  # messages per chat per re-check
    db_path: str = ""
    bot: BotConfig = field(default_factory=BotConfig)
    warnings: tuple[str, ...] = ()

    @cached_property
    def matcher(self) -> KeywordMatcher:
        return KeywordMatcher(self.keywords, self.match_mode)

    def resolved_db_path(self) -> str:
        """SIGNALTAP_DB wins over the config file, which wins over the default."""
        return (
            os.environ.get("SIGNALTAP_DB")
            or (str(Path(self.db_path).expanduser()) if self.db_path else "")
            or str(home_dir() / "queue.db")
        )


def _int(raw: dict[str, Any], key: str, default: int, minimum: int, label: str = "") -> int:
    name = label or key
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ConfigError(f"'{name}' must be a whole number")
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"'{name}' must be a whole number") from None
    if number < minimum:
        raise ConfigError(f"'{name}' must be at least {minimum}")
    return number


def _as_list(value: Any, key: str) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return value.split(",")
    if isinstance(value, (list, tuple)):
        return list(value)
    raise ConfigError(f"'{key}' must be a list")


def normalize_channel(item: Any) -> str | None:
    """Return '@username' or a numeric id string, or None if unusable.

    Accepts '@name', 'name', 't.me/name' links, numeric ids, and message links
    of private chats ('https://t.me/c/1234567890/5' becomes '-1001234567890').
    """
    text = str(item).strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        return str(int(text))
    private = PRIVATE_LINK_RE.match(text)
    if private:
        return f"-100{private.group(1)}"
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        text = text.removeprefix(prefix)
    text = text.split("/")[0].lstrip("@")
    return "@" + text if USERNAME_RE.match(text) else None


def candidate_ids(entry: str) -> list[int]:
    """Peer ids a numeric entry may mean.

    Negative entries are already Telegram's 'marked' ids and match exactly. A
    positive entry is a bare id: a channel or supergroup (-100<id>) or a basic
    group (-<id>).
    """
    number = int(entry)
    if number > 0:
        return [int(f"-100{number}"), -number]
    return [number]


def _parse_bot(raw: Any) -> BotConfig:
    if raw is None:
        return BotConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'bot' must be a mapping")
    admin_ids: list[int] = []
    for item in _as_list(raw.get("admin_ids"), "bot.admin_ids"):
        text = str(item).strip()
        if not text.lstrip("-").isdigit():
            raise ConfigError(f"bot.admin_ids: {item!r} is not a numeric Telegram id")
        if int(text) not in admin_ids:
            admin_ids.append(int(text))
    notify = raw.get("notify_signals", True)
    if not isinstance(notify, bool):
        raise ConfigError("'bot.notify_signals' must be true or false")
    in_listener = raw.get("in_listener", False)
    if not isinstance(in_listener, bool):
        raise ConfigError("'bot.in_listener' must be true or false")
    return BotConfig(
        admin_ids=tuple(admin_ids),
        notify_signals=notify,
        in_listener=in_listener,
        stuck_after=_int(raw, "stuck_after", 300, 30, "bot.stuck_after"),
    )


def parse_config(raw: Any) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("the config file must contain a YAML mapping")
    warnings: list[str] = []
    for key in sorted(set(raw) - TOP_LEVEL_KEYS):
        warnings.append(f"unknown setting {key!r} ignored (typo?)")
    if isinstance(raw.get("bot"), dict):
        for key in sorted(set(raw["bot"]) - BOT_KEYS):
            warnings.append(f"unknown setting 'bot.{key}' ignored (typo?)")

    api_id = _int(raw, "api_id", 0, 1)
    api_hash = raw.get("api_hash")
    if api_hash is None:
        api_hash = ""
    elif not isinstance(api_hash, str):
        raise ConfigError("'api_hash' must be quoted text")

    channels: list[str] = []
    for item in _as_list(raw.get("channels"), "channels"):
        channel = normalize_channel(item)
        if channel is None:
            warnings.append(f"channel entry {item!r} ignored (not a username, id or t.me/c link)")
        elif channel not in channels:
            channels.append(channel)

    keywords: list[str] = []
    seen: set[str] = set()
    for item in _as_list(raw.get("keywords"), "keywords"):
        word = " ".join(str(item).split())
        if not word:
            warnings.append("empty keyword ignored (an empty keyword would match every message)")
            continue
        if word.casefold() in seen:
            continue
        seen.add(word.casefold())
        if len(word) < 2:
            warnings.append(f"keyword {word!r} is very short and will match often")
        keywords.append(word)

    mode = str(raw.get("match_mode", "word"))
    if mode not in MODES:
        raise ConfigError(f"'match_mode' must be one of {', '.join(MODES)}")

    db_path = raw.get("db_path") or ""
    if not isinstance(db_path, str):
        raise ConfigError("'db_path' must be text")

    return Config(
        api_id=api_id,
        api_hash=api_hash.strip(),
        channels=tuple(channels),
        keywords=tuple(keywords),
        match_mode=mode,
        stale_after=_int(raw, "stale_after", 900, MIN_STALE_AFTER),
        catchup_limit=_int(raw, "catchup_limit", 100, 0),
        reconcile_interval=_int(raw, "reconcile_interval", 300, 0),
        reconcile_limit=_int(raw, "reconcile_limit", 30, 1),
        db_path=db_path,
        bot=_parse_bot(raw.get("bot")),
        warnings=tuple(warnings),
    )


def read_raw(path: Path | None = None) -> dict[str, Any]:
    path = path or config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config not found at {path} (run 'signaltap setup')") from None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping")
    return raw


def load_config(path: Path | None = None) -> Config:
    return parse_config(read_raw(path))


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace `path` with `data`, readable by its owner only (mode 600)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:  # mkstemp creates the file with mode 600
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_raw(raw: dict[str, Any], path: Path | None = None, header: str = "") -> None:
    """Atomically replace the config file (mode 600). Comments are not preserved."""
    body = header + yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    write_private(path or config_path(), body.encode("utf-8"))


# ---------------------------------------------------------------- hot reload


class ConfigWatcher:
    """Serves the current Config and reloads it when the file changes.

    A broken edit never takes the listener down or empties the filters: the
    last valid configuration stays active and the error is logged once.
    `generation` goes up by one on every successful reload.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config_path()
        self._config = load_config(self.path)  # must succeed at start-up
        self._sig = self._signature()
        self._failed_sig: tuple[int, int] | None = None
        self.generation = 0
        for warning in self._config.warnings:
            log.warning("config: %s", warning)

    def _signature(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def get(self) -> Config:
        sig = self._signature()
        if sig is None or sig == self._sig or sig == self._failed_sig:
            return self._config
        try:
            new = load_config(self.path)
        except ConfigError as exc:
            self._failed_sig = sig
            log.error("config change ignored, keeping the last valid config: %s", exc)
            return self._config
        self._config, self._sig, self._failed_sig = new, sig, None
        self.generation += 1
        log.info("config reloaded: %d chat(s), %d keyword(s)", len(new.channels), len(new.keywords))
        for warning in new.warnings:
            log.warning("config: %s", warning)
        return self._config
