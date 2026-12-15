import os

import pytest
import yaml
from conftest import BASE

from signaltap.config import (
    ConfigWatcher,
    candidate_ids,
    load_config,
    normalize_channel,
    parse_config,
    write_raw,
)
from signaltap.errors import ConfigError


def make(**extra):
    return parse_config({**BASE, **extra})


def test_minimal_config_gets_defaults():
    cfg = make()
    assert cfg.channels == () and cfg.keywords == ()
    assert (cfg.match_mode, cfg.stale_after, cfg.catchup_limit) == ("word", 900, 100)
    assert cfg.bot.admin_ids == () and cfg.bot.notify_signals is True


@pytest.mark.parametrize("bad", [{}, {"api_id": 0}, {"api_id": "x"}, {"api_id": True}])
def test_bad_api_id_rejected(bad):
    with pytest.raises(ConfigError):
        parse_config(bad)


def test_api_hash_is_optional_but_must_be_text():
    assert parse_config({"api_id": 1}).api_hash == ""  # then read from a credential
    with pytest.raises(ConfigError):
        parse_config({"api_id": 1, "api_hash": 12345678901234567890})


def test_empty_keywords_dropped_with_warning():
    cfg = make(keywords=["buy", "", "  ", "sell"])
    assert cfg.keywords == ("buy", "sell")
    assert any("empty keyword" in w for w in cfg.warnings)
    assert cfg.matcher.find("random chatter") == []


def test_trailing_comma_string_does_not_create_empty_keyword():
    assert make(keywords="buy, sell,").keywords == ("buy", "sell")


def test_keywords_deduplicated_case_insensitively():
    assert make(keywords=["Buy", "buy", "BUY"]).keywords == ("Buy",)


def test_unknown_keys_warn_about_typos():
    cfg = make(keyword=["buy"], bot={"admin_id": [1]})
    assert any("'keyword'" in w for w in cfg.warnings)
    assert any("bot.admin_id" in w for w in cfg.warnings)


def test_channels_normalized():
    cfg = make(
        channels=[
            "mychannel",
            "@Other_Chan",
            -1001234567890,
            "'",
            "t.me/abc_def",
            "https://t.me/c/1987654321/42",
        ]
    )
    assert cfg.channels == (
        "@mychannel",
        "@Other_Chan",
        "-1001234567890",
        "@abc_def",
        "-1001987654321",
    )
    assert any("ignored" in w for w in cfg.warnings)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("@name_ok", "@name_ok"),
        ("name_ok", "@name_ok"),
        ("-100123", "-100123"),
        ("007", "7"),
        ("", None),
        ("abc", None),
        ("has space", None),
        ("t.me/+inviteHash", None),
        ("https://t.me/signals_vip/1234", "@signals_vip"),
        ("t.me/c/1234567890", "-1001234567890"),
        ("1_starts_with_digit", None),
    ],
)
def test_normalize_channel(value, expected):
    assert normalize_channel(value) == expected


def test_candidate_ids():
    assert candidate_ids("-1001234567890") == [-1001234567890]
    assert candidate_ids("-123") == [-123]  # a marked id never grows a -100 prefix
    assert candidate_ids("1234567890") == [-1001234567890, -1234567890]


def test_bad_numbers_and_mode_rejected():
    for extra in (
        {"stale_after": 5},
        {"stale_after": "soon"},
        {"reconcile_limit": 0},
        {"match_mode": "fuzzy"},
        {"catchup_limit": True},
        {"bot": "yes"},
        {"bot": {"admin_ids": ["me"]}},
        {"bot": {"notify_signals": "yes"}},
        {"bot": {"stuck_after": 5}},
    ):
        with pytest.raises(ConfigError):
            make(**extra)


def test_bot_section():
    cfg = make(bot={"admin_ids": [11, "22", 11], "notify_signals": False, "stuck_after": 60})
    assert cfg.bot.admin_ids == (11, 22)
    assert cfg.bot.notify_signals is False and cfg.bot.stuck_after == 60


def test_db_path_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNALTAP_HOME", str(tmp_path))
    monkeypatch.delenv("SIGNALTAP_DB", raising=False)
    assert make().resolved_db_path() == str(tmp_path / "queue.db")
    assert make(db_path="/data/q.db").resolved_db_path() == "/data/q.db"
    monkeypatch.setenv("SIGNALTAP_DB", "/env/q.db")
    assert make(db_path="/data/q.db").resolved_db_path() == "/env/q.db"


def test_write_raw_is_private_and_roundtrips(tmp_path):
    path = tmp_path / "config.yaml"
    write_raw({**BASE, "keywords": ["buy"]}, path, header="# hi\n")
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert load_config(path).keywords == ("buy",)
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def _touch_later(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


def test_watcher_reloads_on_change_and_counts_generations(tmp_path):
    path = tmp_path / "config.yaml"
    write_raw({**BASE, "keywords": ["buy"]}, path)
    watcher = ConfigWatcher(path)
    assert watcher.get().keywords == ("buy",) and watcher.generation == 0
    write_raw({**BASE, "keywords": ["buy", "sell"]}, path)
    _touch_later(path)
    assert watcher.get().keywords == ("buy", "sell") and watcher.generation == 1


def test_watcher_keeps_last_good_config_on_broken_edit(tmp_path):
    path = tmp_path / "config.yaml"
    write_raw({**BASE, "keywords": ["buy"]}, path)
    watcher = ConfigWatcher(path)
    path.write_text("keywords: [unclosed\n  - : :")
    _touch_later(path)
    assert watcher.get().keywords == ("buy",)
    path.write_text(yaml.safe_dump({"api_id": 0}))  # valid YAML, invalid config
    _touch_later(path)
    assert watcher.get().keywords == ("buy",)
    assert watcher.generation == 0


def test_watcher_survives_missing_file_after_start(tmp_path):
    path = tmp_path / "config.yaml"
    write_raw({**BASE, "keywords": ["buy"]}, path)
    watcher = ConfigWatcher(path)
    path.unlink()
    assert watcher.get().keywords == ("buy",)


def test_watcher_refuses_to_start_without_valid_config(tmp_path):
    with pytest.raises(ConfigError):
        ConfigWatcher(tmp_path / "missing.yaml")
