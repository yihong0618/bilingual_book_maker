from html import escape
import json
import sys
from pathlib import Path

from tqdm import tqdm

from book_maker.session_context import after_checkpoint
from book_maker.files import replacement_for, sha256_file, sha256_text
from book_maker.redaction import redact
from book_maker.request_retry import refused_by_provider
from book_maker.session_context import handoff_path
from book_maker.utils import prompt_config_to_kwargs

from .base_loader import BaseBookLoader
from .plain_progress import (
    checkpoint_paths,
    usable_text,
    translate_text,
    read_progress,
    resume_available,
    settings,
    write_progress,
)

import fitz

from ebooklib import epub

PDF_LAYOUTS = ("top-bottom", "side-by-side")


def create_bilingual_pdf(pairs, out_path, title, layout="top-bottom"):
    try:
        with replacement_for(out_path) as candidate:
            _write_bilingual_pdf(pairs, candidate, title, layout)
    except ImportError as e:
        print(f"pdf creation skipped: install reportlab first ({e})")
        return False
    return True


def _write_bilingual_pdf(pairs, out_path, title, layout):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    if layout not in PDF_LAYOUTS:
        raise ValueError(f"unsupported pdf layout: {layout}")

    font = "Helvetica"
    ttf_path = Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf")
    try:
        if ttf_path.exists():
            font = "BBMArialUnicode"
            if font not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(font, str(ttf_path)))
        else:
            font = "STSong-Light"
            if font not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(UnicodeCIDFont(font))
    except Exception:
        font = "Helvetica"

    page_w, page_h = A4
    left = right = 46
    top = 52
    bottom = 46
    font_size = 9.5
    label_size = 8
    leading = 13
    max_w = page_w - left - right
    col_gap = 18
    col_w = (max_w - col_gap) / 2
    width_cache = {}

    def width(text, size=font_size):
        key = (text, size)
        if key not in width_cache:
            width_cache[key] = pdfmetrics.stringWidth(text, font, size)
        return width_cache[key]

    def wrap_line(line, line_w):
        line = line.replace("\t", "    ").rstrip()
        if not line:
            return [""]
        out, cur, cur_w = [], [], 0.0
        for ch in line:
            ch_w = width(ch)
            if cur and cur_w + ch_w > line_w:
                out.append("".join(cur).rstrip())
                cur = [] if ch == " " else [ch]
                cur_w = 0.0 if ch == " " else ch_w
            else:
                cur.append(ch)
                cur_w += ch_w
        if cur:
            out.append("".join(cur).rstrip())
        return out or [""]

    def wrap_text(text, line_w):
        lines = []
        for raw in str(text or "").splitlines() or [""]:
            lines.extend(wrap_line(raw, line_w))
        return lines

    c = canvas.Canvas(str(out_path), pagesize=A4)
    c.setTitle(title)
    page_no = 0

    def new_page():
        nonlocal page_no, y
        if page_no:
            c.showPage()
        page_no += 1
        c.setStrokeColor(colors.HexColor("#d9d9d9"))
        c.setLineWidth(0.4)
        c.line(left, page_h - 36, page_w - right, page_h - 36)
        c.line(left, 34, page_w - right, 34)
        c.setFillColor(colors.HexColor("#666666"))
        c.setFont(font, 8)
        header = title
        while width(header, 8) > max_w:
            header = header[:-4] + "..."
        c.drawString(left, page_h - 28, header)
        c.drawCentredString(page_w / 2, 22, str(page_no))
        c.setFillColor(colors.black)
        c.setFont(font, font_size)
        y = page_h - top

    def ensure(lines=1):
        if y - lines * leading < bottom:
            new_page()

    def draw_label(text, x):
        c.setFillColor(colors.HexColor("#666666"))
        c.setFont(font, label_size)
        c.drawString(x, y, text)
        c.setFillColor(colors.black)
        c.setFont(font, font_size)

    y = page_h - top
    new_page()

    for original, translated in pairs:
        if layout == "top-bottom":
            for label, text in (("Original", original), ("Translation", translated)):
                ensure(2)
                draw_label(label, left)
                y -= leading
                for line in wrap_text(text, max_w):
                    ensure()
                    if line:
                        c.drawString(left, y, line)
                    y -= leading
                y -= 4
            ensure()
            c.setStrokeColor(colors.HexColor("#eeeeee"))
            c.line(left, y + 4, page_w - right, y + 4)
            y -= 4
            continue

        original_lines = wrap_text(original, col_w)
        translated_lines = wrap_text(translated, col_w)
        row_count = max(len(original_lines), len(translated_lines))
        ensure(2)
        draw_label("Original", left)
        draw_label("Translation", left + col_w + col_gap)
        y -= leading
        for i in range(row_count):
            ensure()
            if i < len(original_lines) and original_lines[i]:
                c.drawString(left, y, original_lines[i])
            if i < len(translated_lines) and translated_lines[i]:
                c.drawString(left + col_w + col_gap, y, translated_lines[i])
            y -= leading
        ensure()
        c.setStrokeColor(colors.HexColor("#eeeeee"))
        c.line(left, y + 4, page_w - right, y + 4)
        y -= 6

    c.save()


