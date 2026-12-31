"""A finished translation the export refuses: what the refusal says.

A model can write a structure its source did not have. `[PEAA] (including
the domain layer)` came back as `[PEAA](包含領域層)`, which Pandoc reads as
a link to a file that is not there, and the export check refused the book
after every batch had been paid for -- in the source check's words ("Normalize
the source before translation") and with a block number. The refusal names
the line of book_bilingual.md to edit and the export that rebuilds the book;
the check itself, and what it refuses, are unchanged. Nothing is repaired.

Real bundles and the real Pandoc; only the model is fixed.
"""

import shlex
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from pipeline_helpers import (  # noqa: E402
    FakeTranslator,
    pandoc_or_skip,
    register_fake_format,
    write_fixture,
)

from book_maker.pipeline import cli as harness
from book_maker.pipeline import preflight  # noqa: E402
from book_maker.pipeline.bundle import Bundle, sha256_file  # noqa: E402
from book_maker.pipeline.epub_export import (  # noqa: E402
    BilingualUnsupported,
    export_epub,
)
from book_maker.pipeline.errors import PipelineError  # noqa: E402
from book_maker.pipeline.importer import import_markdown  # noqa: E402
from book_maker.pipeline.messages import (  # noqa: E402
    BILINGUAL_UNSUPPORTED,
    BILINGUAL_UNSUPPORTED_EXPORT,
    UNSUPPORTED_STRUCTURE,
)
from book_maker.pipeline.translate import translate_bundle  # noqa: E402

OPTIONS = ["--api_format", "faketest", "--language", "zh-hans"]

# The reported pair (a real book's run, 261201): the source is fine, the
# translation turns its text into a link.
SOURCE_SENTENCE = "The Service Layer [PEAA] (including the domain layer) of our app."
BROKEN = "[PEAA](包含領域層)"
MENDED = "[PEAA] (包含領域層)"
KIND = "missing link target '包含領域層'"

# Code with a blank line and an unindented line after it, before and after
# the paragraph: the line markers must stay out of it.
BOOK = f"""# Chapter Seven

Opening prose before the code.

```python
x = 1

y = 2
```

## Variation: Fake Service Layer

{SOURCE_SENTENCE}

```
z = 3

w = 4
```

A closing paragraph.
"""


class _LinkMakingTranslator(FakeTranslator):
    def _answer(self, text):
        if "[PEAA] (including the domain layer)" in text:
            return f"服務層(Service Layer){BROKEN}的元件。"
        return super()._answer(text)


def flat(text):
    """`text` without any whitespace: the CLI wraps its long lines."""
    return "".join(text.split())


def quoted(path):
    return shlex.quote(str(path))


def line_of(path, needle):
    """The 1-based line of `path` holding `needle`, which must be unique."""
    lines = path.read_text(encoding="utf-8").split("\n")
    found = [number for number, line in enumerate(lines, 1) if needle in line]
    assert len(found) == 1, found
    return found[0]


@pytest.fixture
def pandoc():
    return pandoc_or_skip()


@pytest.fixture
def link_maker(monkeypatch):
    return register_fake_format(monkeypatch, cls=_LinkMakingTranslator)


