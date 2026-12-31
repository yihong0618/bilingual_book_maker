"""`make_book.py --to-epub`: a PDF (or Markdown) in, a bilingual EPUB beside it.

The same three stages the staged harness runs, in one command, over a bundle
that stays on disk. Nothing is reimplemented here: `prepare` extracts,
`translate_bundle` runs the real translation CLI over the bundle's Markdown,
`export_epub` packages it, and the resume rules are the bundle's own -- a
second run over a finished bundle re-uses the extraction and the translated
batches rather than paying for them again.

What this module owns is the two decisions the harness leaves to the
operator: where the bundle goes (`<name>_book/` beside the PDF, kept, so the
Markdown can be edited and the run resumed) and where the book goes
(`<name>_bilingual.epub` beside the PDF, the name every other BBM route
writes). The copy is made after the export has validated its navigation, so
the file next to the PDF is never a half-built one.
"""

import shutil
from functools import partial
from book_maker.files import replacement_for
from book_maker.provider_loader import provider_notices
from pathlib import Path
from types import SimpleNamespace

from .bundle import Bundle, parse_ocr_lang, parse_pages
from .epub_export import SavedExportFailed, export_epub
from .errors import PipelineError
from .messages import (
    PANDOC_ON_PATH,
    PANDOC_REQUIRED,
    PDF_OPTIONS_INERT,
    PDF_PARSER_DOCLING_ONLY,
    TO_EPUB_BUNDLE,
    TO_EPUB_COPY,
)
from .pdf_figures import FIGURE_POLICY_DEFAULT, render_figures
from .preflight import find_pandoc
from .stages import (
    DATALAB_PARSER,
    PDF_PARSER,
    device_for,
    docling_only_flags,
    prepare,
    source_kind,
    warn_inert_ocr,
)
from .translate import (
    BilingualEdited,
    check_options,
    guard_bilingual,
    parse_bbm_options,
    translate_bundle,
    translation_proxy,
)

BUNDLE_SUFFIX = "_book"
EPUB_SUFFIX = "_bilingual.epub"

# Options the pipeline answers for itself. Everything else the operator
# typed is a translation option and is handed to the translate stage
# untouched -- the model, the key, the language, --test, --use_context, the
# prompt, all of it.
OWNED_OPTIONS = (
    "--to-epub",
    "--pdf-ocr",
    "--with-ocr",
    "--no-gpu",
    "--no-formula-images",
    "--ocr-replace-layer",
    # How a Chinese translation's punctuation is written into the book, not
    # what the model is asked: kept out of the translation run (where row
    # C39 would warn) and of its fingerprint.
    "--no-zh-punctuation",
)
OWNED_VALUE_OPTIONS = (
    "--book_name",
    "--ocr-lang",
    "--ocr-engine",
    "--pages",
    "--device",
    # The image endpoint: resolved here, for the extraction. The inner
    # translation run has no image step, and would warn that nothing uses it.
    "--img-model",
    "--img-base-url",
    "--img-key",
    # How sharp the figures are drawn: the pixels, never the translation.
    # No main-CLI flag yet (packet Q); owned here so that when it comes it
    # can never reach the inner run.
    "--figure-policy",
    "--pdf-image-dpi",
    # Which engine reads the PDF: docling's local models or Datalab.
    "--pdf-parser",
)


def translation_argv(argv):
    """`argv` without the options this route owns.

    `--book_name` goes because the bundle names its own source file (the
    extracted Markdown, not the PDF); the others because they are this
    route's own switches and the translation CLI has never heard of them.
    """
    kept = []
    skip = False
    for token in argv:
        if skip:
            skip = False
            continue
        if token in OWNED_OPTIONS:
            continue
        if token in OWNED_VALUE_OPTIONS:
            skip = True
            continue
        if any(token.startswith(f"{name}=") for name in OWNED_VALUE_OPTIONS):
            continue
        kept.append(token)
    return kept


