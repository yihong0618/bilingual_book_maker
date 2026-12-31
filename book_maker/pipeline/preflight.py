"""What is in this Markdown, asked of Pandoc rather than of a parser of ours.

Two questions, both answered before anything is paid for or published:

* Does every local resource this file names actually resolve inside the
  bundle? A missing image, a link to a heading that is not there and an
  image the book would have to fetch from the network are all failures, not
  warnings on an otherwise finished ebook.
* Does it contain a structure this pipeline does not carry end to end? Those
  are named and refused here, where the answer is "normalize the source",
  instead of being translated as prose or dropped on the way to the EPUB.
  The export asks the same of the bilingual file, where a translation can
  have made one; its refusal names the line to edit (`place_problems`).

Pandoc's own reader decides what the document *is*; this module only walks
the tree it returns. Two forms are checked on the raw text instead, because
Pandoc's answer for them is indistinguishable from ordinary prose or from a
supported form: reference-style images, which the Markdown loader would hand
to the model as text, and C0
control characters, which XML forbids in the EPUB.
"""

import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

from .bundle import contained_path
from .errors import PipelineError
from .messages import (
    PANDOC_MIN_VERSION,
    PANDOC_REQUIRED,
    PANDOC_TOO_OLD,
    HTML_RESOURCE_KIND,
    PRESERVED_WITHOUT_TRANSLATION,
    UNSUPPORTED_STRUCTURE,
)

# Pandoc's own Markdown: pipe tables, fenced divs, footnotes, header
# attributes and `$...$` math are all in it, and they are exactly the
# structures this pipeline preserves. Named explicitly so the reader and
# the writer agree, and so a future Pandoc default change is visible here.
#
# `markdown_in_html_blocks` is off. With it on, an extractor's
# `<table>...</table>` comes back as one raw block per line, because the
# cell text is read as Markdown; the pipeline needs the table to be one
# opaque block, which is also how the Markdown loader carries it.
MARKDOWN_FORMAT = "markdown-markdown_in_html_blocks"

REMOTE_SCHEMES = {"http", "https", "ftp", "ftps", "data"}

# Inline HTML that is preserved verbatim and means nothing structural: a
# printed note number, a line break, an emphasis the extractor kept. The
# note these `<sup>` numbers point at is NOT reconstructed.
ALLOWED_INLINE_HTML = re.compile(
    r"^\s*</?(?:sup|sub|br|em|strong|i|b|u|small)\b[^>]*>\s*$", re.I
)
HTML_COMMENT = re.compile(r"^\s*<!--.*-->\s*$", re.S)

REFERENCE_IMAGE = re.compile(r"!\[[^\]\n]*\]\s*\[[^\]\n]*\]")
HTML_IMAGE = re.compile(r"<img\b", re.I)

# C0 control characters other than tab, LF and CR. XML 1.0 forbids them, so
# one in the text makes the EPUB's XHTML not well-formed; a model shown one
# may also write it back as a `\u0000` escape, which Pandoc reads as raw TeX.
# Both failures used to surface at export, after the translation was paid
# for (skill field test 260925); refused here instead, code fences included.
CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


@dataclass
class Problem:
    kind: str
    location: str
    # The 1-based line of the Markdown the problem is on, when that is known:
    # a raw-text check's own line, or the line its block starts on once
    # `place_problems` has found it. None otherwise.
    line: int = None

    def __str__(self):
        return UNSUPPORTED_STRUCTURE.format(kind=self.kind, location=self.where)

    @property
    def where(self):
        """`line N` when the line is known, else the location as found."""
        return f"line {self.line}" if self.line else self.location


