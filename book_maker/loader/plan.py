"""Coverage-complete translation planning for EPUBs.

Instead of selecting tags to translate (`--translate-tags p`) — which silently
drops any text living in unknown markup — this module *partitions* every text
node in each document's rendered body into exactly one of two states:

    TRANSLATE(unit)   |   SKIP(reason)

("body" literally: a document with a <body> is walked from there, so <head>
text — `<title>`, metadata — is outside the partition and outside the
invariant below. It is never rendered to the reader.)

Units are formed at the nearest block-level ancestor of each translatable text
node, where block/inline is resolved from the book's own stylesheets (simple
selectors only) with HTML defaults as fallback.  A block that contains another
text-bearing block is never itself credited with that text, so double
translation is impossible by construction.

Invariant (checked by tests, reported to users):
    total_chars == sum(unit.chars) + sum(skipped[reason])

Runs of consecutive *short* units are grouped into batches so they reach the
model in one request, with their neighbours in view (`assign_batches`).

Short protected inline content — an excluded ``<code>``, a ``<sup>`` note
reference, an ``<img>`` — no longer cuts its owner's run in two: it becomes an
atomic marker inside the unit's text (see `markers.py`), restored to a clone
of the original node at write-back.

Partitioning is *greedy* (schema 3): only structurally free reasons skip text
(whitespace, links, symbols, hidden/ruby/pagebreak/excluded markup). Content
heuristics — numeric runs, roman numerals, sub-3-letter units — were removed
after measuring that they reclaimed 0-6% of characters while silently
dropping real content; deciding what is worth translating is the classifier's
job now (see the classify package and --plan-classify).
"""

import hashlib
import os
import posixpath
import re
from collections import Counter
from dataclasses import dataclass, field

from bs4.element import NavigableString, Tag

try:
    # bs4 wraps rt/rp content in these subclasses; the strict type check
    # below would otherwise drop them from the walk entirely — never
    # translated (good) but also never accounted (bad).
    from bs4.element import RubyParenthesisString, RubyTextString

    TEXT_NODE_TYPES = (NavigableString, RubyTextString, RubyParenthesisString)
except ImportError:  # very old bs4
    TEXT_NODE_TYPES = (NavigableString,)
from ebooklib import ITEM_DOCUMENT

from ..files import sha256_file
from ..utils import num_tokens_from_text
from .epub_content import parse_chapter
from .helper import is_pure_url
from .markers import (
    INLINE_MARKER_MAX_CHARS,
    INLINE_MARKER_WORDLESS_MAX_CHARS,
    Ordinals,
    is_wordless,
)
from .ledger import (
    # re-exported: the plan file's schema version is this module's API too —
    # callers ask .plan about the plan, not about its storage layer
    PLAN_SCHEMA_VERSION,  # noqa: F401
    VALID_ACTIONS,
    Ledger,
    make_key,
    same_evidence,
)

# Every action a plan JSON may carry; anything else is a typo and must fail
# loud — a misspelled "skip" silently treated as translate would quietly undo
# the user's decision. The schema has exactly two, plus null for "not yet
# decided": who decided lives in `decided_by`, not inside the action.
VALID_PLAN_ACTIONS = VALID_ACTIONS


# --------------------------------------------------------------------- CSS

# Tags that are block-level by HTML default (for our purpose: an element that
# establishes its own line of text, including table cells and list items).
# NB: dfn is inline per the HTML spec — listing it here would split its
# paragraph into two units mid-sentence.
DEFAULT_BLOCK_TAGS = frozenset("""
    address article aside blockquote body caption dd details div dl dt
    fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr html
    li main nav ol p pre section summary table tbody td tfoot th thead tr ul
    """.split())

BLOCKISH_DISPLAY = frozenset(
    [
        "block",
        "flex",
        "grid",
        "table",
        "table-row",
        "table-cell",
        "list-item",
        "flow-root",
    ]
)

# Containers whose text is never document content. svg (<text>/<title>/<desc>)
# and math (<mtext>) fragments would otherwise merge into the nearest prose
# unit, and "translating" them breaks the markup.
NON_CONTENT_TAGS = frozenset(
    ["script", "style", "head", "title", "template", "svg", "math"]
)

# Ruby annotations (furigana readings) are skipped unconditionally — not via
# the user-editable exclude list: get_text() would otherwise splice readings
# into the base text (漢字かんじ) before it ever reaches the model.
RUBY_ANNOTATION_TAGS = frozenset(["rt", "rp", "rtc"])

# Containers whose text renders nothing at all. A skipped node inside one of
# these does not separate the runs around it, so it must not split a segment.
INVISIBLE_CONTAINERS = frozenset(["script", "style", "template", "head", "title"])

# Elements that render something of their own while contributing no text.
# One sitting between two owned text nodes is a barrier: flat replacement
# would leave it in place and move the whole translation past it, so a
# mid-sentence image would surface at the end of the paragraph. Textless
# *non*-rendering elements (an empty <span>, an id-only <a>) are deliberately
# absent — splitting a sentence around an invisible anchor would cost
# translation quality to prevent nothing.
RENDERED_VOID_TAGS = frozenset(
    [
        "img",
        "svg",
        "math",
        "video",
        "audio",
        "canvas",
        "object",
        "iframe",
        "embed",
        "picture",
        "hr",
        "input",
    ]
)

DEFAULT_EXCLUDE_TAGS = ("sup", "code")

# Pop-up note semantics: content hidden by CSS/attributes is still shown by
# popup-capable readers when it carries these, so it must be translated.
_NOTE_EPUB_TYPES = frozenset(
    ["footnote", "endnote", "rearnote", "note", "footnotes", "endnotes"]
)
_NOTE_ROLES = frozenset(["doc-footnote", "doc-endnote"])

# Zero-width / soft-hyphen characters: kept in the document, stripped from
# text sent to the model (soft hyphens split words mid-token).
_INVISIBLE_CHARS_RE = re.compile("[\\u00ad\\u200b\\ufeff]")


def _normalize_text(raw):
    """Whitespace-collapse + invisible-character strip for model-bound text."""
    return " ".join(_INVISIBLE_CHARS_RE.sub("", raw).split())


_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_CSS_DISPLAY_RE = re.compile(r"(?:^|;)\s*display\s*:\s*([\w-]+)", re.I)
_CSS_SIMPLE_SEL_RE = re.compile(r"([a-zA-Z][\w-]*)?(?:\.([\w-]+))?")


_NON_SCREEN_MEDIA_RE = re.compile(r"\b(print|speech|aural)\b")
_PLAIN_SCREEN_RE = re.compile(r"(only\s+)?(screen|all)")


def _media_verdict(prelude):
    """Classify one ``@media`` prelude: unconditional, conditional, or gone.

    Comma-separated queries are *alternatives* — the rule applies if any of
    them matches — so they must be judged separately and OR'd. Reading the
    whole prelude at once made ``@media print, screen`` look like a print
    rule and dropped a stylesheet that every screen reader obeys.
    """
    query = prelude.split("@media", 1)[-1].strip().lower()
    if not query:
        return "unconditional", None
    surviving = []
    for alternative in query.split(","):
        alternative = alternative.strip()
        if not alternative:
            continue
        # `not` negates the whole query, so it inverts every verdict below:
        # `not print` applies on every medium *except* print — which is to
        # say, on the screen an ebook reader renders. Matching "print" as a
        # substring read that as a print rule and dropped it, and a
        # `display:none` that genuinely hides text on screen reached the
        # classifier as ordinary visible prose.
        negated = alternative.startswith("not ")
        core = alternative[4:].strip() if negated else alternative
        if _PLAIN_SCREEN_RE.fullmatch(core):
            if negated:
                continue  # "not screen" / "not all": never applies here
            # applies to every screen; nothing to defer to a device
            return "unconditional", None
        if _NON_SCREEN_MEDIA_RE.search(core):
            if not negated:
                continue
            # "not print": true on screen, and true unconditionally there
            return "unconditional", None
        surviving.append(alternative)
    if not surviving:
        return "drop", None
    # feature queries (max-width, orientation), device-specific media
    # (amzn-kf8), unknown media: true on some devices, false on others
    return "conditional", "@media " + ", ".join(surviving)


def _at_rule_verdict(prelude):
    prelude = prelude.strip()
    lowered = prelude.lower()
    if lowered.startswith("@media"):
        return _media_verdict(lowered)
    if lowered.startswith("@supports"):
        # a feature query is conditional by definition: the reading system
        # that lacks the feature never applies the rule
        return "conditional", " ".join(prelude.split())
    # @font-face / @page / @keyframes and friends declare no selectors we
    # can resolve display through
    return "drop", None


def _flatten_at_rules(css_text, condition=None):
    """Split a stylesheet into unconditional rules and conditional ones.

    Returns ``(unconditional_css, [(condition, css), ...])``. Conditional
    rules are *kept*, not applied: a ``display:none`` that only holds on a
    narrow screen or a particular Kindle must never hide text from every
    reader, but the condition is real evidence about what the text is, so
    it travels to the classifier instead of being thrown away.

    Nested conditions AND-compose (``@media screen && @supports (...)``).
    """
    uncond, cond = [], []

    def emit(text):
        if condition is None:
            uncond.append(text)
        elif text.strip():
            cond.append((condition, text))

    i, n = 0, len(css_text)
    while i < n:
        at = css_text.find("@", i)
        if at == -1:
            emit(css_text[i:])
            break
        emit(css_text[i:at])
        brace = css_text.find("{", at)
        semi = css_text.find(";", at)
        if brace == -1 or (semi != -1 and semi < brace):
            # blockless at-rule (@import/@charset/@namespace)
            i = semi + 1 if semi != -1 else n
            continue
        depth, j = 1, brace + 1
        while j < n and depth:
            if css_text[j] == "{":
                depth += 1
            elif css_text[j] == "}":
                depth -= 1
            j += 1
        verdict, label = _at_rule_verdict(css_text[at:brace])
        if verdict != "drop":
            inner = condition
            if verdict == "conditional":
                inner = label if condition is None else f"{condition} && {label}"
            body_uncond, body_cond = _flatten_at_rules(
                css_text[brace + 1 : j - 1], inner
            )
            uncond.append(body_uncond)
            cond.extend(body_cond)
        i = j
    return " ".join(uncond), cond


