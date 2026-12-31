from pathlib import Path
import pickle
from zipfile import ZipFile

from bs4 import BeautifulSoup
import pytest

from book_maker import cli
from test_epub_loader_correctness import _make_loader, RecordingModel


def paragraphs(output):
    with ZipFile(output) as z:
        return [
            p.get_text()
            for p in BeautifulSoup(z.read("EPUB/a.xhtml"), "html.parser").find_all("p")
        ]


def test_repair_one_only(tmp_path, monkeypatch):
    first, output = _make_loader(
        tmp_path, monkeypatch, [("a.xhtml", ["First", "Second", "123", "Third"])]
    )
    first.make_bilingual_book()
    saved = Path(first.bin_path).read_bytes()
    for target in ("First", "Second"):
        loader, _ = _make_loader(tmp_path, monkeypatch, [])
        loader.retranslate = [str(output), "a.xhtml", target, ""]
        with pytest.raises(SystemExit) as stop:
            loader.make_bilingual_book()
        assert stop.value.code == 0
        assert loader.translate_model.calls == [target]
        assert paragraphs(output)[:7] == [
            "First",
            "<T>First</T>",
            "Second",
            "<T>Second</T>",
            "123",
            "Third",
            "<T>Third</T>",
        ]
        assert Path(first.bin_path).read_bytes() == saved


@pytest.mark.parametrize(
    "bounds", [("Second", "First"), ("First", "absent"), ("123", ""), ("missing", "")]
)
def test_refuse_unplaceable_repair(tmp_path, monkeypatch, bounds):
    first, output = _make_loader(
        tmp_path, monkeypatch, [("a.xhtml", ["First", "Second", "123", "Third"])]
    )
    first.make_bilingual_book()
    previous = output.read_bytes()
    loader, _ = _make_loader(tmp_path, monkeypatch, [])
    loader.retranslate = [str(output), "a.xhtml", *bounds]
    with pytest.raises(SystemExit) as stop:
        loader.make_bilingual_book()
    assert stop.value.code == 1
    assert not loader.translate_model.calls
    assert output.read_bytes() == previous


@pytest.mark.parametrize("workers", [1, 2])
def test_sentence_replay(tmp_path, monkeypatch, workers):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["First. Second.", "Third", "Last"]), ("b.xhtml", ["More"])],
        parallel_workers=workers,
    )
    loader.sentence_mode = True
    loader.block_size = 2
    loader.make_bilingual_book()
    assert ["First.", "Second."] in loader.translate_model.list_calls
    original = paragraphs(output)
    loader._save_temp_book()
    assert paragraphs(tmp_path / "book_bilingual_temp.epub") == original
    again, _ = _make_loader(
        tmp_path, monkeypatch, [], resume=True, parallel_workers=workers
    )
    again.sentence_mode = True
    again.make_bilingual_book()
    assert not again.translate_model.calls
    assert paragraphs(output) == original


def test_old_sentence_cache_kept(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path, monkeypatch, [("a.xhtml", ["First. Second.", "Third"])]
    )
    loader.make_bilingual_book()
    path = Path(loader.bin_path)
    cache = pickle.loads(path.read_bytes())
    cache.pop("sentence_mode", None)
    saved = pickle.dumps(cache)
    path.write_bytes(saved)
    again, _ = _make_loader(tmp_path, monkeypatch, [], resume=True)
    again.sentence_mode = True
    with pytest.raises(SystemExit, match="--resume"):
        again.make_bilingual_book()
    assert path.read_bytes() == saved and not again.translate_model.calls


@pytest.mark.parametrize(
    "workers,budget,sentence",
    [(1, 1, False), (1, 200, False), (2, 200, False), (2, 2, False), (1, 1, True)],
)
def test_exclusions_and_urls(tmp_path, monkeypatch, workers, budget, sentence):
    url = "https://example.org/very-long-link"
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [
            (
                "a.xhtml",
                [
                    "<code>https://secret/</code>Visible",
                    "<code><span>secret</span></code>",
                    "One. Two <code>secret</code>here.",
                    url + " Next",
                    "Visit " + url + " here",
                ],
            ),
            ("b.xhtml", ["End"]),
        ],
        parallel_workers=workers,
    )
    loader.accumulated_num = budget
    loader.sentence_mode = sentence
    loader.translate_tags = "p,span"
    loader.make_bilingual_book()
    calls = loader.translate_model.calls
    assert all("secret" not in t for t in calls)
    assert "Visible" in calls and url + " Next" in calls
    assert "<T>Visit " + url + " here</T>" in paragraphs(output)


