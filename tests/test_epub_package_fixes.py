import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from ebooklib import epub
from lxml import etree

from book_maker import cli
from book_maker.loader import disclosure, font_obfuscation
from book_maker.loader.epub_loader import EPUBBookLoader
from book_maker.translator.google_translator import Google
from test_epub_loader_correctness import _make_loader, _write_epub
from test_font_obfuscation import _write_source, LONG_FONT, IDPF_ALGORITHM


def test_package_paths_and_direction(tmp_path, monkeypatch):
    loader, output = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Text"])])
    book = loader.origin_book
    book.set_direction("rtl")
    book.get_metadata("DC", "identifier")[0][1]["id"] = "source"
    book.items = [i for i in book.items if not isinstance(i, epub.EpubNcx)]
    book.add_item(epub.EpubItem(uid="ncx", file_name="toc.ncx", content=b"original"))
    book.add_item(epub.EpubItem(uid="id", file_name="A #1%.css", content=b"css"))
    loader.make_bilingual_book()
    with ZipFile(output) as archive:
        package = etree.fromstring(archive.read("EPUB/content.opf"))
        assert archive.read("EPUB/A #1%.css") == b"css"
        assert archive.read("EPUB/toc.ncx") == b"original"
        assert len(set(archive.namelist())) == len(archive.namelist())
    ids = package.xpath("//@id")
    assert len(set(ids)) == len(ids)
    assert "A%20%231%25.css" in package.xpath("//@href")
    spine = package.find("{*}spine")
    assert spine.get("page-progression-direction") == "rtl"
    assert spine.get("toc") != "ncx" and spine.get("toc") in ids


def test_canonical_resource_before_alias(tmp_path):
    path = _write_source(tmp_path / "book.epub", LONG_FONT, IDPF_ALGORITHM)
    book = epub.read_epub(str(path))
    other = epub.EpubItem(
        uid="other", file_name="EPUB/fonts/obfuscated.otf", content=b"other"
    )
    book.items.insert(0, other)
    font_obfuscation.deobfuscate_fonts(book, path)
    assert other.content == b"other"
    assert book.get_item_with_id("font").content == LONG_FONT


def test_unrelated_credit_text(tmp_path, monkeypatch):
    loader, output = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Text"])])
    chapter = loader.origin_book.get_item_with_href("a.xhtml")
    extra = b'<p class="bbm-translation-credit-extra">keep</p><p data-class="bbm-translation-credit">also keep</p>'
    chapter.content = chapter.content.replace(b"</body>", extra + b"</body>")
    loader.origin_book.add_item(
        epub.EpubItem(
            uid="css", file_name="a.css", content=b".bbm-translation-credit{}"
        )
    )
    loader.make_bilingual_book()
    with ZipFile(output) as archive:
        chapter = archive.read("EPUB/a.xhtml")
        assert b">keep</p>" in chapter and b">also keep</p>" in chapter
        assert disclosure.CREDIT_PREFIX.encode() in chapter


@pytest.mark.parametrize("supported", [True, False])
def test_cli_uses_only_pinned_glossary_bytes(tmp_path, monkeypatch, supported):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "book.epub"
    _write_epub(source, [("a.xhtml", ["Text"])])
    terms = tmp_path / "terms.txt"
    original = "Word → Original\r\n".encode()
    terms.write_bytes(original)

    def translate(self, text):
        terms.write_bytes(b"unrelated")
        return "translation"

    monkeypatch.setattr(Google, "SUPPORTS_GLOSSARY", supported)
    monkeypatch.setattr(Google, "translate", translate)
    cli.main(
        [
            "--book_name",
            str(source),
            "--api_format",
            "google",
            "--translate-tags",
            "p",
            "--translation-metadata",
            "--glossary",
            str(terms),
        ]
    )
    with ZipFile(tmp_path / "book_bilingual.epub") as archive:
        name = "EPUB/bbm_glossary.txt"
        if supported:
            assert archive.read(name) == original
        else:
            assert name not in archive.namelist()


def test_short_proxy_is_private(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "make_book.py",
            "-phttp://user:password@proxy.example",
            "--extra_body",
            '{"private":"password"}',
        ],
    )
    assert "password" not in EPUBBookLoader._rerun_command()


def test_poetry_notice():
    (notice,) = cli.deprecation_notices(
        SimpleNamespace(), SimpleNamespace(poetry_group_size=True)
    )
    assert "no effect" in notice


def test_manifest_escapes_local_resource_only(tmp_path, monkeypatch):
    loader, output = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Text"])])
    loader.origin_book.add_item(
        epub.EpubItem(uid="css", file_name="A #1%.css", content=b"css")
    )
    loader.make_bilingual_book()
    with ZipFile(output) as archive:
        assert b"A%20%231%25.css" in archive.read("EPUB/content.opf")
        assert archive.read("EPUB/A #1%.css") == b"css"
