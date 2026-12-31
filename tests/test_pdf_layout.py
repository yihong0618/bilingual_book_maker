from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from book_maker.loader.pdf_loader import create_bilingual_pdf

# `--pdf_layout` is an opt-in output format and reportlab is declared in no
# requirements file, so `create_bilingual_pdf` reports the missing import and
# returns False rather than breaking a translation run. Asserting that return
# value without the dependency turns "optional extra absent" into a failing
# test on every clean checkout — the same importorskip guard test_pdf_cli.py
# uses for fitz.
pytest.importorskip("reportlab")


def _run_check(tmp_dir):
    pairs = [
        ("Hello world\nThis is the original.", "你好，世界\n这是译文。"),
        (
            "A longer English line that should wrap inside the PDF column.",
            "一行较长的中文译文，应当在 PDF 栏内自动换行。",
        ),
    ]
    tmp_dir = Path(tmp_dir)
    for layout in ("top-bottom", "side-by-side"):
        out_path = tmp_dir / f"{layout}.pdf"
        assert create_bilingual_pdf(pairs, out_path, "PDF layout test", layout)
        assert out_path.exists()
        assert out_path.stat().st_size > 0


def test_pdf_layouts(tmp_path):
    _run_check(tmp_path)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp_dir:
        _run_check(tmp_dir)


def test_layout_write_failure_keeps_previous_pdf(tmp_path, monkeypatch):
    from reportlab.pdfgen.canvas import Canvas

    output = tmp_path / "book_bilingual_top-bottom.pdf"
    output.write_bytes(b"earlier PDF")

    def interrupted(canvas):
        Path(canvas._filename).write_bytes(b"partial")
        raise OSError("write failed")

    monkeypatch.setattr(Canvas, "save", interrupted)
    with pytest.raises(OSError, match="write failed"):
        create_bilingual_pdf([("hello", "hola")], output, "Book")
    assert output.read_bytes() == b"earlier PDF"
