"""Package the bundle's bilingual Markdown as EPUB3, with Pandoc.

Pandoc reads the Markdown, embeds the images, writes the XHTML and builds
the navigation; this module decides what to ask it for, checks that the file
it produced is actually a book -- a navigable one, with every heading of the
source in its table of contents -- and only then lets it replace the one that
was there before. It makes no model or OCR request of any kind.
"""

import json
import os
import re
import shlex
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ElementTree
import zipfile
from pathlib import Path, PurePosixPath

from book_maker.files import replacement_for, sha256_file, sha256_stream, sha256_text
from .epub_bilingual_nav import relabel_navigation
from .epub_nav import validate_navigation
from .errors import PipelineError
from .importer import _local_source
from .messages import (
    BILINGUAL_EPUB_SAVED,
    EXPORT_COMMAND,
    EXPORT_COPY,
    EXPORT_REBUILD,
    EXPORT_EDIT_LINE,
    EXPORT_LOCATION,
    EXPORT_SAVED,
    EXPORT_UNOWNED,
)
from .pdf_figures import export_figures
from .reading_edition import translation_end
from .preflight import (
    MARKDOWN_FORMAT,
    find_pandoc,
    inspect,
    pandoc_version,
    place_problems,
    run_tool,
)

STAGE = "export"

CSS_SOURCE = Path(__file__).with_name("epub.css")
# Marks an image standing alone in its paragraph as a figure, for the CSS
# above to centre (figures lost their <figure> wrapper, and its centring,
# when their alt text went: packet Q, 260925).
FIGURE_FILTER = Path(__file__).with_name("epub_figures.lua")

# Markdown's deepest heading, and therefore the depth the table of contents
# has to carry.
MAX_HEADING_LEVEL = 6

# Pandoc reports an unreachable image on stderr and still exits 0, leaving a
# book with a hole in it. These are the phrases that mean exactly that.
FETCH_FAILURES = (
    "Could not fetch resource",
    "Could not find image",
    "Could not load",
    "Failed to load",
    "File not found",
)


def export_epub(
    bundle, *, pandoc=None, title=None, language=None, author=None, figure_policy=None
):
    """Build `book_bilingual.epub` from `book_bilingual.md`. Returns its path."""
    source = bundle.bilingual_markdown
    if not source.is_file():
        raise PipelineError(
            f"no bilingual Markdown at {source}; translate the bundle first",
            stage=STAGE,
        )
    bundle.require_published_translation()
    try:
        executable = find_pandoc(pandoc)
        with export_figures(bundle, figure_policy):
            return _build_epub(bundle, executable, title, language, author)
    except SavedExportFailed:
        raise
    except (PipelineError, OSError, ValueError) as error:
        raise SavedExportFailed(bundle, str(error)) from None