def _display_rules(css_text):
    """{(tag_or_None, class_or_None): display} for one flat block of CSS."""
    mapping = {}
    for rule in _CSS_RULE_RE.finditer(css_text):
        selectors, body = rule.groups()
        display = _CSS_DISPLAY_RE.search(body)
        if not display:
            continue
        value = display.group(1).lower()
        for sel in selectors.split(","):
            sel = sel.strip()
            m = _CSS_SIMPLE_SEL_RE.fullmatch(sel)
            if not m or (not m.group(1) and not m.group(2)):
                continue
            tag = m.group(1).lower() if m.group(1) else None
            key = (tag, m.group(2))
            # re-declaring a selector moves it to the end, so iteration
            # order is last-declaration order — which is what decides
            # between equal-specificity rules
            mapping.pop(key, None)
            mapping[key] = value
    return mapping


def parse_css_display(css_text):
    """Extract ``display`` values for simple selectors (tag, .class, tag.class).

    Returns ``(unconditional_rules, conditional_rules)`` where the second maps
    the same selector keys to the list of conditions under which a rule
    applies. Anything fancier (descendant combinators, ids, pseudo-classes)
    is ignored — HTML defaults then apply, which is the right failure mode
    for our purpose.
    """
    css_text = re.sub(r"/\*.*?\*/", " ", css_text, flags=re.S)
    unconditional, conditional = _flatten_at_rules(css_text)
    rules = _display_rules(unconditional)
    conditional_displays = {}
    for condition, text in conditional:
        displays = conditional_displays.setdefault(condition, {})
        for key, value in _display_rules(text).items():
            displays.pop(key, None)
            displays[key] = value
    conditions = {}
    for condition, displays in conditional_displays.items():
        for key, value in displays.items():
            if value != "none":
                continue
            conditions.setdefault(key, [])
            if condition not in conditions[key]:
                conditions[key].append(condition)
    return rules, conditions


# display values we understand. An unrecognised one is not a decision: it
# falls through to the next precedence tier rather than silently meaning
# "inline".
_KNOWN_DISPLAY = BLOCKISH_DISPLAY | frozenset(
    ["none", "inline", "inline-block", "inline-flex", "inline-grid", "contents"]
)


def _inline_display(element):
    """A ``style="display:…"`` value, which outranks every stylesheet."""
    style = element.get("style")
    if not style:
        return None
    m = _CSS_DISPLAY_RE.search(style)
    return m.group(1).lower() if m else None


class DisplayResolver:
    """Resolve whether an element renders block-level.

    Precedence: css(tag.class) > css(.class) > css(tag) > HTML default —
    i.e. real CSS specificity. Within one tier the *last declaration wins*,
    as in CSS; the order the class tokens happen to appear in the HTML
    attribute has no say (``class="a b"`` and ``class="b a"`` must resolve
    identically). Later stylesheets win over earlier ones.
    """

    def __init__(self, css_maps, conditional_maps=()):
        self.rules = {}
        for m in css_maps:
            for key, value in m.items():
                self.rules.pop(key, None)  # re-declaration moves to the end
                self.rules[key] = value
        self._order = {key: i for i, key in enumerate(self.rules)}
        self.conditional = {}
        for m in conditional_maps:
            for key, conditions in m.items():
                bucket = self.conditional.setdefault(key, [])
                for condition in conditions:
                    if condition not in bucket:
                        bucket.append(condition)

    def _last_declared(self, keys):
        """The candidate declared latest in the stylesheets, or None."""
        best = None
        for key in keys:
            if key in self.rules and (
                best is None or self._order[key] > self._order[best]
            ):
                best = key
        return best

    def display_of(self, element):
        """The element's resolved display, or None to fall through.

        Precedence: style attribute > css(tag.class) > css(.class) >
        css(tag). A value we do not recognise is skipped rather than
        obeyed, so a typo cannot turn a paragraph inline.
        """
        inline = _inline_display(element)
        if inline in _KNOWN_DISPLAY:
            return inline
        tag = element.name
        classes = element.get("class") or []
        for tier in ([(tag, c) for c in classes], [(None, c) for c in classes]):
            key = self._last_declared(tier)
            if key is not None and self.rules[key] in _KNOWN_DISPLAY:
                return self.rules[key]
        value = self.rules.get((tag, None))
        return value if value in _KNOWN_DISPLAY else None

    def conditions_for(self, element):
        """Conditions under which *some* rule targets this element.

        Evidence only. A signature that a stylesheet hides on one device and
        shows on another is exactly the judgment call the classifier exists
        to make, and it cannot make it without knowing.
        """
        found = []
        tag = element.name
        classes = element.get("class") or []
        for key in (
            [(tag, c) for c in classes] + [(None, c) for c in classes] + [(tag, None)]
        ):
            for condition in self.conditional.get(key, ()):
                if condition not in found:
                    found.append(condition)
        return found

    def is_block(self, element):
        display = self.display_of(element)
        if display is not None:
            # `contents` and every inline-* value keep the element out of the
            # block partition; its descendants are owned as usual
            return display in BLOCKISH_DISPLAY
        return element.name in DEFAULT_BLOCK_TAGS


# ------------------------------------------------------------- predicates


def classify_skip(text):
    """Return a skip reason for a whole segment, or None if it needs
    translation.

    Only *structural* reasons live here — whitespace / link / symbol — each
    free to decide and safe to act on. Content heuristics (numbers, roman
    numerals) were deleted in schema 3: they reclaimed 0-6% of characters
    while silently dropping real text, and judging content is now the
    classifier's job (--plan-classify). Reasons stay a closed set so the
    coverage report can account for every skipped character.

    Judged over the *segment*, never over a lone text node: markup routinely
    isolates a comma (``<em>Hello</em>, <strong>world</strong>!``), and
    character-class rules applied per node charged that comma and the
    exclamation mark to "symbol" — deleting grammar from the model's input.
    A segment keeps its punctuation because the segment as a whole has
    letters in it; a standalone symbol run still dies.
    """
    t = text.strip()
    if not t:
        return "whitespace"
    if is_pure_url(t):
        return "link"
    if not any(c.isalnum() for c in t):
        return "symbol"
    return None


# What an *unescaped* CSS class selector can match: an identifier — letters,
# digits, `-`, `_`, anything non-ASCII (CJK class names are legal idents),
# not starting with a digit — or a `--`-prefixed custom ident, where digits
# may follow immediately. A class token outside this grammar (`#`, `.`,
# `:`, a leading digit) is unreachable by any plain `.foo` selector, so no
# stylesheet shapes it — it is converter metadata, not a content signature.
# linear-algebra.epub is the measured case: tex4ht stuffs cross-reference
# targets into class attributes (`fcla-xml-2.30li6.xhtml#x7-6000__…`), 769 of
# its 1222 class tokens occur exactly once, and keying on them minted 1182
# ledger rows / 99 classification requests for one merged question's worth
# of content. Ident-only keying: 98 signatures, every styleable token kept.
_CSS_IDENT_RE = re.compile(
    r"^(?:--[-A-Za-z0-9_\u0080-\U0010ffff]*|-?[A-Za-z_\u0080-\U0010ffff][-A-Za-z0-9_\u0080-\U0010ffff]*)$"
)

# A CSS escape: `\HH…` (1–6 hex digits, one optional trailing whitespace
# swallowed — CRLF counting as one, per spec) or `\<any char>` literally.
_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|\\(.)", re.S)

# `.` followed by ident chars and/or escapes (a hex escape consumes one
# trailing whitespace, per spec): a class selector, wherever it
# appears. Declaration values that happen to start a number with `.`
# (`margin: .5em`) match too, but carry no backslash and are ignored by the
# one consumer, which only collects escaped selectors.
_CSS_CLASS_SELECTOR_RE = re.compile(
    r"\.((?:\\[0-9a-fA-F]{1,6}(?:\r\n|[ \t\r\n\f])?|\\.|[-A-Za-z0-9_\u0080-\U0010ffff])+)",
    re.S,
)


def _css_unescape(token):
    def _sub(m):
        if m.group(1) is not None:
            try:
                return chr(int(m.group(1), 16))
            except ValueError:  # beyond U+10FFFF
                return m.group(0)
        return m.group(2)

    return _CSS_ESCAPE_RE.sub(_sub, token)


def escaped_class_tokens(css_text):
    """Class tokens this stylesheet reaches only through escaped selectors.

    The guard on ident-only keying: a selector like ``.fcla\\.30li6\\#x7``
    proves the book really styles that non-ident token, so the token keeps
    its place in signatures even though no plain selector could match it.
    Unescaped selectors are not collected — their tokens pass the ident
    test on their own.
    """
    css_text = re.sub(r"/\*.*?\*/", " ", css_text, flags=re.S)
    # Quoted strings go too: `content: ".xref\#123"` is not a selector, and
    # leaving it in would smuggle its token into the keep-set. (A regex pass,
    # like all CSS reading here — declaration values outside strings can
    # still leak a token in, which errs toward keeping, never dropping.)
    css_text = re.sub(
        r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'", " ", css_text, flags=re.S
    )
    return {
        _css_unescape(m.group(1))
        for m in _CSS_CLASS_SELECTOR_RE.finditer(css_text)
        if "\\" in m.group(1)
    }


def _kept_classes(element, keep):
    """The class tokens that count as this element's shape, sorted.

    Sorted and complete, because neither the order nor the count of class
    tokens is semantic: ``class="a b"`` and ``class="b a"`` are the same
    element to CSS, and keying on the first token alone made them two
    different questions — and merged genuinely different elements that
    happened to share a first class.

    Filtered to CSS identifiers (plus ``keep``, the stylesheets' escaped
    exceptions), because a token no selector can reach describes no shape:
    see _CSS_IDENT_RE. An element whose every token is filtered away is a
    classless element — same signature, same "not nameable" verdict in
    _classed_inline_ancestors.
    """
    return sorted(
        c for c in element.get("class") or [] if c in keep or _CSS_IDENT_RE.match(c)
    )


