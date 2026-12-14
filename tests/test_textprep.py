"""textprep: TUI/markdown -> speakable text."""

from tmux_tts.textprep import clean, split_sentences


def test_plain_text_unchanged():
    assert clean("Hello  world.") == "Hello world."


def test_markdown_emphasis_headers_and_backticks_stripped():
    text = "# Title\n\nThis is **bold**, *italic* and `code`.\n\n## Second"
    out = clean(text)
    assert out == "Title. This is bold, italic and code. Second."
    assert "**" not in out and "`" not in out and "#" not in out


def test_fenced_code_becomes_cue():
    out = clean("Before.\n\n```python\nprint('hi')\n```\n\nAfter.", skip_code=True)
    assert out == "Before. code block skipped. After."


def test_indented_code_becomes_cue():
    out = clean("Text.\n\n    x = 1\n    y = 2\n\nDone.", skip_code=True)
    assert out == "Text. code block skipped. Done."


def test_fenced_code_is_read_line_by_line_by_default():
    out = clean("Before.\n\n```python\nx = 1\nprint('hi')\n```\n\nAfter.")
    assert out == "Before. x = 1. print('hi'). After."


def test_indented_code_is_read_line_by_line_by_default():
    out = clean("Text.\n\n    x = 1\n    y = 2\n\nDone.")
    assert out == "Text. x = 1. y = 2. Done."


def test_blank_lines_inside_code_are_dropped():
    out = clean("```\na = 1\n\n\nb = 2\n```")
    assert out == "a = 1. b = 2."


def test_code_line_punctuation_is_not_doubled():
    out = clean("```\nDone.\nReally!\nWhy?\nplain\n```")
    assert out == "Done. Really! Why? plain."


def test_url_in_code_becomes_link():
    out = clean("```\nsee https://example.com/x now\n```")
    assert "http" not in out
    assert out == "see link now."


def test_split_sentences_on_code_gives_one_per_line():
    out = clean("```python\nx = 1\nprint('hi')\n```")
    assert split_sentences(out) == ["x = 1.", "print('hi')."]


def test_table_becomes_cue():
    text = "Intro.\n\n| name | value |\n|------|-------|\n| a    | 1     |\n\nOutro."
    assert clean(text) == "Intro. table skipped. Outro."


def test_box_drawing_and_tui_glyphs_removed():
    text = "┌──────────┐\n│ hello    │\n└──────────┘\n• bullet one\n• bullet two"
    out = clean(text)
    assert "─" not in out and "│" not in out and "┌" not in out
    assert "•" not in out
    assert out == "hello bullet one bullet two"


def test_ansi_and_control_characters_dropped():
    out = clean("\x1b[31mred\x1b[0m text\x07 with\x00 nul")
    assert out == "red text with nul"


def test_hard_wrapped_lines_joined():
    text = (
        "This paragraph was wrapped by the terminal at about eighty columns and\n"
        "it continues on the next line, which is still the same sentence. A new\n"
        "one starts here."
    )
    out = clean(text)
    assert "\n" not in out
    assert out.startswith("This paragraph was wrapped")
    assert "columns and it continues" in out


def test_list_items_are_not_merged_into_one_line():
    out = clean("- first item\n- second item")
    assert out == "first item. second item."


def test_urls_become_link():
    out = clean("See https://example.com/some/page?x=1 and www.example.org for more.")
    assert "http" not in out
    assert out == "See link and link for more."


def test_empty_input():
    assert clean("") == ""
    assert clean("   \n\t\n") == ""


def test_split_sentences():
    sents = split_sentences("One. Two! Three? Four")
    assert sents == ["One.", "Two!", "Three?", "Four"]


def test_split_sentences_handles_abbreviations_and_empty():
    assert split_sentences("") == []
    sents = split_sentences("Hello world. This is fine.")
    assert sents == ["Hello world.", "This is fine."]


def test_heading_ends_with_sentence_break():
    assert split_sentences(clean("## Result\nThe daemon is ready.")) == [
        "Result.",
        "The daemon is ready.",
    ]
