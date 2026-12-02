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
    assert state.name in output and "without--resume" in output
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