def _signature(element, keep=frozenset()):
    """``tag`` or ``tag.class1.class2`` over the kept class tokens."""
    classes = _kept_classes(element, keep)
    if classes:
        return f"{element.name}." + ".".join(classes)
    return element.name


# Decoration a folio or a verse number routinely wears. Stripped from the
# ends before the numeral test, never from the middle: "1984 was a cold year"
# must stay one prose token sequence.
_NUMERAL_DECORATION = " \t\r\n[](){}<>.,;:!?*·§¶\"'‘’“”«»—–-−_/\\|"
# Separators *inside* a numeric run: "12-13", "1. 2. 3", "4/5".
_NUMERAL_SEPARATORS = re.compile(r"[\s.,;:/\-–—−]+")

# Roman numerals are deliberately NOT detected. Measured over the 45-book
# corpus, a strict canonical matcher produced five rows and four of them were
# wrong: `h3.groupletter` (an index's group letters C, D, I, L, M) and
# `td.character` (character specimens C, I, V, d, m) are alphabet labels that
# happen to spell numerals, and splitting them left A, B, E… in one row and
# C, D, I… in another — a worse partition than the mixed row it replaced.
# The one true hit was 2 units / 4 chars. Roman folios stay a known
# limitation; see docs/260813-fix-FOLIO_SIGNATURE_SUFFIX.md.


def _numeral_kind(text):
    """``"num"`` if this run is made of numbers rather than words, else None.

    Evidence for a *key*, never a verdict. Nothing here skips anything: a
    verse number is content, and schema 3 deleted the content heuristics
    that used to decide otherwise. What this restores is only the classifier's
    ability to answer the question at all — `<h3>190</h3>` and
    `<h3>BIBLIOGRAPHY</h3>` are one row without it, and no single verdict is
    right for both.

    ASCII digits only. `str.isdigit()` is true of ideographic and enclosed
    forms too, which filed jlreq's character-specimen table (`０`, `①`, `⓶`,
    `❸`) as page numbers — those are the book's subject matter, not its
    apparatus.
    """
    core = text.strip(_NUMERAL_DECORATION)
    if not core:
        return None
    tokens = [t for t in _NUMERAL_SEPARATORS.split(core) if t]
    if tokens and all(t.isascii() and t.isdigit() for t in tokens):
        return "num"
    return None


def _owner_numeral_kinds(runs):
    """{id(owner): kind} for owners whose every surviving run is that kind.

    Decided per *owner* rather than per run so that one element always
    answers to one row. The alternative splits an owner's runs across two
    keys, and an inline row's ``parent_key`` — which the disposition reads to
    ask whether any block holding its text survived — can then name a row
    that holds none of it.

    Mixed owners keep the bare signature: a run this cannot name is exactly
    the case the classifier should still see whole.
    """
    kinds = {}
    for owner, text in runs:
        key = id(owner)
        # A second run means this owner's text was cut by something rendering
        # between the pieces — an excluded <code>/<sup>, a nested block. Each
        # piece may read as a numeral while the sentence it came from does
        # not: epub30-spec's `0: <code>PK…</code>, 30: <code>mimetype</code>`
        # leaves the fragments "0:", ", 30:", ", 38:". A folio is a whole
        # element's text, so require that.
        kinds[key] = None if key in kinds else _numeral_kind(text)
    return {k: v for k, v in kinds.items() if v is not None}


# Whitespace, because a class token cannot contain any: `class="a b"` is two
# tokens, so no element can ever produce a signature holding this separator.
# `#` looked natural and was not safe — linear-algebra.epub carries 1152 real
# class names with `#` in them (`span.broken.fcla-xml-2.30li6.xhtml#x7-6000…`),
# and a suffix a document can spell itself is a key collision waiting to
# merge two different questions into one row.
_ROW_SIGNATURE_SEPARATOR = " #"


def _row_signature(element, kind, keep=frozenset()):
    """The ledger key's signature: element shape, plus what its text is made of."""
    signature = _signature(element, keep)
    return f"{signature}{_ROW_SIGNATURE_SEPARATOR}{kind}" if kind else signature


def _inline_hidden(element):
    """display:none via the style attribute, or the HTML ``hidden`` attribute.

    aria-hidden is deliberately NOT a signal: it hides from assistive tech
    only and is routinely set on perfectly visible content.
    """
    if element.has_attr("hidden"):
        return True
    style = element.get("style")
    if style:
        m = _CSS_DISPLAY_RE.search(style)
        return bool(m and m.group(1).lower() == "none")
    return False


def _ancestor_skip_reason(node, exclude_tags, resolver=None):
    hidden = False
    note = False
    for ancestor in node.parents:
        name = ancestor.name
        if name in NON_CONTENT_TAGS:
            return "non-content"
        if name in RUBY_ANNOTATION_TAGS:
            return "ruby"
        if name in exclude_tags:
            return "excluded-tag"
        epub_type = ancestor.get("epub:type") or ""
        if "pagebreak" in epub_type or "page-list" in epub_type:
            return "pagebreak"
        role = ancestor.get("role") or ""
        if role == "doc-pagebreak":
            return "pagebreak"
        if (
            any(tok in _NOTE_EPUB_TYPES for tok in epub_type.split())
            or role in _NOTE_ROLES
        ):
            note = True
        if not hidden and (
            (resolver is not None and resolver.display_of(ancestor) == "none")
            or _inline_hidden(ancestor)
        ):
            hidden = True
    if hidden and not note:
        # note-semantic content stays: popup-capable readers show CSS-hidden
        # footnote asides regardless of the stylesheet
        return "hidden"
    return None


def inline_subtree_root(node, resolver):
    """The outermost inline ancestor of a text node (below its block).

    Skip/translate is decided at this granularity: <span class="line_number">
    <span class="mr">I</span> <span class="mn">5</span></span> reads "I 5" as
    a whole and dies; <a><span>C</span><span>HAPTER </span><span>I</span></a>
    reads "CHAPTER I" as a whole and survives — including its roman numeral,
    which is content there, not apparatus.
    """
    root = node
    for ancestor in node.parents:
        if ancestor.name == "[document]" or resolver.is_block(ancestor):
            break
        root = ancestor
    return root


def _visible_text(root):
    """Subtree text for classification: ruby annotations excluded, invisible
    characters stripped, whitespace collapsed."""
    parts = []
    for node in root.descendants:
        if type(node) not in TEXT_NODE_TYPES:
            continue
        in_annotation = False
        for ancestor in node.parents:
            if ancestor.name in RUBY_ANNOTATION_TAGS:
                in_annotation = True
                break
            if ancestor is root:
                break
        if not in_annotation:
            parts.append(str(node))
    return _normalize_text("".join(parts))


def _separate_brs(root):
    """``one<br/>two`` must not read "onetwo": give each <br> a newline text
    node so unit text keeps the word boundary.  <wbr> is deliberately left
    alone (joining without a space is correct for word-break opportunities),
    as is <br> inside <pre>, where inserted whitespace would render."""
    for br in root.find_all("br"):
        if br.find_parent("pre") is None:
            br.insert_after("\n")


def _text_node_records(body, resolver, exclude_tags):
    """One document-order pass: every text node, its size, why it is skipped
    (if it is), and which block owns it."""
    records = []
    for node in body.descendants:
        if type(node) not in TEXT_NODE_TYPES:
            continue
        stripped = str(node).strip()
        if not stripped:
            # no accountable characters, but still glue inside its owner
            records.append(
                (node, 0, "whitespace", _nearest_block(node, resolver) or body)
            )
            continue
        reason = _ancestor_skip_reason(node, exclude_tags, resolver)
        owner = _nearest_block(node, resolver) or body
        records.append((node, len(stripped), reason, owner))
    return records


def _nearest_block(node, resolver, stop=None):
    for ancestor in node.parents:
        if stop is not None and ancestor is stop:
            return None
        if resolver.is_block(ancestor):
            return ancestor
    return None


# ----------------------------------------------------------- run barriers


def _renders_between(node, owner, resolver):
    """Does this retained-but-unowned text actually render between two runs?

    Hidden text and ruby annotations stay in the DOM without separating the
    words around them — furigana renders *above* its base, a display:none
    span renders nowhere — so neither may split a segment. Splitting on them
    would fragment exactly the books that use them most (Japanese verse,
    every EPUB with popup notes).
    """
    for ancestor in node.parents:
        if ancestor is owner:
            return True
        if (
            ancestor.name in RUBY_ANNOTATION_TAGS
            or ancestor.name in INVISIBLE_CONTAINERS
        ):
            return False
        if resolver.display_of(ancestor) == "none" or _inline_hidden(ancestor):
            return False
    return True


def _marker_candidate(element, owned_ids, owner, resolver):
    """Can this inline element be replaced by an atomic marker?

    Only protected content that renders *something*, holds none of this
    owner's translatable text, and is short enough to stand in a sentence:
    an excluded ``<code>``, a ``<sup>`` note reference, an ``<img>``, an
    inline signature a plan decision skipped. Everything else keeps the
    barrier it has today — a nested block or a ``<br>`` genuinely separates
    the text around it, and a long excluded listing appended at the end of a
    translation (what a dropped marker costs) would be worse than the split.

    "Short enough" is measured against prose. Content with no word in it —
    a URL, a spaced-out formula — is one atom however long it renders, so it
    is measured against the far looser wordless cap instead (see
    ``markers.is_wordless``). Capping those on rendered length is what cut 36
    sentences in half across the corpus.
    """
    if any(
        id(n) in owned_ids for n in element.descendants if type(n) in TEXT_NODE_TYPES
    ):
        return False
    rendered = _visible_text(element)
    cap = (
        INLINE_MARKER_WORDLESS_MAX_CHARS
        if is_wordless(rendered)
        else INLINE_MARKER_MAX_CHARS
    )
    if len(rendered) >= cap:
        return False
    if element.name in RENDERED_VOID_TAGS:
        return True
    holds_void = False
    for node in element.descendants:
        if not isinstance(node, Tag):
            continue
        if resolver.is_block(node) or node.name == "br":
            # a genuine barrier: it separates the text around it, and a
            # token cannot stand in for a line break
            return False
        if node.name in RENDERED_VOID_TAGS:
            holds_void = True
    if holds_void:
        # `<a href="full.jpg"><img src="thumb.jpg"/></a>`: the wrapper owns no
        # translatable text and renders exactly what the replaced element
        # renders, so the *wrapper* is the marker source. Taking the <img>
        # alone (what rejecting the anchor here used to do) restores the
        # image without its link, which single-translate mode then writes
        # into the book.
        return True
    # It has to render between the runs to be worth a placeholder at all: a
    # hidden span or a ruby annotation is not a barrier today and must not
    # become a token either.
    return any(
        type(n) in TEXT_NODE_TYPES
        and str(n).strip()
        and _renders_between(n, owner, resolver)
        for n in element.descendants
    )


