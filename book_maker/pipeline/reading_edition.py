"""The bilingual Markdown a reader gets, laid out for Pandoc.

`MarkdownBookLoader` already knows which translation belongs to which source
block; nothing here re-derives that from the rendered file, because a
rendered file cannot be read back into pairs once an image, a preserved
table or a two-paragraph translation is in it.

What this subclass changes is only the shape of the output:

* blocks are separated by a blank line, so two adjacent text entries stay
  two parsed Markdown blocks instead of collapsing into one paragraph;
* a source heading stays the only heading — it carries a unique identifier
  and defines the table of contents — and its translation follows as an
  ordinary paragraph, so one chapter never appears twice in the TOC;
* every translation sits in a fenced div, which Pandoc turns into a `div`
  the stylesheet can address, carrying the run's target language tag when
  the run stated one and nothing when it did not;
* the machine-translation credit line is written once, at the end, on the
  success path only.

The ordinary `--book_name book.md` path is untouched: none of this happens
unless the harness asks for this class.
"""

import json
import re
import unicodedata
import time
from collections import Counter
from pathlib import Path

from book_maker.loader.disclosure import CREDIT_CLASS, CREDIT_PREFIX, credit_name
from book_maker.loader.md_loader import INLINE_IMAGE, MarkdownBookLoader
from book_maker.markdown_spans import CODE_SPAN, MATH_SPANS
from book_maker.redaction import redact
from book_maker.translation_checks import suspected_echo
from book_maker.zh_punctuation import (
    Normalized,
    chinese_target,
    closes_code_fence,
    code_fence_opening,
    full_width,
    markdown_lines,
)

from .bundle import TRANSLATE_RESULT, TRANSLATE_STATE, TRANSLATE_TEMP, sha256_file
from .messages import ECHO_UNRESOLVED, ZH_PUNCTUATION_WRITTEN
from .preflight import MARKDOWN_FORMAT, parse_markdown, run_tool

TRANSLATION_CLASS = "bbm-translation"
# A translation block's opening line as `_translation_block` writes it: the
# fence's colons, the class, and the run's language tag when it stated one.
TRANSLATION_OPENING = re.compile(
    r'^(:{3,}) \{\.%s(?: lang="[^"\n]*")?\}[ \t]*$' % re.escape(TRANSLATION_CLASS)
)

# How many echoed blocks the warning names before it counts the rest.
ECHO_LINES_NAMED = 10

HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
HEADING_ID = re.compile(r"\s*\{#([A-Za-z0-9_\-:.]+)\}\s*$")
HEADING_ATTRIBUTES = re.compile(r"\s+\{((?:[#.][^\s{}]+|[\w-]+=)[^{}]*)\}\s*$")

# Spans the ordinary Markdown path does not protect, added here so the
# reading edition can carry them through a translation unchanged: maths
# (`markdown_spans.MATH_SPANS`, display forms first) and footnote references.
NOTE_MARK = r"<(?P<mark>sup|sub)>[^<>\n]{1,4}</(?P=mark)>"
EXTRA_PROTECTED = [
    # The importer escaped every punctuation mark on an outside reference.
    # Keep label and destination together, before math consumes the latter.
    (
        r"(?:\\!)?\\\[(?:[^\[\]\n]|\\\[[^\[\]\n]*\\\])*\\\]\\\((?:[^()\n]|\\\([^()\n]*\\\))*\\\)",
        0,
    ),
    *MATH_SPANS,
    (r"\[\^[^\]\s]+\]", 0),
    # A short superscript or subscript is a note mark or an index (`<sup>†</sup>`,
    # 525 of them in a Datalab textbook): kept whole, so a reply cannot split
    # its tags -- Google answered `</sup>(sup)` and the XHTML broke (261026).
    (NOTE_MARK, re.I),
]

