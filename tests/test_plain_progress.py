import pytest

from make_book import main
from pipeline_helpers import FakeTranslator, register_fake_format, write_pdf


def write_source(book, text):
    if book.suffix == ".pdf":
        pytest.importorskip("fitz")
        write_pdf(book, pages=[text])
    elif book.suffix == ".srt":
        book.write_text(f"1\n00:00:01,000 --> 00:00:02,000\n{text}")
    else:
        book.write_text(text)


@pytest.mark.parametrize("suffix", ["srt", "pdf", "txt"])
@pytest.mark.parametrize(
    "changed", ["source", "group", "prompt", "language", "legacy", "broken"]
)
def test_unverified_progress_remains_untouched(
    tmp_path, monkeypatch, capsys, suffix, changed
):
    book = tmp_path / f"book.{suffix}"
    write_source(book, "A source line.")
    fmt = register_fake_format(monkeypatch)
    argv = ["--book_name", str(book), "--api_format", fmt]
    main(argv)
    state = tmp_path / f".book.{suffix}.temp.bin"
    assert state.is_file()
    if changed == "source":
        write_source(book, "A changed line.")
    if changed == "group":
        argv += ["--accumulated_num" if suffix == "srt" else "--batch_size", "2"]
    if changed == "prompt":
        argv += ["--prompt", "Only this: {text}"]
    if changed == "language":
        argv += ["--language", "de"]
    if changed == "legacy":
        state.unlink()
        state = tmp_path / ".book.temp.bin"
        state.write_bytes(b"old translation")
    if changed == "broken":
        state.write_text("[")
    before = state.read_bytes()
    capsys.readouterr()
    with pytest.raises(SystemExit) as stopped:
        main([*argv, "--resume"])
    assert stopped.value.code == 1
    assert not FakeTranslator.instances[-1].translated
    output = "".join(capsys.readouterr().out.split())
    from book_maker.loader.plain_progress import SHARED_PROGRESS, UNVERIFIED_PROGRESS

    message = SHARED_PROGRESS if changed == "legacy" else UNVERIFIED_PROGRESS
    assert "".join(message.format(path=state, book=book).split()) in output
    assert state.read_bytes() == before


@pytest.mark.parametrize("suffix", ["txt", "srt", "pdf"])
def test_another_endpoint_can_reuse_verified_text(tmp_path, monkeypatch, suffix):
    source = tmp_path / f"book.{suffix}"
    write_source(source, "A source line.")
    old = register_fake_format(monkeypatch, name="oldfake")
    new = register_fake_format(monkeypatch, name="newfake")
    argv = ["--book_name", str(source), "--api_format"]
    main([*argv, old])
    main([*argv, new, "--resume"])
    assert (
        FakeTranslator.instances[0].translated
        and not FakeTranslator.instances[-1].translated
    )
    assert (
        "译:"
        in (
            tmp_path
            / ("book_bilingual.srt" if suffix == "srt" else "book_bilingual.txt")
        ).read_text()
    )


def test_srt_and_txt_with_one_stem_keep_separate_progress(tmp_path, monkeypatch):
    fmt = register_fake_format(monkeypatch)
    for suffix in ["srt", "txt"]:
        source = tmp_path / f"book.{suffix}"
        write_source(source, f"=== from {suffix}")
        main(["--book_name", str(source), "--api_format", fmt])
    for suffix in ["srt", "txt"]:
        source = tmp_path / f"book.{suffix}"
        main(["--book_name", str(source), "--api_format", fmt, "--resume"])
        assert not FakeTranslator.instances[-1].translated
        assert (
            f"=== from {suffix}" in (tmp_path / f"book_bilingual.{suffix}").read_text()
        )


def test_failed_replace_preserves_last_complete_checkpoint(tmp_path, monkeypatch):
    from book_maker import files
    from book_maker.loader.plain_progress import write_progress

    path = tmp_path / "progress"
    write_progress(path, {"one": "old"})
    before = path.read_bytes()

    def no_space(candidate, destination):
        assert destination == path
        assert "new" in candidate.read_text()
        raise OSError("no space")

    monkeypatch.setattr(files.os, "replace", no_space)
    with pytest.raises(OSError, match="no space"):
        write_progress(path, {"two": "new"})
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("suffix", ["srt", "txt", "pdf"])
def test_resume_without_any_progress_starts_the_book(
    tmp_path, monkeypatch, capsys, suffix
):
    from book_maker.loader.plain_progress import NO_PROGRESS

    book = tmp_path / f"new.{suffix}"
    write_source(book, "A source line.")
    fmt = register_fake_format(monkeypatch)
    main(["--book_name", str(book), "--api_format", fmt, "--resume"])
    assert FakeTranslator.instances[-1].translated
    assert NO_PROGRESS.format(book=book) in capsys.readouterr().out


def test_resolved_prompt_change_refuses_the_saved_prefix(tmp_path, monkeypatch):
    class PromptAware(FakeTranslator):
        def __init__(self, *args, source_lang, **kwargs):
            super().__init__(*args, **kwargs)
            self.source_lang = source_lang

        def resolved_prompt_parts(self):
            return {"user": "Translate {text}", "system": "Source: " + self.source_lang}

    book = tmp_path / "book.txt"
    write_source(book, "Some prose.")
    fmt = register_fake_format(monkeypatch, cls=PromptAware)
    argv = [
        "--book_name",
        str(book),
        "--api_format",
        fmt,
        "--prompt",
        "Translate {text}",
    ]
    main(argv + ["--source_lang", "en"])
    path = tmp_path / ".book.txt.temp.bin"
    before = path.read_bytes()
    with pytest.raises(SystemExit) as refused:
        main(argv + ["--source_lang", "fr", "--resume"])
    assert refused.value.code == 1 and not PromptAware.instances[-1].translated
    assert path.read_bytes() == before


