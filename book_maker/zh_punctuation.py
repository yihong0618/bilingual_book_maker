"""ASCII punctuation next to Chinese text, written full-width.

A model translating into Chinese sometimes writes an ASCII comma, colon or
parenthesis right after a Chinese character (`測試更簡短(假設…),而且`), and a
book translated by two models then mixes the two forms page by page. This
module writes the full-width form in their place, in a translation's
Markdown. It changes characters in place, one for one, by offset: it never
parses and re-serializes the Markdown, so every character it does not change
is the character it was given, and running it twice gives what running it
once gave.

What it changes, only next to Chinese text ("before" and "after" skip the
emphasis delimiters `*` and `_`, so `**粗體**,` counts as after a Han
character):

* `,` after a Han character or a Chinese mark (`CLOSING_MARKS`, `STOPS`), or
  before a Han character (`Service Layer,而且`);
* `:` `;` `!` `?` after a Han character or a Chinese mark -- only after:
  `C:資料` can be a path;
* `(` after a Han character or a Chinese mark (`。(註…)`), together with the
  `)` that closes it in the same block and table cell; a parenthesis whose
  match is not there stays as it is, and so does an inner pair that is not
  itself next to Chinese text. Marks are judged left to right, so the comma
  in `（…）,而且` is judged after its `）` was written.

The ASCII period is never changed. Markdown syntax is never touched: code
(fenced, indented, inline), anything in square brackets and the `!` that
opens an image, a link's destination and title, reference definitions, URLs
and autolinks, `{...}` attribute blocks, raw HTML (tags, comments, and what
`<code>` and `<pre>` hold), maths, an escaped character, the `:` of a
definition list, and a table's delimiter rows and `|` structure. When in
doubt a mark stays ASCII: a mark left as it was is a cosmetic flaw, a
changed code sample or link destination is damage.
"""

import re
import unicodedata
from collections import Counter
from typing import NamedTuple

from book_maker.markdown_spans import MATH_SPANS
from book_maker.utils import language_code

# The kinds a change is counted by.
COMMA = "comma"
PARENTHESIS = "parenthesis"  # a pair, counted once
COLON = "colon"
SEMICOLON = "semicolon"
EXCLAMATION = "exclamation"
QUESTION = "question"

# Judged by the character before them (the comma also by the one after).
MARKS = {
    ",": ("，", COMMA),
    ":": ("：", COLON),
    ";": ("；", SEMICOLON),
    "!": ("！", EXCLAMATION),
    "?": ("？", QUESTION),
}
FULL_OPEN = "（"
FULL_CLOSE = "）"

# A full-width mark that ends a Chinese phrase: a mark after one of these
# belongs to the Chinese text too.
CLOSING_MARKS = frozenset("）」』》】”’")
# A full-width stop or pause: what follows it is still the Chinese text.
STOPS = frozenset("，。：；！？、")
EMPHASIS = frozenset("*_")

# Han characters: the unified ideographs and their extensions, the
# compatibility ideographs, and the ideographic zero. Built from the code
# points so the ranges can be read.
HAN_RANGES = (
    (0x3007, 0x3007),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x20000, 0x323AF),
)
HAN = re.compile(
    "[" + "".join(f"{chr(first)}-{chr(last)}" for first, last in HAN_RANGES) + "]"
)

# What a backslash escapes in Markdown; a backslash before anything else is
# a backslash.
ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")

# -- block structure, judged line by line ---------------------------------
QUOTE_PREFIX = re.compile(r"^(?: {0,3}>[ \t]?)*")
LIST_PREFIX = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
REFERENCE_DEFINITION = re.compile(r"^ {0,3}\[[^\]\n]+\]:")
DIV_FENCE = re.compile(r"^ {0,3}:{3,}")
DEFINITION_COLON = re.compile(r"^ {0,3}(:)(?=[ \t])")
TABLE_DELIMITER = re.compile(
    r"^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$"
)
# A grid table's border, and a simple or multiline table's rule
# (`-----  ------`). Pandoc lays these tables out by display width, and a
# full-width mark is two columns wide where the ASCII one was one, so from
# such a table on nothing is changed.
GRID_BORDER = re.compile(r"^ {0,3}\+[-=:+]+\+[ \t]*$")
COLUMN_RULE = re.compile(r"^ {0,3}-{2,}(?:[ \t]+-{2,})+[ \t]*$")
# A line that opens a block of its own: a parenthesis is never matched
# across one.
BLOCK_START = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)|>|#{1,6}(?:[ \t]|$))"
)