@pytest.fixture
def nothing_translates(monkeypatch):
    """Any translator built, any translation run, any socket opened fails."""
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("the export built a translator or went online")

    monkeypatch.setattr(_LinkMakingTranslator, "__init__", refuse)
    monkeypatch.setattr("book_maker.cli.main", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def failed_route_run(tmp_path, capsys):
    """`make_book.py --to-epub` over the book: `(book, bundle, its output)`."""
    from book_maker import cli
    from book_maker.pipeline.to_epub import bundle_path

    book = write_fixture(tmp_path, BOOK)
    with pytest.raises(SystemExit) as exited:
        cli.main(["--book_name", str(book), "--to-epub", *OPTIONS])
    assert exited.value.code == 1
    return book, Bundle(bundle_path(book)), capsys.readouterr().out


def route_sentence(bundle, line, copy):
    return BILINGUAL_UNSUPPORTED.format(
        kind=KIND,
        where=f"line {line}",
        bilingual=quoted(bundle.bilingual_markdown),
        bundle=quoted(bundle.root),
        bundle_epub=quoted(bundle.epub),
        copy=quoted(copy),
    )


# --------------------------------------------------------------------------
# The reported case, end to end
# --------------------------------------------------------------------------
def test_the_route_names_the_line_the_translation_broke(
    tmp_path, pandoc, link_maker, capsys
):
    book, bundle, out = failed_route_run(tmp_path, capsys)
    copy = tmp_path / "book_bilingual.epub"

    # The line is the translation's own line inside its div, not the div's
    # opening line and not the source's.
    line = line_of(bundle.bilingual_markdown, BROKEN)
    lines = bundle.bilingual_markdown.read_text(encoding="utf-8").split("\n")
    assert lines[line - 2].startswith(":::")
    assert flat(f"export failed: {route_sentence(bundle, line, copy)}") in flat(out)
    assert "Normalize the source" not in out

    # The translation is complete and kept as it was written; only the
    # export failed, and nothing was published.
    manifest = bundle.read_manifest()
    assert bundle.stage_status("translate") == "completed"
    assert bundle.stage_status("export") != "completed"
    assert (
        sha256_file(bundle.bilingual_markdown)
        == manifest["outputs"]["bilingual_markdown"]["sha256"]
    )
    assert not bundle.epub.exists()
    assert not copy.exists()

    # A rerun only exports, and is refused the same way, without a request.
    from book_maker.pipeline.to_epub import pdf_to_epub

    _LinkMakingTranslator.instances = []
    with pytest.raises(PipelineError) as refused:
        pdf_to_epub(book, ["--book_name", str(book), "--to-epub", *OPTIONS])
    assert refused.value.stage == "export"
    assert refused.value.detail == route_sentence(bundle, line, copy)
    assert _LinkMakingTranslator.instances == []
    assert bundle.stage_status("translate") == "completed"


def test_the_harness_names_the_line_and_the_export_alone(
    tmp_path, pandoc, link_maker, capsys
):
    _, bundle, _ = failed_route_run(tmp_path, capsys)
    line = line_of(bundle.bilingual_markdown, BROKEN)

    assert harness.main(["--pandoc", pandoc, "export", str(bundle.root)]) == 1
    assert capsys.readouterr().out == (
        "export failed: The translation is complete and saved, but the EPUB "
        f"cannot be built from it: missing link target '包含領域層' at line {line} "
        f"of {quoted(bundle.bilingual_markdown)}. Edit that line, then rebuild "
        f"with: python -m book_maker.pipeline export {quoted(bundle.root)}\n"
    )


def test_the_edited_line_builds_the_book_without_a_request(
    tmp_path, pandoc, link_maker, capsys, request
):
    book, bundle, _ = failed_route_run(tmp_path, capsys)
    text = bundle.bilingual_markdown.read_text(encoding="utf-8")
    bundle.bilingual_markdown.write_text(text.replace(BROKEN, MENDED), encoding="utf-8")
    before = bundle.read_manifest()["translation"]
    request.getfixturevalue("nothing_translates")

    assert harness.main(["--pandoc", pandoc, "export", str(bundle.root)]) == 0

    with zipfile.ZipFile(bundle.epub) as archive:
        body = "".join(
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.endswith(".xhtml")
        )
    assert "(包含領域層)" in body
    assert bundle.read_manifest()["translation"] == before
    # The route still refuses to overwrite the edit, as before.
    from book_maker.pipeline.to_epub import pdf_to_epub

    with pytest.raises(PipelineError) as refused:
        pdf_to_epub(book, ["--book_name", str(book), "--to-epub", *OPTIONS])
    assert refused.value.stage == "translate"
    assert refused.value.detail.startswith("Bilingual Markdown was edited")


def test_a_source_with_a_missing_link_target_is_refused_in_the_source_s_words(
    tmp_path, pandoc, link_maker
):
    broken = "# T\n\nSee [the appendix](appendix.md).\n"
    expected = UNSUPPORTED_STRUCTURE.format(
        kind="missing link target 'appendix.md'", location='block 2 under heading "T"'
    )
    assert expected.endswith("Normalize the source before translation.")

    book = write_fixture(tmp_path / "src", broken)
    with pytest.raises(PipelineError) as refused:
        import_markdown(Bundle(tmp_path / "imported").create(), book, pandoc=pandoc)
    assert refused.value.detail == expected

    # An edited source.md is refused by the translate stage, in the same
    # words and before any request.
    book = write_fixture(tmp_path / "fine", "# T\n\nSee the appendix.\n")
    bundle = Bundle(tmp_path / "bundle").create()
    import_markdown(bundle, book, pandoc=pandoc)
    bundle.source.write_text(broken, encoding="utf-8")
    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, OPTIONS, pandoc=pandoc)
    assert refused.value.stage == "translate"
    assert refused.value.detail == expected
    assert _LinkMakingTranslator.instances == []
    assert not bundle.bilingual_markdown.exists()


class _GoodLinkTranslator(FakeTranslator):
    def _answer(self, text):
        if text.strip().startswith("Opening"):
            return (
                "译:开场,见 [官网](https://example.com/peaa) 与 "
                "[插图](assets/plate.png)。"
            )
        return super()._answer(text)