@pytest.mark.parametrize("suffix", ["srt", "pdf", "txt"])
def test_sample_preserves_full_resume(tmp_path, monkeypatch, suffix):
    source = tmp_path / f"book.{suffix}"
    timeline = "00:00:01,000 --> 00:00:02,000"
    if suffix == "srt":
        source.write_text("\n\n".join(f"{i}\n{timeline}\nText." for i in range(1, 5)))
    else:
        write_source(source, "First\nSecond\nThird\nFourth")
    fmt = register_fake_format(monkeypatch)
    args = ["--book_name", str(source), "--api_format", fmt]
    if suffix != "srt":
        args += ["--batch_size", "1"]
    main(args)
    path = tmp_path / f".book.{suffix}.temp.bin"
    saved = path.read_bytes()
    sample = [*args, "--test", "--test_num", "1"]
    main(sample)
    assert len(FakeTranslator.instances[-1].translated) == 1
    assert path.read_bytes() == saved
    main([*sample, "--resume"])
    main([*args, "--resume"])
    assert all(not model.translated for model in FakeTranslator.instances[-2:])


@pytest.mark.parametrize("suffix", ["txt", "pdf"])
def test_empty_reply_retried_and_bad_cache_refused(tmp_path, monkeypatch, suffix):
    import json
    from book_maker import request_retry

    monkeypatch.setattr(request_retry, "_sleep", lambda seconds: None)

    class EmptyFirst(FakeTranslator):
        def _answer(self, text):
            return " " if len(self.translated) == 1 else "Valid"

    source = tmp_path / f"book.{suffix}"
    write_source(source, "Source")
    args = [
        "--book_name",
        str(source),
        "--api_format",
        register_fake_format(monkeypatch, cls=EmptyFirst),
    ]
    main(args)
    assert "Valid" in (tmp_path / "book_bilingual.txt").read_text()
    path = tmp_path / f".book.{suffix}.temp.bin"
    state = json.loads(path.read_text())
    if suffix == "pdf":
        state["translated_batches"]["0"] = ""
    else:
        state["paragraph_batches"] = [" "]
    path.write_text(json.dumps(state))
    with pytest.raises(SystemExit):
        main([*args, "--resume"])


@pytest.mark.parametrize("suffix", ["txt", "srt", "pdf"])
def test_an_interrupted_repeat_of_the_same_sample_keeps_longer_progress(
    tmp_path, monkeypatch, suffix
):
    source = tmp_path / f"book.{suffix}"
    if suffix == "srt":
        source.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nFirst.\n\n2\n00:00:02,000 --> 00:00:03,000\nSecond."
        )
    else:
        write_source(source, "First\nSecond")
    args = [
        "--book_name",
        str(source),
        "--api_format",
        register_fake_format(monkeypatch),
        "--test",
        "--test_num",
        "2",
    ]
    if suffix != "srt":
        args += ["--batch_size", "1"]
    main(args)
    FakeTranslator.instances.clear()
    monkeypatch.setattr(FakeTranslator, "fail_after", 1)
    with pytest.raises(SystemExit):
        main(args)
    monkeypatch.setattr(FakeTranslator, "fail_after", None)
    main([*args, "--resume"])
    assert not FakeTranslator.instances[-1].translated


@pytest.mark.parametrize("suffix", ["txt", "srt", "pdf"])
def test_failed_text_publication_keeps_earlier_output(
    tmp_path, monkeypatch, capsys, suffix
):
    from pathlib import Path
    from book_maker.loader.base_loader import BaseBookLoader

    book = tmp_path / f"book.{suffix}"
    write_source(book, "A source line.")
    output = tmp_path / (
        "book_bilingual.srt" if suffix == "srt" else "book_bilingual.txt"
    )
    output.write_bytes(b"earlier book")
    save = BaseBookLoader.save_file

    def broken(self, path, content):
        monkeypatch.setattr(BaseBookLoader, "save_file", save)
        Path(path).write_bytes(b"partial")
        raise OSError("write failed")

    monkeypatch.setattr(BaseBookLoader, "save_file", broken)
    with pytest.raises((OSError, SystemExit)):
        main(
            [
                "--book_name",
                str(book),
                "--api_format",
                register_fake_format(monkeypatch),
            ]
        )
    assert output.read_bytes() == b"earlier book"
    assert "Bilingual book saved:" not in capsys.readouterr().out
    assert (tmp_path / f".book.{suffix}.temp.bin").exists()


def test_failed_pdf_epub_announces_only_the_written_fallback(
    tmp_path, monkeypatch, capsys
):
    from pathlib import Path
    from ebooklib import epub

    book = tmp_path / "book.pdf"
    write_source(book, "A source line.")
    output = tmp_path / "book_bilingual.epub"
    output.write_bytes(b"earlier book")

    def broken(path, book):
        Path(path).write_bytes(b"partial")
        return False

    monkeypatch.setattr(epub, "write_epub", broken)
    main(["--book_name", str(book), "--api_format", register_fake_format(monkeypatch)])
    log = capsys.readouterr().out
    assert "created epub:" not in log and "book_bilingual.epub" not in log
    fallback = tmp_path / "book_bilingual.txt"
    assert fallback.is_file() and f"Bilingual book saved: {fallback}" in log
    assert output.read_bytes() == b"earlier book"
