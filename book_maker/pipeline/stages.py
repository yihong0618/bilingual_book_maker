"""Which stage a source file needs, and whether it has already had it.

One copy of this decision, because there are now two front doors to the same
pipeline: the staged harness in `pipeline.cli`, and `--to-epub` on
the main CLI. A second copy would be a second set of resume rules, and the
one that drifted would silently re-extract a book somebody had edited.
"""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from .bundle import parse_ocr_lang, parse_pages, sha256_file
from .errors import PipelineError
from .importer import guard_source_replacement, import_markdown
from .messages import (
    EXTRACTION_REUSED_OTHER_RUNTIME,
    PDF_OPTIONS_INERT,
    PDF_PARSER_DOCLING_ONLY,
    SOURCE_REASON_EXTRACT,
    SOURCE_REASON_IMPORT,
    SOURCE_REASON_PAGES,
    SOURCE_REASON_PARSER,
    SOURCE_REASON_PDF,
    SOURCE_REASON_SETTINGS,
    SOURCE_REASON_STRUCTURE,
    STAGE_COMPLETE,
    STRUCTURE_NOT_REUSED,
)
from .pdf_figures import FIGURE_POLICY_DEFAULT
from .pdf_settings import (
    OCR_MODE_REPLACE_LAYER,
    ExtractionSettings,
    check_ocr_engine,
)

MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdown"}
PDF_SUFFIXES = {".pdf"}

# The one parser a PDF is read with. Spelled here rather than imported so
# that a Markdown import never touches the adapter -- importing it would
# pull in docling and torch for a file that is not going near them.
# `book_maker.pipeline.docling_parser.PARSER` is the same string, and a
# test holds them equal.
PDF_PARSER = "docling"
# The hosted engine (`--pdf-parser datalab`), the alternative to docling's
# local models; `book_maker.pipeline.datalab.PARSER` is the same string.
DATALAB_PARSER = "datalab"
PDF_PARSERS = (PDF_PARSER, DATALAB_PARSER)


def source_kind(path):
    suffix = Path(path).suffix.lower()
    if suffix in PDF_SUFFIXES:
        return "pdf"
    if suffix in MARKDOWN_SUFFIXES:
        return "markdown"
    raise PipelineError(
        f"{path} is neither a PDF nor a Markdown file; this harness reads "
        f"{', '.join(sorted(PDF_SUFFIXES | MARKDOWN_SUFFIXES))}"
    )


def check_pdf_options(kind, options):
    """The device for a PDF run, and a refusal when it cannot apply.

    A Markdown import reads no PDF, so `--pdf-ocr`, `--device`,
    `--ocr-lang` and `--pages` have nothing to act on there. Accepting one
    silently would let an operator believe a page selection, a device or a
    set of OCR languages was honoured when the file they handed in never
    went near the parser, so typing any of them with Markdown is an error
    rather than a no-op.

    `--ocr-replace-layer` replaces what the OCR engine reads, so without
    `--pdf-ocr` there is nothing to replace the layer with: refused too.
    An `--ocr-engine` other than auto is a PDF option like the others, and
    its availability is checked only when extraction is needed.
    """
    device = getattr(options, "device", None)
    pdf_ocr = getattr(options, "pdf_ocr", False)
    pages = getattr(options, "pages", None)
    if kind != "pdf" and (pages or docling_only_flags(options)):
        raise PipelineError(PDF_OPTIONS_INERT)
    from book_maker.compat import pdf_route_stops

    stops = pdf_route_stops(SimpleNamespace(**(vars(options) | {"to_epub": True})))
    if stops:
        raise PipelineError(" ".join(stops))
    parse_pages(pages)
    parser = getattr(options, "pdf_parser", None) or PDF_PARSER
    if parser == DATALAB_PARSER:
        flags = docling_only_flags(options)
        if flags:
            raise PipelineError(PDF_PARSER_DOCLING_ONLY.format(flags=flags))
    if kind == "pdf" and not pdf_ocr:
        warn_inert_ocr(options)
    return device_for(device)


def warn_inert_ocr(options):
    if getattr(options, "ocr_lang", None):
        print("--ocr-lang has no effect without --pdf-ocr.")
    if getattr(options, "ocr_engine", None) not in (None, "auto"):
        print("--ocr-engine has no effect without --pdf-ocr.")


