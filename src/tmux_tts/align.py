"""Align spoken sentence tokens to the words on screen.

The spoken text comes from cleaned markdown; the screen text is what the user
sees (markdown source, wrapped lines, a status line, ...).  A
:class:`difflib.SequenceMatcher` over normalized word keys finds the matching
runs; unmatched tokens simply get no highlight.  Stdlib only.
"""

from __future__ import annotations

from difflib import SequenceMatcher

from .screen import ScreenWord

__all__ = ["token_key", "align", "coverage", "MIN_COVERAGE"]

# Below this share of matched tokens the text is treated as "not on screen"
# (for example the reply has scrolled out of the pane's history).
MIN_COVERAGE = 0.40


def token_key(token: str) -> str:
    return "".join(ch for ch in token.lower() if ch.isalnum())


def _token_pairs(sentence_tokens: list[list[str]]) -> list[tuple[str, tuple[int, int]]]:
    pairs: list[tuple[str, tuple[int, int]]] = []
    for i, tokens in enumerate(sentence_tokens):
        for j, token in enumerate(tokens):
            key = token_key(token)
            if key:
                pairs.append((key, (i, j)))
    return pairs


def align(
    sentence_tokens: list[list[str]],
    screen: list[ScreenWord],
) -> dict[tuple[int, int], ScreenWord]:
    """Map ``(sentence, word)`` to the matching screen word, where possible."""
    tokens = _token_pairs(sentence_tokens)
    words = [w for w in screen if w.key]
    if not tokens or not words:
        return {}
    matcher = SequenceMatcher(
        None,
        [key for key, _ in tokens],
        [w.key for w in words],
        autojunk=False,
    )
    out: dict[tuple[int, int], ScreenWord] = {}
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            token_id = tokens[block.a + offset][1]
            out[token_id] = words[block.b + offset]
    return out


def coverage(
    sentence_tokens: list[list[str]],
    mapping: dict[tuple[int, int], ScreenWord],
) -> float:
    """Share of speakable tokens that found a screen word."""
    total = len(_token_pairs(sentence_tokens))
    if not total:
        return 0.0
    return len(mapping) / total