def _iter_owner_events(owner, owned_ids, resolver):
    """Walk one owner's own inline content, in document order.

    Yields ``(kind, node, barrier)`` where kind is:

    ``owned``      a text node this owner's segments are made of;
    ``glue``       whitespace — carried into segment text so words do not
                   merge across inline tag boundaries;
    ``invisible``  retained text that renders nothing here (hidden, ruby
                   annotation, <script>): it neither joins the text nor
                   separates it, but its surrounding whitespace still does;
    ``marker``     a short protected inline *element* (see
                   ``_marker_candidate``): it used to be a ``skipped``
                   barrier, and is now a placeholder token inside the run.

    Text under a descendant block belongs to another owner and is not
    yielded at all; crossing one only records a barrier.

    ``barrier`` is what makes two owned runs *non-adjacent in the rendered
    document*, so one translation written across both would land in the
    wrong place. Three kinds:

    ``block``    a descendant block element — its text belongs to another
                 owner and renders between these two runs;
    ``skipped``  a retained node that renders between them without being in
                 either one (skip-classified visible text, an excluded
                 <code>, a rendered void like <img>);
    ``br``       a line break outside <pre>.

    Whitespace-only text never forms a barrier: it is glue, and gluing is
    exactly what keeps words apart across inline tags.

    Inline *markup* boundaries are deliberately not barriers. Splitting
    ``See <a href="ch3">chapter 3</a> for details.`` into three would
    fragment prose at every cross-reference — common in exactly the
    reference books this mode exists for — and each fragment translates
    worse than the sentence. Placement is solved instead by the insertion
    container rule; the cost is that single-translate mode cannot keep
    inline link markup *inside* a rewritten sentence (bilingual mode keeps
    the original, links and all). Preserving it needs the placeholder
    protocol the 260811 review ranked highest-complexity and did not
    recommend for v1.
    """
    state = {"pending": None}

    def walk(element):
        for child in element.children:
            if isinstance(child, Tag):
                if resolver.is_block(child):
                    # a nested block owns its own text and renders between
                    # this owner's runs
                    state["pending"] = state["pending"] or "block"
                    continue
                if child.name == "br":
                    if child.find_parent("pre") is None:
                        state["pending"] = state["pending"] or "br"
                    continue
                if _marker_candidate(child, owned_ids, owner, resolver):
                    # deliberately no barrier: the token *is* the placement
                    yield "marker", child, None
                    continue
                if child.name in RENDERED_VOID_TAGS:
                    # Replaced elements usually hold nothing, but <canvas>,
                    # <object>, <video> and <iframe> may carry fallback text
                    # that a reading system without the feature *does* show.
                    # It is real content: it has to be reachable, and it has
                    # to be accounted for. A barrier on each side keeps it
                    # separate from the prose it interrupts.
                    state["pending"] = state["pending"] or "skipped"
                    if any(
                        id(n) in owned_ids
                        for n in child.descendants
                        if type(n) in TEXT_NODE_TYPES
                    ):
                        yield from walk(child)
                        state["pending"] = state["pending"] or "skipped"
                    continue
                yield from walk(child)
                continue
            if type(child) not in TEXT_NODE_TYPES:
                continue
            if id(child) in owned_ids:
                barrier = state["pending"]
                state["pending"] = None
                yield "owned", child, barrier
            elif not str(child).strip():
                yield "glue", child, None
            elif _renders_between(child, owner, resolver):
                state["pending"] = state["pending"] or "skipped"
            else:
                yield "invisible", child, None

    yield from walk(owner)


def _owner_segments(owner, owned_ids, resolver, ordinals=None):
    """Split one owner's owned text into maximal barrier-free runs.

    Returns ``[(nodes, text, markers), ...]`` in document order. Each run is a
    place in the document a translation can actually be written back to;
    ``markers`` is the ordered ``{token: source element}`` map of the atomic
    placeholders planted in ``text`` (empty for the ordinary run).

    A marker is only planted *between* two owned text nodes of the same run —
    exactly where a barrier used to cut the sentence. One before the run's
    first node or after its last was never a barrier in effect, and planting
    it there would move protected content the write-back has no better place
    for.
    """
    ordinals = ordinals if ordinals is not None else Ordinals()
    segments = []
    nodes, parts, pending = [], [], []
    for kind, node, barrier in _iter_owner_events(owner, owned_ids, resolver):
        if kind == "owned":
            if barrier is not None and nodes:
                segments.append((nodes, parts))
                nodes, parts = [], []
            else:
                parts.extend(pending)
            pending = []
            nodes.append(node)
            parts.append(str(node))
        elif not nodes:
            # leading whitespace of a run carries no separation of its own
            continue
        elif kind == "marker":
            # held back: a marker with no owned text after it in this run
            # was never a barrier, and has no place to be restored to
            pending.append(node)
        elif kind == "glue":
            (pending if pending else parts).append(str(node))
        else:  # invisible: contributes no characters, may still separate
            _append_glue(pending if pending else parts, node)
    if nodes:
        segments.append((nodes, parts))
    return [_resolve_segment(ns, ps, ordinals) for ns, ps in segments]


def _resolve_segment(nodes, parts, ordinals):
    """Turn a run's collected parts into ``(nodes, text, markers)``.

    Tokens are allocated last, against the run's own finished text: a book
    that prints ``⟦code1⟧`` verbatim gets a renumbered placeholder, so every
    token planted here occurs exactly once in what is sent (BabelDOC's
    collision avoidance).
    """
    literal = _normalize_text("".join(p for p in parts if isinstance(p, str)))
    if not any(isinstance(p, Tag) for p in parts):
        return nodes, literal, {}
    markers = {}
    out = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
            continue
        token = ordinals.allocate(part.name, occupied=literal, taken=markers)
        markers[token] = part
        out.append(token)
    return nodes, _normalize_text("".join(out)), markers


def _append_glue(parts, node):
    """A skipped node that carried surrounding whitespace still separates words.

    ``he <em>walks</em> [<em>back and forth</em>,]`` — the " [" node is skipped
    as a symbol, and dropping it whole would yield "walksback and forth". Only
    the separation survives, never the skipped characters themselves.
    """
    raw = str(node)
    if raw == raw.strip():
        return
    last = parts[-1] if parts else None
    if isinstance(last, str) and last[-1:].isspace():
        return
    parts.append(" ")


def element_segments(element, resolver, exclude_tags=DEFAULT_EXCLUDE_TAGS):
    """The translatable segments this element owns, statelessly recomputed.

    Same rules the partition uses, over one element: text belonging to a
    nested block is another owner's, ancestor-skipped text is nobody's, and
    what is left splits at run barriers.
    """
    _separate_brs(element)
    owned = []
    for node in element.descendants:
        if type(node) not in TEXT_NODE_TYPES:
            continue
        if not str(node).strip():
            continue
        if _nearest_block(node, resolver, stop=element) is not None:
            continue
        if _ancestor_skip_reason(node, exclude_tags, resolver) is None:
            owned.append(node)
    owned_ids = {id(n) for n in owned}
    return [
        (nodes, text)
        for nodes, text, _markers in _owner_segments(element, owned_ids, resolver)
        if classify_skip(text) is None
    ]


def unit_clean_text(element, resolver, exclude_tags=DEFAULT_EXCLUDE_TAGS):
    """An element's translatable text, all its segments joined.

    Kept for verification and tests: a single-segment element (the ordinary
    case) recomputes exactly its unit's text.
    """
    return " ".join(
        text for _nodes, text in element_segments(element, resolver, exclude_tags)
    )


# -------------------------------------------------------------- partition


@dataclass
class Unit:
    """One contiguous run of an owner's text: a place a translation fits.

    Not "a block's text" — a block interrupted by a nested paragraph owns
    two runs, and writing one translation across both put the second half
    before the paragraph that separated them.
    """

    element: object
    file_name: str
    signature: str
    text: str
    chars: int
    group_id: int = None
    # tokens in `text`, filled in by `unit_tokens` the first time a
    # token-budget grouping asks; None until then, and on every run that
    # never asks
    token_count: int = None
    nodes: list = None  # the exact text nodes this unit owns (same soup)
    run_index: int = 0  # which of its owner's runs, in document order
    ordinal: int = 0  # position among the file's units, in document order
    # how many runs the owner produced in total, counting ones this plan
    # dropped: a translated *clone* of the owner is only safe when the owner
    # holds exactly one run, and a dropped run still renders between the
    # others, so it counts here even though it never became a unit
    owner_runs: int = 1
    # the document's display resolver: insertion has to ask the same
    # block/inline questions the partition asked, and asking a different
    # cascade would place the translation somewhere the plan never meant
    resolver: object = None
    # ordered {marker token: source element} for the atomic placeholders in
    # `text`. Empty for the ordinary unit; the write-back replaces each token
    # with a clone of its element.
    markers: dict = field(default_factory=dict)
    shared_tail: bool = False

    @property
    def key(self):
        return make_key("block", self.signature)


@dataclass
class FilePlan:
    file_name: str
    units: list = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    total_chars: int = 0
    # the document's own resolver, kept so callers can re-ask structural
    # questions (barriers, block-ness) about this file's units without
    # rebuilding the CSS cascade
    resolver: object = None
    # every unit the document partitions into, *before* any decision is
    # applied — the ledger is built from these, so a skipped signature keeps
    # its row, its evidence and its provenance
    all_units: list = field(default_factory=list)
    # one entry per classed inline element that owns text: the rows through
    # which line numbers, sigla and other in-sentence apparatus can be ruled
    # on without hard-coding what their class names mean
    inline_rows: list = field(default_factory=list)


