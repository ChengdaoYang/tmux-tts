"""Turn terminal / markdown text into speakable plain text.

Code blocks are read line by line by default; pass ``skip_code=True`` to
replace them with a cue instead.  Tables are always skipped.

This module is used by the fast command-line path, so it must never import
torch, kokoro or soundcard.  spaCy is imported lazily (and only for
:func:`split_sentences`, which the daemon uses).
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["clean", "split_sentences", "strip_tui"]

# Box drawing / block elements / braille spinners, plus the bullets and
# symbols terminal UIs use for decoration.
_GLYPH_RANGES = ((0x2500, 0x259F), (0x2800, 0x28FF))
_GLYPH_EXTRA = set(
    "•●○◉◦▪▫‣⁃∙·"
    "✓✔✗✘×❯❱➜➤▶◀⏵⏸⏹⏺"
    "│┃╎▏▕"
    "\u200b\u200c\u200d\ufeff"
)
# C0/C1 controls we are willing to keep.
_KEEP_CONTROLS = {"\n", "\t"}


def _is_glyph(ch: str) -> bool:
    cp = ord(ch)
    for lo, hi in _GLYPH_RANGES:
        if lo <= cp <= hi:
            return True
    return ch in _GLYPH_EXTRA


_ANSI_RE = re.compile(
    r"""
    \x1b\[[0-?]*[ -/]*[@-~]      # CSI
    | \x1b\][^\x07\x1b]*(?:\x07|\x1b\\)   # OSC
    | \x1b[@-Z\\-_]              # two-byte escapes
    """,
    re.VERBOSE,
)


def strip_tui(text: str) -> str:
    """Drop ANSI escapes and control characters, blank out TUI decoration."""
    text = _ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for ch in text:
        if ch in _KEEP_CONTROLS:
            out.append("\n" if ch == "\n" else " ")
            continue
        if _is_glyph(ch):
            out.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf") and ch not in _KEEP_CONTROLS:
            continue
        if cat == "Cs":
            continue
        out.append(ch)
    return "".join(out)


# --------------------------------------------------------------------------
# hard-wrapped line joining


def _is_fence(line: str) -> str | None:
    stripped = line.lstrip()
    if len(stripped) < 3:
        return None
    ch = stripped[0]
    if ch in "`~" and stripped[:3] == ch * 3:
        return ch
    return None


def _is_verbatim_line(line: str) -> bool:
    """Lines markdown-it must see unchanged (code, tables)."""
    if not line.strip():
        return False
    if line.startswith("    ") or line.startswith("\t"):
        return True
    return line.lstrip().startswith("|")


_BLOCK_START_RE = re.compile(
    r"""^\s*(
        [-*+]\s            # bullet list
        | \d{1,9}[.)]\s    # ordered list
        | \#{1,6}(\s|$)    # heading
        | >                # quote
        | \|               # table
        | ```
        | ~~~
        | (=+|-{3,})\s*$   # setext underline / rule
    )""",
    re.VERBOSE,
)


def _starts_block(line: str) -> bool:
    return bool(_BLOCK_START_RE.match(line))


def joiner_lines(text: str) -> str:
    """Re-join lines that were hard-wrapped by a terminal."""
    lines = text.split("\n")
    maxlen = max((len(line.rstrip()) for line in lines), default=0)
    threshold = max(40, int(round(maxlen * 0.8)))
    out: list[str] = []
    fence: str | None = None
    for line in lines:
        marker = _is_fence(line)
        if marker:
            fence = None if fence == marker else (fence or marker)
            out.append(line)
            continue
        if fence or not line.strip() or _is_verbatim_line(line):
            out.append(line)
            continue
        if out and _can_append(out[-1], line, threshold):
            out[-1] = out[-1].rstrip() + " " + line.strip()
        else:
            out.append(line)
    return "\n".join(out)


def _can_append(prev: str, line: str, threshold: int) -> bool:
    prev_s, cand = prev.rstrip(), line.strip()
    if not prev_s or not cand:
        return False
    if _is_verbatim_line(prev) or _is_verbatim_line(line):
        return False
    if _starts_block(cand):
        return False
    if prev_s.endswith((",", "-", ":", "/", "&")) or cand[0] in ")]}":
        return True
    return len(prev_s) >= threshold or cand[0].islower()


# --------------------------------------------------------------------------
# markdown


_MD = None


def _md():
    global _MD
    if _MD is None:
        from markdown_it import MarkdownIt

        md = MarkdownIt("commonmark")
        for rule in ("table", "strikethrough"):
            try:
                md.enable(rule)
            except Exception:  # pragma: no cover - preset dependent
                pass
        _MD = md
    return _MD


def _inline_text(tok) -> str:
    out: list[str] = []
    for child in tok.children or []:
        t = child.type
        if t in ("text", "code_inline"):
            out.append(child.content)
        elif t in ("softbreak", "hardbreak"):
            out.append(" ")
        elif t == "image":
            out.append(child.content or "")
        # link_open/link_close, emph/strong markers, html_inline: nothing
    return "".join(out)


def _code_text(code: str) -> str:
    """One sentence per non-blank code line, so reading steps line by line."""
    lines: list[str] = []
    for raw in code.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[-1] not in ".!?":
            line += "."
        lines.append(line)
    return " ".join(lines)


def render_markdown(text: str, *, skip_code: bool = False) -> str:
    md = _md()
    tokens = md.parse(text)
    parts: list[str] = []
    i, n = 0, len(tokens)
    list_depth = 0
    while i < n:
        tok = tokens[i]
        t = tok.type
        if t == "list_item_open":
            list_depth += 1
        elif t == "list_item_close":
            list_depth = max(0, list_depth - 1)
        elif t in ("fence", "code_block"):
            if skip_code:
                parts.append(" code block skipped. ")
            else:
                parts.append(" " + _code_text(tok.content) + " ")
        elif t == "table_open":
            depth = 0
            while i < n:
                if tokens[i].type == "table_open":
                    depth += 1
                elif tokens[i].type == "table_close":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            parts.append(" table skipped. ")
            continue
        elif t == "inline":
            piece = _inline_text(tok)
            prev = tokens[i - 1].type if i > 0 else ""
            in_heading = prev == "heading_open"
            in_list_item = list_depth > 0 and prev == "paragraph_open"
            body = piece.rstrip()
            if (in_heading or in_list_item) and body and body[-1] not in ".!?:;":
                piece = body + "."
            parts.append(piece)
        elif t == "html_block":
            pass
        i += 1
    return " ".join(parts)


_URL_RE = re.compile(r"(?i)\b(?:https?://|ftp://|www\.)[^\s<>\"'`]+")