def _build_epub(bundle, executable, title, language, author):
    source = bundle.bilingual_markdown
    text = source.read_text(encoding="utf-8")
    if not text.strip():
        raise PipelineError(f"{source} is empty", stage=STAGE)

    manifest = bundle.read_manifest()
    report = inspect(text, root=bundle.root, pandoc=executable)
    if report.problems:
        place_problems(text, report, root=bundle.root, pandoc=executable)
        raise BilingualUnsupported(bundle, report.problems)

    title = title or _title_from(manifest, bundle)
    language = language or _language_from(manifest)
    author = author or (manifest.get("source") or {}).get("author")
    if not language:
        raise PipelineError(
            "the target language tag is unknown; pass --language",
            stage=STAGE,
        )
    if manifest.get("translation", {}).get("sample"):
        # A partial translation must not be mistaken for the book.
        title = f"{title} (sample)"

    # One book-title H1 with chapter H2s under it splits at H2; anything
    # else splits at its own top level. A headingless manuscript stays one
    # document, which is correct and worth saying out loud.
    split_level = (
        2 if report.top_level_headings == 1 and report.second_level_headings else 1
    )

    pandoc_input = _pandoc_input(bundle, text)
    bundle.work.mkdir(parents=True, exist_ok=True)
    css = CSS_SOURCE.read_bytes()
    with TemporaryDirectory(dir=bundle.work) as directory:
        target = Path(directory) / "writer.part"
        stylesheet = Path(directory) / "epub.css"
        stylesheet.write_bytes(css)
        argv = [
            executable,
            str(pandoc_input),
            "-f",
            MARKDOWN_FORMAT,
            "-t",
            "epub3",
            "--standalone",
            "--toc",
            # Every level Markdown has. The default of 3 drops an H4 and
            # everything under it from the contents without saying so, and a
            # heading a reader cannot navigate to is a heading the book lost.
            f"--toc-depth={MAX_HEADING_LEVEL}",
            f"--split-level={split_level}",
            "--css",
            str(stylesheet),
            "--lua-filter",
            str(FIGURE_FILTER),
            "--resource-path",
            str(bundle.root),
            "--metadata",
            f"title={title}",
            "--metadata",
            f"lang={language}",
            "-o",
            str(target),
        ]
        if author:
            argv += ["--metadata", f"author={author}"]

        legacy = None
        metadata = manifest.get("source") or {}
        cover = metadata.get("cover_image")
        if cover and cover["target"] == report.cover_image:
            # The EPUB writer opens a metadata cover relative to its working
            # directory, not its resource path. Use the imported copy.
            argv += ["--epub-cover-image", str(bundle.root / cover["asset"])]
        elif report.cover_image and "cover_image" not in metadata:
            legacy = _legacy_cover(bundle, metadata, report.cover_image, executable)
        resources = _owned_resources(bundle, manifest)
        owned = {sha256_file(path) for path in resources}
        if legacy is not None:
            owned.add(sha256_file(legacy))
            resources.append(legacy)
            argv += ["--epub-cover-image", str(legacy)]
        # Pandoc 3.11 adds bibliography paths to the sandbox file tree.
        # Without citeproc they are not parsed. Use one defaults file rather
        # than one argument per picture (large books exceed ARG_MAX).
        allowed = Path(directory) / "resources.yaml"
        allowed.write_text(
            json.dumps(
                {"bibliography": [str(path) for path in [stylesheet, *resources]]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        argv.extend(["--defaults", str(allowed)])
        result = run_tool(argv)
        warnings = [
            line
            for line in (result.stderr or "").splitlines()
            if any(phrase in line for phrase in FETCH_FAILURES)
        ]
        if warnings:
            raise PipelineError(
                "pandoc could not read a resource:\n" + "\n".join(warnings), stage=STAGE
            )

        validation = dict(
            expected_images=report.images,
            expected_outline=report.outline,
            ownership=(bundle, owned, css),
        )
        validate_epub(target, **validation)
        with replacement_for(bundle.epub) as labelled:
            relabel_navigation(target, labelled, stage=STAGE)
            validate_epub(labelled, bilingual=True, **validation)

    bundle.add_limitations(report.preserved_lines())
    bundle.update_manifest(
        outputs={
            "epub": {
                "path": bundle.epub.name,
                "sha256": sha256_file(bundle.epub),
                "split_level": split_level,
                "title": title,
                "language": language,
                "author": author,
                "pandoc": pandoc_version(executable),
            }
        }
    )
    bundle.set_stage(STAGE, "completed", output=bundle.epub.name)
    print(BILINGUAL_EPUB_SAVED.format(path=bundle.epub))
    return bundle.epub


class SavedExportFailed(PipelineError):
    """A saved translation can be repaired and exported without a request."""

    def __init__(self, bundle, reason, advice=EXPORT_REBUILD, *, prefix=EXPORT_SAVED):
        self.bundle = bundle
        command = EXPORT_COMMAND.format(bundle=shlex.quote(str(bundle.root)))
        super().__init__(prefix + reason + advice + command, stage=STAGE)

    def naming_copy(self, copy):
        suffix = EXPORT_COPY.format(
            bundle_epub=shlex.quote(str(self.bundle.epub)), copy=shlex.quote(str(copy))
        )
        return PipelineError(self.detail + suffix, stage=STAGE)


class BilingualUnsupported(SavedExportFailed):
    def __init__(self, bundle, problems):
        reasons = [
            EXPORT_LOCATION.format(
                kind=p.kind,
                where=p.where,
                bilingual=shlex.quote(str(bundle.bilingual_markdown)),
            )
            for p in problems
        ]
        super().__init__(
            bundle,
            "\n".join(reasons),
            EXPORT_EDIT_LINE if len(reasons) == 1 else EXPORT_REBUILD,
        )


WRITER_MEMBERS = frozenset(
    {
        "mimetype",
        "META-INF/container.xml",
        "META-INF/com.apple.ibooks.display-options.xml",
        "EPUB/content.opf",
        "EPUB/nav.xhtml",
        "EPUB/toc.ncx",
    }
)
WRITER_DOCUMENT = re.compile(r"EPUB/text/[^/]+\.xhtml")
WRITER_STYLESHEET = "EPUB/styles/stylesheet1.css"


def _legacy_cover(bundle, source, target, pandoc):
    """Only the cover named by the original Markdown, under its recorded folder."""
    if source.get("kind") != "markdown" or not source.get("imported_from"):
        return None
    origin = Path(source["imported_from"])
    directory = origin.parent.resolve()
    cover = _local_source(target, directory)
    if not (cover and cover.is_relative_to(directory) and cover.is_file()):
        return None
    # A relative origin identifies the directory only if the original book
    # is there. For an absolute origin the preserved import is sufficient.
    original = bundle.raw_source if origin.is_absolute() else origin
    if not original.is_file():
        return None
    raw = original.read_text(encoding="utf-8")
    if sha256_text(raw) != source.get("raw_sha256"):
        return None
    return (
        cover
        if inspect(raw, root=directory, pandoc=pandoc).cover_image == target
        else None
    )


def _owned_resources(bundle, manifest):
    """Only recorded regular files still inside the book's asset directory."""
    owned = []
    for relative in (manifest.get("source") or {}).get("assets", {}):
        path = (bundle.root / relative).resolve()
        if path.is_relative_to(bundle.assets) and path.is_file():
            owned.append(path)
    return owned


def _check_owned_members(archive, bundle, owned, css):
    seen = set()
    for info in archive.infolist():
        name = info.orig_filename
        canonical = (
            name == info.filename
            and not any(part in ("", ".", "..") for part in name.split("/"))
            and "\\" not in name
            and not re.match(r"^[A-Za-z]:", name)
            and not any(ord(ch) < 32 for ch in name)
        )
        if canonical and name not in seen:
            seen.add(name)
            if name in WRITER_MEMBERS or WRITER_DOCUMENT.fullmatch(name):
                continue
            if name == WRITER_STYLESHEET:
                if info.file_size == len(css) and archive.read(info) == css:
                    continue
            else:
                with archive.open(info) as member:
                    if sha256_stream(member) in owned:
                        continue
        raise SavedExportFailed(
            bundle,
            EXPORT_UNOWNED.format(
                entry=name if name.isprintable() else repr(name),
                bilingual=shlex.quote(str(bundle.bilingual_markdown)),
            ),
            "",
            prefix="",
        )


def validate_epub(
    path, *, expected_images=(), expected_outline=None, bilingual=False, ownership=None
):
    """Refuse anything that is not a readable, navigable EPUB3 container.

    Cheap structural checks only -- a real EPUBCheck run and a reader pass
    are separate work -- but every one of them has a failure mode behind it:
    a truncated zip, a missing container, an XHTML file Pandoc wrote from
    broken markup, images that never made it in, and a table of contents
    that does not lead to the book.

    `expected_outline` is `preflight.Report.outline` for the document that
    was converted. It is optional only so that the container checks can be
    exercised on a package with no Markdown behind it; the export path
    always supplies it, and `None` still requires a working nav.
    `bilingual` checks the contents after `relabel_navigation`: an entry
    whose heading has a distinct translation must read `original /
    translation`.
    """
    if not path.is_file() or path.stat().st_size == 0:
        raise PipelineError(f"pandoc wrote no EPUB at {path}", stage=STAGE)
    try:
        with zipfile.ZipFile(path) as archive:
            if ownership is not None:
                _check_owned_members(archive, *ownership)
            broken = archive.testzip()
            if broken:
                raise PipelineError(f"corrupt EPUB entry: {broken}", stage=STAGE)
            names = archive.namelist()
            if "mimetype" not in names:
                raise PipelineError("EPUB has no mimetype entry", stage=STAGE)
            mimetype = archive.read("mimetype").decode("ascii", "replace").strip()
            if mimetype != "application/epub+zip":
                raise PipelineError(f"EPUB mimetype is {mimetype!r}", stage=STAGE)
            if "META-INF/container.xml" not in names:
                raise PipelineError("EPUB has no META-INF/container.xml", stage=STAGE)
            documents = [n for n in names if n.lower().endswith((".xhtml", ".html"))]
            if not documents:
                raise PipelineError("EPUB contains no content document", stage=STAGE)
            for name in documents + ["META-INF/container.xml"]:
                data = archive.read(name)
                try:
                    ElementTree.fromstring(data)
                except ElementTree.ParseError as err:
                    raise PipelineError(
                        f"EPUB document {name} is not well-formed XML: {err}",
                        stage=STAGE,
                    )
            if not any(n.lower().endswith(".opf") for n in names):
                raise PipelineError("EPUB has no package document", stage=STAGE)
            _check_images(archive, documents, expected_images)
            validate_navigation(
                archive, expected_outline or [], stage=STAGE, bilingual=bilingual
            )
    except zipfile.BadZipFile as err:
        raise PipelineError(f"pandoc produced an unreadable EPUB: {err}", stage=STAGE)
    return path


def _check_images(archive, documents, expected_images):
    """Every `img` in the book points at a resource the book contains.

    Pandoc renames embedded media (`plate.png` becomes `EPUB/media/file0.png`),
    so comparing file names proves nothing. What has to hold is that each
    `src` resolves inside the archive, that the resource has bytes, and that
    the book ends up with as many distinct images as the Markdown named --
    the failure this guards against is one silently left out.
    """
    entries = {name: info for name, info in zip(archive.namelist(), archive.infolist())}
    referenced = set()
    for document in documents:
        root = PurePosixPath(document).parent
        try:
            tree = ElementTree.fromstring(archive.read(document))
        except ElementTree.ParseError:
            continue  # already reported by the caller's well-formedness pass
        for element in tree.iter():
            if not element.tag.endswith("img"):
                continue
            src = element.get("src")
            if not src:
                raise PipelineError("EPUB has an image with no source", stage=STAGE)
            if "://" in src:
                raise PipelineError(
                    f"EPUB image {src} is a remote reference", stage=STAGE
                )
            resolved = str(PurePosixPath(os.path.normpath(str(root / src))))
            if resolved not in entries:
                raise PipelineError(
                    f"EPUB image {src} is not in the package", stage=STAGE
                )
            if entries[resolved].file_size == 0:
                raise PipelineError(f"EPUB image {src} is empty", stage=STAGE)
            referenced.add(resolved)
    wanted = len(set(expected_images))
    if len(referenced) != wanted:
        raise PipelineError(
            f"the Markdown names {wanted} image(s) and the EPUB carries "
            f"{len(referenced)}",
            stage=STAGE,
        )


LEADING_COMMENT = re.compile(r"^<!--.*-->$")
FIRST_HEADING = re.compile(r"^#{1,6}\s+\S")
# A line that is front matter rather than prose: an image on its own, a
# fenced-div control line (the translation blocks), or a short banner --
# a publisher's name, an affiliation, a series line. Measured on the first
# real paper: OpenDataLoader put the logo and "NVIDIA" above the title.
FRONT_MATTER_LINE = re.compile(r"^(?:!\[[^\]]*\]\([^)]*\)|:::.*)$")
FRONT_MATTER_MAX_CHARS = 80
# A Setext underline: the short line above it is a heading, not a banner,
# and a heading is never moved. (A horizontal rule looks the same and is
# treated the same: conservatively, nothing above it moves.)
SETEXT_UNDERLINE = re.compile(r"^(?:=+|-+)$")
# A fenced div's opening line (`::: {.bbm-translation lang="en"}`) and its
# closing line (`:::` alone).
DIV_OPEN = re.compile(r"^:{3,}\s*(?:\{.*\}|\S+)\s*$")
DIV_CLOSE = re.compile(r"^:{3,}\s*$")


def _is_front_matter(line):
    if SETEXT_UNDERLINE.match(line):
        return False
    return bool(
        LEADING_COMMENT.match(line)
        or FRONT_MATTER_LINE.match(line)
        or len(line) <= FRONT_MATTER_MAX_CHARS
    )


def _all_front_matter(lines):
    """Whether every one of these non-blank lines is front matter.

    A line inside a fenced div goes with the div: a translation block
    belongs to the source line above it, and that line has already been
    judged. Judging the translation's own length made the outcome depend
    on the target language -- a 13-character Chinese banner whose English
    ran to 89 characters was refused (260921, a scanned book whose first
    heading the OCR had lost).
    """
    depth = 0
    for line in lines:
        if depth and DIV_CLOSE.match(line):
            depth -= 1
            continue
        if DIV_OPEN.match(line):
            depth += 1
            continue
        if depth:
            continue
        if not _is_front_matter(line):
            return False
    return True


def _pandoc_input(bundle, text):
    """The file handed to Pandoc, and why it is sometimes not the deliverable.

    Both extractors put a page marker at the top of the document, before the
    first heading, and a paper's first page puts a logo and an affiliation
    there too. Pandoc answers any content before the first heading with a
    chapter of its own, labelled in the table of contents with the book's
    title and linked to the wrong file -- a comment alone makes it a blank
    page, front matter makes it a duplicate entry the validator refuses.

    When everything above the first heading is front matter -- comments,
    images, translation blocks, short lines -- it is moved to just below the
    heading for the conversion. Nothing is dropped, `book_bilingual.md` on
    disk is not touched, and the deliverable keeps the order the extractor
    produced. Prose above the first heading (an untitled preface, an
    abstract with no heading) is not front matter and is left where it is;
    the export then fails on the navigation check, which is the honest
    outcome until such a document gets a heading of its own.
    """
    lines = text.splitlines()
    heading = next(
        (i for i, line in enumerate(lines) if FIRST_HEADING.match(line.strip())), None
    )
    if not heading:
        return bundle.bilingual_markdown
    prefix = [line.strip() for line in lines[:heading] if line.strip()]
    if not prefix or not _all_front_matter(prefix):
        return bundle.bilingual_markdown
    after = heading + 1
    following = next((i for i in range(after, len(lines)) if lines[i].strip()), None)
    if following is not None:
        closing = translation_end(lines, following)
        if closing is not None:
            after = closing + 1
    moved = lines[heading:after] + [""] + lines[:heading] + [""] + lines[after:]
    staged = bundle.work_file("export.md")
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text("\n".join(moved) + "\n", encoding="utf-8")
    return staged


def _title_from(manifest, bundle):
    source = manifest.get("source") or {}
    for candidate in (source.get("title"), source.get("name")):
        if candidate:
            return str(candidate)
    return bundle.root.name


def _language_from(manifest):
    translation = manifest.get("translation") or {}
    return translation.get("language_tag") or None