class UnsafeSingleTranslateError(Exception):
    """Flat replacement would write this unit's translation into the wrong
    place in the document."""


def is_simple_owner(element, resolver):
    """Can this element be cloned to carry a translated copy?

    Only when nothing block-level lives inside it. Cloning a wrapper that
    contains a nested paragraph duplicates that paragraph's text into the
    copy and drops the translation somewhere after the whole wrapper —
    which is how ``<div>Before <p>x</p> After.</div>`` came out with its
    two halves reordered. <body> and <html> are never cloneable at all: a
    document with two <body> elements is not a document.
    """
    if element.name in ("body", "html"):
        return False
    return not any(
        isinstance(child, Tag) and resolver.is_block(child)
        for child in element.descendants
    )


def file_segment_hazards(fp):
    """Every unit of a file that cannot be written back where its text is.

    Yields ``(unit, hazards)``. One walk per *owner*, not per unit: asking
    each unit separately re-walks its owner's whole subtree, which is
    quadratic where it matters most — `mahabharata.epub` hangs a book that
    hangs 158,000 verse lines directly off <body>, half of them spanning
    more than one text node.

    The check is exact rather than approximate: re-segmenting the owner from
    the units' own nodes must reproduce the units. Text that was dropped
    (a symbol-only run, a skipped signature) stays in the document and
    therefore still separates what surrounds it, so the boundaries line up.
    """
    by_owner = {}
    for unit in fp.units:
        entry = by_owner.setdefault(id(unit.element), (unit.element, []))
        entry[1].append(unit)

    for element, units in by_owner.values():
        owned = {id(n) for unit in units for n in unit.nodes}
        expected = [
            [id(n) for n in nodes]
            for nodes, _text, _markers in _owner_segments(element, owned, fp.resolver)
        ]
        actual = [[id(n) for n in unit.nodes] for unit in units]
        if expected == actual:
            continue
        # Something spans a boundary. Report per unit so the message names
        # the text, not just the file.
        boundaries = {tuple(run) for run in expected}
        for unit in units:
            if tuple(id(n) for n in unit.nodes) not in boundaries:
                yield unit, ["noncontiguous"]


def _classed_inline_ancestors(node, owner, keep=frozenset()):
    """Inline elements between a text node and its owner that carry a class.

    A class is what makes an inline element *nameable* — something a verdict
    can be about, and something the same book uses consistently. Classless
    ``<em>``/``<b>`` are typography, not apparatus, and asking about them
    would fill the ledger with rows nobody can act on. Kept classes only:
    an element whose every token the ident filter drops is a classless
    element here too, or the filter would mint the very rows it exists to
    prevent (`inline:span` for junk-classed spans, none for bare ones).

    Every level is listed, not just the outermost: a ``span.line-no`` inside
    a classless ``<a>`` is exactly the apparatus this exists to catch.
    """
    found = []
    for ancestor in node.parents:
        if ancestor is owner:
            break
        if _kept_classes(ancestor, keep):
            found.append(ancestor)
    return found


def _action_of(decision):
    if isinstance(decision, tuple):
        return decision[0]
    return decision


def _skip_reason(decision):
    decided_by = decision[1] if isinstance(decision, tuple) else None
    return "llm-excluded" if decided_by == "llm" else "user-excluded"


def _inline_override_for(node, owner, overrides, keep=frozenset()):
    """The skip reason an inline verdict imposes on this text, or None.

    Outermost wins: once an enclosing subtree is skipped, what its inner
    spans would have said no longer applies to text that is already gone.
    """
    for element in reversed(_classed_inline_ancestors(node, owner, keep)):
        decision = overrides.get(make_key("inline", _signature(element, keep)))
        if _action_of(decision) == "skip":
            return _skip_reason(decision)
    return None


def partition_soup(
    soup,
    resolver,
    file_name,
    exclude_tags=DEFAULT_EXCLUDE_TAGS,
    overrides=None,
    keep_classes=frozenset(),
):
    """Partition every text node of a document into segments and skip reasons.

    ``overrides`` maps scoped ledger keys (``block:p.note``) to a decision
    tuple ``(action, decided_by)``. Applied last, so ``fp.all_units`` still
    holds everything the document partitions into and the ledger can record
    a decision about text that this run will not translate.

    ``keep_classes`` is the book-global set of non-ident class tokens the
    stylesheets reach through escaped selectors (BookCss.keep_classes).
    Book-global on purpose: signatures are keys across every document, so
    the same element must key the same everywhere.
    """
    fp = FilePlan(file_name=file_name, resolver=resolver)
    body = soup.body or soup
    _separate_brs(body)

    overrides = overrides or {}
    records = _text_node_records(body, resolver, exclude_tags)

    # Inline rows are collected over every classed inline element that owns
    # text, *before* any verdict is applied — same reason the block ledger
    # is: a skipped signature must keep its row and its provenance.
    inline_seen = {}
    for node, chars, reason, owner in records:
        if reason is not None or not chars:
            continue
        for element in _classed_inline_ancestors(node, owner, keep_classes):
            entry = inline_seen.setdefault(
                id(element),
                {
                    "element": element,
                    "signature": _signature(element, keep_classes),
                    "owner": owner,
                    "chars": 0,
                    "parts": [],
                },
            )
            entry["chars"] += chars
            entry["parts"].append(str(node))
    position = {}
    owners, owner_order = {}, []
    removed_ids = {}
    for index, (node, chars, reason, owner) in enumerate(records):
        position[id(node)] = index
        fp.total_chars += chars
        if reason is None and chars:
            # An inline verdict removes the subtree's text before segments
            # are formed: what stays in the document renders between the
            # runs around it, which is exactly what a barrier means.
            removed_by = _inline_override_for(node, owner, overrides, keep_classes)
            if removed_by is not None:
                removed_ids.setdefault(id(owner), set()).add(id(node))
                reason = removed_by
        if reason is not None:
            if chars:
                fp.skipped[reason] += chars
            continue
        key = id(owner)
        if key not in owners:
            owners[key] = (owner, [])
            owner_order.append(key)
        owners[key][1].append(node)

    # Segments are emitted per owner but ordered by where they *start* in the
    # document: an owner interrupted by a nested block contributes runs on
    # both sides of it, and collecting owner-first would order them
    # div/0, div/1, p instead of div/0, p, div/1 — which is the order every
    # positional consumer (checkpoints, context windows, --test) then means.
    found = []
    # Marker ordinals are unique per document, which makes them unique inside
    # any one request: a request never spans two documents, and grouping
    # (which decides what shares a request) happens after this.
    ordinals = Ordinals()
    numeral_kinds = {}
    shared_tails = set()
    for key in owner_order:
        owner, nodes = owners[key]
        owned_ids = {id(n) for n in nodes}
        segments = _owner_segments(owner, owned_ids, resolver, ordinals)
        # A verdict belongs to the original block. Removing an inline
        # label from "Page 42" must not turn it into a new #num question.
        evidence = segments
        if key in removed_ids:
            evidence = _owner_segments(owner, owned_ids | removed_ids[key], resolver)
        numeral_kinds.update(
            _owner_numeral_kinds(
                (owner, text) for _, text, _ in evidence if classify_skip(text) is None
            )
        )
        # Adjacent runs can end inside the same wrapper (e.g. em
        # containing a br). The first must not be inserted after both.
        for left, right in zip(segments, segments[1:]):
            if inline_subtree_root(left[0][-1], resolver) is inline_subtree_root(
                right[0][-1], resolver
            ):
                shared_tails.add(id(left[0][-1]))
        for run_index, (seg_nodes, text, markers) in enumerate(segments):
            found.append(
                (
                    position[id(seg_nodes[0])],
                    owner,
                    run_index,
                    len(segments),
                    seg_nodes,
                    text,
                    markers,
                )
            )
    found.sort(key=lambda s: s[0])

    for _pos, owner, run_index, owner_runs, seg_nodes, text, markers in found:
        chars = sum(len(str(n).strip()) for n in seg_nodes)
        reason = classify_skip(text)
        if reason is not None:
            fp.skipped[reason] += chars
            continue
        fp.all_units.append(
            Unit(
                element=owner,
                file_name=file_name,
                signature=_row_signature(
                    owner, numeral_kinds.get(id(owner)), keep_classes
                ),
                text=text,
                chars=chars,
                nodes=seg_nodes,
                run_index=run_index,
                owner_runs=owner_runs,
                resolver=resolver,
                markers=markers,
                shared_tail=id(seg_nodes[-1]) in shared_tails,
            )
        )

    # Inline rows are emitted here, after the owners' kinds are known, so that
    # `parent_key` names the same row the owner's units carry.
    for entry in inline_seen.values():
        fp.inline_rows.append(
            {
                "signature": entry["signature"],
                "chars": entry["chars"],
                "text": _normalize_text("".join(entry["parts"])),
                "parent_key": make_key(
                    "block",
                    _row_signature(
                        entry["owner"],
                        numeral_kinds.get(id(entry["owner"])),
                        keep_classes,
                    ),
                ),
                # Resolved here, while the element is still in hand: the row
                # outlives it, and a `@media (max-width: 600px) {display:none}`
                # on span.line-no is exactly the evidence an inline verdict
                # turns on. Block rows get this too, from their own elements.
                "conditional_css": (
                    resolver.conditions_for(entry["element"])
                    if getattr(resolver, "conditional", None)
                    else []
                ),
            }
        )

    fp.units = list(fp.all_units)
    if overrides:
        kept = []
        for unit in fp.units:
            decision = overrides.get(unit.key)
            if _action_of(decision) == "skip":
                fp.skipped[_skip_reason(decision)] += unit.chars
            else:
                kept.append(unit)
        fp.units = kept
    for ordinal, unit in enumerate(fp.units):
        unit.ordinal = ordinal

    return fp


# ---------------------------------------------------------------- batching

