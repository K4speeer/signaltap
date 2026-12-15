import pytest

from signaltap.matching import KeywordMatcher


def test_empty_keywords_never_match_everything():
    matcher = KeywordMatcher(["", "   ", "\n"])
    assert len(matcher) == 0
    assert matcher.find("anything at all") == []


def test_word_mode_does_not_match_inside_words():
    matcher = KeywordMatcher(["buy"], "word")
    assert matcher.find("BUY BTC now") == ["buy"]
    assert matcher.find("many buyers here") == []
    assert matcher.find("(buy)") == ["buy"]


def test_substring_mode_matches_inside_words():
    assert KeywordMatcher(["buy"], "substring").find("many buyers") == ["buy"]


def test_case_insensitive_and_returns_configured_keyword():
    assert KeywordMatcher(["Take Profit"]).find("TAKE PROFIT at 70000") == ["Take Profit"]


def test_whitespace_differences_do_not_break_phrases():
    assert KeywordMatcher(["take profit"]).find("take   profit\n70000") == ["take profit"]


def test_symbols_and_unicode_keywords():
    assert KeywordMatcher(["$btc"]).find("Long $BTC 65000") == ["$btc"]
    assert KeywordMatcher(["شراء"]).find("إشارة شراء جديدة") == ["شراء"]


def test_regex_characters_in_keywords_are_literal():
    matcher = KeywordMatcher(["tp1+", "a.b"])
    assert matcher.find("tp1+ hit") == ["tp1+"]
    assert matcher.find("axb") == []


def test_no_text_or_no_keywords():
    assert KeywordMatcher(["buy"]).find("") == []
    assert KeywordMatcher([]).find("buy") == []


def test_invalid_mode_rejected():
    with pytest.raises(ValueError):
        KeywordMatcher(["x"], "fuzzy")