# Blocks kept once, in the source language, and never sent to the model.
FOOTNOTE_DEFINITION = re.compile(r"^\[\^[^\]\s]+\]:")
HTML_TABLE = re.compile(r"^\s*<table\b", re.I)
DISPLAY_MATH = re.compile(r"\$\$.+?\$\$|\\\[.+?\\\]", re.DOTALL)
# What is left of a block once its maths and markup are taken out; a block
# with no two letters in a row in it has nothing for the model to translate.
NOT_PROSE = [
    *MATH_SPANS,
    (r"!\[[^\]\n]*\]\([^)]*\)", 0),
    (r"\[\^[^\]\s]+\]", 0),
    (r"<[^>\n]+>", 0),
]
WORD = re.compile(r"[^\W\d_]{2}")
NON_LATIN_LETTER = re.compile(r"[^\W\d_a-zA-Z]")
# A code fence the source block does not have: one in a reply turns the rest
# of the chapter into a code block (Purcell 261026: `$q$```, 199 figures lost).
FENCE = re.compile(r"`{3,}|~{3,}")
# The inline HTML a translation may carry; one whose tags do not pair up is
# not XML, and Pandoc writes raw HTML into the XHTML as it stands.
INLINE_TAG = re.compile(r"<(/?)(sup|sub|b|i|em|strong|u|small)\b[^>]*?(/?)>", re.I)
# Kept whole while a translation's tags are judged: a note mark that came
# back whole from its token, and a code span, whose `<b>` is its text.
KEPT_WHOLE = re.compile(
    f"{NOTE_MARK}|(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)", re.I | re.DOTALL
)

# Removed from the translated copy of a paragraph. The image belongs to the
# source block above it -- one picture, not two -- and a second footnote
# reference would make Pandoc emit the definition twice.
TRANSLATION_ONLY_DROP = re.compile(INLINE_IMAGE + r"|\[\^[^\]\s]+\]")


# What Pandoc takes for a list item at the start of a block: a bullet, or an
# enumerator (`1.`, `1)`, `(a)`, `iv.`) followed by a space. The escape goes
# on the last character of the marker, which is always punctuation.
LIST_MARKER = re.compile(
    r"^(?P<mark>[-*+]|\(?[0-9]+[.)]|\(?[a-zA-Z]{1,4}[.)]|#{1,6})(?=\s|$)"
)


def _escape_emphasis(text):
    """`text` with every unescaped `*` and `_` outside code spans escaped."""
    parts = []
    last = 0
    for match in CODE_SPAN.finditer(text):
        parts.append(re.sub(r"(?<!\\)([*_])", r"\\\1", text[last : match.start()]))
        parts.append(match.group(0))
        last = match.end()
    parts.append(re.sub(r"(?<!\\)([*_])", r"\\\1", text[last:]))
    return "".join(parts)