# A batch is a *transport* shape, not a claim about genre. The stanza-shaped
# "poetry window" this replaces asked three structural questions — same tag,
# same parent, a minority stanza-head class — and answered "no" for most of
# the short text a book actually holds: a heading followed by two short
# paragraphs, a run of list items with a caption in the middle, prose broken
# into short lines. All of it is the same request-sized question, and a
# false batch costs nothing: its members still translate individually, they
# merely share one request.
SHORT_UNIT_CHARS = 70
# Characters a single request may carry from a batch. A group of eight
# sixty-character lines is a different request from eight four-character
# ones, and only the character cap tells them apart.
GROUP_MAX_CHARS = 500

# ---------------------------------------------------------------------------
# The four numbers below are OWNER-SET SAFETY MARGINS (260907), not measured
# optima, and the comments must keep saying so. What is measured is written
# out beside each of them; what the owner chose over that measurement is
# written out too. Do not re-tune any of them into "what the eval said" — the
# eval is the price tag on this decision, not the argument for it.
#
# The ruling, in the owner's terms: a fault means the model could not hold
# the request together, and a translation that came back shifted against its
# source is not a cost problem, it is a wrong book. Schema support is an
# *endpoint* property — a gateway either verifies a schema or does not — and
# says nothing about whether the model behind it follows instructions well
# enough to enumerate 32 segments in order. So the margins are sized for the
# model that cannot, and every route pays for that, including the ones that
# would have been fine. The price is real and is recorded in the branch's
# eval; the owner made the trade knowing it.
# ---------------------------------------------------------------------------

# Units one *general* (token-budget) group may carry.
#
# Measured: the 260905 fault-emergence sweep (923 requests, four books, two
# models, every cell read back out of the produced EPUB) found the first
# content fault at **64 effective units in one request** — 9.4% of the slots
# of a prose-dense book came back shifted against their sources — and none at
# any lower cap on any book. That measurement put the default at 32, half of
# the onset.
#
# Chosen: 16, a quarter of the onset. Not because 32 was measured faulty —
# it was not — but because the sweep's arms cannot speak for the models this
# default has to survive, and a shifted slot is a wrong book rather than an
# expensive one. Half of a single observed onset is a thin margin to hang
# every route's correctness on.
#
# What the sweep also showed, and what is unchanged: the unit count is only
# half the story. 4705 tokens in 48 units was clean, 3563 tokens in 64 units
# faulted, and 64 units of short verse lines were clean on three books. The
# risk tracks *segments x output length* — how long an enumeration the model
# has to hold across its own generation — so `--accumulated_num`'s token
# budget is what actually caps the content of a request, and this is the
# safety net behind it rather than the primary limit. Which is why the token
# budgets below moved by the same factor: halving one axis alone would have
# left the other where it was.
GENERAL_GROUP_MAX_UNITS = 16
# What a request carries when the endpoint is below strict decoding. Half,
# because both content regressions the 260905 json_object eval found were
# large batches, and a probe verdict cannot tell such an endpoint apart in
# advance (both corrupting arms probed `strict`). Derived rather than typed
# so the halving survives a change to the cap above — and the emergence sweep
# is a second reason to keep the margin exactly here: on the sub-strict path
# the *strong* model misaligned more often than the weak one (5 recoveries
# across 6 prose cells against 2 across 9), so this is a format-compliance
# margin, not a competence one. Applied where the verdict is known — at
# request time, in the loader — not to the partition, which has to describe
# the book rather than the endpoint that happens to run it.
#
# The halving is measured in its *reason* and unmeasured in its *size*; it
# now lands on 8 because the cap above moved, which is the point of leaving
# it derived.
SUBSTRICT_GROUP_MAX_UNITS = GENERAL_GROUP_MAX_UNITS // 2

# The grouping budget plan mode assumes when `--accumulated_num` was not
# typed. Named for the session run it was measured on, and since 260906 the
# default for *every* plan run: a plan run without one asked one request per
# paragraph: 45,010 requests for the 209,021 units of the 45-book epub-sample
# corpus, against 8,689 at the earlier 1600-token floor on a schema-verified
# route and 21,065 below strict decoding (measured 260906; the counts fall
# further at this floor — the unit cap binds sooner). Session mode is
# simply where the bill is most obviously wrong — the history is re-read at
# the endpoint's cache rate there, so the run pays by request count.
#
# Measured: the 260906 weak-model B sweep (gpt-4o-mini and deepseek-chat,
# prose and verse, every cell read back from the produced epub) ran
# 1600–4800 **clean** at the then-32-unit cap. No fault onset was found on
# the B axis at all — 4800 is only the largest value anyone tried, not an
# edge — so unlike the unit cap there is no measured number to take a
# fraction of. The old 2400 took a half-margin off 4800 anyway, which
# borrowed a shape from a measurement that did not exist here.
#
# Also measured, and pointing the other way: per-content-token cost falls
# monotonically with request size — 15.5 input-equivalents at 800 against
# 12.3 at 1600 (260905 session-cost eval). A *smaller* budget is the
# expensive direction, and this change picks it deliberately.
#
# Chosen: 1200, owner ruling 260907. Below everything the sweep exercised,
# and below the cost knee the 260905 eval measured. The reasoning is the
# ruling's: the sweep's clean range says those two models held together
# there, not that the models this default meets will, and paying ~26% more
# per content token is the cheaper mistake of the two available. A run that
# wants the measured-cheap end can still type `--accumulated_num`; a run
# that gets a shifted slot cannot untype it.
#
# The other reason it is 1200 rather than something in between: the unit cap
# above halved, and a request is risky by segments x output length. Moving
# one axis without the other would have left the budget as the binding
# constraint at the old size and the change would have bought less than it
# cost. These two numbers are one decision.
SESSION_BUDGET_FLOOR = 1200
# The ceiling caps the fat-prompt growth term below. Proportional to the
# floor, at the same 4:3 ratio it has always had — 1600, where the old pair
# was 2400/3200. It is a clamp on how far a fat custom `--prompt` may push
# the budget up, so it inherits the floor's margin rather than carrying an
# argument of its own; 1600 is also inside the 260906 sweep's measured-clean
# range, for whatever that is worth at the smaller unit cap. (The 2000
# ceiling before that pair came from the 260904 char-denominated degradation
# eval, run before the unit cap and the marker guards existed.)
SESSION_BUDGET_CEILING = 1600
# What a request carries when the endpoint is below strict decoding, for the
# same reason and off the same verdict `SUBSTRICT_GROUP_MAX_UNITS` reads:
# both content regressions the 260905 json_object eval found were large
# batches, and a probe verdict cannot tell such an endpoint apart in advance.
#
# **Typed, not derived, and this is the one place the arithmetic is broken on
# purpose.** `SESSION_BUDGET_FLOOR // 2` would give 600; the owner set 800
# (260907) instead, so the halving no longer holds here and must not be
# restored. The floor above already absorbed the conservative move — going
# from 2400 to 1200 — and halving a floor that has itself just halved would
# have compounded two margins into one number and left the sub-strict path
# paying for the same caution twice. 800 is where the owner stopped: still a
# real margin under the floor, still the bottom of the 260905 cost curve's
# measured range (15.5 input-equivalents per content token at 800 — the most
# expensive rung anyone measured), and no further.
#
# Nothing here is measured except that cost: no B-axis fault onset was ever
# found, on this tier or any other. It is a chosen margin over an unobserved
# edge, sized by judgement.
SUBSTRICT_BUDGET_FLOOR = 800


def session_token_budget(prompt_overhead=None):
    """The plan-mode grouping budget, given this run's prompt overhead.

    Prompts are user-customisable, and a fat prompt is paid for once per
    request whatever the request carries — so the budget has to grow with it
    or the overhead's share of the bill grows instead. The `3 *` term keeps
    the fixed overhead under about a third of a request.

    `prompt_overhead` is the run's own measured prompt tokens, or None when
    nothing could measure them (no translator yet, a route that has no
    prompt, a measurement that raised). Then the floor rules, which is the
    right answer for the default prompts: they measure well under the floor's
    third anyway.
    """
    return int(
        min(
            max(SESSION_BUDGET_FLOOR, 3 * (prompt_overhead or 0)),
            SESSION_BUDGET_CEILING,
        )
    )


