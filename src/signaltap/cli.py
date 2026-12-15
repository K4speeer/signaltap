"""Command line interface.

Logs go to stderr, so commands meant for agents ('next', 'ack', 'fail',
'show', 'events --json', 'status --json') print nothing but JSON on stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__, consumer
from .config import (
    Config,
    ConfigWatcher,
    candidate_ids,
    config_path,
    home_dir,
    load_config,
    normalize_channel,
    parse_config,
    read_raw,
    session_path,
    write_private,
    write_raw,
)
from .credentials import credential_source, get_passphrase, prompt_new_passphrase, read_credential
from .errors import ConfigError, CredentialError, InsecurePermissions, SignalTapError
from .session import check_private, ensure_private_dir, load_session, save_session
from .store import Store, check_health

HEADER = (
    "# SignalTap configuration. Channel ids must be quoted, e.g. '-1001234567890'.\n"
    "# The running listener and bot reload this file by themselves; a broken edit\n"
    "# is ignored and the last good version stays active.\n"
)


def _print_json(data: Any, pretty: bool = False) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2 if pretty else None))


def _queue_store(args: argparse.Namespace) -> Store:
    """The queue: --db, then SIGNALTAP_DB, then the config. Agents need no config."""
    path = getattr(args, "db", None) or os.environ.get("SIGNALTAP_DB")
    return Store(path or load_config().resolved_db_path())


def _unlock_session(cfg: Config) -> str:
    """Check the secret files are private, then decrypt the session."""
    check_private(home_dir(), directory=True)
    check_private(config_path())
    return load_session(session_path(), get_passphrase())


# ------------------------------------------------------------ setup & login


def cmd_setup(args: argparse.Namespace) -> int:
    path = config_path()
    if path.exists() and not args.force:
        raise ConfigError(f"{path} already exists (use --force to overwrite)")
    ensure_private_dir(home_dir())
    try:
        api_id = int(input("Telegram API ID (from https://my.telegram.org): ").strip())
    except ValueError:
        raise ConfigError("the API ID must be a number") from None
    api_hash = getpass.getpass("Telegram API hash (hidden, Enter to supply it as a credential): ")
    raw: dict[str, Any] = {"api_id": api_id}
    if api_hash.strip():
        raw["api_hash"] = api_hash.strip()
    raw.update(
        {
            "channels": [],
            "keywords": [],
            "match_mode": "word",
            "stale_after": 900,
            "catchup_limit": 100,
            "reconcile_interval": 300,
            "reconcile_limit": 30,
            "bot": {
                "admin_ids": [],
                "notify_signals": True,
                "stuck_after": 300,
                "in_listener": False,
            },
        }
    )
    parse_config(raw)
    write_raw(raw, path, HEADER)
    print(f"Saved {path} (mode 600)")
    print("Next: 'signaltap login', then 'signaltap list-ids', then add chats and keywords.")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    from .listener import login

    cfg = load_config()
    path = session_path()
    if path.exists() and not args.force:
        raise ConfigError(f"already logged in ({path}); use --force to replace the session")
    ensure_private_dir(home_dir())
    check_private(config_path())
    passphrase = get_passphrase(new=True)  # before Telegram sends a login code
    print("Logging in to Telegram. Use a dedicated account, not your personal one.")
    session_string, who = asyncio.run(login(cfg))
    save_session(path, session_string, passphrase)
    print(f"Logged in as {who}. Session saved encrypted in {path} (mode 600).")
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    from .listener import logout

    cfg = load_config()
    path = session_path()
    if not path.exists():
        raise ConfigError(f"no session at {path}")
    session_string = _unlock_session(cfg)
    try:
        ended = asyncio.run(logout(cfg, session_string))
    except Exception as exc:
        if not args.force:
            raise ConfigError(
                f"could not reach Telegram ({exc}); the session was kept. Use --force to "
                "delete it locally anyway, then end it in Telegram > Settings > Devices"
            ) from None
        ended = False
    path.unlink()
    print("Session ended on Telegram." if ended else "Session was not active on Telegram.")
    print(f"Deleted {path}.")
    return 0


def cmd_passphrase(_: argparse.Namespace) -> int:
    path = session_path()
    session_string = _unlock_session(load_config())
    save_session(path, session_string, prompt_new_passphrase())
    print(f"Passphrase changed; {path} re-encrypted.")
    print("Update the passphrase secret (Docker secret / systemd credential) too.")
    return 0


# ----------------------------------------------------------------- list-ids


def _monitored_matcher(cfg: Config) -> set[Any]:
    marks: set[Any] = set()
    for entry in cfg.channels:
        if entry.startswith("@"):
            marks.add(entry.casefold())
        else:
            marks.update(candidate_ids(entry))
    return marks


def cmd_list_ids(args: argparse.Namespace) -> int:
    from .listener import list_chats

    cfg = load_config()
    rows = asyncio.run(list_chats(cfg, _unlock_session(cfg), include_users=args.all))
    marks = _monitored_matcher(cfg)
    for row in rows:
        row["monitored"] = row["id"] in marks or (
            row["username"] is not None and row["username"].casefold() in marks
        )
    if args.search:
        needle = args.search.casefold()
        rows = [
            r
            for r in rows
            if needle in r["title"].casefold() or needle in (r["username"] or "").casefold()
        ]
    if args.json:
        _print_json(rows, pretty=True)
        return 0
    print(f"  {'ID':<16} {'KIND':<11} {'ACCESS':<26} TITLE")
    for row in rows:
        access = row["username"] or "private"
        mark = "*" if row["monitored"] else " "
        print(f"{mark} {row['id']:<16} {row['kind']:<11} {access:<26} {row['title']}")
    print(f"\n{len(rows)} chat(s). '*' = monitored. Add one with: signaltap channels add <ID>")
    return 0


# ---------------------------------------------------------------- run & bot


def cmd_run(_: argparse.Namespace) -> int:
    from .listener import run_listener

    watcher = ConfigWatcher()
    cfg = watcher.get()
    session_string = _unlock_session(cfg)
    store = Store(cfg.resolved_db_path())
    try:
        asyncio.run(run_listener(watcher, store, session_string))
    except KeyboardInterrupt:
        return 0
    # run_listener only returns when the connection is gone for good:
    # a non-zero exit lets Docker or systemd restart us.
    print("error: disconnected from Telegram", file=sys.stderr)
    return 1


def cmd_bot(args: argparse.Namespace) -> int:
    from .bot import BotAPI, StatusBot, bot_settings_problem, whoami

    token = read_credential("bot_token")
    if not token:
        raise CredentialError(bot_settings_problem((), None) or "")
    if args.whoami:
        print("Send any message to your bot from the Telegram account that should own it.")
        print(f"Waiting up to {args.wait} seconds...", flush=True)
        senders = whoami(BotAPI(token), args.wait)
        if not senders:
            print("No message arrived. Did you press Start in the bot's chat?")
            return 1
        for sender in senders:
            handle = f" @{sender['username']}" if sender["username"] else ""
            print(f"{sender['id']}  {sender['type']}  {sender['name']}{handle}")
        print("Make it the owner with: signaltap config set bot.admin_ids <id>")
        return 0
    watcher = ConfigWatcher()
    cfg = watcher.get()
    if cfg.bot.in_listener:
        raise ConfigError(
            "bot.in_listener is true, so 'signaltap run' already runs the bot; two copies "
            "would fight over its updates. Set it to false to run the bot on its own"
        )
    problem = bot_settings_problem(cfg.bot.admin_ids, token)
    if problem:
        raise ConfigError(problem)
    store = Store(watcher.get().resolved_db_path())
    try:
        asyncio.run(StatusBot(BotAPI(token), store, watcher).run())
    except KeyboardInterrupt:
        return 0
    return 1


# -------------------------------------------------------------- inspection


def cmd_check(_: argparse.Namespace) -> int:
    cfg = load_config()
    problems = 0
    print(f"config:      {config_path()}")
    print(f"database:    {cfg.resolved_db_path()}")
    print(f"chats:       {', '.join(cfg.channels) or '(none)'}")
    print(f"keywords:    {', '.join(cfg.keywords) or '(none)'}  [mode: {cfg.match_mode}]")
    print(f"expiry:      new signals expire after {cfg.stale_after}s")
    for label, path, directory in (
        ("home", home_dir(), True),
        ("config", config_path(), False),
        ("session", session_path(), False),
    ):
        if not path.exists():
            print(f"{label + ':':<12} missing ({path})")
            continue
        try:
            check_private(path, directory=directory)
            print(f"{label + ':':<12} private ok")
        except InsecurePermissions as exc:
            problems += 1
            print(f"{label + ':':<12} PROBLEM: {exc}")
    api_hash = "config.yaml" if cfg.api_hash else credential_source("api_hash")
    print(f"api hash:    {api_hash or 'MISSING'}")
    print(f"passphrase:  {credential_source('passphrase') or 'asked in the terminal'}")
    token = credential_source("bot_token")
    print(f"bot token:   {token or 'not set (bot disabled)'}")
    if token or cfg.bot.admin_ids:
        owners = ", ".join(map(str, cfg.bot.admin_ids)) or "(none yet: bot disabled)"
        print(f"bot owners:  {owners}")
        where = "inside 'signaltap run'" if cfg.bot.in_listener else "as 'signaltap bot'"
        print(f"bot runs:    {where}")
    for warning in cfg.warnings:
        print(f"warning: {warning}")
    if not api_hash:
        problems += 1
    if not cfg.channels:
        print("warning: no chats configured, nothing will be queued")
    if not cfg.keywords:
        print("warning: no keywords configured, no signal will ever be queued")
    return 1 if problems else 0


def _edit_list(key: str, action: str, value: str | None) -> int:
    raw = read_raw()
    items = [str(x) for x in (raw.get(key) or [])]
    if action == "list":
        for item in items:
            print(item)
        return 0
    assert value is not None
    if key == "channels":
        normalized = normalize_channel(value)
        if normalized is None:
            raise ConfigError(f"{value!r} is not a username, numeric id or t.me/c/ link")
    else:
        normalized = " ".join(value.split())
        if not normalized:
            raise ConfigError("a keyword cannot be empty")
    if key == "channels":
        folded = [(normalize_channel(i) or i).casefold() for i in items]
    else:
        folded = [i.casefold() for i in items]
    if action == "add":
        if normalized.casefold() in folded:
            print(f"already present: {normalized}")
            return 0
        items.append(normalized)
        print(f"added: {normalized}")
    else:
        if normalized.casefold() not in folded:
            raise ConfigError(f"not found: {normalized}")
        items = [i for i, f in zip(items, folded, strict=True) if f != normalized.casefold()]
        print(f"removed: {normalized}")
    raw[key] = items
    parse_config(raw)  # never save something the listener would reject
    write_raw(raw, header=HEADER)
    return 0


def cmd_channels(args: argparse.Namespace) -> int:
    return _edit_list("channels", args.action, getattr(args, "value", None))


def cmd_keywords(args: argparse.Namespace) -> int:
    return _edit_list("keywords", args.action, getattr(args, "value", None))


# Settings 'config set/unset' can change. Lists of chats and keywords have their
# own commands; the API hash is a secret and is never taken on the command line.
CONFIG_KEYS: dict[str, str] = {
    "api_id": "int",
    "match_mode": "text",
    "stale_after": "int",
    "catchup_limit": "int",
    "reconcile_interval": "int",
    "reconcile_limit": "int",
    "db_path": "text",
    "bot.admin_ids": "ids",
    "bot.notify_signals": "bool",
    "bot.stuck_after": "int",
    "bot.in_listener": "bool",
}
LIST_KEYS = {
    "channels": "signaltap channels add/remove",
    "keywords": "signaltap keywords add/remove",
}
TRUE_WORDS = {"true", "yes", "on", "1"}
FALSE_WORDS = {"false", "no", "off", "0"}


def _config_view(cfg: Config) -> dict[str, Any]:
    """The settings in effect, defaults included. The API hash is never shown."""
    return {
        "api_id": cfg.api_id,
        "api_hash": "set" if cfg.api_hash else "(not in the config; read from a credential)",
        "channels": list(cfg.channels),
        "keywords": list(cfg.keywords),
        "match_mode": cfg.match_mode,
        "stale_after": cfg.stale_after,
        "catchup_limit": cfg.catchup_limit,
        "reconcile_interval": cfg.reconcile_interval,
        "reconcile_limit": cfg.reconcile_limit,
        "db_path": cfg.resolved_db_path(),
        "bot.admin_ids": list(cfg.bot.admin_ids),
        "bot.notify_signals": cfg.bot.notify_signals,
        "bot.stuck_after": cfg.bot.stuck_after,
        "bot.in_listener": cfg.bot.in_listener,
    }


def _known_key(key: str) -> str:
    if key in LIST_KEYS:
        raise ConfigError(f"use '{LIST_KEYS[key]}' to change {key}")
    if key == "api_hash":
        raise ConfigError("use 'signaltap config set-api-hash' (it asks without echoing)")
    if key not in CONFIG_KEYS:
        raise ConfigError(f"unknown setting {key!r}; known: {', '.join(CONFIG_KEYS)}")
    return CONFIG_KEYS[key]


def _convert(key: str, kind: str, value: str) -> Any:
    text = value.strip()
    if kind == "int":
        try:
            return int(text)
        except ValueError:
            raise ConfigError(f"{key} must be a whole number") from None
    if kind == "bool":
        if text.lower() in TRUE_WORDS:
            return True
        if text.lower() in FALSE_WORDS:
            return False
        raise ConfigError(f"{key} must be true or false")
    if kind == "ids":
        return [int(x) if x.lstrip("-").isdigit() else x for x in text.replace(",", " ").split()]
    return text


def _save_checked(raw: dict[str, Any]) -> Config:
    cfg = parse_config(raw)  # never save something the listener would reject
    write_raw(raw, header=HEADER)
    return cfg


def _edit_in_editor() -> int:
    """Edit a private copy in $EDITOR; save it only if it is valid. Comments are kept."""
    import shlex
    import subprocess
    import tempfile

    import yaml

    path = config_path()
    original = path.read_bytes() if path.exists() else b""
    if not original:
        raise ConfigError(f"config not found at {path} (run 'signaltap setup')")
    editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".config-edit-", suffix=".yaml")
    try:
        with os.fdopen(fd, "wb") as handle:  # mode 600, next to the real file
            handle.write(original)
        while True:
            try:
                subprocess.run([*editor, tmp_name], check=True)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise ConfigError(f"the editor failed ({exc}); nothing was changed") from None
            edited = Path(tmp_name).read_bytes()
            if edited == original:
                print("No changes.")
                return 0
            try:
                parse_config(yaml.safe_load(edited.decode("utf-8")))
            except (ConfigError, yaml.YAMLError, UnicodeDecodeError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                answer = input("Not saved. Edit again? [Y/n] ").strip().lower()
                if answer in ("n", "no"):
                    print("Nothing was changed.")
                    return 1
                continue
            write_private(path, edited)
            print(f"Saved {path}. A running listener and bot pick it up by themselves.")
            return 0
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)


def cmd_config(args: argparse.Namespace) -> int:
    action = args.action
    if action == "path":
        print(config_path())
        return 0
    if action == "show":
        cfg = load_config()
        view = _config_view(cfg)
        if args.json:
            _print_json(view, pretty=True)
        else:
            width = max(map(len, view))
            for key, value in view.items():
                if isinstance(value, list):
                    value = ", ".join(map(str, value)) or "(none)"
                elif isinstance(value, bool):
                    value = str(value).lower()
                print(f"{key:<{width}}  {value}")
            for warning in cfg.warnings:
                print(f"warning: {warning}")
        return 0
    if action == "get":
        view = _config_view(load_config())
        if args.key not in view:
            raise ConfigError(f"unknown setting {args.key!r}; known: {', '.join(view)}")
        value = view[args.key]
        print(json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value)
        return 0
    if action == "edit":
        return _edit_in_editor()
    if action == "set-api-hash":
        raw = read_raw()
        value = getpass.getpass("Telegram API hash (hidden): ").strip()
        if not value:
            raise ConfigError("the API hash cannot be empty")
        raw["api_hash"] = value
        _save_checked(raw)
        print("api_hash saved")
        return 0

    kind = _known_key(args.key)
    raw = read_raw()
    section = raw
    name = args.key
    if args.key.startswith("bot."):
        name = args.key.removeprefix("bot.")
        if not isinstance(raw.get("bot"), dict):
            raw["bot"] = {}
        section = raw["bot"]
    if action == "set":
        section[name] = _convert(args.key, kind, args.value)
    else:  # unset: back to the default
        section.pop(name, None)
        if args.key.startswith("bot.") and not section:
            raw.pop("bot")
    cfg = _save_checked(raw)
    new = _config_view(cfg)[args.key]
    if isinstance(new, list):
        new = ", ".join(map(str, new)) or "(none)"
    print(f"{args.key} = {str(new).lower() if isinstance(new, bool) else new}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = _queue_store(args)
    ok, detail = check_health(store)
    data = {
        "healthy": ok,
        "detail": detail,
        "started_at": store.get_meta("started_at"),
        "last_message_at": store.get_meta("last_message_at"),
        "paused": store.paused(),
        "events": store.event_counts(),
        "messages": store.message_count(),
    }
    if args.json:
        _print_json(data)
        return 0
    print(f"listener:     {'ALIVE' if ok else 'NOT HEALTHY'} - {detail}")
    print(f"started at:   {data['started_at'] or '-'}")
    print(f"last message: {data['last_message_at'] or '-'}")
    print(f"hand-out:     {'PAUSED' if data['paused'] else 'running'}")
    events = ", ".join(f"{k}={v}" for k, v in sorted(data["events"].items())) or "empty"
    print(f"events:       {events}")
    print(f"messages:     {data['messages']} stored")
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    store = _queue_store(args)
    rows = list(reversed(store.list_events(args.status, args.n)))
    if args.json:
        _print_json([consumer.payload(store, r) for r in rows])
        return 0
    for row in rows:
        data = consumer.payload(store, row)
        text = (data["message"]["text"] if data["message"] else "")[:70]
        print(
            f"#{row['id']:<5} {row['created_at']} {row['kind']:<6} {row['status']:<10} "
            f"chat={row['chat_id']} msg={row['msg_id']} {text!r}"
        )
    return 0


def cmd_messages(args: argparse.Namespace) -> int:
    store = _queue_store(args)
    for row in reversed(store.recent_messages(args.n)):
        flag = "match" if row["matched"] else "     "
        gone = " DELETED" if row["deleted_at"] else ""
        print(
            f"{row['seen_at']} chat={row['chat_id']} msg={row['msg_id']} rev={row['rev']} "
            f"{flag} {row['source']:<9}{gone} {row['text'][:70]!r}"
        )
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    try:
        ok, detail = check_health(_queue_store(args))
    except Exception as exc:  # a health check must never crash noisily
        print(f"unhealthy: {exc}")
        return 1
    print(detail)
    return 0 if ok else 1


# ------------------------------------------------------------ agent commands


def cmd_next(args: argparse.Namespace) -> int:
    store = _queue_store(args)
    deadline = time.monotonic() + max(args.wait, 0)
    while True:
        result = consumer.claim(store, args.consumer)
        if result["event"] is not None or time.monotonic() >= deadline:
            _print_json(result)
            return 0
        time.sleep(1)


def _finish(args: argparse.Namespace, status: str, note: str | None) -> int:
    result = consumer.finish(_queue_store(args), args.id, status, note)
    _print_json(result)
    return 0 if result["ok"] else 1


def cmd_ack(args: argparse.Namespace) -> int:
    return _finish(args, "done", args.note)


def cmd_fail(args: argparse.Namespace) -> int:
    return _finish(args, "failed", args.reason)


def cmd_show(args: argparse.Namespace) -> int:
    store = _queue_store(args)
    row = store.event(args.id)
    if row is None:
        _print_json({"ok": False, "error": f"no event #{args.id}"})
        return 1
    _print_json(consumer.payload(store, row), pretty=True)
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    _queue_store(args).set_paused(True, by="cli")
    print("Paused: 'signaltap next' hands out nothing until 'signaltap resume'.")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    _queue_store(args).set_paused(False)
    print("Resumed.")
    return 0


# --------------------------------------------------------------------- mcp


def cmd_mcp(args: argparse.Namespace) -> int:
    from . import mcp_server

    if args.action == "warning":
        print(mcp_server.WARNING)
        return 0
    store = _queue_store(args)
    if args.action == "status":
        print(f"MCP server: {mcp_server.enabled_detail(store)}")
        return 0 if mcp_server.is_enabled(store) else 1
    if args.action == "disable":
        mcp_server.disable(store)
        print("MCP server disabled: 'signaltap mcp serve' now refuses to start.")
        return 0
    if args.action == "enable":
        if mcp_server.is_enabled(store):
            print(f"Already {mcp_server.enabled_detail(store)}.")
            return 0
        if not sys.stdin.isatty():
            raise ConfigError("'signaltap mcp enable' must be run in a terminal, by a person")
        print(mcp_server.WARNING)
        answer = input(f'Type "{mcp_server.CONFIRM_PHRASE}" to enable the MCP server: ')
        if answer.strip().casefold() != mcp_server.CONFIRM_PHRASE.casefold():
            print("Not enabled.")
            return 1
        mcp_server.enable(store, by=getpass.getuser())
        print("MCP server enabled for this queue. Register it with your agent, e.g.:")
        print("  claude mcp add signaltap -- signaltap mcp serve")
        return 0
    mcp_server.serve(store, args.consumer, args.allow_control)
    return 0


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="signaltap",
        description="Read-only Telegram listener that queues trading signals for agents.",
    )
    parser.add_argument("--version", action="version", version=f"signaltap {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, func: Any, help_text: str, queue: bool = False) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        if queue:
            p.add_argument("--db", help="queue database (default: SIGNALTAP_DB, then the config)")
        p.set_defaults(func=func)
        return p

    p = add("setup", cmd_setup, "create the config file")
    p.add_argument("--force", action="store_true", help="overwrite an existing config")
    p = add("login", cmd_login, "log in to Telegram once and save the encrypted session")
    p.add_argument("--force", action="store_true", help="replace an existing session")
    p = add("logout", cmd_logout, "end the session on Telegram and delete it")
    p.add_argument(
        "--force", action="store_true", help="delete locally even if Telegram is unreachable"
    )
    add("passphrase", cmd_passphrase, "re-encrypt the session with a new passphrase")
    p = add("list-ids", cmd_list_ids, "list the account's channels and groups with their ids")
    p.add_argument("--all", action="store_true", help="include users and bots")
    p.add_argument(
        "--search", metavar="TEXT", help="only chats whose title or username contains TEXT"
    )
    p.add_argument("--json", action="store_true", help="print JSON")

    add("run", cmd_run, "start listening (exits non-zero when the connection is lost)")
    p = add("bot", cmd_bot, "start the Telegram status bot (needs a token and bot.admin_ids)")
    p.add_argument(
        "--whoami",
        action="store_true",
        help="print the id of whoever messages the bot, to set bot.admin_ids, then exit",
    )
    p.add_argument(
        "--wait", type=int, default=60, metavar="SECONDS", help="how long --whoami waits"
    )
    add("check", cmd_check, "validate the config, permissions and secrets (no network)")

    for name, func in (("channels", cmd_channels), ("keywords", cmd_keywords)):
        p = add(name, func, f"list, add or remove {name}")
        actions = p.add_subparsers(dest="action", required=True)
        actions.add_parser("list")
        for action in ("add", "remove"):
            actions.add_parser(action).add_argument("value")

    p = add("config", cmd_config, "show or change settings in the config file")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("show", help="all settings in effect, defaults included").add_argument(
        "--json", action="store_true", help="print JSON"
    )
    actions.add_parser("get", help="print one setting").add_argument("key")
    s = actions.add_parser("set", help="change one setting, e.g. 'config set stale_after 600'")
    s.add_argument("key", help=", ".join(CONFIG_KEYS))
    s.add_argument("value")
    actions.add_parser("unset", help="put one setting back to its default").add_argument("key")
    actions.add_parser("set-api-hash", help="store the Telegram API hash (asked without echo)")
    actions.add_parser("path", help="print where the config file is")
    actions.add_parser("edit", help="open the file in $EDITOR; it is saved only if it is valid")

    p = add("mcp", cmd_mcp, "MCP server for AI agents (read the warning first)")
    actions = p.add_subparsers(dest="action", required=True)
    m = actions.add_parser("serve", help="run the MCP server over stdin/stdout (agents start it)")
    m.add_argument("--consumer", default="mcp", help="name recorded with each claim")
    m.add_argument(
        "--allow-control", action="store_true", help="also offer the pause and resume tools"
    )
    enable_help = "show the prompt-injection warning and enable the server once you accept it"
    actions.add_parser("enable", help=enable_help)
    actions.add_parser("disable", help="turn the server off for this queue")
    actions.add_parser("status", help="whether the server is enabled (exit 1 if not)")
    actions.add_parser("warning", help="print the prompt-injection warning")
    for name in ("serve", "enable", "disable", "status"):
        actions.choices[name].add_argument(
            "--db", help="queue database (default: SIGNALTAP_DB, then the config)"
        )

    p = add("status", cmd_status, "listener health and queue counts", queue=True)
    p.add_argument("--json", action="store_true", help="print JSON")
    p = add("events", cmd_events, "the latest events of the queue", queue=True)
    p.add_argument("--status", action="append", help="only this status (repeatable)")
    p.add_argument("-n", type=int, default=20, help="how many (default 20)")
    p.add_argument("--json", action="store_true", help="print JSON")
    p = add("messages", cmd_messages, "the latest stored messages (audit trail)", queue=True)
    p.add_argument("-n", type=int, default=20, help="how many (default 20)")
    add("health", cmd_health, "exit 0 if the listener is alive (for healthchecks)", queue=True)

    p = add("next", cmd_next, "claim the next event and print it as JSON (for agents)", queue=True)
    p.add_argument(
        "--wait",
        type=float,
        default=0,
        metavar="SECONDS",
        help="wait up to SECONDS for an event (default: return at once)",
    )
    p.add_argument("--consumer", default="agent", help="name recorded with the claim")
    p = add("ack", cmd_ack, "mark a claimed event done", queue=True)
    p.add_argument("id", type=int)
    p.add_argument("--note", help="free text stored with the event")
    p = add("fail", cmd_fail, "mark a claimed event failed", queue=True)
    p.add_argument("id", type=int)
    p.add_argument("--reason", required=True, help="why it failed")
    p = add("show", cmd_show, "print one event as JSON", queue=True)
    p.add_argument("id", type=int)
    add("pause", cmd_pause, "stop handing out events", queue=True)
    add("resume", cmd_resume, "hand out events again", queue=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("SIGNALTAP_LOG", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SignalTapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
