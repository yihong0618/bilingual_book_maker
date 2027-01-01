import pytest

fitz = pytest.importorskip("fitz")

from book_maker.loader.pdf_loader import PDFBookLoader


class DummyModel:
    def __init__(
        self,
        key,
        language,
        api_base=None,
        temperature=1.0,
        source_lang="auto",
        **kwargs,
    ):
        pass

    def translate(self, text):
        return f"<T>{text}"

    def translate_list(self, texts):
        return [f"<T>{t}" for t in texts]


def test_pdf_loader_extracts_and_translates(tmp_path):
    pdf_path = tmp_path / "test.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello world\nThis is a PDF test")
    doc.save(str(pdf_path))

    loader = PDFBookLoader(
        str(pdf_path),
        DummyModel,
        key="",
        resume=False,
        language="en",
        is_test=True,
        test_num=5,
    )

    assert len(loader.origin_book) > 0

    loader.make_bilingual_book()

    out_file = tmp_path / "test_bilingual.txt"
    assert out_file.exists()
    assert out_file.stat().st_size > 0
    # basic content check
    content = out_file.read_text(encoding="utf-8")
    assert "<T>" in content

    # if ebooklib is installed, an EPUB should also be produced
    try:
        import ebooklib
    except Exception:
        ebooklib = None

    if ebooklib is not None:
        epub_file = tmp_path / "test_bilingual.epub"
        assert epub_file.exists()
        assert epub_file.stat().st_size > 0


@pytest.mark.parametrize("interrupt", [False, True])
def test_pdf_resumes_nonblank_batches_in_source_order(tmp_path, monkeypatch, interrupt):
    from book_maker.request_retry import RequestRefused
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format, write_pdf

    class Multiline(FakeTranslator):
        def _account(self, text):
            if not interrupt and self.fail_after == len(self.translated):
                raise RequestRefused("refused")
            super()._account(text)

        def _answer(self, text):
            return f"Translated: {text}\nEnd."

    book = tmp_path / "book.pdf"
    write_pdf(book, pages=["First\nSecond", " \n ", "Third\nFourth", "Last"])
    fmt = register_fake_format(monkeypatch, cls=Multiline)
    argv = ["--book_name", str(book), "--api_format", fmt, "--batch_size", "2"]
    Multiline.fail_after = 1
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == (130 if interrupt else 1)
    assert Multiline.instances[-1].translated == ["First\nSecond"]
    first = "First\nSecond\nTranslated: First\nSecond\nEnd."
    assert (tmp_path / "book_bilingual_temp.txt").read_text() == (
        first + "\nThird\nFourth\nLast"
    )

    Multiline.fail_after = None
    main([*argv, "--resume"])
    assert Multiline.instances[-1].translated == ["Third\nFourth", "Last"]
    assert (tmp_path / "book_bilingual.txt").read_text() == (
        first
        + "\nThird\nFourth\nTranslated: Third\nFourth\nEnd.\nLast\nTranslated: Last\nEnd."
    )


def test_blank_pdf_cannot_replace_book(tmp_path):
    path = tmp_path / "empty.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(path)
    with pytest.raises(SystemExit, match="no text"):
        PDFBookLoader(str(path), DummyModel, "", False, "en").make_bilingual_book()
    assert not (tmp_path / "empty_bilingual.txt").exists()


def test_translation_only_chapters(tmp_path, monkeypatch):
    from zipfile import ZipFile
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format, write_pdf

    class Literal(FakeTranslator):
        def _answer(self, text):
            return "<br> &amp; " + text

    path = tmp_path / "book.pdf"
    write_pdf(path, pages=["One\nTwo"])
    main(
        [
            "--book_name",
            str(path),
            "--api_format",
            register_fake_format(monkeypatch, cls=Literal),
            "--single_translate",
            "--batch_size",
            "1",
            "--language",
            "fr",
        ]
    )
    with ZipFile(tmp_path / "book_bilingual.epub") as z:
        chapters = [z.read(n) for n in z.namelist() if "index_split" in n]
        assert len(chapters) == 2
        for chapter in chapters:
            assert b"original" not in chapter and b"&lt;br&gt; &amp;amp;" in chapter
        assert b">fr</dc:language>" in z.read("EPUB/content.opf")


