#!/usr/bin/env bash
# tmux-tts — Kokoro text-to-speech for tmux selections and AI replies.
#
# Load with, in ~/.tmux.conf:
#   set -g mouse on
#   run-shell ~/program/dev/tmux-tts/tmux-tts.tmux
#
# The spoken word is highlighted *in place*: the pane stays in copy mode and
# the selection moves from word to word.  Controls are one prefix + letter.
#
# Options (set them before sourcing, or later with `tmux set -g`):
#   @tts-voice        voice name                (af_heart)
#   @tts-speed        speaking rate             (1.0)
#   @tts-key-speak    copy mode: speak selection (s)
#   @tts-key-toggle   prefix: play / pause      (a)
#   @tts-key-back     prefix: back one sentence (b, repeatable)
#   @tts-key-forward  prefix: next sentence     (g, repeatable)
#   @tts-key-faster   prefix: speed +0.1x       (u, repeatable)
#   @tts-key-slower   prefix: speed -0.1x       (v, repeatable)
#   @tts-key-stop     prefix: stop & clear      (e; prefix X is an alias)
#   @tts-key-reply    prefix: read the AI reply (R)
#   @tts-key-code     prefix: read/skip code blocks (y)
#   @tts-skip-code    on = skip code blocks (default off; prefix y toggles;
#                     applies from the next reading)
#   @tts-hint-format  format of the hint line (see below; restyle freely)
#   @tts-status       hint text, daemon-owned global option (do not set)
#   @tts-paused       pause flag, daemon-owned global option (do not set)
#   @tts-owner        owning daemon pid, daemon-owned global option (do not set)
#   @tts-hint         "1" while the line is up, daemon-owned session option
#
# Keys are lowercase letters that are free in the default tables; after the
# prefix, the terminal/IME must be in English mode (same as prefix h/j/k/l).
#
# While a document plays, the speaking pane's session gets a second status
# line: line 0 is the hint (speech state + keys, including the current code
# mode), line 1 is the normal status line, unchanged.  The line lasts 1 s after
# the document ends, so a new document within that second keeps it.  Only that
# session is touched, and while the line is up its panes are one row shorter.

CURRENT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TTS="$CURRENT_DIR/bin/tmux-tts"

get_option() {
    tmux show-options -gqv "$1" 2>/dev/null
}

tmux set-option -go @tts-voice af_heart
tmux set-option -go @tts-speed 1.0
tmux set-option -go @tts-skip-code off

KEY_SPEAK="$(get_option @tts-key-speak)";     KEY_SPEAK="${KEY_SPEAK:-s}"
KEY_TOGGLE="$(get_option @tts-key-toggle)";   KEY_TOGGLE="${KEY_TOGGLE:-a}"
KEY_BACK="$(get_option @tts-key-back)";       KEY_BACK="${KEY_BACK:-b}"
KEY_FORWARD="$(get_option @tts-key-forward)"; KEY_FORWARD="${KEY_FORWARD:-g}"
KEY_FASTER="$(get_option @tts-key-faster)";   KEY_FASTER="${KEY_FASTER:-u}"
KEY_SLOWER="$(get_option @tts-key-slower)";   KEY_SLOWER="${KEY_SLOWER:-v}"
KEY_STOP="$(get_option @tts-key-stop)";       KEY_STOP="${KEY_STOP:-e}"
KEY_REPLY="$(get_option @tts-key-reply)";     KEY_REPLY="${KEY_REPLY:-R}"
KEY_CODE="$(get_option @tts-key-code)";       KEY_CODE="${KEY_CODE:-y}"

tmux set-option -go @tts-key-speak "$KEY_SPEAK"
tmux set-option -go @tts-key-toggle "$KEY_TOGGLE"
tmux set-option -go @tts-key-back "$KEY_BACK"
tmux set-option -go @tts-key-forward "$KEY_FORWARD"
tmux set-option -go @tts-key-faster "$KEY_FASTER"
tmux set-option -go @tts-key-slower "$KEY_SLOWER"
tmux set-option -go @tts-key-stop "$KEY_STOP"
tmux set-option -go @tts-key-reply "$KEY_REPLY"
tmux set-option -go @tts-key-code "$KEY_CODE"

# --- v1 cleanup: sticky tts table, prefix T, reader pane, status badge ----

tmux unbind-key -a -T tts 2>/dev/null
if tmux list-keys -T prefix T 2>/dev/null | grep -q 'switch-client -T tts'; then
    tmux unbind-key -T prefix T 2>/dev/null
fi
tmux set-option -gu @tts-reader-pane 2>/dev/null
tmux set-option -gu @tts-reader-height 2>/dev/null

