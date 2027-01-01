"""Bring an existing Markdown file and its local images into a bundle.

This is the entry every extractor shares. Datalab writes the same layout
from a PDF; a hand-written chapter, an OpenDataLoader run or anyone's own
harness arrives here instead, and from `source.md` onwards nothing
downstream can tell which one it was -- imported Markdown is never described
as a Datalab job.

The raw file is kept exactly as it was read. `source.md` is the copy whose
image references were rewritten to bundle-relative paths, and it is the one
a person edits before translating.
"""

import re
import shlex
import shutil
import string
from pathlib import Path
from urllib.parse import unquote

from book_maker.zh_punctuation import code_fence_opening, closes_code_fence

from .bundle import contained_path, sha256_file, sha256_text
from .datalab_markdown import is_datalab, normalize
from .errors import PipelineError
from .messages import (
    HTML_RESOURCE_KIND,
    DATALAB_FIGURE_DESCRIPTIONS,
    EXTRACTION_REPETITION,
    OUTSIDE_ASSET,
    PRESERVED_WITHOUT_TRANSLATION,
    SOURCE_BASELINE_UNKNOWN,
    SOURCE_EDITED,
    SOURCE_REASON_IMPORT,
    SELECTION_HEADING_ADDED,
    STAGE_COMPLETE,
    TITLE_HEADING_ADDED,
)
from .pdf_common import PAGE_MARKER, heading_for_top, pdf_heading_title
from .pdf_furniture import repetition_summary
from .preflight import inspect, meta_text, parse_markdown, place_problems

STAGE = "import"

# Consume code before looking for image or link syntax inside it.
INLINE_REFERENCE = re.compile(
    r"(?<![`\\])(?P<ticks>`+)(?!`)[\s\S]*?(?<!`)(?P=ticks)(?!`)"
    r"|(?P<label>!?\[(?:[^\[\]\n]|\[[^\]\n]*\])*\]\()"
    r"(?P<target><[^>\n]*>[^)\n]*|(?:[^()\n]|\([^()\n]*\))+)\)"
)
TITLE = re.compile(r"""^(.+?)\s+("[^"]*"|'[^']*'|\([^()]*\))$""")


def guard_source_replacement(bundle, stage, reason):
    """Refuse to replace a `source.md` that differs from what was written.

    The one invariant (lead 260928, astra consult): an existing
    `bundle/source.md` may be replaced only when it still matches its
    recorded baseline, `source.working_sha256` -- the text hash the import
    wrote. Called before anything in the bundle is touched, so a refusal
    leaves it byte for byte as it was. No stage status is consulted: a
    failed extraction can sit beside a source someone has already edited.

    No `source.md`: nothing to lose. A `source.md` with no baseline on
    record (a bundle from before the key) is unknown, not untouched, and
    refused too. `reason` is the phrase naming why this run replaces it, or
    a callable returning one, asked only when refusing.
    """
    from .translate import guard_bilingual

    guard_bilingual(bundle)
    if not bundle.source.is_file():
        return
    manifest = bundle.read_manifest() if bundle.manifest_path.is_file() else {}
    baseline = (manifest.get("source") or {}).get("working_sha256")
    current = sha256_text(bundle.source.read_text(encoding="utf-8"))
    if baseline == current:
        return
    why = reason() if callable(reason) else reason
    template = SOURCE_BASELINE_UNKNOWN if not baseline else SOURCE_EDITED
    raise PipelineError(
        template.format(bundle=shlex.quote(str(bundle.root)), reason=why),
        stage=stage,
    )


