# PDF to bilingual EPUB

If you want a PDF as a bilingual book with a table of contents, read two pages first, then run the whole file:

```bash
python make_book.py --book_name paper.pdf --to-epub --pages 1-2 --test
python make_book.py --book_name paper.pdf --to-epub --use_context session
```

Read `paper_pages-1-2_book/source.md` between the two. [Recommended settings for PDF](recommended-pdf.md) has the command for each kind of document and each system.

The route has been checked on arXiv papers and a set of books, scans and browser-saved pages, not on every PDF shape. Issues and pull requests are welcome; attach the PDF if it can be shared, or the page of `source.md` that came out wrong.

## What it does

`--to-epub` reads the PDF with [docling](https://github.com/docling-project/docling)'s layout and table models into Markdown, translates that Markdown with the Markdown loader, and has Pandoc build a reflowable bilingual EPUB. Every paragraph is followed by its translation, and the table of contents follows the headings: each entry reads the heading and its translation, `Chapter 1 / 第1章`. Heading levels are read from the page itself: numbering first (`1.`, `1.1`, `I.`, `A.`), then font size and weight. Figures stay pictures, and each display formula is cropped from the page as a picture and placed where it stood. Pages with no text layer, a scan, are read by the OCR models only when you pass `--pdf-ocr`; a scan whose text layer is wrong can have it replaced with `--ocr-replace-layer`. If you name a vision model with `--img-model`, it looks at each page and corrects the roles docling gave the regions (a heading that is really an author line, a code listing read as footnotes) before the Markdown is written.

Everything lives in a working folder beside the PDF, `<name>_book/`: `source.md` (the extraction), `assets/`, `book_bilingual.md` (the translation) and a manifest. The finished book is copied out as `<name>_bilingual.epub`. Rerunning the same command reuses the extraction and a finished translation, so you can stop, read `source.md`, fix a heading, and go on without paying twice. A finished translation is also reused on another model, key or address, and after the built-in prompt changed, without a key; delete `book_bilingual.md` to translate it again. A PDF is a page description, not a document: it stores glyphs at positions and knows nothing of paragraphs or headings, so every extractor guesses the structure back. A heading one level off or a table that arrives as prose is the format showing through, and a minute's edit in `source.md`.

`source.md` marks where each page starts with a comment, `<!-- page N -->`. N is the page's number in the PDF file, counted from 1: the numbers `--pages` takes, not the number printed on the page. A page with nothing on it keeps its marker, so the numbering never slips. Rarely, docling returns an item with no page. Such items are written once, at the end of `source.md`, under `<!-- unplaced -->`, and the run says how many. Their place in the reading order is lost: move them where they belong, or delete them, before you translate.

## Setup

1. Install the PDF extra: `pip install ".[pdf]"` from a clone of the repository, or `pip install "bbook_maker[pdf]"` from PyPI (Linux without an NVIDIA card and Windows with one add PyTorch's own index: [Installing the PDF extra](../installation-pdf.md)). You also need Pandoc **3.11 or newer** on PATH. No Java.
2. The models (about 500 MB) download on the first run.
3. Read the first two pages before anything longer, and read `source.md`, the headings at least, before you pay for the full translation. They become the table of contents.

The route's flags:

| flag | what it does |
|---|---|
| `--to-epub` | Take this route. |
| `--pdf-parser ENGINE` | `docling` (default, the local models) or `datalab`: see [Datalab instead of the local models](#datalab-instead-of-the-local-models). |
| `--pdf-ocr` | Read pages that have no text layer. Off by default: a born-digital PDF is already readable, and OCR costs several times the time without changing what is read. Layout, heading and table detection run either way. |
| `--ocr-replace-layer` | With `--pdf-ocr`: OCR every page and use that text instead of the text layer the PDF carries. Off by default: a layer is kept and only pages without one are OCR'd. For a scan whose layer is wrong (another language, or garbage from a poor OCR); on a clean scan the layer reads better than the local engine. Turning it on or off reads the PDF again on the next run. |
| `--ocr-lang LANGS` | With `--pdf-ocr`: the languages the OCR engine reads, in its own codes. `auto` picks ocrmac on a Mac and rapidocr elsewhere; the pdf extra installs both, and neither downloads anything. [Which OCR engine](pdf-ocr-engines.md) has the measurement. The codes: rapidocr `ch`, `en`, `latin`; easyocr `ch_sim`, `ja`, `ko`; ocrmac `zh-Hans`, `ja-JP`. A BCP-47 tag behind `iso:` (`iso:zh`, `iso:ja`, `iso:zh-Hant`) works on every engine, so it is the safe choice when you do not know which one will run. rapidocr has no `ch_sim`: for Chinese write `iso:zh`. rapidocr reads one language per run and uses the first. The run prints the engine and languages it used. |
| `--ocr-engine ENGINE` | With `--pdf-ocr`: which OCR engine reads the pages: `auto` (default; the first installed of ocrmac, rapidocr, easyocr), `rapidocr`, `ocrmac` (macOS), `easyocr` or `tesseract`. An engine that is not installed is refused before any page is read. Which to choose, measured: [Which OCR engine](pdf-ocr-engines.md). |
| `--device auto\|cpu\|cuda\|mps\|xpu` | Where the models run. `auto` detects CUDA or MPS and falls back to the CPU. The CPU gives the same text, only slower. |
| `--pages 12-30` | Only these pages, numbered from 1 (`1,3,5-7` works too). Overlapping ranges are read once. The book gets its own names: `<name>_pages-12-30_book/`, `<name>_pages-12-30_bilingual.epub`. |
| `--no-formula-images` | Leave display formulas as `<!-- formula-not-decoded -->` placeholders. Almost never what you want: the parser never reads equations, so without the pictures the mathematics is missing. |
| `--pdf-image-dpi N` | How sharp the figures are, in dots per inch of the PDF's own page size (72 to 600). Default 200: sharp on a tablet or a high-density e-reader; 150 for a smaller book, 300 for figures with tiny labels. A rerun at another value redraws the figures only; the extraction and the translation are kept. Formulas keep their own resolution. A figure that is a single embedded picture keeps that picture's own resolution when it is lower, and no figure goes above 5.6 megapixels. |
| `--img-model MODEL` | A vision model that corrects region roles from the page image. Off unless named here or as the provider entry's `img_model`; never the translating model by fallback. `none` turns an entry's model off. See [Correcting region roles](#correcting-region-roles-with-a-vision-model). |
| `--img-base-url URL` | Where that model is served, when it is not the run's endpoint (OpenAI-compatible only). |
| `--img-key KEY` | The key for `--img-base-url`. Defaults to the run's key on the run's own endpoint. |
| `--no-zh-punctuation` | For a Chinese target: keep the translation's punctuation as the model wrote it. By default ASCII `, : ; ! ? ( )` next to Chinese text are written full-width, and the run says how many. For a book translated without it: [Mend a translation by hand](#mend-a-translation-by-hand). |

Every Markdown-loader flag works unchanged: `--use_context session` (recommended), `--glossary`, `--parallel-workers` (not with a session), `--no-thinking`, `--test`. The full list is on [PDF](../formats/pdf.md). `--resume` and `--single_translate` are not taken: a rerun resumes by itself, and the book is always bilingual. A combination the translation would refuse, such as `--no-thinking` on the codex route, is refused before the extraction starts, so nothing is paid for first. `--classify-model` does nothing on this route yet; the run warns.

## Correcting region roles with a vision model

docling cuts each page into regions and labels them: text, heading, title, caption, footnote, code, table, picture. Some labels are wrong, and the book shows it: an author line in the table of contents, a code listing printed as prose, a figure label promoted to a section. With `--img-model`, each page is shown to the model with docling's regions drawn and numbered on it. The model answers one role per region (text, heading, title, caption, footnote, code) or abstains. Accepted answers replace the labels before the Markdown is written, so the contents and the code blocks come out right. The text itself is never rewritten.

- **What it cannot fix.** Lists, tables, pictures, formulas and running headers and footers are not asked about. A scanned page that docling has shattered into fragments is not rebuilt by relabeling them.
- **What it costs.** About 3,000 prompt tokens per page; 2.7 to 10.6 s per page in the study. In the study behind it, the model fixed 40 of 66 wrong labels on 12 pages; see [Where an LLM fixes layout](../evaluation/pdf-structure-llm-roles.md).
- **What it needs.** An OpenAI-compatible endpoint that accepts images. The run checks once that the model can read a picture. If it cannot, the run says so and extracts with docling's own labels.
- **The model is named, never assumed.** The step runs only on a model you name with `--img-model` or in the provider entry's `img_model`. The shipped `openai` entry names `gpt-6-luna`, so `--provider openai` turns the step on; `--img-model none` turns it off. An on-device translating model is never asked to read a page.
- **Changing it extracts again.** The image model and its address are part of what the extraction is compared against, so adding, changing or dropping `--img-model` reads the PDF again. A bundle whose role pass did not finish is also read again when a run asks for the pass.

The decisions are kept in `<name>_book/.work/extraction/decisions.json`. At the end of the extraction the run prints the pass's token usage on its own line: `Image model (<model> at <address>): …`.

## Datalab instead of the local models

If you already have a [Datalab](https://www.datalab.to) key, `--pdf-parser datalab` sends the PDF to the hosted Datalab Convert API instead of running docling's models. Set `DATALAB_API_KEY` in the environment; without it the run stops before anything is sent.

```bash
python make_book.py --book_name scan.pdf --to-epub --pdf-parser datalab --pages 1-2 --test
```

- **What changes.** Datalab reads scanned pages, figures and every equation itself, inline ones too: they arrive as LaTeX and the EPUB shows them as MathML. Nothing runs locally, so the PDF extra is not needed; Pandoc still is.
- **What it costs.** Billed per page by Datalab (balanced mode, about 0.3 ¢ a page; a 507-page scanned textbook cost $1.52). The PDF is uploaded to Datalab.
- **Flags that do not apply.** `--pdf-ocr`, `--ocr-replace-layer`, `--ocr-engine`, `--ocr-lang`, `--device`, `--img-model`, `--no-formula-images` and `--pdf-image-dpi` configure docling and are refused with Datalab. `--pages` works. A rerun reuses the conversion; another `--pages` is a new one. When Datalab is busy the run waits and asks again; if you stop it, a rerun waits for the same conversion instead of paying for another.
- **What to read in `source.md`.** Datalab's model writes a description of each figure as a paragraph after the image; it is kept and translated, so delete those paragraphs if you do not want them. Heading levels are Datalab's guess: fix them before the full run. A paragraph a page break cut is joined back when nothing else explains the break, and running heads are dropped.
- **A Markdown file Datalab already wrote** can be passed to `--to-epub` directly: `--book_name book.md --to-epub`. Its page separators are read as page markers and no engine runs.

## Mend a translation by hand

If a translated paragraph is wrong, correct it in `<name>_book/book_bilingual.md`, then take two steps:

1. Run `python -m book_maker.pipeline export path/to/<name>_book`. It rebuilds `<name>_book/book_bilingual.epub` from your edit; nothing is extracted or translated again, and no key is needed.
2. Copy `<name>_book/book_bilingual.epub` over `<name>_bilingual.epub` beside the PDF. The export writes only inside the working folder, so the book beside the PDF keeps the old text until you copy it.

A Chinese translation made without the full-width punctuation (by an older version, or with `--no-zh-punctuation`) gets it from `python -m book_maker.pipeline punctuation path/to/<name>_book` in place of the edit; `--dry-run` counts the marks and changes nothing. Only the translations change, nothing is translated, and the file as it was is kept once as `<name>_book/.work/book_bilingual.before-punctuation.md`. Then take the same two steps.

## Recommended commands

Every PDF starts with two pages and a few translated blocks (`--pages 1-2 --test`), then a read of `source.md`. The command for a novel, a textbook, a paper, a scanned book, a scan with a bad text layer and a Chinese scan, and the install and device for macOS, Linux with NVIDIA, Windows, a CPU-only machine and Docker, are on [Recommended settings for PDF](recommended-pdf.md).

## Known limitations

- Inline math equations may not be displayed correctly. Only display formulas are cropped as pictures; maths inside a sentence arrives as whatever text the extractor read from it. With `--pdf-parser datalab` every equation is decoded to LaTeX and shown as MathML.

## What can go wrong

Every failure on this route prints one line starting with `Error:`, before anything is paid for where it can. These are the lines, and what to do.

### Before extraction

- **`Pandoc is required for --to-epub. Install it and make sure pandoc is on PATH.`** Install Pandoc 3.11 or newer from [pandoc.org](https://pandoc.org/installing.html).
- **`pandoc 3.1.3 is too old for EPUB export; Pandoc 3.11 or newer is required …`** Your Pandoc is too old, often because it came from apt (Ubuntu 24.04 ships 3.1.3, Debian 13 ships 3.1.11). Install the release and put it first on PATH; the line names the other way: `--pandoc PATH` before the subcommand of `python -m book_maker.pipeline`.
- **`Reading a PDF needs the pdf extra, which is not installed. …`** From a clone, `pip install ".[pdf]"`; from PyPI, `pip install "bbook_maker[pdf]"` (step 3 of [Installing the PDF extra](../installation-pdf.md)).
- **`--device cuda was asked for, but the installed PyTorch is a CPU-only build.`** Reinstall through the CUDA route. **`… but this machine has no cuda accelerator available.`** Use `--device cpu` or `--device auto`.
- **`--parallel-workers is not supported with --use_context session …`** Choose one.
- **`--no-thinking has no request to travel in on the codex route: …`** Drop `--no-thinking` on codex.
- **`--img-model needs an OpenAI-compatible endpoint; … resolves to the … format.`** The image model is asked at the run's endpoint, or at `--img-base-url`, and that endpoint is not OpenAI-shaped. Give an OpenAI-compatible `--img-base-url` (and `--img-key`), or drop `--img-model`.
- **`--img-base-url names where --img-model is served, and no --img-model was given. …`** Name the model too.
- **`--ocr-replace-layer re-reads pages that already carry a text layer with the OCR engine, so it needs --pdf-ocr.`** Add `--pdf-ocr`.
- **`--pdf-parser datalab sends the PDF to Datalab Convert, which needs a key: …`** Set `DATALAB_API_KEY`, or leave out `--pdf-parser datalab` to read the PDF locally.
- **`--pdf-parser datalab does not run docling, and these options only configure docling: …`** Drop the options it names.
- **`… apply only to PDF input.`** A PDF option given with a Markdown file; drop it.
- **`The page selection is out of order. List pages from first to last.`** `--pages 5,1`; write `--pages 1,5`. Nothing was read.
- **`Requested page N exceeds the last page (M).`** The PDF has fewer pages than `--pages` asks for. Nothing was read.
- **`The target language tag is unknown. Use a language code for --language …`** The EPUB records its language as a code, and `--language` holds a name the tables do not know. Write `TAG:NAME`, for example `--language "tlh:Klingon"`.
- **`Error: translate failed: No API key for the openai endpoint. At https://…, pass --key or set BBM_API_KEY, …`** The PDF has to be read for this run, and the translation has no key. The line names the address and the variables that are read for it. Nothing was read; give the key and rerun.

### During extraction

- **`--ocr-lang has no effect without --pdf-ocr.`** (or `--ocr-engine …`) The page's own text layer is read. Add `--pdf-ocr` if you meant OCR.
- **`N of M selected pages have no text layer (page(s) …); rerun with --pdf-ocr to read them with the OCR models.`** The PDF (or part of it) is a scan. Add `--pdf-ocr`.
- **`No --ocr-lang given: the OCR engine reads its own default languages, which may not be the pages'; …`** Then **`OCR engine: rapidocr (docling's choice on this install), languages: the engine's defaults.`** Check `source.md`. If the scan is not in Chinese or English, rerun with `--ocr-lang`; the bundle is read again.
- **`The parser produced no text for a document whose pages have no text layer; the OCR pass returned pictures only.`** or **`Warning: no text was recognised on page(s) …`** The engine could not read the script. Rerun with `--ocr-lang` for the page's language.
- **`The parser returned no text for this PDF; there is nothing to translate. If its pages are scans, rerun with --pdf-ocr.`** As it says.
- **`Warning: page N extracted C characters, several times what a printed page holds; inspect source.md before translating.`** Something on that page, usually a figure, carries far more text than it shows. A page whose Markdown is thousands of lines is junk, not a long page. Remove it from `source.md` or leave the page out with `--pages`.
- **`The PDF carries JBIG2 image masks, which docling-parse renders wrongly (docling issue #4329); page images are rendered by pypdfium2 instead, the text layer still by docling-parse.`** Information. Scans from the Internet Archive and ABBYY FineReader often use such masks, and docling-parse would draw the page as a smear. The run takes the page image from pypdfium2 for the whole document.
- **`N of M selected pages carry only an invisible OCR text layer (a scanned book with recognised text underneath); that layer is kept as the page's text …`** Information. With `--pdf-ocr` the layer may be mixed with what the OCR engine reads, so name the language with `--ocr-lang`; in the wrong language a readable page turns to garbage. If the layer itself is garbage, rerun with `--pdf-ocr --ocr-replace-layer` and the language.
- **`OCR: replacing the embedded text layer on every page (--ocr-replace-layer)`** Information. Without `--ocr-lang` the language hint follows.
- **`page N: the OCR engine read nothing where the PDF carried a text layer; …`** With `--ocr-replace-layer`, that page came back empty and stays an empty page: its layer is not used in its place. The line also goes into the manifest's limitations; past ten pages the rest are counted (`... and N more`). Rerun with `--ocr-lang` for the page's language, or without `--ocr-replace-layer` to keep the layer.
- **`The OCR engine read nothing on any selected page, and with --ocr-replace-layer the PDF's text layer is not used, so there is nothing to translate; …`** The run stops before any translation is paid for. The manifest records the failed attempt: the reason, the empty pages and the settings used. The usual cause is the wrong `--ocr-lang`, or none on a scan outside the engine's default languages. Rerun with the right one, or without `--ocr-replace-layer` to keep the layer.
- **`Docling returned no text on selected pages: […]`** Those pages are blank, or hold only pictures. Look at them in the PDF if you expected text.
- **`Docling omitted selected pages: […]`** or **`Docling did not convert the complete document (…). …`** The extraction is incomplete, so the run stops before the translation. Try the pages it names on their own with `--pages`.
- **`Some text spans a page-selection boundary; check the first and last paragraphs of each range.`** Information. A paragraph runs from a selected page onto one outside the selection, so its text may be cut or carry a few extra words.
- **`Extraction submission outcome is unknown; do not resubmit until the provider job is checked.`** The connection broke while the PDF was being sent to Datalab. The job may exist and be billed, so look in your Datalab account first.
- **`N item(s) carry no page number; they are placed after the last page in source.md.`** Rare. docling returned items without a page. They are at the end of `source.md`, under `<!-- unplaced -->`, and their place in the reading order is lost. Move them where they belong, or delete them, before you translate.
- **`… has no model for the OCR language 'ch_sim'. …`** The engine does not know that code; the message lists the ones it does. On rapidocr, write `iso:zh` for Chinese. Nothing was read.
- **`… did not read the probe image (…); image steps are skipped this run.`** The image model cannot see pictures at that endpoint. The extraction goes on with docling's own labels.
- **`Region roles: A of B asked items changed by <model> (… kept, … rejected, … pages with many changes); overlay at <path>.`** Information: what the image model changed. **`Region roles: C of D asked items on page N changed; read that page in source.md before translating.`** Most of a page changed; the changes are kept, so look at it. **`Region roles: …; the detector's own labels stand there.`** Part of the pass did not finish (a budget ran out, an answer was rejected, a region went unanswered); those regions keep docling's labels.
- **`Extracting again: the bundle's region-role pass is <status>; this run asks for --img-model …, which only a complete pass satisfies.`** Information. The earlier pass did not finish, so the PDF is read again.
- **`--img-model <model> failed: …`** The image endpoint answered with an error that waiting does not fix, such as a rejected key. The run stops. Fix the key (`--img-key`) or the address.

### After extraction, before translation

- **`The document does not open with a top-level heading, so a heading "<name>" was added above its text; …`** The EPUB's contents need a level-1 heading at the start. Rename it in `source.md` before translating if you like.
- **`Page 12: the selection starts inside a section, so a heading "Page 12" was added above its prose; …`** The same, for a `--pages` range that starts mid-section.
- **`The page selection is not one run of pages, so pages 1-7 were read and the ones outside the selection dropped afterwards; …`** A range with a gap reads everything it spans. A single range reads fewer pages.
- **`Display formulas kept as images: N. …`** Information: the equations are pictures and are not translated.
- **`Warning: a formula region on page N covers S% of the page, which is a layout mistake rather than an equation; …`** That region stays a placeholder instead of a picture of the whole page. The other `Warning: … formula …` lines mean one formula could not be placed; its placeholder stays.
- **`Extraction: removed N control character(s) that docling read from glyphs on page(s) …; they are not text and would break the EPUB.`** Information. docling read some symbols (often a minus or an approximately-equal sign) as invisible control characters, and they were taken out of `source.md`. The symbol they stood for is missing on those pages; put it back in `source.md` if it matters.
- **`Unsupported Markdown structure: control character U+0000 at line N. …`** `source.md` still holds a control character (a bundle extracted before the line above existed, or an edit). Delete it and rerun; nothing has been translated yet.
- **`Unsupported Markdown structure: raw tex '\s' at block 29 … Normalize the source before translation.`** The extractor does not escape Markdown in prose, so a sentence containing `\s`, `[u](y)` or `<k>` reads as raw TeX, a link or HTML. Escape it in `source.md` and rerun; the extraction is not repeated.
- **`Reusing the extraction made with docling … on …; this run would use docling … on …. Delete the bundle directory to extract again.`** Information. The extraction came from another device or docling version.
- **`The extraction may hold text that is not the book's: … Read source.md before translating; nothing was removed.`** Running heads, short lines that repeat beside page breaks, a heading copied beside a page break, or one line repeated down a page. Nothing was changed: read the examples the line names in `source.md`, and delete what is not the book's before the translation is paid for.
- **`… is outside the book's folder, so it was not copied; the reference stays as text.`** A Markdown file given to `--to-epub` points at a picture outside its own folder. The picture is not in the book; its reference is kept as text.
- **`… local file link '…' cannot be packaged in the EPUB; use an internal anchor or a web link`** A link in the Markdown points at a file on your disk. Only pictures travel inside the book. Change the link in `source.md`, or make it plain text, and rerun.

### Translation and export

- **`This book is already translated (by …); the finished translation is reused. Delete book_bilingual.md in the bundle to translate it again.`** Information. It names the models that translated the saved parts. Another model, key or address does not translate the book again, and neither does a newer built-in prompt (the line then ends `It was translated under an earlier built-in prompt.`). Delete `book_bilingual.md` to translate again.
- **`Error: translate failed: Source or translation settings changed; start a new translation bundle.`** You changed the language or `source.md` after a partial translation. Rerun with the original settings, or move the bundle aside and start over.
- **`Error: translate failed: The saved translation in … was started under an earlier built-in prompt and cannot be continued under the current one. …`** The interrupted translation was made by an older version of the tool, whose built-in prompt was different. Finish it with that version, or delete the file the line names to translate the book again. An interrupted bundle that saved nothing is translated afresh without this line.
- **`Error: translate failed: The saved translation needs …. Put the missing files back to resume the run.`** A file of the bundle that the translation was made with (a picture) was deleted. Put it back and rerun.
- **`Error: translate failed: The endpoint refused the request: …`** A rejected key, an account without credit, a model the endpoint does not serve. The run stops at once and keeps what it saved; fix the cause and rerun to continue.
- **`Error: … The unfinished translation may not match book_bilingual.md. …`** You ran `export` or `punctuation` on a book whose translation was interrupted. Move `book_bilingual.md` aside, rerun the original command to finish the translation, then run the step again.
- **`Error: … Bilingual Markdown was edited; rebuild the EPUB from it with: python -m book_maker.pipeline export <name>_book, then copy <name>_book/book_bilingual.epub over <name>_bilingual.epub.`** You edited `book_bilingual.md` by hand. That is allowed, but the run will not overwrite it. Take the two steps the line names (it carries the full paths): the export rebuilds the book in the working folder from your edit, and the copy puts it beside the PDF; see [Mend a translation by hand](#mend-a-translation-by-hand). To translate again instead, delete `book_bilingual.md`.
- **`Error: export failed: The translation is complete and saved, but the EPUB cannot be built from it: missing link target '…' at line N of <name>_book/book_bilingual.md. Edit that line, then rebuild with: python -m book_maker.pipeline export <name>_book, then copy <name>_book/book_bilingual.epub over <name>_bilingual.epub.`** A translation wrote something the EPUB writer reads as Markdown structure: here `[PEAA] (…)` came back as `[PEAA](…)`, a link to a file that is not there. There is one such sentence per problem; where the line cannot be found, it gives the check's own location (`block N under heading "…"`). Nothing is translated again: fix that line of `book_bilingual.md`, then take the two steps the line names; see [Mend a translation by hand](#mend-a-translation-by-hand).
- **`Error: export failed: The translation is complete and saved, but the EPUB was not written: it would carry …, which is not one of the book's own files. …`** The finished archive held a file that does not belong to the book, because something in `book_bilingual.md` refers to it. No EPUB was published. Remove that reference, then run the export command the line gives.
- **`EPUB navigation is invalid: …`** The headings do not form a usable table of contents. Fix the heading levels in `source.md` (one `#` title, then `##`, `###`) and rerun.
- **`Interrupted. Rerun the same command to resume.`** Ctrl+C. Rerun; the stages that finished are not repeated.

### After the run

- **`Image model (<model> at <address>): tokens: …`** The image model's own usage, printed after the extraction, apart from the translation's.
- **`Nothing on this route classifies yet, so --classify-model is ignored on a … book.`** A classify flag or a provider's `classify_model` reached the translation of `source.md`, where nothing classifies. Harmless.

### Limits to know

- Figures stay pictures and their labels are not translated.
- The EPUB carries no `bbm_translation_metadata.json`, and `--no_disclosure` is not honored on this route yet: the credit line is always added.
- `--glossary-auto` learns only when a compaction happens, so a short paper at the default budget learns nothing.
- `--ocr-replace-layer` on a scan with a good visible layer reads worse than the layer (fewer characters, visible misreadings), so keep it for a layer that is wrong. On a scan with an invisible layer the two give nearly the same text.
- With an invisible layer, `--pdf-ocr` alone already has the OCR engine read the page, which is why the Chinese numbers above are close. Keeping such a layer untouched while OCR is on is not possible yet.
- The manifest records a failed attempt only for the all-empty stop.