@pytest.mark.parametrize("change", ["none", "snapshot", "legacy", "pins"])
def test_pdf_resume_binds_terms_and_handoff(tmp_path, change, capsys):
    from book_maker.files import sha256_bytes
    from types import SimpleNamespace
    from book_maker.session_context import schedule_handoff, checkpoint_handoffs
    from book_maker.loader.plain_progress import PlainCheckpointRefused
    from pipeline_helpers import write_pdf

    class Model(DummyModel):
        restored = False

        def __init__(self, *args, handoff_path, **kwargs):
            self.path = handoff_path

        def translate(self, text):
            def save():
                self.path.write_text("mine")
                self.handoff_sha256 = sha256_bytes(b"mine")

            schedule_handoff(save)
            return super().translate(text)

        def restore_session_handoff(self, *, expected_sha256):
            assert expected_sha256 == sha256_bytes(b"mine")
            self.restored = True
            return True

    path = tmp_path / "sample.pdf"
    write_pdf(path, pages=["First"])

    def loader(resume, term):
        return PDFBookLoader(
            str(path),
            Model,
            "",
            resume,
            "en",
            context_mode="session",
            glossary=SimpleNamespace(to_lines=lambda: term),
        )

    with checkpoint_handoffs():
        first = loader(False, "A")
        first.make_bilingual_book()
    if change == "legacy":
        import json
        from pathlib import Path

        cache = Path(first.bin_path)
        state = json.loads(cache.read_bytes())
        del state["handoff_sha256"]
        cache.write_text(json.dumps(state))
    if change == "snapshot":
        (tmp_path / "sample_handoff.md").write_text("foreign")
    if change == "pins":
        with pytest.raises(PlainCheckpointRefused):
            loader(True, "B").make_bilingual_book()
    else:
        resumed = loader(True, "A")
        resumed.translate_model.translate = lambda _: pytest.fail("repaid")
        resumed.make_bilingual_book()
        assert resumed.translate_model.restored == (change == "none")
        assert ("starts fresh" in capsys.readouterr().out) == (
            change in ("snapshot", "legacy")
        )


def test_notice_for_a_textless_page(tmp_path, capsys):
    from pipeline_helpers import write_pdf

    path = tmp_path / "mixed.pdf"
    write_pdf(path, pages=["One", None, "Three"])
    PDFBookLoader(str(path), DummyModel, "", False, "en")
    assert "no text extracted on pages [2]" in capsys.readouterr().out


def test_exactly_ten_lines_make_one_sample_batch(tmp_path):
    from pipeline_helpers import write_pdf

    path = tmp_path / "sample.pdf"
    write_pdf(path, pages=[f"Line {n}" for n in range(20)])
    loader = PDFBookLoader(
        str(path), DummyModel, "", False, "en", is_test=True, test_num=10
    )
    assert len(list(loader._source_batches())) == 1


@pytest.mark.parametrize(
    "limit,paid,expected",
    [
        (None, 2, []),
        (None, 1, ["Third\nFourth"]),
        (2, 2, []),
        (2, 1, []),
        (3, 1, ["Third"]),
        (3, 2, []),
    ],
)
def test_released_pdf_resume(tmp_path, limit, paid, expected, capsys):
    import json
    from book_maker.files import sha256_file, sha256_text
    from book_maker.glossary import Glossary
    from book_maker.loader.plain_progress import PlainCheckpointRefused
    from pipeline_helpers import write_pdf

    path = tmp_path / "book.pdf"
    write_pdf(path, pages=["First\nSecond", "Third\nFourth"])
    # With batch size two, both sample limits and a full run in 1.3.4
    # recorded this partition at the same path, without a glossary field.
    original = ["First\nSecond", "Third\nFourth"]
    state = {
        "extraction": {
            "source_sha256": sha256_file(path),
            "language": "en",
            "prompt_sha256": sha256_text("{}"),
            "batch_size": 2,
            "partition_sha256": sha256_text(json.dumps(original)),
        },
        "translated_batches": {str(i): f"paid {i}" for i in range(paid)},
    }
    cache = tmp_path / ".book.pdf.temp.bin"
    cache.write_text(json.dumps(state))
    before = cache.read_bytes()
    calls = []

    def resume(term):
        loader = PDFBookLoader(
            str(path),
            DummyModel,
            "",
            True,
            "en",
            is_test=limit is not None,
            test_num=limit or 10,
            glossary=Glossary.parse(f"First -> {term}"),
        )
        loader.batch_size = 2
        loader.translate_model.translate = lambda text: calls.append(text) or "new"
        loader.make_bilingual_book()

    resume("One")
    assert calls == expected
    output = (tmp_path / "book_bilingual.txt").read_text()
    assert output.startswith("First\nSecond\npaid 0")
    if limit == 2:
        assert "Third" not in output and "paid 1" not in output
    elif expected:
        assert output.endswith(expected[0] + "\nnew")
    else:
        assert output.endswith("Third\nFourth\npaid 1")
    assert "cannot verify the original pinned terms" in capsys.readouterr().out
    if limit:
        assert cache.read_bytes() == before
    if expected:
        with pytest.raises(PlainCheckpointRefused):
            resume("Changed")
        assert calls == expected
