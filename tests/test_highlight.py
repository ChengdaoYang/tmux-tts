"""highlight: the copy-mode selection walker (fake tmux runner)."""

from tmux_tts.highlight import (
    NOT_ON_SCREEN,
    Highlighter,
    build_locate,
    build_select,
)
from tmux_tts.screen import ScreenWord, words_from_lines


def commands(args: list[str]) -> list[list[str]]:
    out: list[list[str]] = []
    cur: list[str] = []
    for arg in args:
        if arg == ";":
            if cur:
                out.append(cur)
                cur = []
        else:
            cur.append(arg)
    if cur:
        out.append(cur)
    return out


def option(command: list[str], flag: str) -> str | None:
    if flag in command:
        index = command.index(flag)
        if index + 1 < len(command):
            return command[index + 1]
    return None


class Fake:
    """Minimal tmux: display-message, capture-pane, copy-mode, send-keys."""

    def __init__(
        self, in_mode=True, history=100, rows=24, locate="0 8 98 10"
    ):
        self.in_mode = in_mode
        self.history = history
        self.rows = rows
        # locate answers: a string, or a list consumed in order (the last one
        # repeats).  The fourth value is the cursor's absolute copy-mode line.
        self.locate = [locate] if isinstance(locate, str) else list(locate)
        assert self.locate, "at least one locate answer is needed"
        self.calls: list[list[str]] = []
        self.lines: dict[int, str] = {}  # absolute capture line -> text

    def __call__(self, args):
        self.calls.append(list(args))
        if any("copy_cursor_x" in str(a) for a in args):
            if len(self.locate) > 1:
                return self.locate.pop(0)
            return self.locate[0]
        cmd = args[0]
        if cmd == "display-message":
            return f"{1 if self.in_mode else 0} {self.history} {self.rows}"
        if cmd == "copy-mode":
            self.in_mode = True
            return ""
        if cmd == "capture-pane":
            start = option(list(args), "-S") or "-"
            end = option(list(args), "-E") or "-"
            lo = 0 if start == "-" else int(start) + self.history
            if end == "-":
                hi = max(self.lines) if self.lines else self.history + self.rows - 1
            else:
                hi = int(end) + self.history
            lo = max(0, lo)
            return "".join(
                self.lines.get(i, "") + "\n" for i in range(lo, hi + 1)
            )
        return ""

    def sends(self) -> list[list[str]]:
        return [c for c in self.calls if c and c[0] == "send-keys"]

    def selects(self) -> list[list[str]]:
        return [
            c
            for c in self.sends()
            if "begin-selection" in c and "start-of-line" not in c
        ]

    def has(self, name: str) -> bool:
        return any(name in c for c in self.sends())

    def cancel_calls(self) -> int:
        return sum(1 for c in self.sends() if "cancel" in c)


def screen_words(*lines: str, first: int = 10) -> list[ScreenWord]:
    return words_from_lines(list(lines), first=first)


def test_build_locate_ends_with_the_cursor_query():
    word = ScreenWord(line=50, col=5, chars=4, cell=5, last_cell=8, cells=4, key="word")
    cmds = commands(build_locate(word, hsize=100, rows=24, pane="%1"))
    assert cmds[0][-1] == "clear-selection"
    goto = [c for c in cmds if "goto-line" in c][0]
    assert goto[-1] == str(100 - 50 + 8)
    down = [c for c in cmds if "cursor-down" in c][0]
    assert option(down, "-N") == "8"
    assert cmds[-4][-1] == "start-of-line"
    assert cmds[-3][-1] == "begin-selection"
    query = cmds[-2]
    assert query[0] == "display-message"
    assert query[1] == "-p"
    assert option(query, "-t") == "%1"
    assert query[-1] == (
        "#{copy_cursor_x} #{copy_cursor_y} "
        "#{scroll_position} #{selection_start_y}"
    )
    assert cmds[-1][-1] == "clear-selection"
    assert option(cmds[-1], "-t") == "%1"
    assert not any("cursor-right" in c for c in cmds)


def test_build_locate_skips_cursor_down_on_row_zero():
    word = ScreenWord(line=0, col=0, chars=3, cell=0, last_cell=2, cells=3, key="top")
    cmds = commands(build_locate(word, hsize=100, rows=24, pane="%1"))
    assert [c for c in cmds if "goto-line" in c][0][-1] == "100"
    assert not any("cursor-down" in c for c in cmds)
    assert cmds[-4][-1] == "start-of-line"


def test_build_locate_clamps_at_the_edges_of_history():
    old = ScreenWord(line=5, col=0, chars=3, cell=0, last_cell=2, cells=3, key="old")
    cmds = commands(build_locate(old, hsize=100, rows=24, pane="%1"))
    assert [c for c in cmds if "goto-line" in c][0][-1] == "100"
    assert option([c for c in cmds if "cursor-down" in c][0], "-N") == "5"

    new = ScreenWord(line=110, col=0, chars=3, cell=0, last_cell=2, cells=3, key="new")
    cmds = commands(build_locate(new, hsize=100, rows=24, pane="%1"))
    assert [c for c in cmds if "goto-line" in c][0][-1] == "0"
    assert option([c for c in cmds if "cursor-down" in c][0], "-N") == "10"


