"""Keyword matching.

The matcher only *flags* a message; it never decides whether a message is
stored (every message of a monitored chat is). An empty keyword can never be
created here, because it would match every message.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

MODES = ("word", "substring")


def squash(text: str) -> str:
    """Collapse every whitespace run (spaces, tabs, newlines) to one space."""
    return " ".join(text.split())


class KeywordMatcher:
    """Case-insensitive keyword matcher.

    mode "word":      the keyword must not touch other letters or digits, so
                      "buy" matches "BUY now" but not "buyers".
    mode "substring": the keyword may appear anywhere, even inside a word.
    """

    def __init__(self, keywords: Iterable[str], mode: str = "word") -> None:
        if mode not in MODES:
            raise ValueError(f"match mode must be one of {MODES}, got {mode!r}")
        self.mode = mode
        self._items: list[tuple[str, re.Pattern[str]]] = []
        for raw in keywords:
            keyword = squash(str(raw))
            if not keyword:  # never build a pattern that matches everything
                continue
            body = re.escape(keyword)
            if mode == "word":
                body = rf"(?<!\w){body}(?!\w)"
            self._items.append((keyword, re.compile(body, re.IGNORECASE)))

    def __len__(self) -> int:
        return len(self._items)

    def find(self, text: str) -> list[str]:
        """Return the keywords found in `text`, in configuration order."""
        if not text or not self._items:
            return []
        flat = squash(text)
        return [keyword for keyword, pattern in self._items if pattern.search(flat)]
