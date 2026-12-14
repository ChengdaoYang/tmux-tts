# tmux-tts

Kokoro-82M text-to-speech for tmux: highlight text in a pane and press `s`, or
press `prefix R` in a Claude Code / pi pane, and hear it in `af_heart` while the
word being spoken is highlighted **in place, on the original text in the same
pane**. There is no separate reader pane: the highlight follows the audio on
the selected text, and on the agent's reply as it appears on screen.

Built for Windows Terminal → WSL → tmux, CPU only, started with tmux.

## Requirements

- tmux 3.2+ (developed against 3.2a), `mode-keys vi`, mouse enabled (the plugin
  sets `mouse on` via the two lines below).
- WSLg PulseAudio (`PULSE_SERVER=unix:/mnt/wslg/PulseServer`) — playback goes
  through [SoundCard](https://pypi.org/project/SoundCard/) → `libpulse`.
  No PortAudio, no `apt install`.
- [uv](https://docs.astral.sh/uv/) for the Python environment (3.12).

## Install

```bash
cd ~/program/dev/tmux-tts
uv sync                     # creates .venv (torch CPU, kokoro, soundcard, spaCy)
./bin/tmux-tts status       # sanity check: "daemon not running"
```

Append to `~/.tmux.conf`:

```tmux
# tmux-tts: Kokoro text-to-speech (~/program/dev/tmux-tts)
set -g mouse on
run-shell ~/program/dev/tmux-tts/tmux-tts.tmux
```

Then `tmux source-file ~/.tmux.conf`. The plugin starts the daemon
(`bin/tmux-tts daemon --ensure`) and keeps it warm; the first load of Kokoro
takes ~17 s (about 1.3 GiB RSS) and is logged to
`$XDG_RUNTIME_DIR/tmux-tts/daemon.log`.

`tmux-tts.tmux` must be executable (`chmod +x`): tmux's `run-shell` executes it.

Sourcing the plugin also cleans up a v1 install: the sticky `tts` key table,
`prefix T` (only when it is still `switch-client -T tts`), the reader-pane
options and the `TTS` status badge are removed.

## Keys

Controls are a single prefix plus a letter — no sticky mode. The letters are
free in the default tmux tables and unbound in Windows Terminal.

| Where | Key | Action |
|---|---|---|
| copy mode (vi and emacs) | `s` | speak the selection, highlight in place, stay in copy mode |
| copy mode | mouse drag end | copy selection, keep the highlight |
| copy mode | right click | menu: **Speak selection** / Copy selection / Cancel |
| prefix | `a` | play / pause; after the end, replay from the start |
| prefix | `b` | back one sentence (repeatable: 500 ms) |
| prefix | `g` | forward one sentence (repeatable) |
| prefix | `u` | speed up +0.1× (repeatable; `u u u` = +0.3×) |
| prefix | `v` | slow down −0.1× (repeatable) |
| prefix | `e` | stop speech and clear the highlight (`prefix X` is an alias) |
| prefix | `R` | read the pane's final Claude Code / pi reply |
| prefix | `y` | read / skip code blocks (applies from the next reading) |

`-r` repeats the action when the key is pressed again within `repeat-time`
(500 ms). Note the usual tmux caveat: the *same* letter typed within 500 ms
after `prefix b`/`g`/`u`/`v` repeats it.

### Options

| Option | Default | Meaning |
|---|---|---|
| `@tts-voice` | `af_heart` | Kokoro voice |
| `@tts-speed` | `1.0` | initial speaking rate |
| `@tts-key-speak` | `s` | copy-mode speak key |
| `@tts-key-toggle` | `a` | prefix: play / pause |
| `@tts-key-back` | `b` | prefix: previous sentence |
| `@tts-key-forward` | `g` | prefix: next sentence |
| `@tts-key-faster` | `u` | prefix: speed up |
| `@tts-key-slower` | `v` | prefix: slow down |
| `@tts-key-stop` | `e` | prefix: stop and clear |
| `@tts-key-reply` | `R` | prefix: read the agent reply |
| `@tts-key-code` | `y` | prefix: read / skip code blocks |
| `@tts-skip-code` | `off` | `on` skips code blocks (applies from the next reading) |

Set them with `tmux set -g @tts-voice af_bella` **before** sourcing the plugin
(or re-source afterwards). To make skipping code blocks your default, put
`set -g @tts-skip-code on` in `~/.tmux.conf`; `prefix y` toggles it on the
live server.

### IME note

The controls are letters after the prefix. With a Chinese IME (for example
Microsoft Pinyin) the letter goes into IME
composition instead of tmux. Switch the terminal IME to English mode first
(`Shift`); this is the same requirement as the default `prefix h/j/k/l`.

## In-place highlight

tmux 3.2a cannot style arbitrary pane text; the only reachable highlight is the
copy-mode selection. The daemon therefore keeps the pane in copy mode and moves
a one-word selection from word to word as the audio plays.

- **Selection (`s`)**: the plugin uses
  `send-keys -X copy-pipe-no-clear`, so the pane stays in copy mode. The CLI
  reads `#{selection_start_x} #{selection_start_y} #{selection_end_x}`
  `#{selection_end_y}`, captures the pane with coordinates, and sends the
  selected words as a `highlight` payload with `speak`. (tmux 3.2a has no
  `pipe-no-clear`; `copy-pipe-no-clear` is the equivalent and also fills the
  paste buffer.)
- **Reply (`prefix R`)**: the CLI takes the last 1000 lines of the pane, and
  the daemon enters copy mode itself when the first word starts.
- **Alignment**: the daemon aligns the sentence's whitespace tokens to the
  screen words with `difflib.SequenceMatcher` over lowercase alphanumerics.
  Wrapped lines, markdown source, and CJK all work. If under 40% of the tokens
  match (for example the reply has scrolled out of history) the highlight is
  disabled with `tts: text not on screen — reading without highlight`.
- **Movement**: two chained tmux calls per word. The first scrolls the target
  line to about a third of the pane (`goto-line` + `top-line` +
  `cursor-down`), runs `start-of-line` and prints its position: on tmux 3.2a
  `cursor-down` keeps a stale column when the top row is blank. The daemon then
  moves down the wrapped rows to the target, moves right by the word's column
  (`cursor-right`, character-based so wide CJK characters work), and selects
  the word (`begin-selection` + `cursor-right`). Updates are coalesced to the
  latest word, so a slow call never lags behind the audio.
- **Drift**: if new output trims the history while reading, the absolute line
  numbers shift. At every sentence start the daemon re-checks the first mapped
  word and shifts all mappings, re-aligns the remaining tokens, or disables the
  highlight if the text is gone.
- **Ending**: on done, stop, or a new `speak`, the selection is cleared and
  `send -X cancel` leaves copy mode if the pane is still in it. Pause leaves the
  highlight on the current word.
- **Trade-off**: while reading with a highlight, the pane is in copy mode, so
  typing goes to copy-mode key bindings until reading ends. Pressing `q` leaves
  copy mode; speech continues and the highlight does not come back.

## Status line

While a document is playing or paused, the speaking pane's session gets a
second status line. Line 0 is the hint, line 1 is the session's normal status
line, unchanged:

```
[TTS 1.2x 3/12] a:pause  b:back  g:next  u:faster  v:slower  e:stop  y:skip code
```

The bracket is drawn in reverse video, the keys in the normal style. It reads
`[TTS paused 1.2x 3/12]` with `a:play` while paused, and `[TTS loading]`
until Kokoro has finished loading. The last item is `y:skip code` when code
blocks will be read and `y:read code` when they will be skipped (each label is
the action the key performs). The letters are read from the
`@tts-key-*` options when the line is drawn, so remapped keys show correctly.

The line disappears one second after the document ends or you press
`prefix e`; a new document within that second keeps it. Only the speaking
pane's session is touched: other sessions keep their single line. While the
line is up, the panes in that session are one row shorter (tmux has to make
room), and they grow back when it goes; programs in them get SIGWINCH and may
redraw. The highlight survives the resize and re-finds the words.

Restyle the line with the global option `@tts-hint-format`. The daemon owns
the global options `@tts-status`, `@tts-paused` and `@tts-owner`, and the
session option `@tts-hint`; do not set them by hand. The text is ASCII only:
tmux 3.2a and Windows Terminal disagree on the width of some symbols. If the
session already sets its own `status` or `status-format`, the hint is not
shown there.

The old version of the plugin put the hint at the left end of
`status-right`; sourcing this version removes that fragment and resets
`status-right-length` to the default.

## How it works

```
tmux key ──► bin/tmux-tts (bash) ──► tmux_tts.cli (stdlib + markdown-it only)
                                        │  unix socket, JSON lines
                                        ▼
                             tmux_tts.daemon (asyncio)
                               ├─ Player: synthesis worker + playback thread
                               ├─ Highlighter: copy-mode selection walker
                               ├─ StatusBar: second status line (per session)
                               ├─ engine.KokoroEngine (KPipeline, CPU, af_heart)
                               └─ engine.SoundcardSink (24 kHz mono, 50 ms blocks)
                                        │  events: doc, sentence, word, state, done, closed
                                        ▼
                             in-place highlight in the same pane (copy mode)
```

- Sentences are split with spaCy's rule-based sentencizer (already a Kokoro
  dependency through misaki), and each sentence is synthesized on demand with a
  two-sentence look-ahead while the current one plays.
- Word highlighting uses Kokoro's per-token `start_ts`/`end_ts`; if an engine
  returns no timestamps the sentence duration is spread over the words in
  proportion to their length.
- Playback writes 50 ms blocks and checks the pause/skip/stop flags between
  blocks, so pause and stop are near-instant; a speed change discards the
  look-ahead and restarts the current sentence at the new rate.
- `prefix a` after the end replays the document from sentence 0 (the highlight
  re-enters copy mode).
- The CLI path never imports torch/kokoro/soundcard (`status` takes ~0.1 s).
- The daemon exits by itself when its tmux server is gone (checked every 60 s).

### Markdown / terminal cleanup

`textprep.clean()` removes ANSI escapes, box-drawing/block glyphs, braille
spinners and TUI bullets, joins lines hard-wrapped by a terminal, then parses
the text with markdown-it-py: inline text is spoken, fenced and indented code
are read line by line by default (each non-blank line becomes one sentence,
with a full stop added unless it ends in `.`, `!` or `?`), with
`@tts-skip-code on` they become "code block skipped.", tables become "table
skipped.", and bare URLs become "link".

### AI replies

`replies.latest_reply(pane_id)`:

- **Claude Code** — `~/.claude/sessions/*.json` whose `tmux` field ends with
  `.<pane_id>` and whose pid is alive and inside the pane's process tree, then
  the last `type == "assistant"` transcript entry with a `text` block
  (`~/.claude/projects/*/<sessionId>.jsonl`).
- **pi** — the session file the pane recorded in the `@pi_session` option when
  it exists; otherwise a process in the pane whose cmdline is `pi`, its
  `/proc/<pid>/cwd`, and the newest
  `~/.pi/agent/sessions/--<cwd '/'→'-'>--/*.jsonl`. Either way the last
  assistant `text` block.
- Anything else: `tts: no Claude Code/pi session here — select text in copy mode (prefix [)`.

The reply is spoken from the transcript (markdown cleaned); the on-screen
highlight is aligned to what is visible. A long reply that has scrolled past
the pane's history reads with the "reading without highlight" message.

## Troubleshooting

- `tmux-tts: daemon not running` — `./bin/tmux-tts daemon --ensure`, then read
  `$XDG_RUNTIME_DIR/tmux-tts/daemon.log`.
- No audio — check `PULSE_SERVER` (WSLg) and `python -c "import soundcard as sc;
  print(sc.all_speakers())"` inside `.venv`. Synthesis still works without a
  sink (it falls back to a silent one).
- No highlight — the pane must be in copy mode when `s` is pressed. For
  `prefix R`, the daemon enters copy mode by itself; the word has to be visible
  in the last 1000 lines.
- No `s` binding — `tmux list-keys -T copy-mode-vi | grep speak`; re-source the
  plugin after editing `~/.tmux.conf`.
- spaCy tries to download `en_core_web_sm` at runtime — it is declared as a
  pinned wheel in `pyproject.toml`; re-run `uv sync`.
- After updating the code, restart the daemon (kill the pid in
  `$XDG_RUNTIME_DIR/tmux-tts/daemon.pid`); sourcing the plugin only ensures it
  is running.

## Development

```bash
uv run pytest              # 100 tests, ~18 s (includes real isolated tmux servers)
bash -n tmux-tts.tmux bin/tmux-tts
time bin/tmux-tts status   # < 0.3 s, no torch import
```

Layout:

```
tmux-tts.tmux      plugin entry (options, key bindings, v1 cleanup, daemon ensure)
bin/tmux-tts       shim -> .venv/bin/python -m tmux_tts.cli
src/tmux_tts/
  cli.py           speak | reply --pane ID | ctl <action> | daemon | status
  textprep.py      TUI/markdown -> speakable text, sentence splitting
  replies.py       latest Claude Code / pi reply for a pane
  screen.py        pane text -> positioned screen words, selection geometry
  align.py         spoken tokens -> screen words (SequenceMatcher)
  highlight.py     copy-mode selection walker (worker thread, drift, finish)
  statusbar.py     second status line (worker thread, linger, ownership)
  protocol.py      socket path + JSON-lines helpers
  daemon.py        asyncio server, playback state machine, Engine/Sink seams
  engine.py        KokoroEngine + SoundcardSink (daemon only)
tests/             pytest (textprep, replies, screen, align, highlight,
                   statusbar (unit + real tmux), plugin migration,
                   daemon with FakeEngine, copy-mode integration)
```

Measured on this machine (WSL, CPU): warm Kokoro load ~17 s, ~1.25 GiB RSS,
first sentence of a document ~1.4 s, real-time factor ≈0.6 for synthesis.