def test_build_select_moves_down_then_right_and_selects():
    word = ScreenWord(line=50, col=5, chars=4, cell=5, last_cell=8, cells=4, key="word")
    cmds = commands(build_select(word, 2, pane="%1"))
    assert cmds[0][-1] == "cursor-down"
    assert option(cmds[0], "-N") == "2"
    assert cmds[1][-1] == "cursor-right"
    assert option(cmds[1], "-N") == "5"
    assert cmds[2][-1] == "begin-selection"
    assert cmds[3][-1] == "cursor-right"
    assert option(cmds[3], "-N") == "3"


def test_build_select_omits_zero_counts():
    word = ScreenWord(line=10, col=0, chars=1, cell=0, last_cell=0, cells=1, key="x")
    cmds = commands(build_select(word, 0, pane="%1"))
    assert [c[-1] for c in cmds] == ["begin-selection"]
    assert all(option(c, "-N") not in ("0", "-1") for c in cmds)


def test_show_word_locates_then_selects_a_wrapped_row():
    fake = Fake(in_mode=True, history=100, rows=24, locate="0 8 90 18")
    hl = Highlighter(run=fake, message=False)
    words = screen_words("alpha beta gamma", first=20)
    mapping = {(0, j): w for j, w in enumerate(words)}
    hl.bind(1, "%1", mapping, [["alpha", "beta", "gamma"]], start=20, end=20)
    hl.process_once()
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 2})
    hl.process_once()

    locates = [c for c in fake.sends() if "start-of-line" in c]
    selects = fake.selects()
    assert len(locates) == 1
    assert len(selects) == 1
    cmds = commands(selects[0])
    assert cmds[0][-1] == "cursor-down"
    assert option(cmds[0], "-N") == "2"  # 20 - 18
    assert option(cmds[1], "-N") == "11"
    assert cmds[2][-1] == "begin-selection"
    assert option(cmds[3], "-N") == "4"


def test_show_word_skips_when_locate_is_not_at_column_zero():
    fake = Fake(in_mode=True, locate="3 8 90 18")
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl)
    hl.process_once()
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.process_once()
    assert not fake.selects()
    assert hl._bind is not None and not hl._bind.disabled


def test_show_word_skips_when_k_is_outside_the_pane():
    for line in (17, 42):
        fake = Fake(in_mode=True, locate="0 8 90 18")
        hl = Highlighter(run=fake, message=False)
        words = screen_words("alpha beta gamma", first=line)
        mapping = {(0, j): w for j, w in enumerate(words)}
        hl.bind(1, "%1", mapping, [["alpha", "beta", "gamma"]], start=line, end=line)
        hl.process_once()
        hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
        hl.process_once()
        assert not fake.selects(), line
        assert hl._bind is not None and not hl._bind.disabled, line


def _bind_words(hl: Highlighter, doc=1, pane="%1", *, enter_mode=True, words=None):
    words = words if words is not None else screen_words("alpha beta gamma")
    mapping = {(0, j): w for j, w in enumerate(words)}
    hl.bind(
        doc,
        pane,
        mapping,
        [["alpha", "beta", "gamma"]],
        enter_mode=enter_mode,
        start=10,
        end=10,
    )
    return mapping


def test_coalesces_to_the_latest_word():
    fake = Fake(in_mode=True)
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl)
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 1})
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 2})
    hl.process_once()
    moves = fake.selects()
    assert len(moves) == 1
    cmds = commands(moves[0])
    rights = [option(c, "-N") for c in cmds if c and c[-1] == "cursor-right"]
    assert "11" in rights  # column of the third word (gamma)
    assert "4" in rights  # its three remaining characters


def test_user_leaving_copy_mode_stops_the_highlight():
    fake = Fake(in_mode=False)
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl, enter_mode=False)
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.process_once()
    assert not fake.selects()
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 1})
    hl.process_once()
    assert not fake.selects()
    assert not any(c[0] == "copy-mode" for c in fake.calls)


def test_reply_enters_copy_mode_itself():
    fake = Fake(in_mode=False)
    fake.lines[10] = "alpha beta gamma"
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl, enter_mode=True)
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 1})
    hl.process_once()
    assert any(c[0] == "copy-mode" for c in fake.calls)
    assert fake.selects()