@dataclass
class Report:
    images: list = field(default_factory=list)
    heading_ids: list = field(default_factory=list)
    headings: list = field(default_factory=list)
    preserved: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)
    top_level_headings: int = 0
    second_level_headings: int = 0
    # `(level, text, identifier)` for the headings Pandoc found at the top
    # level of the document (including transparent Divs), in document order.
    # Pandoc excludes headings inside lists and block quotes from its TOC.
    outline: list = field(default_factory=list)
    cover_image: str = None

    @property
    def top_level_heading_ids(self):
        """The same headings' identifiers, in document order.

        The Markdown loader recognises the same set (a line beginning with
        `#`), so the reading edition can stamp each heading with the
        identifier the source already resolved its internal links against.
        """
        return [identifier for _, _, identifier in self.outline]

    @property
    def ok(self):
        return not self.problems

    def preserved_lines(self):
        return [
            PRESERVED_WITHOUT_TRANSLATION.format(kind=kind, count=count)
            for kind, count in sorted(self.preserved.items())
            if count
        ]

    def raise_if_problems(self, stage):
        if self.problems:
            raise PipelineError("\n".join(str(p) for p in self.problems), stage=stage)


def find_pandoc(explicit=None):
    """The Pandoc to run, resolved before any paid work happens.

    Resolves the executable and checks its release: a Pandoc older than
    PANDOC_MIN_VERSION writes a table of contents the navigation check
    refuses, and that refusal would otherwise come after the translation.
    """
    candidate = explicit or shutil.which("pandoc")
    if not candidate:
        raise PipelineError(PANDOC_REQUIRED)
    path = Path(candidate)
    if path.is_absolute() or path.parent != Path("."):
        if not path.is_file():
            raise PipelineError(PANDOC_REQUIRED)
        resolved = str(path)
    else:
        resolved = shutil.which(candidate)
        if not resolved:
            raise PipelineError(PANDOC_REQUIRED)
    require_pandoc_version(resolved)
    return resolved


def pandoc_version(pandoc):
    result = run_tool([pandoc, "--version"])
    first = (result.stdout or "").splitlines()[:1]
    return first[0].strip() if first else "pandoc"


def require_pandoc_version(pandoc):
    """Refuse a Pandoc older than PANDOC_MIN_VERSION, naming what was found."""
    found = pandoc_version(pandoc)
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?", found)
    if not match:
        raise PipelineError(PANDOC_TOO_OLD.format(found=found))
    release = tuple(int(part or 0) for part in match.groups())
    if release < PANDOC_MIN_VERSION:
        raise PipelineError(PANDOC_TOO_OLD.format(found=found))


