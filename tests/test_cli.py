import json
from pathlib import Path

import pytest
from conftest import CHAT, NOW, make_config

from signaltap import cli
from signaltap.config import load_config
from signaltap.ingest import Incoming, ingest
from signaltap.session import save_session
from signaltap.store import Store


def run(*argv):
    return cli.main(list(argv))


def test_keywords_add_remove_list(home, capsys):
    assert run("keywords", "add", "Sell") == 0
    assert load_config().keywords == ("buy", "Sell")
    assert run("keywords", "add", "sell") == 0  # duplicate, case-insensitive
    assert "already present" in capsys.readouterr().out
    assert run("keywords", "remove", "BUY") == 0
    assert load_config().keywords == ("Sell",)
    assert run("keywords", "remove", "missing") == 1
    assert "not found" in capsys.readouterr().err


def test_empty_keyword_is_refused(home):
    assert run("keywords", "add", "   ") == 1
    assert load_config().keywords == ("buy",)


def test_channels_add_normalizes_and_rejects_junk(home):
    assert run("channels", "add", "signals_vip") == 0
    assert run("channels", "add", "-1001234567890") == 0
    assert run("channels", "add", "https://t.me/c/1987654321/10") == 0
    assert load_config().channels == ("@signals_vip", "-1001234567890", "-1001987654321")
    assert run("channels", "add", "@Signals_VIP") == 0  # already there
    assert run("channels", "remove", "t.me/signals_vip") == 0
    assert run("channels", "add", "not valid!") == 1


def test_check_reports_permissions_and_secrets(home, capsys, monkeypatch):
    assert run("check") == 0
    out = capsys.readouterr().out
    assert "config:      private ok" in out and "no chats configured" in out
    assert "bot token:   not set" in out
    (home / "config.yaml").chmod(0o644)
    assert run("check") == 1
    assert "chmod 600" in capsys.readouterr().out


def test_run_refuses_loose_permissions_before_anything_else(home, capsys, monkeypatch):
    monkeypatch.setenv("SIGNALTAP_PASSPHRASE", "a long enough passphrase")
    save_session(home / "session.enc", "secret", "a long enough passphrase")
    (home / "session.enc").chmod(0o640)
    assert run("run") == 1
    assert "chmod 600" in capsys.readouterr().err


def test_run_with_wrong_passphrase_fails_cleanly(home, capsys, monkeypatch):
    save_session(home / "session.enc", "secret", "the real passphrase!")
    monkeypatch.setenv("SIGNALTAP_PASSPHRASE", "not the passphrase")
    assert run("run") == 1
    assert "wrong passphrase" in capsys.readouterr().err


def test_commands_fail_cleanly_without_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SIGNALTAP_HOME", str(tmp_path / "empty"))
    monkeypatch.delenv("SIGNALTAP_DB", raising=False)
    for command in ("check", "login", "list-ids", "run", "status"):
        assert run(command) == 1
        assert "signaltap setup" in capsys.readouterr().err


def test_bot_needs_a_token(home, capsys):
    assert run("bot") == 1
    assert "no bot token" in capsys.readouterr().err


def test_bot_is_off_without_an_owner_or_when_embedded(home, capsys, monkeypatch):
    monkeypatch.setenv("SIGNALTAP_BOT_TOKEN", "123:abc")
    assert run("bot") == 1
    assert "bot.admin_ids" in capsys.readouterr().err
    assert run("config", "set", "bot.admin_ids", "111") == 0
    assert run("config", "set", "bot.in_listener", "yes") == 0
    assert load_config().bot.in_listener is True
    capsys.readouterr()
    assert run("bot") == 1
    assert "already runs the bot" in capsys.readouterr().err


def test_embedded_bot_starts_only_when_asked_and_configured(home, monkeypatch):
    import asyncio

    from signaltap.config import ConfigWatcher
    from signaltap.listener import start_embedded_bot

    store = Store(home / "q.db")

    async def started():
        task = start_embedded_bot(ConfigWatcher(), store)
        if task is None:
            return False
        task.cancel()
        return True

    assert asyncio.run(started()) is False  # in_listener is off
    run("config", "set", "bot.in_listener", "true")
    assert asyncio.run(started()) is False  # no token, no owner
    monkeypatch.setenv("SIGNALTAP_BOT_TOKEN", "123:abc")
    assert asyncio.run(started()) is False  # no owner
    run("config", "set", "bot.admin_ids", "111")
    assert asyncio.run(started()) is True
    store.close()


def test_status_and_health_on_a_fresh_queue(home, capsys):
    assert run("status") == 0
    assert "NOT HEALTHY" in capsys.readouterr().out
    assert run("health") == 1


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """A queue reached through SIGNALTAP_DB alone: agents need no config file."""
    path = tmp_path / "agent" / "q.db"
    monkeypatch.setenv("SIGNALTAP_HOME", str(tmp_path / "no-config-here"))
    monkeypatch.setenv("SIGNALTAP_DB", str(path))
    store = Store(path)
    ingest(
        store,
        make_config(stale_after=10**9),  # never expires during the test
        Incoming(chat_id=CHAT, msg_id=1, text="buy BTC 65000", sent_at=NOW),
        NOW,
    )
    return store