# -- inline spans -----------------------------------------------------------
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
AUTOLINK = re.compile(
    r"<(?:[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\s]*"
    r"|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9](?:[A-Za-z0-9.\-]*[A-Za-z0-9])?)>"
)
HTML_TAG = re.compile(
    r"""</?([A-Za-z][A-Za-z0-9\-]*)(?:\s(?:[^<>"']|"[^"]*"|'[^']*')*)?/?>"""
)
# Elements whose content is not prose.
VERBATIM_ELEMENTS = frozenset({"code", "pre", "kbd", "samp", "math", "script", "style"})
DISPLAY_MATH, BRACKET_MATH, PAREN_MATH, INLINE_MATH = (
    re.compile(pattern, flags) for pattern, flags in MATH_SPANS
)
ATTRIBUTES = re.compile(r"\{[^{}\n]*\}")
URL = re.compile(
    r"(?:(?:https?|ftp)://|www\.|mailto:)(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]|[^\x00-\x7f\s])+",
    re.IGNORECASE,
)


class Normalized(NamedTuple):
    """A text and how many marks of each kind were written full-width."""

    text: str
    counts: Counter

    @property
    def total(self):
        return sum(self.counts.values())


def chinese_target(language):
    """Whether `language`, as `--language` takes it, is Chinese.

    The language decides, not the script: Japanese is written with Han
    characters too, and its punctuation is its own. Any spelling the
    language-tag resolver knows is taken (`zh-hant`, `zh-TW`, `traditional
    chinese`, `cantonese`).
    """
    tag = language_code(language)
    return bool(tag) and tag.split("-", 1)[0].lower() == "zh"


def full_width(text):
    """`text` with the ASCII marks next to Chinese text written full-width.

    Returns a `Normalized`; its counts are by kind, a parenthesis pair once.
    """
    if not text:
        return Normalized(text, Counter())
    lines = markdown_lines(text)
    protected = bytearray(len(text))
    paragraph = [0] * len(text)
    starts = _protect_blocks(text, lines, protected, paragraph)
    _protect_code_html_math(text, protected, paragraph)
    _protect_links_and_urls(text, protected, paragraph)
    pairs = _pairs(text, protected, paragraph, starts)
    return _convert(text, protected, pairs)


def markdown_lines(text):
    """`(start, end, content)` per line; `end` is past its newline.

    Split at `\\n` only, as Markdown splits lines: `str.splitlines` also
    breaks at a form feed or a line separator inside a paragraph.
    """
    lines = []
    start = 0
    for line in text.split("\n"):
        end = min(start + len(line) + 1, len(text))
        lines.append((start, end, line.rstrip("\r")))
        start = end
    if lines and lines[-1][0] == len(text) and len(lines) > 1:
        lines.pop()  # the empty remainder after a final newline
    return lines


def code_fence_opening(content):
    """The fence (its backticks or tildes) a line opens, or None."""
    containers = []
    while True:
        quote = QUOTE_PREFIX.match(content)
        if quote.end():
            containers.append(("quote", quote.group().count(">")))
            content = content[quote.end() :]
        marker = LIST_PREFIX.match(content)
        if not marker:
            break
        containers.append(("list", marker.end()))
        content = content[marker.end() :]
    opening = FENCE.match(content)
    if not opening:
        return None
    fence = opening.group(1)
    if fence[0] == "`" and "`" in content[opening.end() :]:
        return None  # a backtick fence's info string holds no backtick
    return fence, containers


def closes_code_fence(fence, content):
    """Whether `content` closes the code block `fence` opened."""
    fence, containers = fence
    content = content.expandtabs(4)
    for kind, width in containers:
        if kind == "quote":
            quote = QUOTE_PREFIX.match(content)
            if quote.group().count(">") != width:
                return False
            content = content[quote.end() :]
        else:
            if _indent(content) < width:
                return False
            content = content[width:]
    closing = re.match(r"^ {0,3}(`+|~+)[ \t]*$", content)
    return bool(
        closing
        and closing.group(1)[0] == fence[0]
        and len(closing.group(1)) >= len(fence)
    )


def _protect(protected, start, end):
    protected[start:end] = b"\x01" * (end - start)