def test_an_image_file_link_is_refused_but_a_web_link_is_left_alone(
    tmp_path, pandoc, monkeypatch
):
    register_fake_format(monkeypatch, cls=_GoodLinkTranslator)
    # The plate is in the bundle because the source shows it.
    book = write_fixture(
        tmp_path / "src", "# T\n\nOpening prose.\n\n![A plate](assets/plate.png)\n"
    )
    bundle = Bundle(tmp_path / "bundle").create()
    import_markdown(bundle, book, pandoc=pandoc)
    translate_bundle(bundle, OPTIONS, pandoc=pandoc)
    written = bundle.bilingual_markdown.read_bytes()

    # Pandoc moves the plate to media/fileN.png, but leaves the
    # hyperlink at assets/plate.png. The original file existing on disk
    # does not make the link usable inside an EPUB.
    with pytest.raises(BilingualUnsupported, match="assets/plate.png"):
        export_epub(bundle, pandoc=pandoc)
    assert not bundle.epub.exists()

    assert bundle.bilingual_markdown.read_bytes() == written
    text = written.decode("utf-8")
    assert "[官网](https://example.com/peaa)" in text
    assert "[插图](assets/plate.png)" in text
    bundle.bilingual_markdown.write_text(
        text.replace("[插图](assets/plate.png)", "插图")
    )
    export_epub(bundle, pandoc=pandoc)
    with zipfile.ZipFile(bundle.epub) as archive:
        body = "".join(
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.endswith(".xhtml")
        )
    assert 'href="https://example.com/peaa"' in body


# --------------------------------------------------------------------------
# When no line can be found (`test_preflight_lines.py` places them)
# --------------------------------------------------------------------------
def test_without_a_second_reading_the_refusal_keeps_the_check_s_locations(
    tmp_path, pandoc, monkeypatch
):
    real = preflight.parse_markdown

    def no_marked_reading(executable, text):
        if "<!-- bbm-line" in text:
            raise PipelineError("pandoc exited 64: no")
        return real(executable, text)

    monkeypatch.setattr(preflight, "parse_markdown", no_marked_reading)
    bundle = Bundle(tmp_path / "bundle").create()
    bundle.bilingual_markdown.write_text(
        "# Book\n\nOne [a](gone-a.md).\n\nTwo [b](gone-b.md).\n", encoding="utf-8"
    )

    with pytest.raises(BilingualUnsupported) as refused:
        export_epub(bundle, pandoc=pandoc)

    assert refused.value.stage == "export"
    for target, block in (("gone-a.md", 2), ("gone-b.md", 3)):
        assert (
            f"""missing link target '{target}' at block {block} under heading "Book" """
            in refused.value.detail
        )
    assert refused.value.detail.count("python -m book_maker.pipeline export") == 1
    copy = tmp_path / "my book_bilingual.epub"
    assert quoted(copy).startswith("'")
    route = refused.value.naming_copy(copy)
    assert route.stage == "export"
    assert route.detail.endswith(
        f"then copy {quoted(bundle.epub)} over {quoted(copy)}."
    )


@pytest.mark.parametrize(
    "failure", ["parse", "writer", "resource", "figures", "executable"]
)
def test_export_failure_keeps_the_markdown_and_names_one_rebuild(
    tmp_path, pandoc, monkeypatch, capsys, failure
):
    from subprocess import CompletedProcess
    from book_maker.pipeline import epub_export

    bundle = Bundle(tmp_path / "book bundle").create()
    bundle.bilingual_markdown.write_text("# Book\n\nTranslated.\n")
    before = bundle.bilingual_markdown.read_bytes()
    real = preflight.run_tool

    def run(argv, **kwargs):
        if failure == "parse" and "json" in argv:
            raise PipelineError("pandoc: line 3, column 7: parse failed")
        if "epub3" in argv:
            if failure == "writer":
                raise PipelineError("writer failed")
            return CompletedProcess(
                argv, 0, "", "Could not fetch resource: missing.png"
            )
        return real(argv, **kwargs)

    monkeypatch.setattr(preflight, "run_tool", run)
    monkeypatch.setattr(epub_export, "run_tool", run)
    binary = str(tmp_path / "absent-pandoc") if failure == "executable" else pandoc
    command = ["--pandoc", binary, "export", str(bundle.root), "--language", "en"]
    if failure == "figures":
        command += ["--figure-policy", "dpi:150"]
    assert harness.main(command) == 1
    out = capsys.readouterr().out
    detail = {
        "parse": "line 3, column 7",
        "writer": "writer failed",
        "resource": "missing.png",
        "figures": "--figure-policy needs a bundle extracted from a PDF",
        "executable": "Pandoc",
    }[failure]
    command = f"python -m book_maker.pipeline export {quoted(bundle.root)}"
    assert detail in out and out.rstrip().endswith(command) and out.count(command) == 1
    assert bundle.bilingual_markdown.read_bytes() == before