def substrict_token_budget(prompt_overhead=None):
    """The same budget, for an endpoint below strict decoding.

    Half, then floored at `SUBSTRICT_BUDGET_FLOOR`. Since the 260907 ruling
    that floor is a typed 800 rather than half of `SESSION_BUDGET_FLOOR`
    (which would be 600), so for the stock prompts the *floor* is what binds
    here, not the halving — see the constant for why the owner stopped
    short of compounding the two margins. Clamping to the unhalved floor
    instead would make the two route classes identical for the stock prompt,
    which is the one case the split exists for.
    """
    return max(SUBSTRICT_BUDGET_FLOOR, session_token_budget(prompt_overhead) // 2)


# The three route classes an untyped `--accumulated_num` defaults by, and
# what the run calls each one out loud.
#
# "session" is not a fourth derivation, it is the *first* one: the budget
# `--use_context session` has shipped with since 260905, measured on that
# eval and left exactly as it was. It sits above the endpoint question on
# purpose — a session run's bill is its request count whatever the endpoint
# decodes, the number was evaluated as a whole, and quietly halving it on the
# codex route (which offers no schema verdict at all) would change a shipped,
# measured default under cover of a new one.
BUDGET_ROUTES = {
    "session": "session run",
    "schema": "schema-verified endpoint",
    "substrict": "endpoint below strict decoding",
}


def derived_token_budget(prompt_overhead=None, route="schema"):
    """The untyped `--accumulated_num` default, by route class.

    One function so the loader and the dry-run preview cannot disagree about
    which derivation applies where.
    """
    if route == "substrict":
        return substrict_token_budget(prompt_overhead)
    return session_token_budget(prompt_overhead)


def plan_budget_notice(prompt_overhead=None, route=None):
    """The one line a plan run prints about the budget it derived.

    Shared so the dry-run preview and the run itself cannot drift apart —
    the same reason `compact_budget_notice` is shared, and it derives from
    the same overhead rather than being handed a number, so the sentence and
    the grouping cannot be computed two different ways.

    `route` is a key of `BUDGET_ROUTES`, or None for "no endpoint to ask
    yet" — the dry run's case, which names both numbers rather than
    promising one the run may not use.
    """
    if route is None:
        return (
            f"plan grouping: budget "
            f"{derived_token_budget(prompt_overhead, 'schema')} tokens per "
            f"request on a schema-verified endpoint, "
            f"{derived_token_budget(prompt_overhead, 'substrict')} below "
            f"strict decoding (derived; --accumulated_num overrides)"
        )
    return (
        f"plan grouping: budget "
        f"{derived_token_budget(prompt_overhead, route)} tokens per "
        f"request ({BUDGET_ROUTES[route]}; derived, --accumulated_num "
        f"overrides)"
    )


def unit_tokens(unit):
    """Tokens in a unit's text, counted once and remembered on the unit.

    `num_tokens_from_text`'s own encoding (cl100k_base) and nothing else:
    grouping has to be a property of the book, so that the same book
    partitions into the same requests whichever endpoint runs it, and so
    that `--accumulated_num` means the same thing here as it does in tag
    mode, which counts the same way.
    """
    if unit.token_count is None:
        unit.token_count = num_tokens_from_text(unit.text)
    return unit.token_count


def assign_batches(
    units,
    group_size=8,
    next_group_id=0,
    token_budget=None,
    max_units=GENERAL_GROUP_MAX_UNITS,
):
    """Group consecutive units so they share one request.

    Without `token_budget` (None), a run is consecutive units of fewer than
    `SHORT_UNIT_CHARS` characters, whatever their tag or parent. A run of two
    or more is cut into groups at `group_size` units **and** at
    `GROUP_MAX_CHARS` characters, whichever comes first; each group gets a
    `group_id`. A long unit is its own request (`group_id` stays None) and
    ends the run around it. `max_units` does not apply to this path — the
    short-run grouping has always been bounded by `group_size` instead.

    With `token_budget` (plan mode's `--accumulated_num N`), *any*
    consecutive units are packed — mixed lengths, prose included — greedily
    to at most N tokens and at most `max_units` units (`--max-batch-units`,
    defaulting to `GENERAL_GROUP_MAX_UNITS`). A unit that is over budget on
    its own stays solo. Either way a group of one keeps `group_id` None, so
    the single-translate path is untouched.

    Returns the next unused group id. A pure function of unit order and
    text, so the same book always partitions into the same requests.
    """
    if token_budget is not None:
        # 0 is the off switch (`--accumulated_num 1`): a budget nothing
        # fits leaves every unit its own request — the short-run rule below
        # must not quietly take over, or "off" still groups.
        if token_budget <= 0:
            return next_group_id
        return _assign_general_batches(units, token_budget, next_group_id, max_units)

    def emit(run):
        nonlocal next_group_id
        if len(run) < 2:
            return
        group, total = [], 0
        for unit in run:
            if group and (
                len(group) >= group_size or total + unit.chars > GROUP_MAX_CHARS
            ):
                for member in group:
                    member.group_id = next_group_id
                next_group_id += 1
                group, total = [], 0
            group.append(unit)
            total += unit.chars
        for member in group:
            member.group_id = next_group_id
        next_group_id += 1

    run = []
    for unit in units:
        if unit.chars < SHORT_UNIT_CHARS:
            run.append(unit)
            continue
        emit(run)
        run = []
    emit(run)
    return next_group_id


def _assign_general_batches(
    units, token_budget, next_group_id, max_units=GENERAL_GROUP_MAX_UNITS
):
    """Pack any consecutive units into requests of `token_budget` tokens."""
    group, total = [], 0

    def close():
        nonlocal next_group_id
        if len(group) < 2:
            return
        for member in group:
            member.group_id = next_group_id
        next_group_id += 1

    for unit in units:
        tokens = unit_tokens(unit)
        if group and (len(group) >= max_units or total + tokens > token_budget):
            close()
            group, total = [], 0
        if tokens > token_budget:
            # Over budget with nothing open beside it: its own request, and
            # a group cannot be started on it.
            continue
        group.append(unit)
        total += tokens
    close()
    return next_group_id


def partition_file(
    soup,
    resolver,
    file_name,
    exclude_tags=DEFAULT_EXCLUDE_TAGS,
    overrides=None,
    poetry_group_size=8,
    next_group_id=0,
    token_budget=None,
    max_units=GENERAL_GROUP_MAX_UNITS,
    keep_classes=frozenset(),
):
    """partition_soup + grouping; the one entry point loaders use."""
    fp = partition_soup(
        soup,
        resolver,
        file_name,
        exclude_tags=exclude_tags,
        overrides=overrides,
        keep_classes=keep_classes,
    )
    next_group_id = assign_batches(
        fp.units,
        group_size=poetry_group_size,
        next_group_id=next_group_id,
        token_budget=token_budget,
        max_units=max_units,
    )
    return fp, next_group_id


# ------------------------------------------------------------------- plan


def planning_settings(exclude_tags, only_files=None, exclude_files=None):
    """Canonical settings whose selected occurrence evidence depends on them.

    The group size is deliberately absent: it decides how many units share a
    request, never which units exist or what a row's evidence says, so
    changing it used to invalidate a fully decided plan for nothing. The plan
    JSON keeps its own `poetry_group_size` key (schema compatibility) — it is
    simply not part of this comparison.
    """
    return {
        "exclude_tags": sorted(exclude_tags),
        "only_files": sorted(only_files or ()),
        "exclude_files": sorted(exclude_files or ()),
    }


class TranslationPlan:
    def __init__(
        self,
        files,
        exclude_tags,
        poetry_group_size,
        only_files=None,
        exclude_files=None,
        token_budget=None,
        batch_units=GENERAL_GROUP_MAX_UNITS,
    ):
        self.files = files
        self.exclude_tags = tuple(exclude_tags)
        self.poetry_group_size = poetry_group_size
        # `--accumulated_num` as the general grouping's budget, or None for
        # the short-run-only grouping. Recorded (see `plan_meta`) because it
        # is part of how this plan's requests were shaped.
        self.token_budget = token_budget
        # `--max-batch-units`: units the budget path may put in one request.
        # Recorded for the same reason the budget is — it shaped the requests.
        self.batch_units = batch_units
        self.only_files = frozenset(only_files or ())
        self.exclude_files = frozenset(exclude_files or ())

    @property
    def total_chars(self):
        return sum(f.total_chars for f in self.files)

    @property
    def translate_chars(self):
        return sum(u.chars for f in self.files for u in f.units)

    @property
    def skipped_totals(self):
        total = Counter()
        for f in self.files:
            total.update(f.skipped)
        return total

    @property
    def coverage(self):
        total = self.total_chars
        if total == 0:
            return 1.0
        return self.translate_chars / total

    def build_ledger(self, decisions=None, overrides=None):
        """Every signature this book contains, with its evidence.

        Built from `all_units`, which keeps a row for a signature this run
        will skip. `decisions` is a loaded ledger whose answers and
        provenance are carried forward onto the fresh rows.

        `overrides` is what the partition was built with, and it is needed
        to know whether the evidence is comparable at all: an *inline* skip
        removes its text before segments are formed, so the surrounding
        block runs — their count, their characters, their samples, even
        their folio suffixes — describe a different partition from the one
        a plan written without that skip recorded. Comparing the two would
        reopen the very decisions that produced the override, on every
        single run. Block skips are applied after `all_units` is complete
        and leave the evidence untouched, so they stay comparable.
        """
        evidence_comparable = not any(
            key.startswith("inline:") and _action_of(decision) == "skip"
            for key, decision in (overrides or {}).items()
        )
        ledger = Ledger()
        for f in self.files:
            # one pass per file, not two: the conditional-CSS evidence is
            # gathered as each unit goes by. A second walk cost another
            # O(units) on books whose unit count runs to six figures.
            resolver = f.resolver
            conditional = bool(getattr(resolver, "conditional", None))
            for u in f.all_units:
                ledger.add_occurrence("block", u.signature, u.chars, u.text)
                if conditional:
                    conditions = resolver.conditions_for(u.element)
                    if conditions:
                        ledger.note_conditional_css("block", u.signature, conditions)
            for row in f.inline_rows:
                ledger.add_occurrence(
                    "inline",
                    row["signature"],
                    row["chars"],
                    row["text"],
                    parent_key=row["parent_key"],
                )
                if row.get("conditional_css"):
                    ledger.note_conditional_css(
                        "inline", row["signature"], row["conditional_css"]
                    )
        ledger.finalize(self.total_chars)
        if decisions is not None:
            ledger.reopened_keys.update(decisions.reopened_keys)
            ledger.settings_changed = decisions.settings_changed
            for key, row in ledger.rows.items():
                prior = decisions.rows.get(key)
                if prior is None:
                    continue
                if evidence_comparable and not same_evidence(row, prior):
                    if any(
                        prior.get(field) is not None
                        for field in ("action", "decided_by", "content_type")
                    ):
                        ledger.reopened_keys.add(key)
                    continue
                if prior.get("decided_by") == "all":
                    # `--plan-classify all` ruled by policy, not by looking:
                    # its rows are not decisions to carry forward. Leave them
                    # null so this run's decider (model or agent) rules on
                    # them fresh, with no prior verdict to lean on. Recorded
                    # as reopened rather than merely left blank: the file is
                    # what the agent reads and what the next run loads, so a
                    # row cleared only in memory would be handed over looking
                    # decided, and reopened again on every run.
                    if prior.get("action") is not None:
                        ledger.reopened_keys.add(key)
                    continue
                row["action"] = prior.get("action")
                row["decided_by"] = prior.get("decided_by")
                row["content_type"] = prior.get("content_type")
        self.record_dispositions(ledger)
        return ledger

    def record_dispositions(self, ledger):
        """What actually happened to each row once its action was applied."""
        translated = Counter()
        for f in self.files:
            for u in f.units:
                translated[u.key] += u.chars
        translated_keys = set(translated)
        for key, row in ledger.rows.items():
            if row["action"] is None:
                # No action has been applied, so nothing has happened to this
                # text and there is nothing to report. The greedy partition
                # does hold it — but a run refuses to start while any row is
                # undecided, so "translated: N chars" would describe a run
                # that will not happen. That claim survived in the file an
                # agent handoff writes, and contradicted the very skip the
                # agent then recorded on the same row.
                row["disposition"] = None
            elif row["action"] == "skip":
                row["disposition"] = f"skipped: {row['chars']} chars"
            elif key in translated:
                row["disposition"] = f"translated: {translated[key]} chars"
            elif row["scope"] == "inline":
                # An inline row carries no unit of its own: its text travels
                # inside the block that holds it. That only makes it
                # translated if such a block survived — when every block
                # holding it was skipped, its text stayed in the document
                # untranslated, and claiming otherwise puts a false entry in
                # the one record an auditor reads.
                row["disposition"] = (
                    "translated with its block"
                    if ledger.parents_of(key) & translated_keys
                    else "not translated: every block holding it was skipped"
                )
            else:
                row["disposition"] = "removed-by: an enclosing skip"
        return ledger

    def report(self, ledger=None, max_rows=25):
        lines = []
        ledger = ledger if ledger is not None else self.build_ledger()
        rows = list(ledger.rows.values())
        lines.append(
            f"Translation plan: {len(self.files)} documents, "
            f"{self.total_chars} chars, coverage "
            f"{100 * self.coverage:.1f}%"
        )
        lines.append(f"{'signature':38s} {'units':>6s} {'chars':>9s} {'%':>6s}  sample")
        for row in rows[:max_rows]:
            sample = row["samples"][0][:60] if row["samples"] else ""
            lines.append(
                f"{row['key']:38s} {row['units']:6d} {row['chars']:9d} "
                f"{row['pct']:6.1f}  {sample}"
            )
        if len(rows) > max_rows:
            hidden = sum(r["chars"] for r in rows[max_rows:])
            lines.append(f"... {len(rows) - max_rows} more signatures ({hidden} chars)")
        skipped = self.skipped_totals
        if skipped:
            skip_desc = ", ".join(f"{k}={v}" for k, v in skipped.most_common())
            lines.append(f"skipped characters: {skip_desc}")
        # Keyed by file as well as group id: `build_plan` threads one id
        # supply through the whole book, but the loader partitions each file
        # on its own and starts again at 0, so a bare id set would fold every
        # book's groups down to the largest file's count.
        groups = {
            (f.file_name, u.group_id)
            for f in self.files
            for u in f.units
            if u.group_id is not None
        }
        batched = [u for f in self.files for u in f.units if u.group_id is not None]
        requests = len(groups)
        limit = (
            f"<= {self.batch_units} units / {self.token_budget} tokens"
            if self.token_budget
            else f"<= {self.poetry_group_size} units"
        )
        lines.append(
            f"batches: {len(batched)} unit(s) in {requests} request(s) "
            f"({limit} per request)"
        )
        return "\n".join(lines)

    def plan_meta(self, book_path):
        if not book_path:
            # the hash is what binds a plan to its book; a plan without one
            # cannot be validated on load, so it must never be written
            raise ValueError("plan JSON requires book_path to bind its sha256")
        return {
            "coverage": self.coverage,
            "total_chars": self.total_chars,
            "translate_chars": self.translate_chars,
            "skipped": dict(self.skipped_totals),
            "exclude_tags": list(self.exclude_tags),
            "poetry_group_size": self.poetry_group_size,
            # Recorded the way `poetry_group_size` is, and deliberately not
            # in `planning_settings` for the same reason: the budget decides
            # how many units share a request, never which units exist or
            # what a row's evidence says, so changing it must not reopen a
            # decided plan. Additive — no row key and no resume slot
            # moves with it.
            "token_budget": self.token_budget,
            # Same treatment, for the same reason: the unit cap decides how
            # many units share a request, never which units exist.
            "batch_units": self.batch_units,
            "book_sha256": file_sha256(book_path),
            "planning_settings": planning_settings(
                self.exclude_tags,
                self.only_files,
                self.exclude_files,
            ),
        }

    def save_json(self, path, book_path=None, ledger=None):
        ledger = ledger if ledger is not None else self.build_ledger()
        ledger.save(path, self.plan_meta(book_path))
        return ledger


# One run hashes the same book up to three times — validating a saved plan,
# stamping the plan it writes, and feeding the resume fingerprint — and the
# file is streamed in 1 MB chunks each time. Keyed on identity *and* the
# stat that changes when the bytes do, so a book replaced mid-run is hashed
# again rather than remembered wrong.
_SHA256_CACHE = {}


def file_sha256(path):
    stat = os.stat(path)
    key = (os.path.abspath(path), stat.st_ino, stat.st_size, stat.st_mtime_ns)
    cached = _SHA256_CACHE.get(key)
    if cached is not None:
        return cached
    digest = sha256_file(path)
    _SHA256_CACHE[key] = digest
    return digest


def load_plan_overrides(json_path, book_path, expected_settings=None):
    """Load a saved plan and turn its answers into partition overrides.

    Returns ``(ledger, overrides)`` where overrides maps a scoped key to
    ``(action, decided_by)`` for every row that must not be translated.
    The ledger comes back whole — affirmative "translate" rows included,
    with their provenance — so the next save records what was decided
    rather than silently re-asking. Schema 3 dropped those rows on load,
    which is why a model's agreement and its silence looked identical.

    A stale plan (book hash mismatch, older schema) is refused loudly. An
    *unanswered* one is not: `--plan-dry-run` and agent mode both write a
    plan whose rows are null by design, and refusing it here would make the
    documented workflow — draft the plan, then classify or edit it — fail on
    the file we told the user to generate. Unanswered rows are questions,
    and the caller's undecided gate is where questions get asked;
    `require_decided` is the separate last gate before money is spent.
    """
    ledger = Ledger.load(json_path, expected_sha256=file_sha256(book_path))
    if (
        expected_settings is not None
        and ledger.meta.get("planning_settings") != expected_settings
    ):
        ledger.settings_changed = True
        ledger.reopen_decisions()
    overrides = {
        key: (row["action"], row["decided_by"])
        for key, row in ledger.rows.items()
        if row["action"] == "skip"
    }
    return ledger, overrides


class BookCss:
    """Per-document CSS resolution.

    A chapter only obeys the stylesheets it actually links (<link
    rel="stylesheet">, resolved relative to the document) plus its inline
    <style> blocks — a chapter-local `.note {display:none}` must not hide
    same-class prose in other chapters. Documents that declare no
    stylesheets fall back to the merge of every sheet in the book.
    """

    def __init__(self, book):
        self.by_path = {}
        # Non-ident class tokens some stylesheet reaches through an escaped
        # selector (`.fcla\.xml\#x7`): the exceptions the signature filter
        # honours. Book-global — signatures key rows across documents —
        # which is also why chapter-local <style> blocks are not scanned:
        # a per-chapter keep-set would key the same element differently in
        # different files.
        keep = set()
        for item in book.get_items():
            name = getattr(item, "file_name", "") or ""
            media = getattr(item, "media_type", "") or ""
            if media == "text/css" or name.lower().endswith(".css"):
                try:
                    text = item.content.decode("utf-8", "ignore")
                    self.by_path[posixpath.normpath(name)] = parse_css_display(text)
                    keep |= escaped_class_tokens(text)
                except Exception as e:
                    print(f"warning: could not parse stylesheet {name}: {e}")
        self.global_maps = list(self.by_path.values())
        self.keep_classes = frozenset(keep)

    @staticmethod
    def _resolver(maps):
        return DisplayResolver([m[0] for m in maps], [m[1] for m in maps])

    def resolver_for(self, file_name, soup):
        base = posixpath.dirname(file_name)
        maps = []
        for link in soup.find_all("link"):
            rel = link.get("rel") or []
            if isinstance(rel, str):
                rel = [rel]
            if "stylesheet" not in [r.lower() for r in rel] and (
                (link.get("type") or "").lower() != "text/css"
            ):
                continue
            href = (link.get("href") or "").split("#")[0]
            if not href:
                continue
            target = posixpath.normpath(posixpath.join(base, href))
            if target in self.by_path:
                maps.append(self.by_path[target])
        for style in soup.find_all("style"):
            maps.append(parse_css_display(style.get_text()))
        if not maps:
            maps = self.global_maps
        return self._resolver(maps)


def is_fixed_layout(book):
    """EPUB 3 ``rendition:layout: pre-paginated`` (fixed layout).

    FXL text is absolutely positioned in boxes sized for the original words;
    translation breaks the layout, and image-only FXL books (comics) have no
    text at all — callers warn, the coverage gate handles the rest.
    """
    try:
        metas = book.get_metadata(None, "meta")
    except KeyError:
        return False
    for value, attrs in metas:
        if (attrs or {}).get("property") == "rendition:layout":
            return "pre-paginated" in (value or "")
    return False


def build_plan(
    book,
    exclude_tags=DEFAULT_EXCLUDE_TAGS,
    poetry_group_size=8,
    overrides=None,
    only_files=None,
    exclude_files=None,
    token_budget=None,
    batch_units=GENERAL_GROUP_MAX_UNITS,
):
    """Build a TranslationPlan for an ebooklib book object.

    File-filter semantics mirror the loader's process_item: an only-list
    wins outright; the exclude-list applies only when no only-list is given.
    """
    css_index = BookCss(book)
    files = []
    next_group_id = 0
    for item in book.get_items_of_type(ITEM_DOCUMENT):
        if only_files:
            if item.file_name not in only_files:
                continue
        elif exclude_files and item.file_name in exclude_files:
            continue
        soup = parse_chapter(item.content)
        fp, next_group_id = partition_file(
            soup,
            css_index.resolver_for(item.file_name, soup),
            item.file_name,
            exclude_tags=exclude_tags,
            overrides=overrides,
            poetry_group_size=poetry_group_size,
            next_group_id=next_group_id,
            token_budget=token_budget,
            max_units=batch_units,
            keep_classes=css_index.keep_classes,
        )
        files.append(fp)
    return TranslationPlan(
        files,
        exclude_tags,
        poetry_group_size,
        only_files=only_files,
        exclude_files=exclude_files,
        token_budget=token_budget,
        batch_units=batch_units,
    )