def _print_image_usage(structure):
    """`Image model (<model> at <base>): <usage>`, once the pass has run.

    The pass's requests are metered on a translator of their own, so they
    are reported apart from the translation's (which the inner run prints).
    Nothing is printed when no request was made (a reused bundle).
    """
    from .messages import IMAGE_MODEL_USAGE

    usage = getattr(structure.translator, "usage", None)
    summary = usage.summary() if usage is not None else None
    if summary:
        print(
            IMAGE_MODEL_USAGE.format(
                model=structure.model, base=structure.where(), summary=summary
            )
        )


def selection_stem(pdf_path, pages=None):
    """`<stem>` for the whole PDF, `<stem>_pages-6-7` for a page selection.

    A selection gets its own bundle and its own book: a chapter run must
    not overwrite the whole-book run beside it, and a rerun with the same
    selection must find its own extraction and translation to resume.
    """
    stem = Path(pdf_path).stem
    if pages:
        return f"{stem}_pages-{''.join(str(pages).split())}"
    return stem


def bundle_path(pdf_path, pages=None):
    pdf = Path(pdf_path)
    return pdf.parent / f"{selection_stem(pdf, pages)}{BUNDLE_SUFFIX}"


def epub_path(pdf_path, pages=None):
    pdf = Path(pdf_path)
    return pdf.parent / f"{selection_stem(pdf, pages)}{EPUB_SUFFIX}"