def _indent(content):
    width = 0
    for char in content:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def _protect_blocks(text, lines, protected, paragraph):
    """Code blocks and the lines that are structure, not prose.

    Fills `paragraph` with an id per position: a blank or a protected line
    starts a new one, so nothing is matched across a block. Returns the
    positions where a line opens a block of its own (`BLOCK_START`).
    """
    fence = None
    indented = False
    previous_blank = True
    number = 0
    block_starts = set()
    chunk = None  # where the current run of non-blank lines began
    laid_out = None  # where the first column-laid-out table's run began

    for start, end, content in lines:
        if fence is None and content.strip():
            chunk = start if chunk is None else chunk
            if laid_out is None and (
                GRID_BORDER.match(content) or COLUMN_RULE.match(content)
            ):
                laid_out = chunk
        elif not content.strip():
            chunk = None
        boundary = False
        if fence is not None:
            if closes_code_fence(fence, content):
                fence = None
            _protect(protected, start, end)
            boundary = True
        elif code_fence_opening(content):
            fence = code_fence_opening(content)
            _protect(protected, start, end)
            boundary = True
        elif not content.strip():
            previous_blank = True
            boundary = True
        elif _indent(content) >= 4 and (previous_blank or indented):
            indented = True
            _protect(protected, start, end)
            boundary = True
        else:
            indented = False
            if (
                REFERENCE_DEFINITION.match(content)
                or DIV_FENCE.match(content)
                or TABLE_DELIMITER.match(content)
                or GRID_BORDER.match(content)
            ):
                _protect(protected, start, end)
                boundary = True
            else:
                colon = DEFINITION_COLON.match(content)
                if colon:
                    _protect(protected, start + colon.start(1), start + colon.end(1))
                if BLOCK_START.match(content):
                    block_starts.add(start)
        if content.strip():
            previous_blank = False
        if boundary:
            number += 1
            paragraph[start:end] = [number] * (end - start)
            number += 1
        else:
            paragraph[start:end] = [number] * (end - start)
    if laid_out is not None:
        _protect(protected, laid_out, len(text))
    return block_starts


def _same_paragraph(paragraph, start, end):
    return paragraph[start] == paragraph[end]


def _protect_code_html_math(text, protected, paragraph):
    """Escapes, code spans, raw HTML, autolinks and maths, left to right.

    One pass, because each of these hides the others' delimiters: a
    backtick inside an HTML comment opens nothing, a `<` inside a code span
    is code.
    """
    size = len(text)
    i = 0
    while i < size:
        if protected[i]:
            i += 1
            continue
        char = text[i]
        if char == "\\":
            span = BRACKET_MATH.match(text, i) or PAREN_MATH.match(text, i)
            if span:
                _protect(protected, i, span.end())
                i = span.end()
            elif i + 1 < size and text[i + 1] in ASCII_PUNCTUATION:
                _protect(protected, i, i + 2)
                i += 2
            else:
                i += 1
        elif char == "`":
            i = _code_span(text, i, protected, paragraph)
        elif char == "<":
            i = _html(text, i, protected)
        elif char == "$":
            span = DISPLAY_MATH.match(text, i) or INLINE_MATH.match(text, i)
            if span:
                _protect(protected, i, span.end())
                i = span.end()
            else:
                i += 1
        else:
            i += 1


def _code_span(text, start, protected, paragraph):
    """Protect the code span opening at `start`; the position after it.

    A run of N backticks is closed by the next run of exactly N in the same
    paragraph. Without one the run is literal backticks, protected alone.
    """
    run = start
    while run < len(text) and text[run] == "`":
        run += 1
    length = run - start
    closing = re.compile(r"(?<!`)`{%d}(?!`)" % length)
    match = closing.search(text, run)
    if (
        match
        and _same_paragraph(paragraph, start, match.start())
        and not any(protected[run : match.start()])
    ):
        _protect(protected, start, match.end())
        return match.end()
    _protect(protected, start, run)
    return run


def _html(text, start, protected):
    """Protect an HTML comment, autolink or tag at `start`; the position after.

    A `<code>`, `<pre>` (and the other `VERBATIM_ELEMENTS`) is protected
    with everything up to its closing tag.
    """
    for pattern in (HTML_COMMENT, AUTOLINK):
        match = pattern.match(text, start)
        if match:
            _protect(protected, start, match.end())
            return match.end()
    tag = HTML_TAG.match(text, start)
    if not tag:
        return start + 1
    end = tag.end()
    name = tag.group(1).lower()
    if (
        name in VERBATIM_ELEMENTS
        and not tag.group(0).startswith("</")
        and not tag.group(0).endswith("/>")
    ):
        closing = re.compile(r"</%s\s*>" % re.escape(name), re.IGNORECASE)
        found = closing.search(text, end)
        if found:
            end = found.end()
    _protect(protected, start, end)
    return end


