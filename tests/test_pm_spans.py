import pytest

from book_maker.pipeline.bundle import Bundle
from book_maker.pipeline.importer import _relocate_assets
from book_maker.pipeline.reading_edition import ReadingEditionMarkdownLoader
from book_maker.zh_punctuation import full_width


@pytest.mark.parametrize(
    "source",
    [
        "~~~\n![](absent.png)\n~~~",
        "See `![](absent.png)` here.",
        "See ``a ` ![](absent.png)`` here.",
    ],
)
def test_literal_image(tmp_path, source):
    result, copied = _relocate_assets(source, tmp_path, Bundle(tmp_path / "bundle"))
    assert result == source and not copied


@pytest.mark.parametrize("name", ["two words.png", "one(2).png", "notes.html#part"])
def test_target(tmp_path, name):
    (tmp_path / name.split("#")[0]).write_bytes(b"image")
    source = f"![[alt]]({name})"
    result, copied = _relocate_assets(source, tmp_path, Bundle(tmp_path / "bundle"))
    assert copied and f"assets/{name}" in result


def test_code():
    source = "Use `a  b [^1]` here."
    assert ReadingEditionMarkdownLoader._translation_text(source, source) == source


def test_quote_list():
    source = "- > ~~~\n  > 中文,代碼\n  > ~~~"
    assert full_width(source + "\n\n中文,後文").text == source + "\n\n中文，後文"


@pytest.mark.parametrize("mark", ["”", "…", "—"])
def test_url(mark):
    text = "https://example.org" + mark + "中文,後文"
    assert full_width(text).text == text.replace(",", "，")
