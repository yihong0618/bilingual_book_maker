import json
from pathlib import Path

import pytest

from book_maker.files import sha256_bytes

from book_maker.loader.md_loader import MarkdownBookLoader, MarkdownCheckpointRefused
from book_maker.translator.claude_batch import state_path_beside


class Model:
    def __init__(self, *args, **kwargs):
        self.calls = []
        self.handoff_path = kwargs["handoff_path"]
        self.session = kwargs["context_mode"] == "session" or None
        self.restored = False

    def translate(self, text):
        self.calls.append(text)
        if self.session:
            self.handoff_path.write_text("report")
            self.handoff_sha256 = sha256_bytes(b"report")
        return text

    def restore_session_handoff(self, *, expected_sha256):
        assert expected_sha256 == sha256_bytes(b"report")
        self.restored = True
        return True


def loader(tmp_path, **kwargs):
    book = tmp_path / "novel.md"
    if not book.exists():
        book.write_text("One.\n\nTwo.")
    options = dict(language="en", resume=False)
    obj = MarkdownBookLoader(str(book), Model, "", **(options | kwargs))
    obj.batch_size = 1
    return obj


@pytest.mark.parametrize(
    "change",
    [{"language": "ja"}, {"source_lang": "fr"}, {"prompt_config": {"user": "{text}"}}],
)
def test_settings(tmp_path, change):
    obj = loader(tmp_path)
    obj.make_bilingual_book()
    path = Path(obj.bin_path)
    before = path.read_bytes()
    with pytest.raises(MarkdownCheckpointRefused):
        loader(tmp_path, resume=True, **change).make_bilingual_book()
    assert path.read_bytes() == before


def test_preserves_epub(tmp_path):
    old = tmp_path / ".novel.temp.bin"
    old.write_bytes(b"epub")
    loader(tmp_path).make_bilingual_book()
    assert old.read_bytes() == b"epub"
    assert (tmp_path / ".novel.md.temp.bin").exists()


@pytest.mark.parametrize(
    "data",
    ["[", '["other"]', '{"format":"markdown-batches-v1","source":"old","results":[]}'],
)
def test_unverified(tmp_path, data):
    old = tmp_path / ".novel.temp.bin"
    old.write_text(data)
    with pytest.raises(MarkdownCheckpointRefused, match="novel.temp.bin"):
        loader(tmp_path, resume=True)
    assert old.read_text() == data


def test_blank(tmp_path):
    obj = loader(tmp_path)
    obj.translate_model.translate = lambda text: " "
    with pytest.raises(ValueError, match="blank"):
        obj.make_bilingual_book()
    path = Path(obj.bin_path)
    state = json.loads(path.read_bytes())
    assert state["results"] == [None, None]
    state["results"][0] = [""]
    path.write_text(json.dumps(state))
    with pytest.raises(MarkdownCheckpointRefused):
        loader(tmp_path, resume=True).make_bilingual_book()


@pytest.mark.parametrize(
    "receipt",
    [
        {"batches": [{"id": "job"}]},
        {"submitting": {"keys": ["id"]}},
        {"results": {"id": {}}},
        {},
    ],
)
def test_no_live_duplicate(tmp_path, receipt):
    obj = loader(tmp_path)
    state_path_beside(obj.bin_path).write_text(json.dumps(receipt))
    with pytest.raises(MarkdownCheckpointRefused, match="--batch-api"):
        obj.make_bilingual_book()
    assert not obj.translate_model.calls


def test_output_replacement(tmp_path, monkeypatch):
    obj = loader(tmp_path)
    path = Path(obj._output_path())
    path.write_text("good")
    real = obj.save_file

    def broken(out, lines):
        if str(out).endswith(".txt"):
            return real(out, lines)
        Path(out).write_text("partial")
        raise OSError("disk")

    monkeypatch.setattr(obj, "save_file", broken)
    with pytest.raises(OSError):
        obj.make_bilingual_book()
    assert path.read_text() == "good"


@pytest.mark.parametrize("changed", [True, False])
def test_session(tmp_path, changed, capsys):
    opts = dict(context_flag=True, context_mode="session")
    obj = loader(tmp_path, **opts)
    obj.make_bilingual_book()
    path = Path(obj.bin_path)
    state = json.loads(path.read_bytes())
    state["results"][-1] = None
    path.write_text(json.dumps(state))
    if changed:
        obj.translate_model.handoff_path.write_text("other")
    resumed = loader(tmp_path, resume=True, **opts)
    resumed.make_bilingual_book()
    assert len(resumed.translate_model.calls) == 1
    assert resumed.translate_model.restored is not changed
    if changed:
        assert "fresh" in capsys.readouterr().out


def test_leading_image(tmp_path):
    (tmp_path / "novel.md").write_text(
        "![label](a.png) This is prose.\n\n![](b.png){width=50%}"
    )
    obj = loader(tmp_path)
    obj.make_bilingual_book()
    assert len(obj.translate_model.calls) == 1
    assert "This is prose" in obj.translate_model.calls[0]


def test_markdown_session_never_replaces_epub_report(tmp_path):
    path = tmp_path / "novel_handoff.md"
    path.write_text("EPUB handoff")
    obj = loader(tmp_path, context_flag=True, context_mode="session")
    obj.make_bilingual_book()
    assert path.read_text() == "EPUB handoff"
    assert (tmp_path / "novel.md_handoff.md").read_text() == "report"
