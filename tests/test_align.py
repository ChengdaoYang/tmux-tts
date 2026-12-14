"""align: spoken tokens vs the words rendered on screen."""

from tmux_tts.align import MIN_COVERAGE, align, coverage, token_key
from tmux_tts.screen import words_from_lines


def keys(mapping: dict, tokens: list[str]) -> list[str | None]:
    out = []
    for j, token in enumerate(tokens):
        word = mapping.get((0, j))
        out.append(word.key if word else None)
    return out


def test_token_key_strips_punctuation_and_lowercases():
    assert token_key("Hello,") == "hello"
    assert token_key("(world!)") == "world"
    assert token_key("**bold**") == "bold"
    assert token_key("—") == ""


def test_align_wrapped_selection_text():
    # the terminal wrapped the line; each physical word keeps its position
    screen = words_from_lines(
        ["alpha beta gamma", "delta epsilon"], first=40
    )
    tokens = [["alpha", "beta", "gamma", "delta", "epsilon"]]
    mapping = align(tokens, screen)
    assert keys(mapping, tokens[0]) == ["alpha", "beta", "gamma", "delta", "epsilon"]
    assert mapping[(0, 0)].line == 40
    assert mapping[(0, 3)].line == 41
    assert mapping[(0, 3)].col == 0


def test_align_markdown_reply_skips_unmatched_cue():
    # what the user reads on screen (markdown source, backticks) ...
    screen = words_from_lines(
        [
            "## Notes",
            "",
            "Run **pytest** first.",
            "```sh",
            "uv run pytest -q",
            "```",
            "Then read the log.",
        ]
    )
    # ... and what is spoken (markdown rendered, code replaced by a cue)
    tokens = [
        "Notes.",
        "Run pytest first.",
        "code block skipped.",
        "Then read the log.",
    ]
    tokens = [sentence.split() for sentence in tokens]
    mapping = align(tokens, screen)
    assert mapping[(0, 0)].key == "notes"
    assert mapping[(1, 0)].key == "run"
    assert mapping[(1, 1)].key == "pytest"
    assert mapping[(1, 2)].key == "first"
    assert (2, 0) not in mapping  # "code block skipped." has no screen words
    assert mapping[(3, 3)].key == "log"
    assert coverage(tokens, mapping) >= MIN_COVERAGE


def test_align_repeated_words_uses_runs():
    screen = words_from_lines(["the cat sat on the mat"])
    tokens = [["the", "cat", "sat", "on", "the", "mat"]]
    mapping = align(tokens, screen)
    assert keys(mapping, tokens[0]) == ["the", "cat", "sat", "on", "the", "mat"]
    assert mapping[(0, 4)].col == screen[4].col


def test_coverage_under_40_percent_is_refused():
    screen = words_from_lines(["completely unrelated output here"])
    tokens = [["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]]
    mapping = align(tokens, screen)
    assert coverage(tokens, mapping) < MIN_COVERAGE
    assert len(mapping) == 0


def test_align_empty_key_tokens_are_ignored():
    screen = words_from_lines(["hello world"])
    tokens = [["hello", "—", "world"]]
    mapping = align(tokens, screen)
    assert set(mapping) == {(0, 0), (0, 2)}
    assert coverage(tokens, mapping) == 1.0


def test_align_no_screen_words():
    assert align([["hello"]], []) == {}
    assert coverage([["hello"]], {}) == 0.0