def run_tool(argv, stdin_text=None):
    """One argument array, never a shell string."""
    try:
        # Every reader and writer runs without network or ambient file access.
        result = subprocess.run(
            [argv[0], "--sandbox", *argv[1:]],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except OSError as err:
        raise PipelineError(f"could not run {argv[0]}: {err}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise PipelineError(
            f"{Path(argv[0]).name} exited {result.returncode}: {detail or 'no output'}"
        )
    return result


def parse_markdown(pandoc, text):
    """The document as Pandoc's JSON AST."""
    result = run_tool([pandoc, "-f", MARKDOWN_FORMAT, "-t", "json"], stdin_text=text)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as err:
        raise PipelineError(f"pandoc returned unreadable JSON: {err}")


def inspect(text, *, root, pandoc, for_translation=False):
    """Walk one Markdown document and report resources, limits and refusals."""
    ast = parse_markdown(pandoc, text)
    report = Report(cover_image=meta_text((ast.get("meta") or {}).get("cover-image")))
    walker = _Walker(report, Path(root), for_translation=for_translation)
    walker.scan_raw(text)
    walker.document(ast)
    return report


def _with_lines(text, pattern):
    """`(match, 1-based line number)` for each match of `pattern` in `text`,
    newlines counted once over the whole scan."""
    last_pos, last_line = 0, 1
    for match in pattern.finditer(text):
        last_line += text.count("\n", last_pos, match.start())
        last_pos = match.start()
        yield match, last_line


class _RawResources(HTMLParser):
    """Check the local files named in markup Pandoc can carry through unchanged."""

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.unsupported = False

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.unsupported = True
            return
        for name, value in attrs:
            if not value:
                continue
            if (
                name in ("src", "poster")
                or (tag == "object" and name == "data")
                or (name in ("href", "xlink:href") and tag not in ("a", "area"))
            ):
                self.check(value)
            elif name == "srcset":
                for candidate in value.split(","):
                    if candidate.strip():
                        self.check(candidate.split()[0])

    def check(self, value):
        if value.startswith("#"):
            return
        url = urlparse(value.strip())
        try:
            if url.scheme not in ("", "file") or url.netloc:
                raise ValueError
            path = contained_path(self.root, unquote(url.path))
            if path.is_file():
                return
        except (OSError, PipelineError, ValueError):
            pass
        self.unsupported = True


class _Walker:
    def __init__(self, report, root, *, for_translation=False):
        self.report = report
        self.for_translation = for_translation
        self.root = Path(root)
        self.heading = None
        self.block_index = 0
        self.depth = 0
        self.seen_ids = set()
        self.rejected_html = set()
        self.pending_anchors = []
        # The line the counted block being walked starts on, and its entry
        # in the lines `place_problems` found; None when not known.
        self.block_line = None
        self.node = None

    # -- locations ----------------------------------------------------
    def location(self):
        if self.heading:
            return f'block {self.block_index} under heading "{self.heading}"'
        return f"block {self.block_index}"

    def problem(self, kind, location=None, line=None):
        if not location:
            location, line = self.location(), self.block_line
        self.report.problems.append(Problem(kind, location, line))

    def preserve(self, kind):
        self.report.preserved[kind] = self.report.preserved.get(kind, 0) + 1

    # -- raw text -----------------------------------------------------
    def scan_raw(self, text):
        for match, line in _with_lines(text, CONTROL_CHARACTER):
            self.problem(
                f"control character U+{ord(match.group()):04X}", f"line {line}", line
            )
        text = blank_out_code(text)
        for match, line in _with_lines(text, REFERENCE_IMAGE):
            self.problem("reference-style image", f"line {line}", line)

    def document(self, ast, lines=None):
        self.inspect_html(ast.get("meta") or {})
        self.blocks(ast.get("blocks") or [], lines=lines)
        self.resolve_anchors()

    def inspect_html(self, node):
        # Even opaque table cells and figure captions can carry raw fragments.
        if isinstance(node, list):
            for child in node:
                self.inspect_html(child)
        elif isinstance(node, dict):
            if "t" not in node:
                for child in node.values():
                    self.inspect_html(child)
                return
            content = node.get("c")
            if node.get("t") in ("RawInline", "RawBlock") and content[0] == "html":
                fragment = _RawResources(self.root)
                fragment.feed(content[1])
                fragment.close()
                if fragment.unsupported:
                    self.rejected_html.add(id(node))
                    self.problem(HTML_RESOURCE_KIND)
            else:
                self.inspect_html(content)

    # -- blocks -------------------------------------------------------
    def blocks(self, blocks, top=True, lines=None):
        """Walk a list of blocks; `top` counts each as a block of its own.

        `lines` runs beside a counted list: each block's `_Line`, or None
        where its line is not known. A block that is not counted (a list
        item's paragraph) keeps the line of the counted block it is in.
        """
        # `depth` is how deeply nested this list is; only the outermost one
        # holds the headings the Markdown loader also treats as headings.
        self.depth += 0 if top else 1
        root = self.block_index == 0 and top
        outer = self.block_line, self.node
        try:
            for index, block in enumerate(blocks):
                if top:
                    self.block_index += 1
                    self.node = lines[index] if lines else None
                    self.block_line = self.node.line if self.node else None
                else:
                    self.node = None
                if root:
                    self.inspect_html(block)
                self.block(block)
        finally:
            self.depth -= 0 if top else 1
            self.block_line, self.node = outer

    def block(self, block):
        kind = block.get("t")
        content = block.get("c")
        if kind == "Header":
            attr, inlines = content[1], content[2]
            self.heading = plain_text(inlines)
            level = content[0]
            identifier = attr[0] if attr else ""
            self.report.headings.append((level, self.heading, identifier))
            if level == 1:
                self.report.top_level_headings += 1
            elif level == 2:
                self.report.second_level_headings += 1
            if identifier:
                if identifier in self.seen_ids:
                    self.problem(f"duplicate heading identifier {identifier!r}")
                self.seen_ids.add(identifier)
            if self.depth == 0:
                self.report.outline.append((level, self.heading, identifier))
            self.inlines(inlines)
            return
        if kind == "Table":
            self.preserve("tables")
            return
        if kind == "CodeBlock":
            self.preserve("code blocks")
            return
        if kind == "RawBlock":
            if id(block) in self.rejected_html:
                return
            fmt, raw = content[0], content[1]
            if HTML_COMMENT.match(raw or ""):
                return
            if fmt == "html" and _is_html_table(raw or ""):
                # An extractor's tables arrive like this. Carried through
                # once, in the source language, never sent to the model.
                self.preserve("HTML tables")
                return
            self.problem(_raw_kind(fmt, raw))
            return
        if kind in ("Para", "Plain", "LineBlock"):
            self.inlines(_flatten(content))
            return
        if kind == "Div":
            if self.for_translation:
                self.problem("source fenced div")
            # Divs are transparent to Pandoc's TOC; block quotes/lists are not.
            children = self.node.children if self.node else None
            self.blocks(content[1], top=True, lines=children)
            return
        if kind == "BlockQuote":
            self.blocks(content, top=False)
            return
        if kind in ("BulletList",):
            for item in content:
                self.blocks(item, top=False)
            return
        if kind == "OrderedList":
            for item in content[1]:
                self.blocks(item, top=False)
            return
        if kind == "DefinitionList":
            for term, definitions in content:
                self.inlines(term)
                for definition in definitions:
                    self.blocks(definition, top=False)
            return
        if kind == "Figure":
            self.blocks(content[2], top=False)
            return
        if kind in ("HorizontalRule", "Null"):
            return
        # Anything Pandoc knows that this pipeline has never carried.
        self.problem(f"unsupported block {kind}")

    # -- inlines ------------------------------------------------------
    def inlines(self, inlines):
        for inline in inlines or []:
            self.inline(inline)

    def inline(self, inline):
        if not isinstance(inline, dict):
            return
        kind = inline.get("t")
        content = inline.get("c")
        if kind == "Image":
            self.image(content)
            return
        if kind == "Link":
            self.link(content)
            return
        if kind == "Math":
            # Carried, not translated: the reading edition protects the
            # same spans Pandoc calls math, so the formula reaches the
            # output unchanged and the prose around it is translated.
            self.preserve("math")
            return
        if kind == "Note":
            # One definition, kept in the source language. The reference
            # stays on the source copy of the paragraph, which is what
            # keeps a single definition with a working backlink.
            self.preserve("footnotes")
            self.blocks(content, top=False)
            return
        if kind == "RawInline":
            if id(inline) in self.rejected_html:
                return
            fmt, raw = content[0], content[1]
            if HTML_COMMENT.match(raw or "") or ALLOWED_INLINE_HTML.match(raw or ""):
                return
            self.problem(_raw_kind(fmt, raw))
            return
        if kind in (
            "Emph",
            "Strong",
            "Strikeout",
            "Superscript",
            "Subscript",
            "SmallCaps",
            "Underline",
        ):
            self.inlines(content)
            return
        if kind in ("Quoted", "Cite"):
            self.inlines(content[1])
            return
        if kind == "Span":
            self.inlines(content[1])
            return
        # Str, Space, SoftBreak, LineBreak, Code — nothing to resolve.

    # -- resources ----------------------------------------------------
    def image(self, content):
        target = _target(content[2])
        if not target:
            self.problem("image with no target")
            return
        scheme = urlparse(target).scheme.lower()
        if scheme in REMOTE_SCHEMES:
            self.problem(f"remote image {target!r}")
            return
        relative = _local_path(target)
        if Path(relative).is_absolute():
            self.problem(f"absolute image path {target!r}")
            return
        try:
            resolved = contained_path(self.root, relative, what="image")
        except PipelineError:
            self.problem(f"image outside the bundle {target!r}")
            return
        if not resolved.is_file():
            self.problem(f"missing image {target!r}")
            return
        self.report.images.append(relative)
        self.inlines(content[1])

    def link(self, content):
        target = _target(content[2])
        self.inlines(content[1])
        if not target:
            return
        if target.startswith("#"):
            self.pending_anchors.append((target[1:], self.location(), self.block_line))
            return
        scheme = urlparse(target).scheme.lower()
        if scheme:
            # An ordinary external hyperlink stays as it is; it does not
            # make the ebook depend on the network to render.
            return
        relative = _local_path(target).split("#", 1)[0]
        if not relative:
            return
        try:
            resolved = contained_path(self.root, relative, what="link")
        except PipelineError:
            self.problem(f"link outside the bundle {target!r}")
            return
        if not resolved.is_file():
            self.problem(f"missing link target {target!r}")
        else:
            self.problem(
                f"local file link {target!r} cannot be packaged in the EPUB; use an internal anchor or a web link"
            )

    def resolve_anchors(self):
        known = {identifier for _, _, identifier in self.report.headings if identifier}
        self.report.heading_ids = sorted(known)
        for anchor, location, line in self.pending_anchors:
            if anchor not in known:
                self.problem(f"link to unknown anchor #{anchor}", location, line)


FENCE = re.compile(r"^(\s*)(`{3,}|~{3,}).*$")


def blank_out_code(text):
    """`text` with fenced code replaced by empty lines of the same count.

    The two raw-text checks below look for forms Pandoc's AST cannot
    distinguish from prose. Neither means anything inside a code fence, and
    a book that documents `<img>` must not be refused for printing it.
    """
    lines = text.splitlines()
    return "\n".join(
        "" if state else line for line, state in zip(lines, _fence_states(lines))
    )


# What `_fence_states` says of a line: prose, the line that opens a fenced
# code block, or a line inside one (its closing fence included).
PROSE, FENCE_OPENS, IN_FENCE = 0, 1, 2


def _fence_states(lines):
    """One `PROSE`, `FENCE_OPENS` or `IN_FENCE` per line, in order."""
    states = []
    marker = None
    for line in lines:
        if marker is None:
            match = FENCE.match(line)
            if match:
                marker = match.group(2)
                states.append(FENCE_OPENS)
                continue
            states.append(PROSE)
        else:
            states.append(IN_FENCE)
            stripped = line.strip()
            if stripped.startswith(marker[0] * len(marker)) and set(stripped) <= {
                marker[0]
            }:
                marker = None
    return states


# -- where a problem's block starts ------------------------------------------
# Pandoc's `markdown` reader reports no source positions (its `sourcepos`
# extension is for the commonmark readers only), so the walker knows a block
# by its count, which nobody can find in a file of tens of thousands of
# lines. `place_problems` asks Pandoc instead: a comment carrying the line
# number goes before every line that can start a block, the text is read
# again, and a block straight after such a comment starts on that line.
# The comments are trusted only where they changed nothing: with them taken
# out, the blocks must be the document's own.
LINE_MARKER = "<!-- {token} {line} -->"
# A fenced div's opening line (`::: {.bbm-translation lang="zh-hans"}`): the
# translation inside starts on the next line, with no blank line between.
DIV_OPENS = re.compile(r"^:{3,}\s*(?:\{.*\}|[^\s:{]\S*)\s*:*\s*$")
ATX_HEADING = re.compile(r"^#{1,6}(?:\s|$)")
# Lines that start no block of their own, so a comment before one would be
# taken for the line of the block after it: a link reference or footnote
# definition, and a YAML metadata delimiter (a rule carries no problem).
LINK_DEFINITION = re.compile(r"^\[[^\]^]+\]:[ \t]+\S")
LIST_ITEM = re.compile(r"^(?:[-+*]|\d{1,9}[.)])[ \t]")
STARTS_NO_BLOCK = re.compile(r"^(?:\[[^\]\n]*\]:|(?:-{3,}|\.{3})\s*$)")


@dataclass
class _Line:
    """The line a counted block starts on (None: not known), and for a Div
    the same for each block inside it."""

    line: int = None
    children: list = None


def place_problems(text, report, *, root, pandoc, for_translation=False):
    """Give each problem `inspect` found in a block the line it starts on.

    `text`, `root`, `pandoc` and `for_translation` are the ones `report` was
    made with. Only the problems with no line yet are placed; one whose
    block cannot be placed for certain keeps its location as it is, and so
    does every one when Pandoc cannot read the marked text. Diagnostics
    only: what is refused, and in what order, is `inspect`'s alone.
    Returns `report`.
    """
    unplaced = [problem for problem in report.problems if problem.line is None]
    if not unplaced:
        return report
    marked, token = _marked_text(text)
    try:
        ast = parse_markdown(pandoc, text)
        original = ast.get("blocks") or []
        read = parse_markdown(pandoc, marked).get("blocks") or []
    except PipelineError:
        return report
    before, after = LINE_MARKER.format(token=token, line="\0").split("\0")
    pattern = re.compile(re.escape(before) + r"(\d+)" + re.escape(after))
    lines = _lines_for(original, *_without_markers(read, pattern))
    walker = _Walker(Report(), Path(root), for_translation=for_translation)
    walker.document(ast, lines=lines)
    placed = walker.report.problems
    # The same walk over the same document: anything else and no line is
    # given rather than a wrong one.
    if [(p.kind, p.location) for p in placed] != [
        (p.kind, p.location) for p in unplaced
    ]:
        return report
    for problem, twin in zip(unplaced, placed):
        problem.line = twin.line
    return report


def _marked_text(text):
    """`(text with a line-number comment before each block start, token)`.

    A block can start on a line at column 0 after a blank line (or on the
    first line), on the line after a fenced div's opening line, and on the
    line after an ATX heading that itself starts a block. Nothing is marked
    inside fenced code. The token is one `text` does not contain, so no
    comment of the book's own is taken for a marker.
    """
    token = "bbm-line"
    while token in text:
        token += "x"
    lines = text.split("\n")
    out = []
    may_start = True
    in_list = False
    for number, (line, state) in enumerate(zip(lines, _fence_states(lines)), 1):
        starts = (
            may_start
            and state != IN_FENCE
            and line[:1].strip() != ""
            and not (in_list and LIST_ITEM.match(line))
            and not STARTS_NO_BLOCK.match(line)
            and not (number == 1 and line.startswith("%"))  # a title block
        )
        if starts:
            out += [LINE_MARKER.format(token=token, line=number), ""]
        out.append(line)
        if line[:1].strip():
            in_list = bool(LIST_ITEM.match(line))
        may_start = state == PROSE and (
            not line.strip()
            or LINK_DEFINITION.match(line)
            or (starts and bool(DIV_OPENS.match(line) or ATX_HEADING.match(line)))
        )
    return "\n".join(out), token


def _without_markers(blocks, pattern):
    """`(blocks without the line markers, their _Line entries)`.

    A block's line is the marker's straight before it; markers are looked
    for where `_marked_text` puts them, among the top-level blocks and
    inside fenced divs.
    """
    kept, entries = [], []
    line = None
    for block in blocks:
        if block.get("t") == "RawBlock":
            match = pattern.fullmatch((block["c"][1] or "").strip())
            if match:
                line = int(match.group(1))
                continue
        children = None
        if block.get("t") == "Div":
            attr, inner = block["c"]
            inner, children = _without_markers(inner, pattern)
            block = {"t": "Div", "c": [attr, inner]}
        kept.append(block)
        entries.append(_Line(line, children))
        line = None
    return kept, entries


def _lines_for(original, read, entries):
    """The `_Line` of each of the document's own top-level blocks, or None.

    Where the marked text read back block for block as the document, every
    block has its line. Where a marker changed how Pandoc read it (it split
    a loose list, say), only the blocks before the first difference and
    after the last keep theirs: the ones between could not be matched with
    certainty.
    """
    if read == original:
        return entries
    lines = [None] * len(original)
    head = 0
    while head < min(len(original), len(read)) and original[head] == read[head]:
        lines[head] = entries[head]
        head += 1
    tail = 1
    while (
        tail <= min(len(original), len(read)) - head and original[-tail] == read[-tail]
    ):
        lines[-tail] = entries[-tail]
        tail += 1
    return lines


HTML_TABLE_START = re.compile(r"^\s*<table\b", re.I)


def _is_html_table(raw):
    """A complete, parseable `<table>` element and nothing else.

    Complete matters: an unclosed table is the shape that silently loses
    the rest of a chapter, and it is refused by name instead.
    """
    if not HTML_TABLE_START.match(raw):
        return False
    try:
        ElementTree.fromstring(raw.strip())
    except ElementTree.ParseError:
        return False
    return True


def _raw_kind(fmt, raw):
    snippet = (raw or "").strip().splitlines()[:1]
    head = snippet[0][:40] if snippet else ""
    if HTML_IMAGE.search(head):
        return HTML_RESOURCE_KIND
    if re.match(r"^\s*</?table\b", head, re.I):
        return "malformed HTML table"
    return f"raw {fmt} {head!r}" if head else f"raw {fmt}"


def _target(target):
    value = (target or ["", ""])[0]
    value = (value or "").strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    return value


def _local_path(target):
    return unquote(target.split("#", 1)[0])


def _flatten(content):
    # LineBlock is a list of inline lists; Para/Plain are already flat.
    if content and isinstance(content[0], list):
        flat = []
        for line in content:
            flat.extend(line)
        return flat
    return content


def plain_text(inlines):
    parts = []
    for inline in inlines or []:
        if not isinstance(inline, dict):
            continue
        kind, content = inline.get("t"), inline.get("c")
        if kind == "Str":
            parts.append(content)
        elif kind in ("Space", "SoftBreak", "LineBreak"):
            parts.append(" ")
        elif kind in ("Code", "Math"):
            parts.append(content[1])
        elif kind in (
            "Emph",
            "Strong",
            "Strikeout",
            "Superscript",
            "Subscript",
            "SmallCaps",
            "Underline",
        ):
            parts.append(plain_text(content))
        elif kind == "Quoted":
            opening, closing = (
                ("‘", "’") if content[0]["t"] == "SingleQuote" else ("“", "”")
            )
            parts.append(opening + plain_text(content[1]) + closing)
        elif kind in ("Cite", "Span", "Link", "Image"):
            parts.append(plain_text(content[1]))
    return "".join(parts).strip()


def meta_text(node):
    if node is None:
        return None
    kind, content = node.get("t"), node.get("c")
    if kind == "MetaString":
        return str(content).strip()
    if kind in ("MetaInlines", "MetaBlocks"):
        if kind == "MetaBlocks":
            content = [i for b in content for i in (b.get("c") or [])]
        return plain_text(content)
    if kind == "MetaList" and content:
        return meta_text(content[0])
    return None