def _protect_links_and_urls(text, protected, paragraph):
    """Square brackets, link destinations, attribute blocks and URLs."""
    size = len(text)
    i = 0
    while i < size:
        if protected[i]:
            i += 1
            continue
        char = text[i]
        if char == "!" and i + 1 < size and text[i + 1] == "[":
            _protect(protected, i, i + 1)
            i += 1
        elif char == "[":
            i = _brackets(text, i, protected, paragraph)
        elif char == "{":
            span = ATTRIBUTES.match(text, i)
            if span:
                _protect(protected, i, span.end())
                i = span.end()
            else:
                i += 1
        elif char in "hHfFwWmM" and (
            i == 0 or not text[i - 1].isascii() or not text[i - 1].isalnum()
        ):
            span = URL.match(text, i)
            if span:
                end = span.end()
                for offset, char in enumerate(span.group()):
                    if (
                        char in "‘’“”…–—"
                        or unicodedata.east_asian_width(char)
                        in (
                            "F",
                            "W",
                        )
                        and unicodedata.category(char).startswith("P")
                    ):
                        end = i + offset
                        break
                _protect(protected, i, end)
                i = end
            else:
                i += 1
        else:
            i += 1


def _matching(text, start, opener, closer, protected, paragraph):
    """The position of the `closer` that balances `opener` at `start`, or None."""
    depth = 0
    for j in range(start, len(text)):
        if not _same_paragraph(paragraph, start, j):
            return None
        if protected[j]:
            continue
        if text[j] == opener:
            depth += 1
        elif text[j] == closer:
            depth -= 1
            if depth == 0:
                return j
    return None


def _brackets(text, start, protected, paragraph):
    """Protect `[...]` and a `(...)` right after it; the position after them.

    An unmatched `[` is a literal bracket, protected alone. A destination
    whose `)` is not found is protected to the end of its line: it may be a
    link whose title holds an unbalanced parenthesis.
    """
    close = _matching(text, start, "[", "]", protected, paragraph)
    if close is None:
        _protect(protected, start, start + 1)
        return start + 1
    _protect(protected, start, close + 1)
    after = close + 1
    if after < len(text) and text[after] == "(" and not protected[after]:
        end = _matching(text, after, "(", ")", protected, paragraph)
        if end is None:
            line_end = text.find("\n", after)
            end = (line_end if line_end != -1 else len(text)) - 1
        _protect(protected, after, end + 1)
        return end + 1
    return after


def _pairs(text, protected, paragraph, block_starts):
    """`{open: close}` for the parentheses that match in one block and cell."""
    pairs = {}
    stack = []
    current = None
    for i, char in enumerate(text):
        if paragraph[i] != current or i in block_starts:
            current = paragraph[i]
            stack = []
        if protected[i]:
            continue
        if char == "|":
            stack = []
        elif char == "(":
            stack.append(i)
        elif char == ")" and stack:
            pairs[stack.pop()] = i
    return pairs


def _convert(text, protected, pairs):
    chars = list(text)
    counts = Counter()
    closes = set()
    for i, char in enumerate(chars):
        if protected[i]:
            continue
        if char == "(":
            if i in pairs and _chinese_before(chars, protected, i):
                chars[i] = FULL_OPEN
                closes.add(pairs[i])
                counts[PARENTHESIS] += 1
        elif char == ")":
            if i in closes:
                chars[i] = FULL_CLOSE
        elif char in MARKS:
            wide, kind = MARKS[char]
            if _chinese_before(chars, protected, i) or (
                char == "," and _han_after(chars, protected, i)
            ):
                chars[i] = wide
                counts[kind] += 1
    return Normalized("".join(chars), counts)


def _chinese_before(chars, protected, i):
    """Whether the visible character before `i` is Han or a Chinese mark."""
    j = i - 1
    while j >= 0 and chars[j] in EMPHASIS and not protected[j]:
        j -= 1
    if j < 0 or protected[j]:
        return False
    return chars[j] in CLOSING_MARKS or chars[j] in STOPS or bool(HAN.match(chars[j]))


def _han_after(chars, protected, i):
    """Whether the visible character after `i` is Han."""
    j = i + 1
    while j < len(chars) and chars[j] in EMPHASIS and not protected[j]:
        j += 1
    return j < len(chars) and not protected[j] and bool(HAN.match(chars[j]))
