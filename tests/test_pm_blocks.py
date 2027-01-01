from pathlib import Path
import pytest
from test_md_loader import make_loader


@pytest.mark.parametrize("single", [True, False])
def test_markdown_block_separation(tmp_path, single):
    prose = ["First.", "Second.", "- one\n- two"]
    literal = ["| a | b |\n|---|---|\n| a | b |", "~~~\nline\nnext\n~~~"]
    path = tmp_path / "book.md"
    path.write_text("\n\n".join(prose + literal))
    loader = make_loader(path)
    loader.single_translate = single
    loader.make_bilingual_book()
    expected = []
    for block in prose:
        if not single:
            expected.append(block)
        expected.append(f"<T>{block}</T>")
    assert Path(loader._output_path()).read_text() == "\n\n".join(expected + literal)