class PDFBookLoader(BaseBookLoader):
    def __init__(
        self,
        pdf_name,
        model,
        key,
        resume,
        language,
        model_api_base=None,
        is_test=False,
        test_num=5,
        prompt_config=None,
        single_translate=False,
        context_flag=False,
        context_paragraph_limit=0,
        context_mode="window",
        context_compact_at=None,
        no_context_compact=False,
        glossary=None,
        glossary_auto=None,
        temperature=1.0,
        source_lang="auto",
        parallel_workers=1,
        pdf_layout="none",
        language_tag=None,
    ) -> None:
        if fitz is None:
            raise Exception("PyMuPDF (fitz) is required to use PDF loader")

        self.pdf_name = pdf_name
        self._prompt_config = prompt_config
        self.language = language
        self.language_tag = language_tag
        self._pins = glossary.to_lines() if glossary else ""
        self._session = context_mode == "session"
        self._snapshot = handoff_path(pdf_name)
        if is_test:
            self._snapshot = self._snapshot.with_name(
                f"{self._snapshot.stem}.sample-{test_num}.md"
            )
        self._snapshot_digest = None
        self.translate_model = model(
            key,
            language,
            api_base=model_api_base,
            temperature=temperature,
            source_lang=source_lang,
            context_flag=context_flag,
            context_paragraph_limit=context_paragraph_limit,
            context_mode=context_mode,
            context_compact_at=context_compact_at,
            no_context_compact=no_context_compact,
            glossary=glossary,
            glossary_auto=glossary_auto,
            handoff_path=self._snapshot,
            **prompt_config_to_kwargs(prompt_config),
        )
        self.is_test = is_test
        self.p_to_save = []
        self.bilingual_result = []
        self.bilingual_temp_result = []
        self.test_num = test_num
        self.batch_size = 10
        self.single_translate = single_translate
        self.parallel_workers = max(1, parallel_workers)
        self.pdf_layout = pdf_layout

        try:
            self._source_sha256 = sha256_file(self.pdf_name)
            doc = fitz.open(self.pdf_name)
            lines = []
            total_pages = len(doc)
            with tqdm(total=total_pages, desc="Extracting text", unit="pg") as pbar:
                empty_pages = []
                for number, page in enumerate(doc, 1):
                    text = page.get_text("text")
                    if not text.strip():
                        empty_pages.append(number)
                    lines.extend(text.splitlines())
                    pbar.update(1)
            if not lines or not any(line.strip() for line in lines):
                raise SystemExit(
                    f"{pdf_name}: no text extracted. For scans use --to-epub --pdf-ocr."
                )
            if empty_pages:
                print(
                    f"Warning: no text extracted on pages {empty_pages}. For scans use --to-epub --pdf-ocr."
                )
            self.origin_book = lines
        except Exception as e:
            raise Exception("can not load file") from e

        self.resume = resume
        self.bin_path, self.resume_path = checkpoint_paths(
            pdf_name, test_num if is_test else None
        )

    def _make_new_book(self, book):
        pass

    def _try_create_epub(self):
        """Try to create an EPUB file from translated content.

        The EPUB is created from the `self.bilingual_result` list which alternates
        original and translated strings. If EPUB creation fails for any reason,
        this function will log the error and leave the TXT fallback intact.
        """
        if epub is None:
            # ebooklib not installed; skip EPUB generation
            return False

        if not self.bilingual_result:
            return False

        try:
            book = epub.EpubBook()
            title = Path(self.pdf_name).stem
            # Minimal metadata
            try:
                book.set_identifier(title)
                book.set_title(title)
                if self.language_tag:
                    book.set_language(self.language_tag)
            except Exception:
                # be tolerant about metadata API differences
                pass

            chapters = []
            for i, (orig, trans) in enumerate(self._pairs()):
                # basic html content: original then translated
                content = ""
                if orig:
                    content += (
                        '<div class="original">'
                        + "<p>"
                        + escape(orig).replace("\n", "<br/>")
                        + "</p></div>"
                    )
                if trans:
                    content += (
                        '<div class="translation">'
                        + "<p>"
                        + escape(trans).replace("\n", "<br/>")
                        + "</p></div>"
                    )

                chap = epub.EpubHtml(
                    title=f"part_{i}",
                    file_name=f"index_split_{i:03d}.xhtml",
                    lang=(
                        book.get_metadata("DC", "language")[0][0]
                        if book.get_metadata("DC", "language")
                        else None
                    ),
                )
                chap.content = content
                book.add_item(chap)
                chapters.append(chap)

            # table of contents and spine
            book.toc = tuple(chapters)
            book.spine = ["nav"] + chapters

            # add navigation files
            book.add_item(epub.EpubNcx())
            book.add_item(epub.EpubNav())

            out_path = f"{Path(self.pdf_name).parent}/{Path(self.pdf_name).stem}_bilingual.epub"
            with replacement_for(out_path) as candidate:
                if epub.write_epub(str(candidate), book) is False:
                    raise OSError("EbookLib could not write the EPUB")
            return True
        except Exception as e:
            print(f"create epub failed: {e}")
            return False

    def _try_create_pdfs(self):
        if self.pdf_layout == "none":
            return

        layouts = PDF_LAYOUTS if self.pdf_layout == "all" else (self.pdf_layout,)
        pairs = list(self._pairs())
        for layout in layouts:
            out_path = (
                Path(self.pdf_name).parent
                / f"{Path(self.pdf_name).stem}_bilingual_{layout}.pdf"
            )
            if create_bilingual_pdf(pairs, out_path, Path(self.pdf_name).stem, layout):
                print(f"created pdf: {out_path.name}")

    def _pairs(self):
        rows = iter(self.bilingual_result)
        for row in rows:
            yield ("", row) if self.single_translate else (row, next(rows, ""))

    def _source_batches(self, *, legacy=False):
        lines = self.origin_book
        if self.is_test and not legacy:
            lines = lines[: self.test_num]
        requested = 0
        for offset in range(0, len(lines), self.batch_size):
            text = "\n".join(lines[offset : offset + self.batch_size])
            if text.strip():
                yield text
                if legacy and self.is_test:
                    # 1.3.4 stopped *after* exceeding the requested count.
                    requested += self.batch_size
                    if requested > self.test_num:
                        break

    def _restore_batches(self, state, batches):
        results = state["translated_batches"]
        if not isinstance(results, dict):
            raise ValueError
        expected = self._binding
        original = batches
        # The released format had neither a report field nor a pin hash.
        # Samples shared the full-run path. Never relax a newer binding.
        legacy = (
            set(state) == {"extraction", "translated_batches"}
            and "pins_sha256" not in state["extraction"]
            and (not self.is_test or self.resume_path != self.bin_path)
        )
        if legacy:
            expected = expected.copy()
            expected.pop("pins_sha256", None)
            if self.is_test:
                original = list(self._source_batches(legacy=True))
                expected["partition_sha256"] = sha256_text(
                    json.dumps(original, ensure_ascii=False)
                )
        if state["extraction"] != expected or len(results) > len(original):
            raise ValueError
        saved = [results[str(index)] for index in range(len(results))]
        if not all(usable_text(text) for text in saved):
            raise ValueError
        if legacy and saved and self._pins:
            print("The old PDF checkpoint cannot verify the original pinned terms.")
        # Do not include the extra whole batch bought by an old sample.
        # A paid batch straddling the limit cannot be split by output line:
        # keep it paired with its actual input and never resend it.
        self.p_to_save = saved[: len(batches)]
        if (
            original is not batches
            and original[: len(self.p_to_save)] != batches[: len(self.p_to_save)]
        ):
            print("Keeping the last paid PDF batch intact beyond the sample limit.")
            return original[: len(batches)]
        return batches

    def _snapshot_hash(self):
        try:
            return sha256_file(self._snapshot)
        except OSError:
            return None

    def _render_batches(self, batches):
        result = []
        for index, text in enumerate(batches):
            if not self.single_translate:
                result.append(text)
            if index < len(self.p_to_save):
                result.append(self.p_to_save[index])
        return result

    def make_bilingual_book(self):
        batches = list(self._source_batches())
        self._binding = settings(
            self._source_sha256,
            self.language,
            self._resolved_prompt(),
            batch_size=self.batch_size,
            partition_sha256=sha256_text(json.dumps(batches, ensure_ascii=False)),
        )
        if self._pins:
            self._binding["pins_sha256"] = sha256_text(self._pins)
        if self.resume and resume_available(self.resume_path, self.pdf_name):
            with read_progress(self.resume_path) as state:
                batches = self._restore_batches(state, batches)
                digest = state.get("handoff_sha256")
            if self.p_to_save and self._session:
                restore = getattr(self.translate_model, "restore_session_handoff", None)
                if restore and digest and digest == self._snapshot_hash():
                    if restore(expected_sha256=digest):
                        self._snapshot_digest = digest
                else:
                    print("No matching handoff; the resumed session starts fresh.")
        self._batches = batches
        restored = len(self.p_to_save)
        try:
            for index, text in enumerate(tqdm(batches, desc="Translating", unit="b")):
                if index < len(self.p_to_save):
                    continue
                self.p_to_save.append(translate_text(self.translate_model, text))
                self._save_progress()
                after_checkpoint()
                if self._session:
                    digest = getattr(self.translate_model, "handoff_sha256", None)
                    if digest and digest != self._snapshot_digest:
                        self._snapshot_digest = digest
                        self._save_progress()
            self.bilingual_result = self._render_batches(batches)

            txt_out = (
                f"{Path(self.pdf_name).parent}/{Path(self.pdf_name).stem}_bilingual.txt"
            )
            self._publish_text(txt_out)

            # try to create an EPUB alongside the TXT fallback; if EPUB fails we still keep the TXT file
            epub_ok = self._try_create_epub()
            if epub_ok:
                print(f"created epub: {Path(self.pdf_name).stem}_bilingual.epub")
            else:
                print(
                    "epub creation skipped or failed; bilingual text saved to txt fallback"
                )
            self._try_create_pdfs()
            # A pdf run leaves a txt always and an epub when it can. The book
            # is the epub where there is one; the txt is what the operator has
            # otherwise, and naming the fallback beats naming nothing.
            self.announce_saved_book(
                f"{Path(self.pdf_name).parent}/"
                f"{Path(self.pdf_name).stem}_bilingual.epub"
                if epub_ok
                else txt_out
            )

        except (KeyboardInterrupt, Exception) as e:
            if not restored or len(self.p_to_save) > restored:
                self._save_progress()
            self._save_temp_book()
            if refused_by_provider(e):
                raise
            print(redact(e))
            print("you can resume it next time")
            sys.exit(130 if isinstance(e, KeyboardInterrupt) else 1)

    def _save_temp_book(self):
        self.bilingual_temp_result = self._render_batches(self._batches)
        self.save_file(
            f"{Path(self.pdf_name).parent}/{Path(self.pdf_name).stem}_bilingual_temp.txt",
            self.bilingual_temp_result,
        )

    def _save_progress(self):
        write_progress(
            self.bin_path,
            {
                "extraction": self._binding,
                "handoff_sha256": self._snapshot_digest,
                "translated_batches": dict(enumerate(self.p_to_save)),
            },
            sample_fields=(
                ("extraction", "translated_batches") if self.is_test else None
            ),
        )
