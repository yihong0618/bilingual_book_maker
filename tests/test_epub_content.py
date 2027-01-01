"""EPUB chapter bytes reach planning, translation, and resume with one meaning."""

from hashlib import sha256
from xml.etree import ElementTree
import zipfile

import pytest
from bs4 import dammit

from book_maker.loader.epub_content import parse_chapter, serialize_chapter
from book_maker.loader.plan import build_plan
from test_epub_loader_correctness import (
    RecordingModel,
    _make_loader,
    _replace_epub_member,
    _write_epub,
)

IPA = "[/juːˈtəʊpɪə/]"
BARE = f"<html><body><p>{IPA}</p></body></html>".encode()


def _legacy(text):
    return (
        '<?xml version="1.0" encoding="windows-1252" standalone="yes"?>'
        '<html><head><meta charset="windows-1252"/></head>'
        f"<body>\n<p>{text}</p></body></html>"
    ).encode("windows-1252")


LEGACY = _legacy("café")
UNTOUCHED = _legacy("thé")


def _source(tmp_path, **chapters):
    path = tmp_path / "book.epub"
    _write_epub(path, [(name + ".xhtml", []) for name in chapters])
    for name, data in chapters.items():
        _replace_epub_member(path, f"EPUB/{name}.xhtml", data)


@pytest.mark.parametrize("plan", [False, True])
def test_undeclared_utf8_beats_a_wrong_guess_in_planning_and_execution(
    tmp_path, monkeypatch, plan
):
    monkeypatch.setattr(dammit, "_chardet_dammit", lambda data: "gb18030")
    _source(tmp_path, chapter=BARE)
    loader, output = _make_loader(tmp_path, monkeypatch, [])
    if plan:
        loader.plan_mode = True
        loader.plan_classify = "all"
        loader.translate_tags = "auto"
    units = build_plan(loader.origin_book).files[0].units
    assert [unit.text for unit in units] == [IPA]
    loader.make_bilingual_book()
    assert loader.translate_model.calls == [IPA]
    with zipfile.ZipFile(output) as archive:
        chapter = archive.read("EPUB/chapter.xhtml")
    assert IPA.encode() in chapter
    assert b"<?xml" not in chapter


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_bom_precedes_a_conflicting_declaration(encoding):
    markup = '<?xml version="1.0" encoding="windows-1252"?><p>咖啡</p>'
    assert parse_chapter(markup.encode(encoding)).p.text == "咖啡"


@pytest.mark.parametrize(
    "content, expected",
    [
        (LEGACY, "café"),
        ('<meta charset="gb2312"><p>中文</p>'.encode("gb2312"), "中文"),
        (b'<meta charset="windows-1252"><p>\xc3\xa9</p>', "Ã©"),
        (
            b'<?xml version="1.0" encoding = "windows-1252"?>'
            b'<meta charset="utf-8"><p>\xc3\xa9</p>',
            "Ã©",
        ),
        (
            b'<?xml version="1.0" encoding="unknown"?>'
            b'<meta charset="windows-1252"><p>\x80</p>',
            "€",
        ),
        (b'<?xml version="1.0" encoding="ascii"?>' + BARE, IPA),
        (b'<meta charset="not-a-codec">' + BARE, IPA),
        (b'<!-- <meta charset="windows-1252"> -->' + BARE, IPA),
        (b'<meta data-charset="windows-1252">' + BARE, IPA),
        (
            b'<meta http-equiv="Content-Type" content="text/html; charset=windows-1252"><p>\x80</p>',
            "€",
        ),
        ("<p>Résumé</p>", "Résumé"),
    ],
)
def test_explicit_encoding_and_strict_fallbacks(content, expected):
    assert parse_chapter(content).p.text == expected


def test_undeclared_non_utf8_still_uses_detection(monkeypatch):
    monkeypatch.setattr(dammit, "_chardet_dammit", lambda data: "windows-1252")
    assert parse_chapter(b"<p>\x80</p>").p.text == "€"


def test_only_the_leading_xml_declaration_is_relabelled():
    rest = (
        b'<?xml-stylesheet encoding="windows-1252"?>'
        b'<!-- encoding="windows-1252" -->'
        b'<p>encoding="windows-1252"</p>'
    )
    xml = b"<?xml version='1.0' encoding = 'windows-1252' standalone='yes'?>"
    assert serialize_chapter(parse_chapter(xml + rest)) == (
        b"<?xml version='1.0' encoding = 'utf-8' standalone='yes'?>" + rest
    )
    assert serialize_chapter(parse_chapter(rest)) == rest


class CoffeeModel(RecordingModel):
    def translate(self, text):
        self.calls.append(text)
        return "咖啡"


def _check_edition(output):
    with zipfile.ZipFile(output) as archive:
        data = archive.read("EPUB/chapter.xhtml")
        assert archive.read("EPUB/other.xhtml") == UNTOUCHED
    assert data.startswith(b'<?xml version="1.0" encoding="utf-8" standalone="yes"?>')
    assert "咖啡".encode() in data
    root = ElementTree.fromstring(data)
    assert root.find("head/meta").get("charset") == "utf-8"
    assert [p.text for p in root.findall(".//p")] == ["café", "咖啡"]


def test_only_rewritten_chapters_change_encoding_including_recovery_and_retranslation(
    tmp_path, monkeypatch
):
    _source(tmp_path, chapter=LEGACY, other=UNTOUCHED)
    loader, output = _make_loader(tmp_path, monkeypatch, [], model=CoffeeModel)
    loader.only_filelist = "chapter.xhtml"
    loader.disclose = False
    loader.make_bilingual_book()
    assert loader.translate_model.calls == ["café"]
    _check_edition(output)

    loader._save_temp_book()
    _check_edition(tmp_path / "book_bilingual_temp.epub")

    again, _ = _make_loader(tmp_path, monkeypatch, [], model=CoffeeModel)
    again.disclose = False
    again.retranslate = [str(output), "", "café", "café"]
    with pytest.raises(SystemExit) as stopped:
        again.make_bilingual_book()
    assert stopped.value.code == 0
    assert again.translate_model.calls == ["café"]
    _check_edition(output)


@pytest.mark.parametrize("old_encoding", ["gb18030", "utf-8"])
def test_resume_checks_the_saved_decode_not_the_decoder_version(
    tmp_path, monkeypatch, old_encoding
):
    _source(tmp_path, chapter=BARE)
    previous, _ = _make_loader(tmp_path, monkeypatch, [])
    # Pre-fix job identity, for the same bytes guessed wrong or right.
    old_text = IPA.encode().decode(old_encoding)
    digest = sha256(old_text.encode()).hexdigest()[:16]
    previous._planned_job_ids = [f"epub:0:chapter.xhtml:0:{digest}"]
    previous.p_to_save = ["saved translation"]
    previous._save_progress()
    checkpoint = tmp_path / ".book.temp.bin"
    saved = checkpoint.read_bytes()
    resumed, output = _make_loader(tmp_path, monkeypatch, [], resume=True)
    if old_text != IPA:
        with pytest.raises(ValueError, match="decoded text.*restart"):
            resumed.make_bilingual_book()
        assert checkpoint.read_bytes() == saved
        assert not output.exists()
    else:
        resumed.make_bilingual_book()
        with zipfile.ZipFile(output) as archive:
            assert b"saved translation" in archive.read("EPUB/chapter.xhtml")
    assert resumed.translate_model.calls == []