@provider_notices()
def pdf_to_epub(
    pdf_path,
    argv,
    *,
    device=None,
    pdf_ocr=False,
    ocr_lang=None,
    pages=None,
    formula_images=True,
    ocr_replace_layer=False,
    ocr_engine="auto",
    img_model=None,
    img_base_url=None,
    img_key=None,
    quiet=False,
    pandoc=None,
    figure_policy=FIGURE_POLICY_DEFAULT,
    pdf_parser=PDF_PARSER,
    zh_punctuation=True,
    prepare_stage=prepare,
    figure_stage=render_figures,
    translate_stage=partial(translate_bundle, require_language=True),
    export_stage=export_epub,
):
    """Extract, translate and export one PDF. Returns the EPUB beside it.

    `pdf_parser` picks the engine that reads a PDF: docling (local models)
    or datalab (the hosted Convert API). A Markdown file -- one Datalab
    wrote earlier, say -- is imported instead, and neither engine runs.

    `zh_punctuation` False (`--no-zh-punctuation`) keeps a Chinese
    translation's ASCII punctuation as the model wrote it.

    The stage functions are parameters so the routing can be tested without
    a PDF parser, a model or Pandoc; the defaults are the real stages and
    nothing else is injectable.
    """
    pdf = Path(pdf_path)
    kind = source_kind(pdf)
    parser = pdf_parser or PDF_PARSER
    # docling's own switches with another engine, or with no engine at all,
    # are refused before anything is read or sent.
    typed = SimpleNamespace(
        pdf_ocr=pdf_ocr,
        ocr_replace_layer=ocr_replace_layer,
        ocr_engine=ocr_engine,
        ocr_lang=ocr_lang,
        device=device,
        img_model=img_model,
        formula_images=formula_images,
        pdf_image_dpi=figure_policy.value,
    )
    flags = docling_only_flags(typed)
    if (flags or pages) and kind != "pdf":
        raise PipelineError(PDF_OPTIONS_INERT)
    if flags and parser == DATALAB_PARSER:
        raise PipelineError(PDF_PARSER_DOCLING_ONLY.format(flags=flags))
    docling = kind == "pdf" and parser == PDF_PARSER
    # All resolved before the PDF is opened: an unusable Pandoc, a
    # translation option or a page selection that does not parse must not
    # cost an extraction.
    try:
        executable = find_pandoc(pandoc)
    except PipelineError as err:
        if err.detail != PANDOC_REQUIRED:
            raise  # too old: the message already names the fix
        raise PipelineError(PANDOC_ON_PATH)
    options = check_options(translation_argv(argv))
    parse_pages(pages)  # a selection that does not parse is refused here too
    parse_ocr_lang(ocr_lang)  # and an empty language list
    if docling and not pdf_ocr:
        warn_inert_ocr(typed)
    # The image model (`--img-model`, else the provider entry's img_model,
    # else off) contributes to reuse. Bind keys and build the client only
    # after the extraction stage knows it needs a new conversion.
    structure = None
    translation = parse_bbm_options(options)
    image = SimpleNamespace(
        img_model=img_model, img_base_url=img_base_url, img_key=img_key
    )
    # docling's pass only: Datalab and an import never load it, a provider
    # entry's img_model included.
    if docling and (
        (img_model or "").strip() or getattr(translation, "provider", None)
    ):
        from .docling_parser import image_request

        structure = image_request(image, translation, defer=True)

    bundle = Bundle(bundle_path(pdf, pages))
    try:
        guard_bilingual(bundle)
    except BilingualEdited as edited:
        raise edited.naming_copy(epub_path(pdf, pages)) from None
    print(TO_EPUB_BUNDLE.format(path=bundle.root))
    with translation_proxy(translation):
        prepare_stage(
            bundle,
            pdf,
            pandoc=executable,
            device=device_for(device),
            pages=pages,
            ocr=pdf_ocr,
            ocr_lang=ocr_lang,
            formula_images=formula_images,
            progress=not quiet,
            structure=structure,
            before_extract=lambda: parse_bbm_options(
                options,
                require_key=True,
                require_language=True,
                paid_extraction=parser == DATALAB_PARSER or structure is not None,
            ),
            # Handed on only when asked for, as the stage's seams take it.
            **({"parser": parser} if parser != PDF_PARSER else {}),
            **({"ocr_replace_layer": True} if ocr_replace_layer else {}),
            **({"ocr_engine": ocr_engine} if (ocr_engine or "auto") != "auto" else {}),
        )
    if structure is not None and structure.translator is not None:
        _print_image_usage(structure)
    # The figures, drawn at the policy asked for: after an extraction, and
    # on a rerun that reused one, so another policy redraws them (and only
    # them) before the book is built. The export below always rebuilds the
    # EPUB, so the new pixels reach it and the copy beside the PDF.
    destination = epub_path(pdf, pages)
    try:
        guard_bilingual(bundle)
        figure_stage(bundle, pdf, figure_policy)
        translate_stage(
            bundle,
            options,
            pandoc=executable,
            # Handed on only when turned off, as the stage's seams take it.
            **({} if zh_punctuation else {"zh_punctuation": False}),
        )
    except BilingualEdited as edited:
        # The translate stage refuses a hand-edited book_bilingual.md
        # without knowing this route's copy; the route's refusal names the
        # export and then the copy over `destination`, since the harness
        # export writes nothing beside the PDF (lead 260925, Codex review
        # 01a0dc74, docs/260925-docs-SKILL_FIELD_TEST_FRICTIONS.md).
        raise edited.naming_copy(destination) from None
    try:
        built = export_stage(bundle, pandoc=executable)
    except SavedExportFailed as refused:
        # The same for the export's check of the finished book_bilingual.md:
        # its refusal names the export, and the route's the copy as well.
        raise refused.naming_copy(destination) from None

    # Only now, with a validated book in the bundle: a copy made from a
    # failed export would put a broken EPUB under the name a reader opens.
    # Through a sibling and a rename: a copy that dies halfway must not
    # leave a truncated file under the name a reader opens, and a previous
    # good book under that name survives until the new one is complete.
    try:
        with replacement_for(destination) as candidate:
            shutil.copyfile(built, candidate)
            shutil.copymode(built, candidate)
    except OSError as err:
        raise SavedExportFailed(
            bundle, f"could not save {destination}: {err}"
        ).naming_copy(destination) from None
    print(TO_EPUB_COPY.format(path=destination))
    return destination