OLD_BADGE='#{?#{==:#{client_key_table},tts}, #[reverse] TTS #[default],}'
status_right="$(tmux show-options -gv status-right 2>/dev/null)"
if [[ $status_right == *"$OLD_BADGE"* ]]; then
    tmux set-option -g status-right "${status_right//"$OLD_BADGE"/}"
elif [[ $status_right == *'#[reverse] TTS #[default]'* ]]; then
    tmux set-option -g status-right "${status_right//'#[reverse] TTS #[default]'/}"
fi

# --- migrate off the old status-right hint -----------------------------

OLD_HINT='#{?#{@tts-status},#[reverse][#{@tts-status}]#[noreverse] #{@tts-key-toggle}:#{?#{@tts-paused},play,pause} #{@tts-key-back}:back #{@tts-key-forward}:next #{@tts-key-faster}:faster #{@tts-key-slower}:slower #{@tts-key-stop}:stop ,}'
status_right="$(tmux show-options -gv status-right 2>/dev/null)"
if [[ $status_right == *"$OLD_HINT"* ]]; then
    tmux set-option -g status-right "${status_right//"$OLD_HINT"/}"
fi
status_length="$(tmux show-options -gv status-right-length 2>/dev/null)"
if [ "${status_length:-}" = "150" ]; then
    tmux set-option -gu status-right-length
fi

# The hint line is a global user option so it can be restyled; -o keeps a
# value the user already set.  Migrate the old default (without the code
# item) to the new one.
OLD_HINT_FORMAT='#[reverse] [#{@tts-status}] #[noreverse]  #{@tts-key-toggle}:#{?#{@tts-paused},play,pause}  #{@tts-key-back}:back  #{@tts-key-forward}:next  #{@tts-key-faster}:faster  #{@tts-key-slower}:slower  #{@tts-key-stop}:stop'
HINT_FORMAT="$OLD_HINT_FORMAT  #{@tts-key-code}:#{?#{==:#{@tts-skip-code},on},read code,skip code}"
current_hint_format="$(get_option @tts-hint-format)"
if [ "$current_hint_format" = "$OLD_HINT_FORMAT" ]; then
    tmux set-option -g @tts-hint-format "$HINT_FORMAT"
else
    tmux set-option -go @tts-hint-format "$HINT_FORMAT"
fi

# --- copy mode: speak the selection, keep copy mode (the highlight needs it) ---

for table in copy-mode-vi copy-mode; do
    tmux bind-key -T "$table" "$KEY_SPEAK" \
        send-keys -X copy-pipe-no-clear "$TTS speak --pane #{pane_id}"
    tmux bind-key -T "$table" MouseDragEnd1Pane \
        send-keys -X copy-pipe-no-clear
    tmux bind-key -T "$table" MouseDown3Pane \
        display-menu -T tts -x M -y M \
        "Speak selection" s "send-keys -X copy-pipe-no-clear \"$TTS speak --pane #{pane_id}\"" \
        "Copy selection" c "send-keys -X copy-pipe-and-cancel" \
        "" "" "" \
        "Cancel" q "send-keys -X cancel"
done

# --- prefix keys: one letter per action, no sticky mode -----------------

tmux bind-key "$KEY_TOGGLE" run-shell -b "$TTS ctl toggle"
tmux bind-key -r "$KEY_BACK" run-shell -b "$TTS ctl prev"
tmux bind-key -r "$KEY_FORWARD" run-shell -b "$TTS ctl next"
tmux bind-key -r "$KEY_FASTER" run-shell -b "$TTS ctl faster"
tmux bind-key -r "$KEY_SLOWER" run-shell -b "$TTS ctl slower"
tmux bind-key "$KEY_STOP" run-shell -b "$TTS ctl stop"
tmux bind-key "$KEY_REPLY" run-shell -b "$TTS reply --pane #{pane_id}"
tmux bind-key "$KEY_CODE" if-shell -F '#{==:#{@tts-skip-code},on}' \
    'set-option -g @tts-skip-code off ; display-message "tts: code blocks will be read (from the next reading)"' \
    'set-option -g @tts-skip-code on ; display-message "tts: code blocks will be skipped (from the next reading)"'

# v1 kept prefix X for stop; keep it as an alias unless it is already bound.
if [ "$KEY_STOP" != "X" ]; then
    tmux bind-key X run-shell -b "$TTS ctl stop"
fi

# --- keep the daemon warm ----------------------------------------------

if [ "${TMUX_TTS_NO_DAEMON:-}" != "1" ]; then
    tmux run-shell -b "$TTS daemon --ensure"
fi