def test_tag_budget_resume_refused(tmp_path, monkeypatch):
    loader, _ = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Test"])])
    loader.make_bilingual_book()
    again, _ = _make_loader(tmp_path, monkeypatch, [], resume=True)
    again.accumulated_num = 50
    with pytest.raises(SystemExit, match="--accumulated_num"):
        again.make_bilingual_book()
    assert not again.translate_model.calls


@pytest.mark.parametrize("plan", [False, True])
def test_workers_save_completed_prefix(tmp_path, monkeypatch, plan):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["Alpha"]), ("b.xhtml", ["Beta"])],
        parallel_workers=2,
    )
    for i in range(2):
        if i:
            loader, _ = _make_loader(
                tmp_path, monkeypatch, [], parallel_workers=2, resume=True
            )
        if plan:
            loader.plan_mode = True
            loader.plan_classify = "all"
            loader.translate_tags = "auto"
            loader.accumulated_num = 100
        loader.make_bilingual_book()
        assert Path(loader.bin_path).exists()
    assert not loader.translate_model.calls


class Fixed:
    def __init__(self, *args, **kwargs):
        pass

    def translate(self, text):
        return "translated " + text


def test_workers_without_context(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["Alpha"]), ("b.xhtml", ["Beta"])],
        parallel_workers=2,
        model=Fixed,
    )
    loader.make_bilingual_book()
    assert "translated Alpha" in paragraphs(output)


def test_no_jobs(tmp_path, monkeypatch):
    loader, output = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["123"])])
    output.write_bytes(b"previous")
    with pytest.raises(SystemExit) as stop:
        loader.make_bilingual_book()
    assert stop.value.code
    assert output.read_bytes() == b"previous"


@pytest.mark.parametrize("answer", ["empty", "exception", "interrupt"])
def test_no_result_keeps_progress(tmp_path, monkeypatch, answer, capsys):
    class Failed(RecordingModel):
        def translate(self, text):
            if answer == "empty":
                return "  "
            if answer == "interrupt":
                raise KeyboardInterrupt
            raise RuntimeError("offline")

    loader, output = _make_loader(
        tmp_path, monkeypatch, [("a.xhtml", ["Alpha"])], model=Failed
    )
    Path(loader.bin_path).write_bytes(b"prior")
    with pytest.raises(SystemExit):
        loader.make_bilingual_book()
    assert not output.exists()
    assert Path(loader.bin_path).read_bytes() == b"prior"
    assert "No new EPUB progress" in capsys.readouterr().out


def test_checkpoint_data_only(tmp_path, monkeypatch):
    loader, _ = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Alpha"])])
    path = Path(loader.bin_path)
    path.write_bytes(
        pickle.dumps(
            {
                "version": 3,
                "order": "document",
                "translations": [],
                "job_ids": [],
                "other": Path,
            }
        )
    )
    with pytest.raises(ValueError, match="global"):
        _make_loader(tmp_path, monkeypatch, [], resume=True)


def test_damaged_cache_cli(tmp_path, monkeypatch):
    loader, _ = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Alpha"])])
    Path(loader.bin_path).write_bytes(b"broken")
    with pytest.raises(SystemExit, match="book.temp.bin"):
        cli.main(
            ["--book_name", loader.epub_name, "--api_format", "google", "--resume"]
        )