def _url_sub(m: re.Match[str]) -> str:
    return "link"


def replace_urls(text: str) -> str:
    return _URL_RE.sub(_url_sub, text)


_WS_RE = re.compile(r"\s+")


def collapse(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def clean(text: str, *, skip_code: bool = False) -> str:
    """TUI + markdown text -> one speakable line.

    Code blocks are read line by line by default; ``skip_code=True`` replaces
    each with "code block skipped." instead.
    """
    if not text:
        return ""
    text = strip_tui(text)
    text = joiner_lines(text)
    text = render_markdown(text, skip_code=skip_code)
    text = replace_urls(text)
    return collapse(text)


# --------------------------------------------------------------------------
# sentences

_NLP = None


def _nlp():
    global _NLP
    if _NLP is None:
        import spacy

        nlp = spacy.blank("en")
        nlp.add_pipe("sentencizer")
        nlp.max_length = 2_000_000
        _NLP = nlp
    return _NLP


_SPLIT_RE = re.compile(r"(?<=[.!?])[\"'”’)]*\s+")


def split_sentences(text: str) -> list[str]:
    """Split into sentences for the synthesis queue and the highlight."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        doc = _nlp()(text)
        raw = [sent.text for sent in doc.sents]
    except Exception:  # pragma: no cover - fall back to regex
        raw = _SPLIT_RE.split(text)
    out: list[str] = []
    for sent in raw:
        sent = collapse(sent)
        if not sent:
            continue
        if not any(ch.isalnum() for ch in sent):
            continue
        out.append(sent)
    return out