def import_markdown(
    bundle,
    input_path,
    *,
    pandoc,
    origin=None,
    stage=STAGE,
    kind="markdown",
    reason=SOURCE_REASON_IMPORT,
):
    """Copy `input_path` and its local images into `bundle`.

    `stage` and `kind` exist for the extraction adapters: a Datalab run has
    already written Markdown and images to a working directory, and the
    only differences from an import are the stage its status is recorded
    under and the fact that the origin was a PDF.

    An edited `source.md` already in the bundle is refused before anything
    is written (`guard_source_replacement`); `reason` names why this run
    would replace it.

    Markdown carrying Datalab's page separators -- from the Datalab engine
    or a file Datalab wrote earlier -- is rewritten into the forms the
    pipeline carries (`datalab_markdown`) before its images are relocated,
    here and nowhere else, so `source.raw.md` stays Datalab's own bytes.
    """
    source_file = Path(input_path)
    if not source_file.is_file():
        raise PipelineError(f"no Markdown file at {source_file}", stage=stage)
    raw = source_file.read_text(encoding="utf-8")
    if not raw.strip():
        raise PipelineError(f"{source_file} has no content", stage=stage)

    guard_source_replacement(bundle, stage, reason)
    bundle.create()
    bundle.set_stage(stage, "running")

    try:
        working, notes = _normalized(raw, origin or source_file, bundle)
        for line in notes:
            print(line)
        rewritten, copied = _relocate_assets(working, source_file.parent, bundle)
        bundle.raw_source.write_text(raw, encoding="utf-8")
        bundle.source.write_text(rewritten, encoding="utf-8")
        # The baseline goes on record as soon as the file is written, not
        # only on success: a source the preflight then refuses is still
        # the tool's own text, and a rerun may replace it.
        bundle.update_manifest(source={"working_sha256": sha256_text(rewritten)})
        report = inspect(rewritten, root=bundle.root, pandoc=pandoc)
        if any(problem.kind == HTML_RESOURCE_KIND for problem in report.problems):
            place_problems(rewritten, report, root=bundle.root, pandoc=pandoc)
        report.raise_if_problems(stage)
        cover = None
        if report.cover_image:
            local = _local_source(report.cover_image, source_file.parent)
            if local and _inside(local, source_file.parent) and local.is_file():
                asset = _copy_asset(bundle, local, source_file.parent, copied)
                cover = {"target": report.cover_image, "asset": asset}
    except PipelineError:
        # The manifest is the only record a later stage reads; a refusal
        # that left the stage "running" would let translate start on a
        # source that was never accepted.
        bundle.set_stage(stage, "failed")
        raise

    ast = parse_markdown(pandoc, rewritten)
    meta = _document_metadata(ast, report)
    normalized = bool(notes)
    notes = notes[1:] + report.preserved_lines()
    if kind == "pdf":
        summary = repetition_summary(ast["blocks"], report.headings)
        if summary:
            print(summary)
            notes.append(summary)
    manifest = bundle.read_manifest()
    previous = manifest.get("source", {}).get("limitations")
    existing = manifest.get("limitations", [])
    if previous is None:
        # Older imports recorded these sentences without listing their owner.
        previous = [
            line
            for line in existing
            if line == DATALAB_FIGURE_DESCRIPTIONS
            or line.startswith(
                (
                    "Possible page furniture or repeated text:",
                    EXTRACTION_REPETITION.partition("{")[0],
                    PRESERVED_WITHOUT_TRANSLATION.partition("{")[0],
                    TITLE_HEADING_ADDED.partition("{")[0],
                )
            )
            or (
                line.startswith("Page ")
                and SELECTION_HEADING_ADDED.split("{page}")[1] in line
            )
        ]
    retained = [line for line in existing if line not in previous]
    bundle.update_manifest(
        limitations=list(dict.fromkeys(retained + notes)),
        source={
            "limitations": notes,
            "origin": str(origin or source_file),
            "kind": kind,
            "imported_from": str(source_file),
            # The bytes the stage started from, so a rerun can tell whether
            # it is being asked to redo work it already did.
            "origin_sha256": sha256_file(origin or source_file),
            "raw_sha256": sha256_text(raw),
            "working_sha256": sha256_text(rewritten),
            "name": Path(origin or source_file).stem,
            "title": meta.get("title"),
            "author": meta.get("author"),
            "assets": bundle.asset_fingerprints(),
            "assets_copied": copied,
            "cover_image": cover,
            "normalized": "datalab" if normalized else None,
        },
    )
    bundle.set_stage(stage, "completed", images=len(set(report.images)))
    for line in report.preserved_lines():
        print(line)
    print(STAGE_COMPLETE.format(stage=stage))
    return report


def _normalized(raw, origin, bundle):
    """`(text to import, lines to print)`: Datalab's forms rewritten.

    The lines are the rewrite's summary, then what the operator should read
    in source.md before paying for a translation (also recorded as
    limitations). Anything without Datalab's page separators is returned
    as it was, with no lines.
    """
    if not is_datalab(raw):
        return raw, []
    result = normalize(raw)
    text = result.text
    lines = result.lines()
    first = PAGE_MARKER.search(text)
    first_page = int(first.group(1)) if first else None
    headed = heading_for_top(text, first_page, pdf_heading_title(bundle, origin))
    if headed is not None:
        text, heading = headed
        lines.append(
            SELECTION_HEADING_ADDED.format(page=first_page)
            if first_page and first_page >= 2
            else TITLE_HEADING_ADDED.format(title=heading)
        )
    lines.append(DATALAB_FIGURE_DESCRIPTIONS)
    return text, lines