def docling_only_flags(options):
    """The docling options typed on `options`, as a phrase, or "".

    What configures docling's local models -- OCR, its engine, mode and
    languages, the device, the image model, the formula crops, the figure
    resolution (Datalab returns its own figure crops) -- has
    nothing to act on when Datalab reads the PDF, and a run that accepted
    one would honour it in name only. Read as typed: a default is not a
    choice.
    """
    typed = []
    if getattr(options, "pdf_ocr", False):
        typed.append("--pdf-ocr")
    if getattr(options, "ocr_replace_layer", False):
        typed.append("--ocr-replace-layer")
    if (getattr(options, "ocr_engine", None) or "auto") != "auto":
        typed.append("--ocr-engine")
    if getattr(options, "ocr_lang", None):
        typed.append("--ocr-lang")
    if getattr(options, "device", None):
        typed.append("--device")
    if (getattr(options, "img_model", None) or "").strip():
        typed.append("--img-model")
    if getattr(options, "formula_images", True) is False:
        typed.append("--no-formula-images")
    # The CLI keeps the resolution as `pdf_image_dpi`, the harness as a
    # `figure_policy` (its `--pdf-image-dpi` and `--figure-policy`).
    dpi = getattr(options, "pdf_image_dpi", None)
    policy = getattr(options, "figure_policy", None)
    if (dpi is not None and dpi != FIGURE_POLICY_DEFAULT.value) or (
        policy is not None and policy != FIGURE_POLICY_DEFAULT
    ):
        typed.append("--pdf-image-dpi")
    return ", ".join(typed)


def device_for(device):
    """The device as asked for; `auto` is docling's own detection."""
    return (device or "auto").lower()


def already_prepared(bundle, input_path, parser, pages, settings=None, device=None):
    """Whether this bundle already holds this input, prepared this way.

    A second run over a finished bundle must not buy the extraction again,
    and must not overwrite a `source.md` somebody edited between the two
    runs -- editing it is the whole reason the stage is separate.

    Prepared this way: the same parser, the same pages, and the same
    extraction settings (`ExtractionSettings.identity()`: OCR on or off,
    its engine, mode and languages, the table mode, the formula pictures).
    A rerun that changes any of them is asking for different text, and
    reusing the old one would honour the flag in name only. Without OCR
    the OCR fields are inert and do not count; a manifest from before a
    key existed counts as that key's default, which is what those runs did.

    The docling version and the device are provenance, not settings: the
    extraction stands, and the operator is told once that it was made
    elsewhere.

    The finished stage's name, or False. `reuse_verdict` gives the reason
    as well, which the replacement guard names in its refusal.
    """
    finished, _ = reuse_verdict(bundle, input_path, parser, pages, settings, device)
    return finished


def reuse_verdict(
    bundle, input_path, parser, pages, settings=None, device=None, report=True
):
    """`(finished stage or False, why not)`: `already_prepared` with its reason.

    The reason is the first check that failed, as the phrase the
    replacement guard puts in its refusal (`importer.guard_source_replacement`);
    None when the bundle is reused. The checks and their order are the
    reuse decision's own -- this only names the one that decided.

    `report` prints the decision's lines (a structure pass extracted again,
    an extraction made on another runtime); off, it has no side effect, so
    a refusal can ask for its reason without saying "Extracting again".
    """
    finished, reason, lines = _verdict(
        bundle, input_path, parser, pages, settings, device
    )
    if report:
        for line in lines:
            print(line)
    return finished, reason


def _verdict(bundle, input_path, parser, pages, settings, device):
    """`(finished, reason, lines to print)`, printing nothing."""
    settings = settings or ExtractionSettings()
    markdown = parser is None
    if not bundle.manifest_path.is_file():
        return False, _again(markdown), []
    manifest = bundle.read_manifest()
    stages = manifest.get("stages") or {}
    done = [
        name
        for name in ("import", "extract")
        if (stages.get(name) or {}).get("status") == "completed"
    ]
    if not done:
        return False, _again(markdown), []
    source = manifest.get("source") or {}
    if source.get("origin_sha256") != sha256_file(input_path):
        return False, SOURCE_REASON_IMPORT if markdown else SOURCE_REASON_PDF, []
    extraction = manifest.get("extraction") or {}
    lines = []
    if "extract" in done:
        if extraction.get("provider") != parser:
            return False, SOURCE_REASON_PARSER, []
        if (extraction.get("page_range") or None) != (pages or None):
            return False, SOURCE_REASON_PAGES, []
        if parser == DATALAB_PARSER:
            from .datalab import matches_request, request_for

            if not matches_request(
                extraction.get("request"), request_for(pages), pages
            ):
                return False, SOURCE_REASON_SETTINGS, []
            return done[0], None, []
        if ExtractionSettings.from_manifest(extraction).identity() != (
            settings.identity()
        ):
            return False, SOURCE_REASON_SETTINGS, []
        # Asked for a structure pass that never ran (the endpoint could not
        # see a page then) or did not finish: that bundle holds the
        # detector's labels, in part or whole, not what this run asks for,
        # so it is extracted again (rulings 260923). Only `complete` counts.
        if settings.structure and not _structure_complete(extraction):
            status = _structure_status(extraction)
            line = STRUCTURE_NOT_REUSED.format(status=status, model=settings.structure)
            return False, SOURCE_REASON_STRUCTURE.format(status=status), [line]
        other = _other_runtime(extraction, device_for(device))
        if other:
            lines.append(other)
    return done[0], None, lines


