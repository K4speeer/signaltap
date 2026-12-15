"""Errors the command line reports as a clean one-line message."""


class SignalTapError(Exception):
    """Base class: the CLI prints these as 'error: ...' instead of a traceback."""

    exit_code = 1


class ConfigError(SignalTapError):
    """The configuration file is missing, unreadable or invalid."""


class CredentialError(SignalTapError):
    """A secret (passphrase, bot token, API hash) is missing or unreadable."""


class SessionError(SignalTapError):
    """The encrypted Telegram session is missing, damaged or cannot be decrypted."""


class InsecurePermissions(SessionError):
    """A secret file or folder can be read by someone other than its owner."""


class NotLoggedIn(SignalTapError):
    """Telegram no longer accepts the stored session."""

    exit_code = 2


class StoreError(SignalTapError):
    """The queue database cannot be used."""
