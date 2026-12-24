import json
import re

import pytest

from book_maker.loader.txt_loader import TXTBookLoader


class EchoModel:
    instances = []

    def __init__(
        self,
        key,
        language,
        api_base=None,
        temperature=1.0,
        source_lang="auto",
        **kwargs,
    ):
        self.calls = []
        EchoModel.instances.append(self)

    def translate(self, text):
        self.calls.append(text)
        return f"<T>{text}</T>"


class InterruptingModel(EchoModel):
    def translate(self, text):
        self.calls.append(text)
        if len(self.calls) > 1:
            raise KeyboardInterrupt
        return f"<T>{text}</T>"


def make_loader(path, model=EchoModel, *, resume=False, is_test=False, test_num=5):
    return TXTBookLoader(
        str(path),
        model,
        key="",
        resume=resume,
        language="en",
        is_test=is_test,
        test_num=test_num,
    )


def test_txt_resume_uses_saved_batches_without_duplication(tmp_path):
    book = tmp_path / "book.txt"
    book.write_text("one\ntwo\nthree\n", encoding="utf-8")

    loader = make_loader(book, InterruptingModel)
    loader.batch_size = 1
    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()
    assert exc.value.code == 130

    resumed = make_loader(book, EchoModel, resume=True)
    resumed.batch_size = 1
    resumed.make_bilingual_book()

    content = (tmp_path / "book_bilingual.txt").read_text(encoding="utf-8")
    assert content.count("<T>one</T>") == 1
    assert content.count("<T>two</T>") == 1
    assert content.count("<T>three</T>") == 1
    assert EchoModel.instances[-1].calls == ["two", "three"]


def test_txt_test_num_limits_translated_lines(tmp_path):
    book = tmp_path / "book.txt"
    book.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")

    loader = make_loader(book, is_test=True, test_num=2)
    loader.batch_size = 10
    loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.txt").read_text(encoding="utf-8")
    assert "one" in content
    assert "two" in content
    assert "three" not in content
    assert "four" not in content
    assert EchoModel.instances[-1].calls == ["one\ntwo"]


def test_txt_resume_state_preserves_multiline_translations(tmp_path):
    book = tmp_path / "book.txt"
    book.write_text("one\ntwo\n", encoding="utf-8")

    loader = make_loader(book)
    loader.make_bilingual_book()
    state = json.loads((tmp_path / ".book.txt.temp.bin").read_text(encoding="utf-8"))
    assert state["paragraph_batches"] == ["<T>one\ntwo</T>"]

    resumed = make_loader(book, EchoModel, resume=True)
    resumed.make_bilingual_book()
    assert resumed.p_to_save == state["paragraph_batches"]
    assert not resumed.translate_model.calls


@pytest.mark.parametrize("single", [False, True])
def test_only_wholly_special_groups_are_copied(tmp_path, monkeypatch, single):
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    book = tmp_path / "book.txt"
    book.write_text(" 7 \n\nOne\nTwo\n10\n12\n   \nThree")
    fmt = register_fake_format(monkeypatch)
    argv = ["--book_name", str(book), "--api_format", fmt, "--batch_size", "2"]
    main([*argv, "--single_translate"] if single else argv)
    assert FakeTranslator.instances[-1].translated == ["One\nTwo", "   \nThree"]
    expected = (
        " 7 \n\n"
        + ("" if single else "One\nTwo\n")
        + "译:One\nTwo\n10\n12\n"
        + ("" if single else "   \nThree\n")
        + "译:Three"
    )
    assert (tmp_path / "book_bilingual.txt").read_text() == expected


@pytest.mark.parametrize("size", ["0", "-1", "1.5"])
def test_invalid_batch_size_stops_at_parse_time(size, capsys):
    from book_maker.cli import parse_args

    with pytest.raises(SystemExit) as stopped:
        parse_args(["--book_name", "book.txt", "--batch_size", size])
    assert stopped.value.code == 2
    assert "use a positive whole number" in capsys.readouterr().err


@pytest.mark.parametrize("size,count", [(10, 315), (20, 158)])
def test_line_groups_keep_the_sample_books_request_count(
    tmp_path, monkeypatch, size, count
):
    from pathlib import Path
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    book = tmp_path / "book.txt"
    book.write_bytes(
        (
            Path(__file__).resolve().parents[1] / "test_books/the_little_prince.txt"
        ).read_bytes()
    )
    fmt = register_fake_format(monkeypatch)
    main(["--book_name", str(book), "--api_format", fmt, "--batch_size", str(size)])
    assert len(FakeTranslator.instances[-1].translated) == count


def test_progress_bar_counts_batches_across_an_interrupted_run(tmp_path, capsys):
    book = tmp_path / "book.txt"
    # The number-only line is copied, so it is no part of the total.
    book.write_text("one\n7\ntwo\nthree\n", encoding="utf-8")

    def progress(model, resume=False, quiet=False):
        loader = make_loader(book, model, resume=resume)
        loader.batch_size = 1
        loader.quiet = quiet
        try:
            loader.make_bilingual_book()
        except SystemExit:
            pass
        return re.findall(r"\d/\d", capsys.readouterr().err)

    stopped = progress(InterruptingModel)
    assert (stopped[0], stopped[-1]) == ("0/3", "1/3")
    resumed = progress(EchoModel, resume=True)
    assert (resumed[0], resumed[-1]) == ("1/3", "3/3")
    assert progress(EchoModel, quiet=True) == []
