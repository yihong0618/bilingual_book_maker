import json
from zipfile import ZipFile

from bs4 import BeautifulSoup
from test_epub_loader_correctness import _make_loader
from test_translation_plan import ClassifyingModel


def planned(tmp_path, monkeypatch, paragraphs=(), resume=False):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", paragraphs)],
        model=ClassifyingModel,
        resume=resume,
    )
    loader.plan_mode = True
    loader.translate_tags = "auto"
    loader.plan_classify = "model"
    return loader, output


def test_shared_wrapper_keeps_break_order(tmp_path, monkeypatch):
    loader, output = planned(tmp_path, monkeypatch, ["<em>one<br/>two</em>"])
    loader.make_bilingual_book()
    with ZipFile(output) as archive:
        p = BeautifulSoup(archive.read("EPUB/a.xhtml"), "html.parser").p
        assert list(p.stripped_strings) == ["one", "T[one]", "two", "T[two]"]


def test_inline_skip_does_not_create_new_numeric_row(tmp_path, monkeypatch):
    loader, output = planned(
        tmp_path,
        monkeypatch,
        [
            '<span class="label">Page </span>42',
            "Prose that is long enough to stay above the coverage threshold.",
        ],
    )
    chapter = loader.origin_book.get_item_with_href("a.xhtml")
    chapter.content = chapter.content.replace(b"<p>", b'<p class="folio">', 1)
    original = chapter.content

    def decide(ledger, *args):
        return {
            key: ("skip" if "folio" in key or "label" in key else "translate", "prose")
            for key in ledger.rows
        }

    monkeypatch.setattr(loader, "_classify_plan", decide)
    loader.make_bilingual_book()
    assert not any("42" in text for text in loader.p_to_save)
    again, _ = planned(tmp_path, monkeypatch, resume=True)
    again.origin_book.get_item_with_href("a.xhtml").content = original
    again.make_bilingual_book()
    assert not again.translate_model.classified


def test_reopened_block_is_translated(tmp_path, monkeypatch):
    loader, output = planned(
        tmp_path,
        monkeypatch,
        ["Visible", "Other body text that keeps this run above the minimum coverage."],
    )
    chapter = loader.origin_book.get_item_with_href("a.xhtml")
    chapter.content = chapter.content.replace(b"<p>", b'<p class="note">', 1)
    original = chapter.content
    loader.make_bilingual_book()
    plan = tmp_path / "book_plan.json"
    data = json.loads(plan.read_text())
    row = next(r for r in data["signatures"] if "note" in r["key"])
    row.update(action="skip", samples=["stale"])
    plan.write_text(json.dumps(data))
    again, _ = planned(tmp_path, monkeypatch)
    again.origin_book.get_item_with_href("a.xhtml").content = original
    again.make_bilingual_book()
    assert "T[Visible]" in again.p_to_save