def _again(markdown):
    """The reason when no finished stage is on record at all."""
    return SOURCE_REASON_IMPORT if markdown else SOURCE_REASON_EXTRACT


def _structure_status(extraction):
    """The recorded pass outcome; a manifest from before the key says less."""
    status = extraction.get("structure_status")
    if status:
        return status
    if extraction.get("structure_applied") is False:
        return "not_run"
    return "unrecorded"


def _structure_complete(extraction):
    from .decisions import STATUS_COMPLETE

    return _structure_status(extraction) == STATUS_COMPLETE


def _other_runtime(extraction, device):
    """The line for a reused extraction made on another docling or device."""
    old_version = extraction.get("version")
    new_version = _installed_docling()
    old_requested = extraction.get("device_requested") or "auto"
    other_version = new_version is not None and old_version != new_version
    if not other_version and old_requested == device:
        return None
    return EXTRACTION_REUSED_OTHER_RUNTIME.format(
        old_version=old_version or "unknown",
        old_device=extraction.get("device") or old_requested,
        new_version=new_version or "unknown",
        new_device=device,
    )


def _installed_docling():
    """docling's installed version, read without importing docling."""
    try:
        from importlib.metadata import version

        return version("docling")
    except Exception:
        return None


def prepare(
    bundle,
    input_path,
    *,
    pandoc,
    device=None,
    pages=None,
    ocr=False,
    ocr_lang=None,
    formula_images=True,
    progress=True,
    settings=None,
    structure=None,
    ocr_replace_layer=False,
    ocr_engine="auto",
    parser=PDF_PARSER,
    before_extract=None,
):
    """Import or extract, chosen by the input's suffix and `parser`.

    A PDF is read by docling (the default) or by Datalab
    (`parser="datalab"`, `datalab.extract_pdf`); a Markdown file is
    imported whichever is named.

    The extraction settings are built from `ocr`, `ocr_engine`, `ocr_lang`,
    `formula_images` and `ocr_replace_layer` unless `settings` is given,
    and the same value is what the bundle is compared against and what the
    extraction runs with.

    The adapter is imported here rather than at the top of the file so a
    Markdown import never pulls in the PDF parser, its models or its
    process management for a file it is not going to read.

    `structure` (a `docling_parser.StructureRequest`) puts its model, base and
    revision into the settings, so a bundle made by another model, or by
    none, is not reused for this one.
    """
    kind = source_kind(input_path)
    if settings is None:
        settings = ExtractionSettings(
            ocr=bool(ocr),
            ocr_engine=ocr_engine or "auto",
            ocr_mode=OCR_MODE_REPLACE_LAYER if ocr_replace_layer else "default",
            ocr_lang=tuple(parse_ocr_lang(ocr_lang) or ()),
            formula_images=bool(formula_images),
        )
    if structure is not None:
        settings = replace(
            settings,
            structure=structure.model,
            structure_rev=structure.rev,
            structure_base=getattr(structure, "base", None),
        )
    finished, reason, lines = _verdict(
        bundle,
        input_path,
        (parser or PDF_PARSER) if kind == "pdf" else None,
        pages,
        settings,
        device,
    )
    if finished:
        for line in lines:
            print(line)
        print(STAGE_COMPLETE.format(stage=finished))
        return None
    # An edited source.md is refused before anything is said or touched;
    # the import and the extraction ask again themselves, for their other
    # callers (`importer.guard_source_replacement`).
    guard_source_replacement(
        bundle, "import" if kind == "markdown" else "extract", reason
    )
    for line in lines:
        print(line)
    if kind == "markdown":
        return import_markdown(bundle, input_path, pandoc=pandoc, reason=reason)
    if settings.ocr:
        check_ocr_engine(settings.ocr_engine)
    if structure is not None:
        structure.bind()
    if before_extract is not None:
        before_extract()
    if parser == DATALAB_PARSER:
        from .datalab import extract_pdf as datalab_extract

        return datalab_extract(
            bundle, input_path, pandoc=pandoc, page_range=pages, reason=reason
        )
    from .docling_parser import extract_pdf

    return extract_pdf(
        bundle,
        input_path,
        pandoc=pandoc,
        device=device or "auto",
        page_range=pages,
        settings=settings,
        progress=progress,
        reason=reason,
        **({"structure": structure} if structure is not None else {}),
    )