class ReadingEditionMarkdownLoader(MarkdownBookLoader):
    """Bilingual Markdown written for a reading edition rather than a diff."""

    # Set by `reading_edition_loader_class`; None means "behave like the
    # plain loader", which is what makes this class usable on its own.
    _state_file = None
    _output_file = None
    _temp_file = None
    _completion_file = None
    _language_tag = None
    # Pandoc's identifiers for the source headings, in document order.
    _heading_ids = ()
    _pandoc = None
    # The bundle whose manifest records what the run noticed; None outside
    # the harness.
    _bundle = None
    # Each assembly's stamped heading lines (`_heading_line`), and the
    # `source.md` lines of blocks that came back as their source.
    _stamped_headings = None
    echo_lines = ()
    # For a Chinese target, ASCII punctuation next to Chinese text in a
    # translation is written full-width (`zh_punctuation.full_width`) as the
    # book is assembled; `--no-zh-punctuation` turns it off. The saved
    # translations keep what the model wrote. Counted per assembly, by kind.
    _zh_punctuation = True
    zh_punctuation_counts = None

    _endpoint = ()
    _legacy_history = ()

    def __init__(self, *args, **kwargs):
        self._parts = {}
        super().__init__(*args, **kwargs)

    def _accept_batch(self, index, translated, model, names):
        super()._accept_batch(index, translated, model, names)
        if not self._track_models:
            return
        if not names:
            # A fixed service or a route with one pinned model.
            if len(getattr(model, "_model_names", ()) or ()) > 1:
                return  # No evidence that any particular model answered.
            names = [credit_name(model)]
        if len(names) == 1:
            names = names * len(translated)
        if len(names) != len(translated):
            return
        for part, name in enumerate(names):
            self._parts[index, part] = self._endpoint, redact(str(name))

    def _restore_checkpoint(self, state):
        super()._restore_checkpoint(state)
        for row in state.get("endpoint_history", []):
            if "parts" not in row:
                continue
            endpoint = tuple(map(tuple, row["endpoint"]))
            name = row["model"]
            for index, part in row["parts"]:
                if not (
                    isinstance(name, str)
                    and type(index) is int
                    and type(part) is int
                    and 0 <= index < len(self.p_to_save)
                    and 0 <= part < len(self.p_to_save[index] or [])
                    and (index, part) not in self._parts
                ):
                    raise ValueError("invalid checkpoint")
                self._parts[index, part] = endpoint, name

    def _history(self):
        by_model = {}
        for part, author in sorted(self._parts.items()):
            by_model.setdefault(author, []).append(part)
        return [
            *self._legacy_history,
            *(
                {"endpoint": endpoint, "model": model, "parts": parts}
                for (endpoint, model), parts in by_model.items()
            ),
        ]

    @staticmethod
    def _history_summary(history):
        """Keep per-part positions in the checkpoint, not its manifest projection."""
        return [
            (
                {
                    "endpoint": row["endpoint"],
                    "model": row["model"],
                    "count": len(row["parts"]),
                    "first_part": row["parts"][0],
                }
                if "parts" in row
                else row
            )
            for row in history
        ]

    def _checkpoint_data(self):
        state = super()._checkpoint_data()
        if self._track_models:
            state["endpoint_history"] = self._history()
        return state

    def _save_progress(self):
        state = super()._save_progress()
        if self._track_models:
            # The atomic result file is authoritative across a kill between writes.
            self._bundle.update_manifest(
                translation={
                    "endpoint_history": self._history_summary(state["endpoint_history"])
                }
            )
        return state

    def _credit_names(self):
        if not self._track_models:
            return redact(str(credit_name(self.translate_model)))
        names = {}
        legacy = []
        for row in self._legacy_history:
            endpoint = dict(row.get("endpoint", ()))
            models = (
                row.get("model")
                or endpoint.get("model_list")
                or endpoint.get("model")
                or ""
            )
            if isinstance(models, str):
                models = models.split(",")
            legacy.extend(redact(name.strip()) for name in models if name.strip())
        for index, batch in enumerate(self.p_to_save):
            for part in range(len(batch or [])):
                author = self._parts.get((index, part))
                if author:
                    names[author[1]] = None
                elif legacy:
                    names.update(dict.fromkeys(legacy))
                    legacy = []
        return ", ".join(names) or redact(str(credit_name(self.translate_model)))

    # -- where the files go -------------------------------------------
    def _state_path(self, md_name):
        if self._state_file is None:
            return super()._state_path(md_name)
        Path(self._state_file).parent.mkdir(parents=True, exist_ok=True)
        return str(self._state_file)

    def _output_path(self):
        if self._output_file is None:
            return super()._output_path()
        return str(self._output_file)

    def _temp_output_path(self):
        if self._temp_file is None:
            return super()._temp_output_path()
        Path(self._temp_file).parent.mkdir(parents=True, exist_ok=True)
        return str(self._temp_file)

    # -- what never reaches the model ----------------------------------
    def _flush_paragraph(self, current_paragraph, line=None):
        """A paragraph, unless it is a structure that is carried as it is.

        Three shapes are kept once, in the source language, and never sent
        anywhere: a footnote definition (a second, translated definition of
        the same note is a duplicate Pandoc resolves by printing both), an
        HTML table (an extractor's normal output, whose cells are not
        prose the pipeline can pair), and a block that is nothing but
        display math.
        """
        if not current_paragraph:
            return
        text = "\n".join(current_paragraph)
        # Only Pandoc decides whether an underlined paragraph is a heading.
        # Normalize that block for the base loader's ATX-heading machinery;
        # leave the inspectable source and every other Markdown block alone.
        if self._pandoc and re.search(r"\n[=-]+\s*$", text):
            ast = parse_markdown(self._pandoc, text)
            blocks = ast.get("blocks", [])
            if len(blocks) == 1 and blocks[0]["t"] == "Header":
                normalized = run_tool(
                    [
                        self._pandoc,
                        "-f",
                        "json",
                        "-t",
                        MARKDOWN_FORMAT,
                        "--markdown-headings=atx",
                        "--wrap=none",
                    ],
                    stdin_text=json.dumps(ast),
                ).stdout.strip()
                self._append_block([normalized], translatable=True, line=line)
                return
        self._append_block(
            current_paragraph, translatable=not self._is_carried_block(text), line=line
        )

    @staticmethod
    def _is_carried_block(text):
        stripped = text.strip()
        if FOOTNOTE_DEFINITION.match(stripped):
            return True
        if HTML_TABLE.match(stripped):
            return True
        # Nothing but maths, markup and numbering -- display math, a figure's
        # `$\mathbf{J}$`, `$\phi = -\int \mathbf{E} \cdot d\mathbf{s}$  (2.7)`:
        # translating it would print the formula twice, and a model shown
        # only placeholders answers with a note about them (Purcell 261026:
        # 625 such blocks, 25 answered "your text is only placeholders").
        bare = stripped
        for pattern, flags in NOT_PROSE:
            bare = re.sub(pattern, " ", bare, flags=flags)
        # What is left of a label is lone Latin letters (`(c)`, `$Q_1$`'s
        # neighbours). Any other letter is prose: a Devanagari word can be one
        # letter and its vowel signs ("मैं भी हूँ।"), and the signs, like the
        # accents of decomposed Latin, are marks, not letters, to `\w`.
        if NON_LATIN_LETTER.search(bare):
            return False
        bare = "".join(c for c in bare if not unicodedata.category(c).startswith("M"))
        return not WORD.search(bare)

    @staticmethod
    def _protect_inline_markdown(text):
        """The base protection, plus math and footnote references.

        The token counter continues from the base's dictionary, so the two
        passes cannot mint the same token, and `_restore_inline_markdown`
        puts all of them back unchanged.
        """
        protected, replacements = MarkdownBookLoader._protect_inline_markdown(text)

        def replace(match):
            token = f"@@BBM_MD_PROTECT_{len(replacements)}@@"
            replacements[token] = match.group(0)
            return token

        for pattern, flags in EXTRA_PROTECTED:
            protected = re.sub(pattern, replace, protected, flags=flags)
        return protected, replacements

    # -- assembly ------------------------------------------------------
    def _render_bilingual_result(self, translate_missing):
        self._used_ids = {}
        self._heading_serial = 0
        self._pending_ids = list(self._heading_ids)
        self._stamped_headings = {}
        result = super()._render_bilingual_result(translate_missing)
        result = self._settle_heading_attributes(result)
        if translate_missing:
            # Only a finished book is stamped. The partial file an
            # interrupted run leaves behind is not a translation of the
            # book and must not claim to be one.
            name = self._credit_names()
            if name:
                result.append(self._credit_block(name))
        return result

    def _assemble_render_items(self, render_items, batches, translated_batches):
        self.pair_count = 0
        self.zh_punctuation_counts = Counter()
        self._full_width = self._zh_punctuation and chinese_target(
            self._language_tag or self.target_language
        )
        self.batch_count = len(batches)
        self.untranslated_batches = sum(
            1 for translated in translated_batches if not translated
        )
        self.echo_lines = self._echoed_lines(batches, translated_batches)
        return super()._assemble_render_items(render_items, batches, translated_batches)

    def _echoed_lines(self, batches, translated_batches):
        """The `source.md` lines of blocks that came back as their source.

        Judged on every pair the book is assembled from, resumed batches
        included, so the report covers the whole book and not only what
        this process translated. Warning only: the block is kept as the
        model returned it (T3, lead 260925 with astra consult, rescoped to
        detection; docs/260925-docs-SKILL_FIELD_TEST_FRICTIONS.md).

        Wired here only, for the reading edition. The plain Markdown,
        EPUB, txt and srt loaders do not run this check.
        """
        target = self._language_tag or self.target_language
        lines = []
        for batch, translated in zip(batches, translated_batches):
            if not translated or len(translated) != len(batch.block_texts):
                continue
            for source, reply, line in zip(
                batch.block_texts, translated, batch.block_lines
            ):
                if line is not None and suspected_echo(source, reply, target):
                    lines.append(line)
        return lines

    def _emit_pair(self, result, source_text, translated_text):
        self.pair_count += 1
        match = HEADING.match(source_text.strip())
        if match:
            translation = self._punctuated(self._heading_translation(translated_text))
            if self.single_translate:
                result.append(self._heading_line(match, translation))
                return
            result.append(self._heading_line(match, None))
            result.append(self._translation_block(self._shield_marker("", translation)))
            return
        translation = self._punctuated(
            self._translation_text(source_text, translated_text)
        )
        if not self.single_translate:
            result.append(source_text)
        if translation:
            translation = self._shield_marker(source_text, translation)
            result.append(self._translation_block(translation))
        elif self.single_translate:
            # Nothing but an image or a note marker: the source copy of the
            # block is the only place it can live.
            result.append(source_text)

    def _punctuated(self, translation):
        """`translation` with full-width punctuation next to Chinese text.

        Only for a Chinese target and unless turned off; anything else is
        returned as it came. Applied to the text the book shows, never to
        the saved translation, so every pair a book is assembled from --
        resumed batches included -- gets it, and the checkpoint keeps what
        the model wrote.
        """
        if not translation or not self._full_width:
            return translation
        normalized = full_width(translation)
        self.zh_punctuation_counts.update(normalized.counts)
        return normalized.text

    @staticmethod
    def _translation_text(source_text, translated_text):
        """The translated paragraph, with what belongs to the source removed.

        `_restore_inline_markdown` puts every protected span back into both
        copies, which is right for a link or a code span and wrong for an
        image and a footnote reference: the first would print the picture
        twice, the second would make Pandoc emit two identically-worded
        definitions of one note. The surrounding translated prose stays. So
        does a code fence only when the source block has one, and inline
        HTML only when its tags still pair up; otherwise the tags go and
        their text stays.
        """
        # Never clean inside a restored span, even when it contains note
        # syntax, repeated spaces or a literal HTML example.
        kept = [match.group() for match in KEPT_WHOLE.finditer(translated_text)]
        prose = KEPT_WHOLE.split(translated_text)[:: KEPT_WHOLE.groups + 1]
        prose = [TRANSLATION_ONLY_DROP.sub("", piece) for piece in prose]
        if not FENCE.search(source_text):
            prose = [FENCE.sub("", piece) for piece in prose]
        if not _tags_pair_up("".join(prose)):
            prose = [INLINE_TAG.sub("", piece) for piece in prose]
        cleaned = []
        for i, piece in enumerate(prose):
            piece = re.sub(r"[ \t]{2,}", " ", piece)
            cleaned.append(
                re.sub(r"[ \t]+([,.;:!?)\u3001\u3002\uff0c\uff0e])", r"\1", piece)
            )
            if i < len(kept):
                cleaned.append(kept[i])
        return "".join(cleaned).strip()

    @staticmethod
    def _shield_marker(source_text, translation):
        """A translation that starts like a list item, kept as prose.

        `2.1. 方法` or `(a) 动作融合` begins with what Pandoc reads as a list
        marker, so a numbered heading's translation came back as an ordered
        list inside its div (found 260920). The marker's punctuation is
        escaped, unless the source block began with a marker too -- then it
        is a list, and stays one.
        """
        if LIST_MARKER.match(source_text.lstrip()):
            return translation
        match = LIST_MARKER.match(translation)
        if not match:
            return translation
        punctuation = match.end("mark") - 1
        return translation[:punctuation] + "\\" + translation[punctuation:]

    # -- headings -------------------------------------------------------
    def _heading_line(self, match, replacement):
        hashes, text = match.group(1), match.group(2)
        existing = HEADING_ATTRIBUTES.search(text)
        attributes = existing.group(1) if existing else ""
        if existing:
            text = text[: existing.start()].rstrip()
        source_id = re.search(r"(?:^|\s)#([^\s]+)", attributes)
        identifier = self._next_identifier(source_id.group(1) if source_id else text)
        # Replace just the ID; keep source classes and key/value attributes.
        attributes = re.sub(r"(?:^|\s)#[^\s]+", "", attributes).strip()
        suffix = f" {attributes}" if attributes else ""
        if replacement is not None:
            text = replacement
        attribute = f"{{#{identifier}{suffix}}}"
        line = f"{hashes} {text} {attribute}"
        if self._stamped_headings is not None:
            self._stamped_headings[line] = (hashes, text, attribute, identifier)
        return line

    def _settle_heading_attributes(self, result):
        """Every stamped heading's `{#id}` read by Pandoc as its attribute.

        An emphasis opener that never closes (an OCR'd `## *习题5.22`, a
        stray `**`) makes Pandoc read the attribute as heading text: the
        literal `{#...}` then shows in the heading and in the contents.
        Asked of Pandoc once for the whole book; a heading it misreads has
        its `*` and `_` escaped, which prints them as the source printed
        them (skill field test 260925). Only a heading with a `*` or `_` in
        its text can be misread that way, or changed by the escape, so only
        those are asked about; a book with none makes no Pandoc call.
        """
        stamped = self._stamped_headings
        indexes = [
            i
            for i, item in enumerate(result)
            if item in stamped and re.search(r"[*_]", stamped[item][1])
        ]
        if not indexes or not self._pandoc:
            return result
        lines = [result[i] for i in indexes]
        blocks = parse_markdown(self._pandoc, "\n\n".join(lines)).get("blocks", [])
        if len(blocks) != len(lines):
            return result
        for index, line, block in zip(indexes, lines, blocks):
            hashes, text, attribute, identifier = stamped[line]
            if block.get("t") == "Header" and block["c"][1][0] == identifier:
                continue
            result[index] = f"{hashes} {_escape_emphasis(text)} {attribute}"
        return result

    def _next_identifier(self, fallback):
        """The identifier Pandoc already gave this heading, if we have it.

        Reusing the canonical one is what keeps a `[see](#chapter-two)`
        written against the source working in the bilingual file and in the
        EPUB; a slug of our own would silently break every internal link,
        and Pandoc's own duplicate suffixes (`notes`, `notes-1`) come along
        with it. The slug below is only for a heading Pandoc did not report
        -- an edited file, or one nested where the loader sees it and the
        parser does not.
        """
        while self._pending_ids:
            candidate = self._pending_ids.pop(0)
            if candidate and candidate not in self._used_ids:
                self._used_ids[candidate] = 1
                self._heading_serial += 1
                return candidate
        return self._claim_id(self._slug(fallback))

    def _claim_id(self, candidate):
        """A heading identifier that is used exactly once in this book.

        Repeated chapter titles ("Notes", "Introduction") are normal, and
        two headings sharing an id give Pandoc two navigation entries
        pointing at the same place.
        """
        self._heading_serial += 1
        if not candidate or not re.match(r"^[^\W\d_]", candidate, re.UNICODE):
            candidate = f"section-{self._heading_serial}"
        if candidate not in self._used_ids:
            self._used_ids[candidate] = 1
            return candidate
        suffix = 1
        unique = f"{candidate}-{suffix}"
        while unique in self._used_ids:
            suffix += 1
            unique = f"{candidate}-{suffix}"
        self._used_ids[unique] = 1
        return unique

    @staticmethod
    def _slug(text):
        slug = re.sub(r"[^\w\s-]", "", text.strip().lower(), flags=re.UNICODE)
        slug = re.sub(r"[\s_]+", "-", slug).strip("-")
        return re.sub(r"-{2,}", "-", slug)

    @staticmethod
    def _heading_translation(text):
        """A translated heading as running text.

        Models return `## 第一章` for `## Chapter One`; kept as a heading it
        would be a second TOC entry for the same chapter, and kept with the
        hashes visible it would be neither. A heading never holds a code
        fence, so one in the reply is the model's, and goes.
        """
        stripped = FENCE.sub("", text).strip()
        stripped = re.sub(r"^#{1,6}\s*", "", stripped)
        stripped = HEADING_ATTRIBUTES.sub("", stripped)
        return stripped.strip()

    # -- fenced divs ----------------------------------------------------
    def _translation_block(self, text):
        attributes = f".{TRANSLATION_CLASS}"
        if self._language_tag:
            attributes += f' lang="{self._language_tag}"'
        return self._fence(text.strip(), attributes)

    def _credit_block(self, name):
        line = f"{CREDIT_PREFIX}{name}, {time.localtime().tm_year}."
        return self._fence(line, f".{CREDIT_CLASS}")

    @staticmethod
    def _fence(text, attributes):
        """A fenced div long enough that the text inside cannot close it."""
        longest = 0
        for line in text.splitlines():
            run = re.match(r"^\s*(:{3,})", line)
            if run:
                longest = max(longest, len(run.group(1)))
        colons = ":" * max(3, longest + 1)
        return f"{colons} {{{attributes}}}\n{text}\n{colons}"

    # -- completion ------------------------------------------------------
    def make_bilingual_book(self):
        super().make_bilingual_book()
        self._report_echoes()
        self._report_zh_punctuation()
        self._write_completion_record()

    def _report_zh_punctuation(self):
        """One line, when the finished book had any mark written full-width."""
        count = sum(self.zh_punctuation_counts.values())
        if count:
            print(ZH_PUNCTUATION_WRITTEN.format(count=count))

    def _report_echoes(self):
        """Say once which blocks came back identical, and record them.

        On a bundle the warning is also a manifest limitation. The previous
        translation's line is dropped first (`translation.limitations`), so
        a rerun that no longer echoes leaves nothing stale behind.
        """
        warning = echo_warning(self.echo_lines)
        if warning:
            print(warning)
        if self._bundle is None:
            return
        previous = (self._bundle.read_manifest().get("translation") or {}).get(
            "limitations"
        )
        self._bundle.drop_limitations(previous or [])
        recorded = [warning] if warning else []
        self._bundle.add_limitations(recorded)
        self._bundle.update_manifest(translation={"limitations": recorded})

    def _write_completion_record(self):
        """Proof, on disk, that the book was finished.

        The interrupt path in the base loader exits zero after saving
        progress, so a caller that reads an exit status alone cannot tell a
        finished translation from an abandoned one. This file is written
        after `save_file` returned, on the success path, and nowhere else.
        """
        if self._completion_file is None:
            return
        output = Path(self._output_path())
        record = {
            "completed": True,
            "output": str(output),
            "output_sha256": sha256_file(output),
            "pairs": getattr(self, "pair_count", 0),
            "batches": getattr(self, "batch_count", 0),
            "untranslated_batches": getattr(self, "untranslated_batches", 0),
            "sample": bool(self.is_test),
            "test_num": self.test_num if self.is_test else None,
            "translator": self._credit_names(),
            "endpoint_history": self._history_summary(self._history()),
        }
        path = Path(self._completion_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )


def saved_credit(path):
    """Read the final credit if an older bundle has no completion record."""
    tail = path.read_text(encoding="utf-8").rstrip().splitlines()[-3:]
    if len(tail) == 3 and CREDIT_CLASS in tail[0] and tail[1].startswith(CREDIT_PREFIX):
        match = re.fullmatch(r"(.+), \d{4}\.", tail[1][len(CREDIT_PREFIX) :])
        if match:
            return match.group(1)
    return None


def _tags_pair_up(text):
    open_tags = []
    for match in INLINE_TAG.finditer(text):
        closing, name, self_closing = match.groups()
        name = name.lower()
        if self_closing:
            continue
        if not closing:
            open_tags.append(name)
        elif not open_tags or open_tags.pop() != name:
            return False
    return not open_tags


def full_width_translations(text):
    """A finished `book_bilingual.md` with its translations' punctuation fixed.

    `zh_punctuation.full_width` over the content of each translation block
    this module wrote, and nothing else: the source blocks, an operator's
    edits outside the translations and the credit line stay as they are.
    A block is recognized by its opening line (`TRANSLATION_OPENING`)
    outside a code block, and ends at its fence alone on a line
    (`translation_end`). An opening line without that closing fence is left
    alone, and so is what follows it. Returns a `Normalized` with the
    counts of every block together.
    """
    lines = markdown_lines(text)
    contents = [line[2] for line in lines]
    pieces = []
    counts = Counter()
    kept = 0  # where the text not yet copied begins
    fence = None
    index = 0
    while index < len(lines):
        content = lines[index][2]
        if fence is not None:
            if closes_code_fence(fence, content):
                fence = None
        elif code_fence_opening(content):
            fence = code_fence_opening(content)
        else:
            closing = translation_end(contents, index)
            if closing:
                start, end = lines[index][1], lines[closing][0]
                normalized = full_width(text[start:end])
                pieces += [text[kept:start], normalized.text]
                counts.update(normalized.counts)
                kept = end
                index = closing
        index += 1
    pieces.append(text[kept:])
    return Normalized("".join(pieces), counts)