def test_finish_cancels_only_when_the_pane_is_in_copy_mode():
    fake = Fake(in_mode=True)
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl)
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.process_once()
    hl.feed({"event": "done", "doc": 1})
    hl.process_once()
    assert fake.cancel_calls() == 1

    left = Fake(in_mode=True)
    hl2 = Highlighter(run=left, message=False)
    _bind_words(hl2)
    hl2.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl2.process_once()
    left.in_mode = False  # the user pressed q
    hl2.feed({"event": "done", "doc": 1})
    hl2.process_once()
    assert left.cancel_calls() == 0


def test_new_selection_bind_keeps_the_existing_copy_mode():
    fake = Fake(in_mode=True)
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl, doc=1)
    hl.process_once()
    before = fake.cancel_calls()
    # a new `s` in the same pane arrives while the old document is playing
    _bind_words(hl, doc=2, enter_mode=False)
    hl.process_once()
    assert fake.cancel_calls() == before
    assert "copy-mode" not in [c[0] for c in fake.calls]


def test_low_coverage_bind_shows_the_message():
    fake = Fake(in_mode=True)
    hl = Highlighter(run=fake, message=True)
    hl.bind(3, "%1", {}, [["hello", "world"]])
    hl.process_once()
    assert any(
        c[0] == "display-message" and NOT_ON_SCREEN in c[-1] for c in fake.calls
    )


def test_entry_validates_and_shifts_mappings_at_copy_mode_entry():
    fake = Fake(in_mode=False)
    fake.lines[10] = "moved away"
    # the live pane moved 20 lines down the history before entry
    fake.lines[30] = "alpha beta gamma"
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl, enter_mode=True)
    hl.process_once()
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.process_once()
    bound = hl._bind
    assert bound is not None
    assert any(c[0] == "copy-mode" for c in fake.calls)
    assert bound.words[(0, 0)].line == 30
    assert bound.words[(0, 1)].line == 30
    assert bound.words[(0, 1)].key == "beta"
    assert bound.start == 30 and bound.end == 30
    assert bound.entered is True and bound.validate is False
    selects = fake.selects()
    assert len(selects) == 1
    # the select uses k = word.line - located line = 30 - 10
    assert option(commands(selects[0])[0], "-N") == "20"


def test_entry_disables_when_nothing_matches():
    fake = Fake(in_mode=False)
    fake.lines[10] = "moved away"
    fake.lines[30] = "unrelated text here"
    hl = Highlighter(run=fake, message=True)
    _bind_words(hl, enter_mode=True)
    hl.process_once()
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.process_once()
    bound = hl._bind
    assert bound is not None and bound.disabled is True
    assert not fake.selects()
    assert any(
        c[0] == "display-message" and NOT_ON_SCREEN in c[-1] for c in fake.calls
    )


def test_sentence_events_never_touch_the_map():
    fake = Fake(in_mode=True)
    hl = Highlighter(run=fake, message=False)
    _bind_words(hl, enter_mode=False)
    hl.process_once()
    bound = hl._bind
    assert bound is not None
    before = dict(bound.words)
    before_start = bound.start
    fake.lines[10] = "moved away"
    fake.lines[30] = "alpha beta gamma"
    for i in (0, 1):
        hl.feed(
            {
                "event": "sentence",
                "doc": 1,
                "i": i,
                "tokens": ["alpha", "beta", "gamma"],
            }
        )
    hl.process_once()
    assert not any(c and c[0] == "capture-pane" for c in fake.calls)
    assert bound.words == before
    assert bound.start == before_start


def test_show_word_relocates_when_copy_mode_history_differs():
    # the pane says history=100, but copy mode's frozen screen has 101
    # (it pushed a row when the pane was resized)
    fake = Fake(
        in_mode=True,
        history=100,
        rows=24,
        locate=["0 8 98 11", "0 8 99 10", "0 8 99 10"],
    )
    hl = Highlighter(run=fake, message=False)
    words = screen_words("alpha beta gamma", first=20)
    mapping = {(0, j): w for j, w in enumerate(words)}
    hl.bind(1, "%1", mapping, [["alpha", "beta", "gamma"]], start=20, end=20)
    hl.process_once()
    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 0})
    hl.process_once()

    locates = [c for c in fake.sends() if "start-of-line" in c]
    selects = fake.selects()
    assert len(locates) == 2
    assert len(selects) == 1
    first = [c for c in commands(locates[0]) if "goto-line" in c][0]
    second = [c for c in commands(locates[1]) if "goto-line" in c][0]
    assert int(second[-1]) == int(first[-1]) + 1  # 89 vs 88
    assert hl._bind is not None
    assert hl._bind.copy_history == 101
    # the select uses k = word.line - line from the second answer
    assert option(commands(selects[0])[0], "-N") == "10"

    hl.feed({"event": "word", "doc": 1, "i": 0, "j": 1})
    hl.process_once()
    locates = [c for c in fake.sends() if "start-of-line" in c]
    assert len(locates) == 3, "the second word needs only one locate"
    third = [c for c in commands(locates[2]) if "goto-line" in c][0]
    assert third[-1] == "89"  # based on the cached copy-mode history 101