def _relocate_assets(text, source_dir, bundle):
    """Rewrite local image/link targets to `assets/...` and copy the files.

    Only the inline `](target)` form is handled, deliberately: reference
    style and HTML images are refused by preflight rather than half
    supported here, because the Markdown loader would hand them to the
    model as prose.
    """
    bundle.assets.mkdir(parents=True, exist_ok=True)
    mapping = {}
    copied = []
    outside = set()

    def relocate(match):
        if match.group("ticks"):
            return match.group()
        prefix, target, suffix = match.group("label"), match.group("target"), ")"
        require_image = prefix.startswith("!")
        path, title = _split_target(target)
        if path is None:
            return match.group(0)
        if path in mapping:
            return f"{prefix}{_join_target(mapping[path], title)}{suffix}"
        local = _local_source(path, source_dir)
        if local is None:
            return match.group(0)
        if not _inside(local, source_dir):
            if path not in outside:
                print(OUTSIDE_ASSET.format(path=path))
                outside.add(path)
            # Preserve what the reader saw without leaving an active target
            # for preflight, Pandoc or an ebook reader to resolve later.
            return "".join(
                "\\" + ch if ch in string.punctuation else ch for ch in match.group(0)
            )
        if not local.is_file():
            if require_image:
                raise PipelineError(
                    f"{path} is referenced but not readable at {local}", stage=STAGE
                )
            return match.group(0)
        relative = _copy_asset(bundle, local, source_dir, copied)
        if "#" in path:
            relative += "#" + path.partition("#")[2]
        mapping[path] = relative
        return f"{prefix}{_join_target(relative, title)}{suffix}"

    # An inline code span can cross a soft line break. Match over a
    # paragraph, never across a blank line or a code fence.
    fence = None
    lines = []
    paragraph = []

    def flush():
        if paragraph:
            lines.append(INLINE_REFERENCE.sub(relocate, "".join(paragraph)))
            paragraph.clear()

    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        if fence is not None:
            lines.append(line)
            if closes_code_fence(fence, content):
                fence = None
        else:
            fence = code_fence_opening(content)
            if fence or not content.strip():
                flush()
                lines.append(line)
            else:
                paragraph.append(line)
    flush()
    return "".join(lines), copied


def _copy_asset(bundle, local, source_dir, copied):
    destination = _asset_destination(bundle, local, source_dir)
    if not destination.exists() or sha256_file(destination) != sha256_file(local):
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, destination)
        copied.append(destination.relative_to(bundle.root).as_posix())
    return destination.relative_to(bundle.root).as_posix()


def _split_target(target):
    """`(path, title)` from the inside of `](...)`, or `(None, None)`."""
    value = target.strip()
    if not value:
        return None, None
    if value.startswith("<"):
        end = value.find(">")
        if end < 0:
            return None, None
        return value[1:end], value[end + 1 :].strip() or None
    title = TITLE.fullmatch(value)
    return title.groups() if title else (value, None)


def _join_target(path, title):
    rendered = f"<{path}>" if re.search(r"[\s()]", path) else path
    return f"{rendered} {title}" if title else rendered


def _inside(path, directory):
    directory = Path(directory).resolve()
    return path == directory or directory in path.parents


def _local_source(path, source_dir):
    """The file a target names, or None when it names something remote."""
    if re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", path) or path.startswith("#"):
        return None
    decoded = unquote(path.split("#", 1)[0])
    if not decoded:
        return None
    return (Path(source_dir) / decoded).resolve()


def _asset_destination(bundle, local, source_dir):
    """Keep a contained source's directory and disambiguate different bytes."""
    relative = local.relative_to(Path(source_dir).resolve())
    if relative.parts and relative.parts[0] == bundle.assets.name:
        # The source already keeps its images in an `assets/` directory;
        # nesting it inside the bundle's would give `assets/assets/...`.
        relative = (
            Path(*relative.parts[1:]) if len(relative.parts) > 1 else Path(local.name)
        )
    root = contained_path(bundle.root, bundle.assets.name, what="asset")
    destination = contained_path(root, relative, what="asset")
    if destination.exists() and sha256_file(destination) != sha256_file(local):
        stem, suffix = destination.stem, destination.suffix
        counter = 2
        while True:
            candidate = contained_path(
                root, destination.with_name(f"{stem}-{counter}{suffix}"), what="asset"
            )
            if not candidate.exists() or sha256_file(candidate) == sha256_file(local):
                return candidate
            counter += 1
    return destination


def _document_metadata(ast, report):
    """Title and author, from the document itself and nowhere else."""
    meta = ast.get("meta") or {}
    result = {}
    for key in ("title", "author"):
        value = meta_text(meta.get(key))
        if value:
            result[key] = value
    if "title" not in result:
        for level, heading, _ in report.headings:
            if level == 1 and heading:
                result["title"] = heading
                break
    return result