def translation_end(lines, opening):
    """The index of the line that closes the block opened at `opening`, or None.

    In a block `_fence` wrote, every colon run inside is shorter than the
    fence, so the first line with a run as long is the closing one -- or,
    when it is anything but the fence alone, the block is not ours.
    """
    match = TRANSLATION_OPENING.match(lines[opening])
    if not match:
        return None
    fence = match.group(1)
    for later in range(opening + 1, len(lines)):
        content = lines[later]
        run = re.match(r"^\s*(:{3,})", content)
        if run and len(run.group(1)) >= len(fence):
            return later if content.rstrip() == fence else None
    return None


def echo_warning(lines):
    """`ECHO_UNRESOLVED` for these `source.md` lines, or None when there are none."""
    if not lines:
        return None
    named = ", ".join(f"line {line}" for line in lines[:ECHO_LINES_NAMED])
    rest = len(lines) - ECHO_LINES_NAMED
    if rest > 0:
        named += f" and {rest} more"
    return ECHO_UNRESOLVED.format(count=len(lines), blocks=named)


def reading_edition_loader_class(
    bundle,
    *,
    language_tag=None,
    heading_ids=(),
    pandoc=None,
    zh_punctuation=True,
    endpoint=(),
    legacy_history=(),
):
    """A loader class bound to one bundle, for `cli.main`'s md seam.

    A subclass rather than a configured instance because the CLI builds the
    loader itself — that is the whole point of going through it — and a
    subclass carries the bundle without any global being patched.
    """

    class BundleMarkdownLoader(ReadingEditionMarkdownLoader):
        _track_models = True
        _endpoint = tuple(map(tuple, endpoint))
        # Old entries name a replaced endpoint, but not what it translated.
        _legacy_history = tuple(
            row
            for row in legacy_history
            if "parts" not in row and "first_part" not in row
        )
        _state_file = bundle.work_file(TRANSLATE_STATE)
        _output_file = bundle.bilingual_markdown
        _temp_file = bundle.work_file(TRANSLATE_TEMP)
        _completion_file = bundle.work_file(TRANSLATE_RESULT)
        _language_tag = language_tag
        _heading_ids = tuple(heading_ids)
        _pandoc = pandoc
        _bundle = bundle
        _zh_punctuation = zh_punctuation

    return BundleMarkdownLoader