def json_out(capsys):
    return json.loads(capsys.readouterr().out)


def test_agent_flow_next_ack(queue, capsys):
    assert run("next", "--consumer", "hermes") == 0
    event = json_out(capsys)["event"]
    assert event["kind"] == "signal" and event["message"]["text"] == "buy BTC 65000"
    assert run("next") == 0
    assert json_out(capsys) == {"event": None, "paused": False}
    assert run("ack", str(event["id"]), "--note", "order 1") == 0
    assert json_out(capsys)["event"]["status"] == "done"
    assert run("ack", str(event["id"])) == 1
    assert json_out(capsys)["ok"] is False


def test_agent_flow_fail_show_events(queue, capsys):
    run("next")
    event_id = json_out(capsys)["event"]["id"]
    assert run("fail", str(event_id), "--reason", "risk: too large") == 0
    capsys.readouterr()
    assert run("show", str(event_id)) == 0
    assert json_out(capsys)["note"] == "risk: too large"
    assert run("events", "--json", "--status", "failed") == 0
    assert [e["id"] for e in json_out(capsys)] == [event_id]
    assert run("show", "999") == 1


def test_pause_resume_cli(queue, capsys):
    run("pause")
    capsys.readouterr()
    run("next")
    assert json_out(capsys) == {"event": None, "paused": True}
    run("resume")
    capsys.readouterr()
    run("next")
    assert json_out(capsys)["event"] is not None


def test_status_json_and_messages(queue, capsys):
    assert run("status", "--json") == 0
    data = json_out(capsys)
    assert data["events"] == {"new": 1} and data["messages"] == 1
    assert run("messages", "-n", "5") == 0
    assert "buy BTC 65000" in capsys.readouterr().out


def test_config_set_get_unset(home, capsys):
    assert run("config", "set", "stale_after", "600") == 0
    assert load_config().stale_after == 600
    assert run("config", "set", "match_mode", "substring") == 0
    assert run("config", "set", "bot.notify_signals", "off") == 0
    assert run("config", "set", "bot.admin_ids", "111, 222") == 0
    cfg = load_config()
    assert cfg.match_mode == "substring"
    assert cfg.bot.notify_signals is False
    assert cfg.bot.admin_ids == (111, 222)
    capsys.readouterr()
    assert run("config", "get", "stale_after") == 0
    assert capsys.readouterr().out.strip() == "600"
    assert run("config", "unset", "stale_after") == 0
    assert load_config().stale_after == 900
    assert (home / "config.yaml").stat().st_mode & 0o777 == 0o600


def test_config_rejects_bad_values_and_keeps_file(home):
    before = (home / "config.yaml").read_text()
    assert run("config", "set", "stale_after", "5") == 1  # below the minimum
    assert run("config", "set", "stale_after", "soon") == 1
    assert run("config", "set", "match_mode", "fuzzy") == 1
    assert run("config", "set", "bot.notify_signals", "maybe") == 1
    assert run("config", "set", "bot.admin_ids", "me") == 1
    assert run("config", "set", "nonsense", "1") == 1
    assert run("config", "set", "keywords", "buy") == 1  # has its own command
    assert run("config", "set", "api_hash", "x") == 1  # secret, never on the command line
    assert (home / "config.yaml").read_text() == before


def test_config_show_hides_api_hash(home, capsys):
    assert run("config", "show") == 0
    out = capsys.readouterr().out
    assert "abcdef0123456789" not in out
    assert "keywords" in out and "buy" in out
    assert run("config", "show", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["api_hash"] == "set"
    assert data["stale_after"] == 900


def test_config_set_api_hash_prompts(home, monkeypatch):
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: " newhash123 ")
    assert run("config", "set-api-hash") == 0
    assert load_config().api_hash == "newhash123"


def _fake_editor(monkeypatch, *contents):
    """Each editor run replaces the file with the next text."""
    texts = iter(contents)

    def edit(argv, check):
        Path(argv[-1]).write_text(next(texts))

    monkeypatch.setattr("subprocess.run", edit)


def test_config_edit_saves_valid_changes_with_comments(home, monkeypatch, capsys):
    text = "# mine\napi_id: 12345\napi_hash: 'abcdef0123456789'\nkeywords: [buy, sell]\n"
    _fake_editor(monkeypatch, text)
    assert run("config", "edit") == 0
    assert (home / "config.yaml").read_text() == text
    assert load_config().keywords == ("buy", "sell")
    assert (home / "config.yaml").stat().st_mode & 0o777 == 0o600
    assert not list(home.glob(".config-edit-*"))


def test_config_edit_refuses_invalid_text(home, monkeypatch):
    before = (home / "config.yaml").read_text()
    _fake_editor(monkeypatch, "api_id: 12345\nstale_after: 1\n", "api_id: [")
    answers = iter(["y", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert run("config", "edit") == 1
    assert (home / "config.yaml").read_text() == before