def test_cli_repair_resume_has_own_identity(tmp_path, monkeypatch):
    from book_maker.translator.google_translator import Google

    monkeypatch.chdir(tmp_path)
    first, output = _make_loader(
        tmp_path, monkeypatch, [("a.xhtml", ["First", "Second", "Third"])]
    )
    first.make_bilingual_book()
    full = Path(first.bin_path).read_bytes()
    original = output.read_bytes()
    calls = []

    def answer(self, text):
        calls.append(text)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return "patched " + text

    monkeypatch.setattr(Google, "translate", answer)
    args = [
        "--book_name",
        first.epub_name,
        "--api_format",
        "google",
        "--translate-tags",
        "p",
        "--retranslate",
        str(output),
        "a.xhtml",
        "Second",
        "Third",
    ]
    with pytest.raises(SystemExit) as stopped:
        cli.main(args)
    assert stopped.value.code == 130
    assert output.read_bytes() == original
    assert Path(first.bin_path).read_bytes() == full
    with pytest.raises(SystemExit) as success:
        cli.main(args + ["--resume"])
    assert success.value.code == 0
    assert calls == ["Second", "Third", "Third"]
    assert paragraphs(output)[2:6] == [
        "Second",
        "patched Second",
        "Third",
        "patched Third",
    ]
    assert Path(first.bin_path).read_bytes() == full


def test_smoke_counts_groups_not_requests(tmp_path, monkeypatch, capsys):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["Alpha", "Beta"]), ("b.xhtml", ["Gamma", "Delta"])],
        is_test=True,
        parallel_workers=2,
    )
    loader.block_size = 2
    loader.make_bilingual_book()
    assert "2 planned group(s)" in " ".join(capsys.readouterr().out.split())
    assert len(loader.translate_model.list_calls) == 2


def test_old_tag_cache_resumes_without_payment(tmp_path, monkeypatch):
    loader, _ = _make_loader(tmp_path, monkeypatch, [("a.xhtml", ["Original"])])
    loader.make_bilingual_book()
    path = Path(loader.bin_path)
    state = pickle.loads(path.read_bytes())
    state.pop("sentence_mode", None)
    path.write_bytes(pickle.dumps(state))
    again, output = _make_loader(tmp_path, monkeypatch, [], resume=True)
    again.make_bilingual_book()
    assert not again.translate_model.calls
    assert "<T>Original</T>" in paragraphs(output)


@pytest.mark.parametrize("plan", [False, True])
def test_session_report_follows_checkpoint(tmp_path, monkeypatch, plan):
    from book_maker.files import sha256_file
    from book_maker.session_context import checkpoint_handoffs, schedule_handoff
    from test_session_mode_translator import _translator

    path = tmp_path / "book_handoff.md"

    def run(resume):
        loader, _ = _make_loader(
            tmp_path, monkeypatch, [("a.xhtml", ["A paragraph."])], resume=resume
        )
        if plan:
            loader.plan_mode = True
            loader.plan_classify = "all"
            loader.translate_tags = "auto"
        loader.context_mode = "session"
        model = loader.translate_model = _translator(handoff_path=path)

        def translate(text):
            from book_maker.session_context import HandoffReport

            assert not resume, "already translated"
            schedule_handoff(
                lambda: model._write_session_handoff(
                    HandoffReport(1, "Original report.")
                )
            )
            return "Translated."

        model.translate = translate
        with checkpoint_handoffs():
            loader.make_bilingual_book()
        return loader

    first = run(False)
    cache = Path(first.bin_path)
    saved = pickle.loads(cache.read_bytes())
    assert saved["handoff_sha256"] == sha256_file(path)
    assert run(True).translate_model.session.messages()
    old = path.read_bytes()
    path.write_bytes(old.replace(b"Original report.", b"Foreign report."))
    assert not run(True).translate_model.session.messages()
    path.write_bytes(old)
    del saved["handoff_sha256"]
    cache.write_bytes(pickle.dumps(saved))
    assert not run(True).translate_model.session.messages()


def test_incompatible_resume_displays_literal_path(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "[bold]books"
    folder.mkdir()
    loader, _ = _make_loader(folder, monkeypatch, [("a.xhtml", ["First"])])
    loader.make_bilingual_book()
    resumed, _ = _make_loader(folder, monkeypatch, [], resume=True)
    resumed.language = "French"
    capsys.readouterr()
    with pytest.raises(SystemExit):
        resumed.make_bilingual_book()
    message = capsys.readouterr().out
    assert f"The resume cache {loader.bin_path} was written" in message
    assert "--glossary" in message
    assert not resumed.translate_model.calls
