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


def test_multiline_code(tmp_path):
    text = "A `literal\n![](missing.png)` example."
    assert _relocate_assets(text, tmp_path, Bundle(tmp_path / "bundle")) == (text, [])


def test_nested_reference_stays_whole_when_translating():
    image = "![[alt]](<assets/a (2).png>)"
    text = image + " prose."
    protected, refs = ReadingEditionMarkdownLoader._protect_inline_markdown(text)
    assert list(refs.values()) == [image]
    assert protected.endswith(" prose.")
    assert ReadingEditionMarkdownLoader._translation_text(text, text) == "prose."


def test_local_link_is_not_silently_broken(tmp_path):
    from book_maker.pipeline.preflight import inspect
    from pipeline_helpers import pandoc_or_skip

    (tmp_path / "notes.html").write_text("note")
    report = inspect("[notes](notes.html#part)", root=tmp_path, pandoc=pandoc_or_skip())
    assert any("notes.html#part" in problem.kind for problem in report.problems)


def test_outside_reference_is_not_reactivated(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    escaped, _ = _relocate_assets(
        "![[alt]](../unrelated.bin)", source, Bundle(tmp_path / "bundle")
    )
    protected, refs = ReadingEditionMarkdownLoader._protect_inline_markdown(escaped)
    assert list(refs.values()) == [escaped]
    assert "alt" not in protected
