"""screen: cell widths, positioned words, selection geometry."""

from tmux_tts.screen import (
    Selection,
    capture_words,
    char_width,
    filter_selection,
    same_words,
    selection_bounds,
    words_from_lines,
)


def test_char_width():
    assert char_width("a") == 1
    assert char_width("你") == 2
    assert char_width("あ") == 2
    assert char_width("\u0301") == 0  # combining acute
    assert char_width("\u200b") == 0  # zero width space


def test_words_from_lines_ascii():
    words = words_from_lines(["hello, world!"], first=7)
    assert [(w.line, w.col, w.chars, w.cell, w.last_cell, w.cells) for w in words] == [
        (7, 0, 6, 0, 5, 6),
        (7, 7, 6, 7, 12, 6),
    ]
    assert [w.key for w in words] == ["hello", "world"]


def test_words_from_lines_cjk_offsets():
    words = words_from_lines(["CJK 你好世界 结束"])
    assert [(w.col, w.chars, w.cell, w.last_cell, w.cells) for w in words] == [
        (0, 3, 0, 2, 3),
        (4, 4, 4, 10, 8),
        (9, 2, 13, 15, 4),
    ]
    assert [w.key for w in words] == ["cjk", "你好世界", "结束"]


def test_words_from_lines_ignores_blank_and_space_only():
    assert [w.key for w in words_from_lines(["", "   ", "one"])] == ["one"]


def test_selection_contains_columns():
    sel = Selection(line0=10, cell0=5, line1=12, cell1=9)
    before = words_from_lines(["xx hello"], first=10)[-1]  # cells 3..7
    assert not sel.contains(before)  # starts before cell 5
    inside = words_from_lines(["xxxxx hi"], first=10)[-1]  # cells 6..7
    assert sel.contains(inside)
    last = words_from_lines(["xxxxxx bye"], first=12)[-1]  # last line, cells 7..9
    assert sel.contains(last)
    outside = words_from_lines(["xxxxxxx bye"], first=12)[-1]  # ends after cell 9
    assert not sel.contains(outside)


def test_filter_selection_keeps_line_and_cell_range():
    words = words_from_lines(["alpha beta gamma"], first=3)
    sel = Selection(line0=3, cell0=6, line1=3, cell1=9)
    assert [w.key for w in filter_selection(words, sel)] == ["beta"]
    assert filter_selection(words, None) == words


class Fake:
    def __init__(self, info="0 100 24", captured=""):
        self.info = info
        self.captured = captured
        self.calls: list[list[str]] = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args and args[0] == "display-message":
            fmt = args[-1]
            if "selection_start_x" in fmt:
                return "1 1 10 4 3 4"
            return self.info
        if args and args[0] == "capture-pane":
            return self.captured
        return ""


def test_selection_bounds_normalizes_reversed_selection():
    sel = selection_bounds("%1", run=Fake())
    assert sel == Selection(line0=4, cell0=3, line1=4, cell1=10)


def test_selection_bounds_none_without_selection():
    class NoSel(Fake):
        def __call__(self, args):
            self.calls.append(list(args))
            return "1 0 0 0 0 0"

    assert selection_bounds("%1", run=NoSel()) is None


def test_capture_words_negative_start_maps_to_absolute_lines():
    fake = Fake(info="0 100 24", captured="one two\nthree\n")
    words = capture_words("%1", start=-5, run=fake)
    assert {w.line for w in words} == {119, 120}
    # absolute line 119 is 19 lines below the visible top (history 100)
    capture = [c for c in fake.calls if c[0] == "capture-pane"][0]
    assert capture[capture.index("-S") + 1] == "19"
    assert capture[capture.index("-E") + 1] == "-"


def test_same_words_matches_the_live_words():
    words = words_from_lines(["alpha5 beta5 gamma5"])
    assert same_words(words, "alpha5 beta5 gamma5") is True


def test_same_words_allows_partial_edge_words():
    lines = ["alpha5 beta5 gamma5"]
    live = filter_selection(
        words_from_lines(lines),
        Selection(line0=0, cell0=0, line1=0, cell1=100),
    )
    live = [w for w in live if w.key == "beta5"]
    assert same_words(live, "pha5 beta5 gamma") is True


def test_same_words_joins_a_word_split_by_a_wrap():
    words = words_from_lines(["wor", "d12"])
    assert [w.key for w in words] == ["wor", "d12"]
    assert same_words(words, "wor\nd12") is True


def test_same_words_matches_cjk():
    words = words_from_lines(["CJK 你好世界 测试文本 结束"])
    assert same_words(words, "CJK 你好世界 测试文本 结束") is True


def test_same_words_rejects_different_words():
    live = words_from_lines(["para6 alpha6 beta6"])
    assert same_words(live, "alpha5 beta5") is False


def test_same_words_rejects_empty_words():
    assert same_words([], "alpha5") is False
