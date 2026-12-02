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
