import os
import pickle
import threading
import zipfile
from pathlib import Path

import pytest
from ebooklib import ITEM_DOCUMENT, epub

from book_maker.loader.epub_loader import EPUBBookLoader
from book_maker.request_retry import RequestRefused


class RecordingModel:
    instances = []

    def __init__(
        self,
        key,
        language,
        api_base=None,
        context_flag=False,
        context_paragraph_limit=0,
        temperature=1.0,
        source_lang="auto",
        **kwargs,
    ):
        self.calls = []
        self.list_calls = []
        self.contexts_at_call = []
        self.context_flag = context_flag
        self.context_paragraph_limit = context_paragraph_limit or 3
        self.context_list = []
        self.context_translated_list = []
        type(self).instances.append(self)

    def translate(self, text):
        self.calls.append(text)
        self.contexts_at_call.append(list(self.context_list))
        translated = f"<T>{text}</T>"
        if self.context_flag:
            self.context_list.append(text)
            self.context_translated_list.append(translated)
            self.context_list = self.context_list[-self.context_paragraph_limit :]
            self.context_translated_list = self.context_translated_list[
                -self.context_paragraph_limit :
            ]
        return translated

    def translate_list(self, texts):
        plain_texts = [str(text) for text in texts]
        self.list_calls.append(plain_texts)
        return [self.translate(text) for text in plain_texts]


class InterruptingModel(RecordingModel):
    def translate(self, text):
        if self.calls:
            raise KeyboardInterrupt
        return super().translate(text)


class OrderedCompletionModel(RecordingModel):
    """Make chapter B finish before chapter A after A obtained index zero."""

    a_started = threading.Event()
    b_finished = threading.Event()

    def translate(self, text):
        self.calls.append(text)
        if text == "chapter A":
            type(self).a_started.set()
            assert type(self).b_finished.wait(timeout=2)
        elif text == "chapter B":
            assert type(self).a_started.wait(timeout=2)
            type(self).b_finished.set()
        return f"<T>{text}</T>"


class ParallelInterruptingModel(RecordingModel):
    first_finished = threading.Event()

    def translate(self, text):
        if text == "chapter A":
            result = super().translate(text)
            type(self).first_finished.set()
            return result
        assert type(self).first_finished.wait(timeout=2)
        raise KeyboardInterrupt


class FailingModel(RecordingModel):
    def translate(self, text):
        raise RuntimeError(f"cannot translate {text}")


def _write_epub(path, chapters):
    book = epub.EpubBook()
    book.set_identifier("correctness-baseline")
    book.set_title("Correctness baseline")
    book.set_language("en")

    items = []
    for index, (file_name, paragraphs) in enumerate(chapters):
        item = epub.EpubHtml(
            title=f"Chapter {index + 1}", file_name=file_name, lang="en"
        )
        body = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
        item.content = f"<html><body>{body}</body></html>"
        book.add_item(item)
        items.append(item)

    book.toc = tuple(items)
    book.spine = items
    epub.write_epub(str(path), book)


def _replace_epub_member(path, member_name, content):
    """Replace one archive member without leaving a duplicate ZIP entry."""
    replacement = path.with_suffix(".replacement.epub")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(replacement, "w") as target:
        for info in source.infolist():
            target.writestr(
                info,
                (
                    content.encode("utf-8")
                    if info.filename == member_name
                    else source.read(info.filename)
                ),
            )
    replacement.replace(path)


def _write_epub_with_custom_nav(path):
    book = epub.EpubBook()
    book.set_identifier("nav-correctness-baseline")
    book.set_title("Navigation correctness baseline")
    book.set_language("en")

    chapter = epub.EpubHtml(
        uid="chapter", title="Chapter one", file_name="chapter.xhtml", lang="en"
    )
    chapter.content = "<html><body><p>Chapter body</p></body></html>"
    nav = epub.EpubNav(uid="nav", file_name="toc.xhtml")
    book.add_item(chapter)
    book.add_item(nav)
    book.toc = (epub.Link("chapter.xhtml", "Chapter one", "chapter-link"),)
    book.spine = [nav, chapter]
    epub.write_epub(str(path), book)

    custom_nav = """<?xml version="1.0" encoding="utf-8"?>
    <html xmlns="http://www.w3.org/1999/xhtml"
          xmlns:epub="http://www.idpf.org/2007/ops" lang="en">
      <head><title>Source navigation title</title></head>
      <body data-source-marker="preserve-me">
        <h1>Source navigation heading</h1>
        <nav epub:type="toc" id="toc" role="doc-toc">
          <h2>Source table of contents</h2>
          <ol><li><a href="chapter.xhtml">Chapter one</a></li></ol>
        </nav>
      </body>
    </html>"""
    _replace_epub_member(path, "EPUB/toc.xhtml", custom_nav)


def _make_loader(
    tmp_path,
    monkeypatch,
    chapters,
    model=RecordingModel,
    *,
    resume=False,
    parallel_workers=1,
    context_flag=False,
    is_test=False,
    test_num=5,
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "book.epub"
    if not source.exists():
        _write_epub(source, chapters)

    loader = EPUBBookLoader(
        str(source),
        model,
        key="",
        resume=resume,
        language="zh-hans",
        context_flag=context_flag,
        context_paragraph_limit=3,
        parallel_workers=parallel_workers,
        is_test=is_test,
        test_num=test_num,
    )
    return loader, source.with_name("book_bilingual.epub")


def _document_texts(path):
    book = epub.read_epub(str(path))
    return {
        item.file_name: item.get_body_content().decode("utf-8")
        for item in book.get_items_of_type(ITEM_DOCUMENT)
    }


def test_plan_mode_preserves_translated_imported_nav_and_manifest(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "book.epub"
    _write_epub_with_custom_nav(source)
    loader = EPUBBookLoader(
        str(source),
        RecordingModel,
        key="",
        resume=False,
        language="zh-hans",
    )
    loader.plan_mode = True
    loader.plan_classify = "all"
    loader.translate_tags = "auto"
    loader.quiet = True

    loader.make_bilingual_book()

    output = tmp_path / "book_bilingual.epub"
    with zipfile.ZipFile(output) as archive:
        nav = archive.read("EPUB/toc.xhtml").decode("utf-8")
        opf = archive.read("EPUB/content.opf").decode("utf-8")
    assert 'data-source-marker="preserve-me"' in nav
    assert 'id="toc"' in nav
    assert 'id="id"' not in nav
    assert "Source navigation heading" in nav
    assert "&lt;T&gt;Source navigation heading&lt;/T&gt;" in nav
    nav_manifest = next(line for line in opf.splitlines() if 'href="toc.xhtml"' in line)
    assert 'properties="nav"' in nav_manifest


def test_spine_comment_survives_the_rebuild_instead_of_crashing_it(
    tmp_path, monkeypatch
):
    """An XML comment inside <spine> must not become an itemref.

    ebooklib's _load_spine turns every child of <spine> into an
    (idref, linear) tuple, comments included — they come back as
    (None, None), and writing that book dies inside lxml with "Argument
    must be bytes or unicode, got 'NoneType'".
    vertically-scrollable-manga.epub keeps a commented-out
    page-progression-direction exactly there.
    """
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "book.epub"
    _write_epub(source, [("chapter.xhtml", ["Chapter body"])])
    with zipfile.ZipFile(source) as archive:
        opf = archive.read("EPUB/content.opf").decode("utf-8")
    assert "<spine" in opf
    head, _, tail = opf.partition("<spine")
    tag, _, rest = tail.partition(">")
    _replace_epub_member(
        source,
        "EPUB/content.opf",
        f'{head}<spine{tag}><!-- page-progression-direction="rtl" -->{rest}',
    )

    loader = EPUBBookLoader(
        str(source),
        RecordingModel,
        key="",
        resume=False,
        language="zh-hans",
    )
    # Pin the trigger: if ebooklib stops parsing the comment into the spine,
    # this fails and the filter below is dead code to remove.
    assert (None, None) in loader.origin_book.spine

    rebuilt = loader._make_new_book(loader.origin_book)
    assert (None, None) not in rebuilt.spine
    # Every real entry survives. Compared over the tuples only, because a
    # spine entry may also arrive as an item object rather than an idref.
    assert [entry for entry in rebuilt.spine if isinstance(entry, tuple)] == [
        entry for entry in loader.origin_book.spine if entry[0]
    ]
    assert all(
        entry[0] if isinstance(entry, tuple) else entry for entry in rebuilt.spine
    )

    epub.write_epub(str(tmp_path / "rebuilt.epub"), rebuilt)


def test_empty_nav_is_generated_with_rebuilt_book_title(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "book.epub"
    _write_epub(source, [("chapter.xhtml", ["Chapter body"])])
    loader = EPUBBookLoader(
        str(source),
        RecordingModel,
        key="",
        resume=False,
        language="zh-hans",
    )
    rebuilt = loader._make_new_book(loader.origin_book)
    rebuilt.add_item(epub.EpubNav(uid="nav", file_name="generated-nav.xhtml"))

    output = tmp_path / "generated.epub"
    epub.write_epub(str(output), rebuilt)

    with zipfile.ZipFile(output) as archive:
        nav = archive.read("EPUB/generated-nav.xhtml").decode("utf-8")
    assert rebuilt.title == "Correctness baseline"
    # the rebuilt book's language is the language it was made to be read in
    assert rebuilt.language == "zh-hans"
    assert "<h2>Correctness baseline</h2>" in nav


def test_epub_sequential_bilingual_output_preserves_source(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path, monkeypatch, [("one.xhtml", ["one", "two"])]
    )

    loader.make_bilingual_book()

    content = _document_texts(output)["one.xhtml"]
    assert content.index("one") < content.index("&lt;T&gt;one&lt;/T&gt;")
    assert content.index("two") < content.index("&lt;T&gt;two&lt;/T&gt;")


def test_epub_sequential_single_translate_removes_source(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path, monkeypatch, [("one.xhtml", ["source only"])]
    )
    loader.single_translate = True

    loader.make_bilingual_book()

    content = _document_texts(output)["one.xhtml"]
    assert content.count("<p>") == 1
    assert "&lt;T&gt;source only&lt;/T&gt;" in content


def test_epub_sequential_honors_excluded_files(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("keep.xhtml", ["translate me"]), ("skip.xhtml", ["do not translate"])],
    )
    loader.exclude_filelist = "skip.xhtml"

    loader.make_bilingual_book()

    assert loader.translate_model.calls == ["translate me"]
    documents = _document_texts(output)
    assert "&lt;T&gt;translate me&lt;/T&gt;" in documents["keep.xhtml"]
    assert "&lt;T&gt;do not translate&lt;/T&gt;" not in documents["skip.xhtml"]


def test_epub_sequential_honors_only_filelist(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("keep.xhtml", ["translate me"]), ("skip.xhtml", ["do not translate"])],
    )
    loader.only_filelist = "keep.xhtml"

    loader.make_bilingual_book()

    assert loader.translate_model.calls == ["translate me"]
    # --only_filelist narrows the *work*, not the book. Dropping the other
    # documents leaves the copied spine, the nav and the NCX pointing at
    # files the package no longer contains (epubcheck RSC-007).
    documents = _document_texts(output)
    assert set(documents) >= {"keep.xhtml", "skip.xhtml"}
    assert "do not translate" in documents["skip.xhtml"]
    assert "&lt;T&gt;do not translate&lt;/T&gt;" not in documents["skip.xhtml"]


def test_epub_parallel_only_filelist_keeps_the_untranslated_documents(
    tmp_path, monkeypatch
):
    # same invariant on the parallel path, which assembles the output book
    # from a different list
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [
            ("keep.xhtml", ["translate me"]),
            ("skip.xhtml", ["do not translate"]),
            ("also.xhtml", ["nor this"]),
        ],
        parallel_workers=4,
    )
    loader.only_filelist = "keep.xhtml"

    loader.make_bilingual_book()

    assert loader.translate_model.calls == ["translate me"]
    documents = _document_texts(output)
    assert set(documents) >= {"keep.xhtml", "skip.xhtml", "also.xhtml"}
    assert "nor this" in documents["also.xhtml"]


def test_epub_sequential_test_num_limits_requests(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["one", "two", "three"])],
        is_test=True,
        test_num=2,
    )

    loader.make_bilingual_book()

    assert loader.translate_model.calls == ["one", "two"]


def test_epub_sequential_context_follows_document_order(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["one", "two", "three"])],
        context_flag=True,
    )

    loader.make_bilingual_book()

    assert loader.translate_model.contexts_at_call == [[], ["one"], ["one", "two"]]


def test_epub_translation_plan_has_stable_document_order_ids(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["one", "two"]), ("b.xhtml", ["three"])],
    )
    document_items = list(loader.origin_book.get_items_of_type(ITEM_DOCUMENT))

    first = loader._build_translation_plan(document_items, ["p"])
    second = loader._build_translation_plan(document_items, ["p"])
    first_jobs = [job for chapter in first for job in chapter.jobs]
    second_jobs = [job for chapter in second for job in chapter.jobs]

    assert [job.global_index for job in first_jobs] == [0, 1, 2]
    assert [job.document_index for job in first_jobs] == [0, 0, 1]
    assert [job.node_index for job in first_jobs] == [0, 1, 0]
    assert [job.context_group for job in first_jobs] == [
        "a.xhtml",
        "a.xhtml",
        "b.xhtml",
    ]
    assert [job.job_id for job in first_jobs] == [job.job_id for job in second_jobs]
    assert len({job.job_id for job in first_jobs}) == 3


def test_epub_translation_plan_assigns_stable_batch_indexes(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["one", "two", "three", "four", "five"])],
    )
    loader.block_size = 2
    document_items = list(loader.origin_book.get_items_of_type(ITEM_DOCUMENT))

    [chapter] = loader._build_translation_plan(document_items, ["p"])

    assert [job.batch_index for job in chapter.jobs] == [0, 0, 1, 1, 2]


def test_epub_sequential_accumulated_num_batches_in_document_order(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("book_maker.loader.epub_loader.num_tokens_from_text", len)
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["one", "two", "three"])],
    )
    loader.accumulated_num = 100

    loader.make_bilingual_book()

    assert loader.translate_model.list_calls == [["one", "two", "three"]]
    content = _document_texts(output)["one.xhtml"]
    for text in ("one", "two", "three"):
        assert content.count(f"&lt;T&gt;{text}&lt;/T&gt;") == 1


def test_epub_sequential_sentence_mode_preserves_sentence_order(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["First sentence. Second sentence."])],
    )
    loader.sentence_mode = True

    loader.make_bilingual_book()

    assert loader.translate_model.list_calls == [
        ["First sentence.", "Second sentence."]
    ]
    content = _document_texts(output)["one.xhtml"]
    assert content.index("First sentence.") < content.index("Second sentence.")
    assert content.index("&lt;T&gt;First sentence.&lt;/T&gt;") < content.index(
        "&lt;T&gt;Second sentence.&lt;/T&gt;"
    )


def test_epub_sequential_interrupt_and_resume_uses_completed_prefix(
    tmp_path, monkeypatch
):
    chapters = [("one.xhtml", ["one", "two", "three"])]
    loader, _ = _make_loader(tmp_path, monkeypatch, chapters, model=InterruptingModel)

    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()
    # an interrupted run has no finished book, and says so (P9)
    assert exc.value.code == 130
    assert loader.p_to_save == ["<T>one</T>"]

    resumed, output = _make_loader(
        tmp_path, monkeypatch, chapters, model=RecordingModel, resume=True
    )
    resumed.make_bilingual_book()

    assert resumed.translate_model.calls == ["two", "three"]
    content = _document_texts(output)["one.xhtml"]
    for text in ("one", "two", "three"):
        assert content.count(f"&lt;T&gt;{text}&lt;/T&gt;") == 1


def test_plan_mode_interrupt_saves_progress_despite_accumulated_num(
    tmp_path, monkeypatch
):
    # The `accumulated_num == 1` guard on the interrupt save is tag-mode
    # shaped: its positional slots are unreliable mid-batch. Plan-mode
    # checkpoints record finished units only, so a batched plan run must
    # save exactly like an unbatched one.
    chapters = [("one.xhtml", ["one", "two", "three"])]
    loader, _ = _make_loader(tmp_path, monkeypatch, chapters, model=InterruptingModel)
    loader.plan_mode = True
    loader.plan_classify = "all"
    loader.accumulated_num = 800
    saved = []
    monkeypatch.setattr(loader, "_save_progress", lambda: saved.append(True))
    monkeypatch.setattr(loader, "_save_temp_book", lambda: None)

    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()

    assert exc.value.code == 130
    assert saved == [True]


def test_epub_sequential_batch_excludes_inline_code_content(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["before <code>secret()</code> after"])],
    )

    loader.make_bilingual_book()

    assert loader.translate_model.calls == ["before  after"]


def test_epub_sequential_translation_failure_exits_nonzero(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["one"])],
        model=FailingModel,
    )

    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()
    assert exc.value.code != 0


REFUSAL = "Example refused the request (HTTP 403): this key may not use this model"


@pytest.mark.parametrize("accumulated_num", [1, 200], ids=["unbatched", "batched"])
@pytest.mark.parametrize("route", ["sequential", "plan", "parallel", "parallel-plan"])
def test_a_refusal_mid_book_stops_the_run(
    tmp_path, monkeypatch, capsys, route, accumulated_num
):
    # A translator answers with a translation or raises; a fatal error is a
    # raise like any other, and every route has to stop on it.
    chapter_one_sent = threading.Event()

    class RefusedAtChapterTwo(RecordingModel):
        def translate(self, text):
            if text == "two":
                # in a parallel run, chapter one is under way before two fails
                assert chapter_one_sent.wait(timeout=2)
                raise RequestRefused(REFUSAL)
            chapter_one_sent.set()
            return super().translate(text)

    monkeypatch.setenv("COLUMNS", "1000")  # one physical line per message
    parallel = route.startswith("parallel")
    chapters = [("a.xhtml", ["one"]), ("b.xhtml", ["two"])]
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        chapters,
        model=RefusedAtChapterTwo,
        parallel_workers=2 if parallel else 1,
    )
    loader.quiet = True
    loader.accumulated_num = accumulated_num
    if route.endswith("plan"):
        loader.plan_mode = True
        loader.plan_classify = "all"
        loader.translate_tags = "auto"
    previous = b"the edition an earlier run finished"
    output.write_bytes(previous)

    with pytest.raises(SystemExit) as stopped:
        loader.make_bilingual_book()

    assert stopped.value.code == 1
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    # the reason alone, in the loader's own words: no traceback
    assert "Traceback" not in captured.out + captured.err
    assert "Bilingual book saved:" not in captured.out + captured.err
    assert output.read_bytes() == previous
    # Tag-mode slots are positional and unreliable mid-batch; plan-mode
    # checkpoints are unit-keyed. Only a run whose slots can be trusted
    # leaves a checkpoint behind, and only a sequential one a recovery book.
    keeps_progress = accumulated_num == 1 or route.endswith("plan")
    if parallel:
        assert f"Error processing chapter b.xhtml: {REFUSAL}" in lines
        assert f"chapter failed: b.xhtml: {REFUSAL}" in lines
        assert (
            "1/2 chapters failed — saving progress, not writing the bilingual "
            "book. Re-run with --resume."
            if keeps_progress
            else "1/2 chapters failed — not writing the bilingual book."
        ) in lines
    else:
        assert REFUSAL in lines
    recovery = output.with_name("book_bilingual_temp.epub")
    assert (tmp_path / ".book.temp.bin").exists() == keeps_progress
    assert recovery.exists() == (keeps_progress and not parallel)
    if recovery.exists():
        assert "&lt;T&gt;one&lt;/T&gt;" in _document_texts(recovery)["a.xhtml"]
    if keeps_progress:
        resumed, _ = _make_loader(tmp_path, monkeypatch, chapters, resume=True)
        assert resumed.p_to_save == ["<T>one</T>"]


@pytest.mark.parametrize("route", ["tag", "plan"])
def test_no_chapter_starts_after_one_has_failed(tmp_path, monkeypatch, capsys, route):
    # Two workers, five chapters, the second refused. The chapter already
    # running when it fails finishes; the two that have not started send
    # nothing. Their translations would be paid for and thrown away: the
    # checkpoint is the document-ordered prefix, and it ends at the failure.
    chapter_three_sent = threading.Event()
    chapter_two_failed = threading.Event()

    class RefusedAtChapterTwo(RecordingModel):
        def translate(self, text):
            if text == "two":
                assert chapter_three_sent.wait(timeout=2)
                self.calls.append(text)  # sent, and refused
                raise RequestRefused(REFUSAL)
            if text == "three":
                chapter_three_sent.set()
                assert chapter_two_failed.wait(timeout=2)
            return super().translate(text)

    monkeypatch.setenv("COLUMNS", "1000")  # one physical line per message
    chapters = [
        (f"{name}.xhtml", [text])
        for name, text in zip("abcde", ["one", "two", "three", "four", "five"])
    ]
    loader, output = _make_loader(
        tmp_path, monkeypatch, chapters, model=RefusedAtChapterTwo, parallel_workers=2
    )
    loader.quiet = True
    if route == "plan":
        loader.plan_mode = True
        loader.plan_classify = "all"
        loader.translate_tags = "auto"
    process_chapter = loader._process_chapter_parallel

    def noting_the_failure(chapter_data):
        result = process_chapter(chapter_data)
        if result["error"]:
            chapter_two_failed.set()
        return result

    monkeypatch.setattr(loader, "_process_chapter_parallel", noting_the_failure)

    with pytest.raises(SystemExit) as stopped:
        loader.make_bilingual_book()

    assert stopped.value.code == 1
    assert sorted(loader.translate_model.calls) == ["one", "three", "two"]
    lines = capsys.readouterr().out.splitlines()
    # a chapter that never started did not fail
    assert [line for line in lines if line.startswith("chapter failed: ")] == [
        f"chapter failed: b.xhtml: {REFUSAL}"
    ]
    assert (
        "1/5 chapters failed — saving progress, not writing the bilingual book. "
        "Re-run with --resume."
    ) in lines
    assert not output.exists()
    # chapter three was translated, but the prefix ends at chapter two
    resumed, _ = _make_loader(tmp_path, monkeypatch, chapters, resume=True)
    assert resumed.p_to_save == ["<T>one</T>"]


class UserFacingError(Exception):
    user_facing = True


class AuthenticationError(Exception):
    """Named as the provider SDKs name a rejected key."""


SDK_REFUSAL = "Error code: 401 - {'error': {'message': 'Invalid or missing API key.'}}"


@pytest.mark.parametrize(
    "kind", ["unexpected", "user-facing", "connection", "provider-refusal"]
)
def test_a_translation_exception_is_reported_by_kind_and_recovered(
    tmp_path, monkeypatch, capsys, kind
):
    raised = {
        "unexpected": RuntimeError("translator stopped"),
        "user-facing": UserFacingError("Set the API key and run again"),
        "connection": RuntimeError("Connection refused by the server"),
        "provider-refusal": AuthenticationError(SDK_REFUSAL),
    }[kind]

    class StopAfterOne(RecordingModel):
        def translate(self, text):
            if self.calls:
                raise raised
            return super().translate(text)

    monkeypatch.setenv("COLUMNS", "1000")  # one physical line per message
    chapters = [("chapter.xhtml", ["one", "two"])]
    loader, output = _make_loader(tmp_path, monkeypatch, chapters, model=StopAfterOne)
    loader.quiet = True
    with pytest.raises(SystemExit) as stopped:
        loader.make_bilingual_book()

    assert stopped.value.code == 1
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    if kind == "unexpected":
        assert "Traceback (most recent call last):" in captured.err
        assert "RuntimeError: translator stopped" in captured.err
    else:
        assert "Traceback" not in captured.out + captured.err
    if kind == "user-facing":
        assert "Set the API key and run again" in lines
    if kind == "provider-refusal":
        # the endpoint's reason, once, and nothing else about the error
        assert [line for line in lines if "401" in line] == [
            f"The endpoint refused the request: {SDK_REFUSAL}"
        ]
    if kind == "connection":
        assert (
            "Translation failed: Connection error - Connection refused by the server"
            in lines
        )
        assert "Please check your network connection or API server status." in lines
    assert lines.count("Saving progress...") == 1
    assert not output.exists()
    recovery = _document_texts(output.with_name("book_bilingual_temp.epub"))
    assert "&lt;T&gt;one&lt;/T&gt;" in recovery["chapter.xhtml"]
    resumed, _ = _make_loader(tmp_path, monkeypatch, chapters, resume=True)
    assert resumed.p_to_save == ["<T>one</T>"]


def test_a_failed_recovery_book_is_reported_and_the_run_still_exits_1(
    tmp_path, monkeypatch, capsys
):
    class StopAfterOne(RecordingModel):
        def translate(self, text):
            if self.calls:
                raise RuntimeError("translator stopped")
            return super().translate(text)

    chapters = [("chapter.xhtml", ["one", "two"])]
    loader, output = _make_loader(tmp_path, monkeypatch, chapters, model=StopAfterOne)
    loader.quiet = True

    def fail_write(path, book, options):
        raise OSError("disk full")

    monkeypatch.setattr(epub, "write_epub", fail_write)
    with pytest.raises(SystemExit) as stopped:
        loader.make_bilingual_book()

    assert stopped.value.code == 1
    err = capsys.readouterr().err
    # both tracebacks: the run's own failure, then the recovery book's
    assert "RuntimeError: translator stopped" in err
    assert "OSError: disk full" in err
    assert not output.with_name("book_bilingual_temp.epub").exists()
    assert not list(tmp_path.glob(".*.tmp")), "a write candidate was left behind"
    resumed, _ = _make_loader(tmp_path, monkeypatch, chapters, resume=True)
    assert resumed.p_to_save == ["<T>one</T>"]


@pytest.mark.parametrize("failure", ["publication", "checkpoint", "interrupt"])
def test_a_stopped_run_reports_on_standard_output_as_written(
    tmp_path, monkeypatch, capsys, failure
):
    # Beside the loader's other messages, through rich, with markup in the
    # text escaped: "[/dev/disk3]" is printed, not read as a closing tag.
    # And whole: a pipe gets no wrapped path.
    reason = "[Errno 28] No space left on device: [/dev/disk3]"
    interrupted = []

    class Stopping(RecordingModel):
        def translate(self, text):
            if failure == "interrupt" and self.calls:
                interrupted.append(True)
                raise KeyboardInterrupt
            return super().translate(text)

    monkeypatch.setenv("COLUMNS", "40")  # narrower than every expected line
    loader, output = _make_loader(
        tmp_path, monkeypatch, [("chapter.xhtml", ["one", "two"])], model=Stopping
    )
    loader.quiet = True
    code = 1
    if failure == "publication":

        def fail_write(path, book, options):
            raise OSError(reason)

        monkeypatch.setattr(epub, "write_epub", fail_write)
        expected = f"Could not write EPUB for {output}: {reason}"
    elif failure in ("checkpoint", "interrupt"):
        dump = pickle.dump

        def fail_dump(payload, stream):
            if failure == "checkpoint" or interrupted:
                raise OSError(reason)
            dump(payload, stream)

        monkeypatch.setattr(pickle, "dump", fail_dump)
        expected = f"Could not save EPUB progress to {loader.bin_path}: {reason}"
        if failure == "interrupt":
            expected, code = f"Interrupt recovery failed: {expected}", 130

    with pytest.raises(SystemExit) as stopped:
        loader.make_bilingual_book()

    assert stopped.value.code == code
    captured = capsys.readouterr()
    assert captured.out.splitlines().count(expected) == 1
    assert expected not in captured.err


@pytest.mark.parametrize("workers", [1, 2], ids=["sequential", "parallel"])
@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "old-checkpoint"])
@pytest.mark.parametrize("failure", ["exception", "write"])
def test_failed_accumulated_tag_run_saves_no_progress(
    tmp_path, monkeypatch, failure, existing, workers
):
    # Tag-mode slots are positional and unreliable mid-batch, so a failed
    # run with accumulated_num above 1 neither creates nor rewrites a
    # checkpoint.
    class Failing(RecordingModel):
        def translate(self, text):
            if failure == "exception":
                raise RuntimeError("translator stopped")
            return super().translate(text)

    checkpoint = tmp_path / ".book.temp.bin"
    original = (Path(__file__).parent / "fixtures/epub-progress-v3.pickle").read_bytes()
    if existing:
        checkpoint.write_bytes(original)
    chapters = (
        [("chapter.xhtml", ["one", "two"])]
        if workers == 1
        else [("a.xhtml", ["one"]), ("b.xhtml", ["two"])]
    )
    loader, output = _make_loader(
        tmp_path, monkeypatch, chapters, model=Failing, parallel_workers=workers
    )
    loader.quiet = True
    loader.accumulated_num = 200
    if failure == "write":

        def fail_write(path, book, options):
            raise OSError("disk full")

        monkeypatch.setattr(epub, "write_epub", fail_write)

    with pytest.raises(SystemExit) as stopped:
        loader.make_bilingual_book()

    assert stopped.value.code == 1
    assert not output.exists()
    assert not output.with_name("book_bilingual_temp.epub").exists()
    if existing:
        assert checkpoint.read_bytes() == original
    else:
        assert not checkpoint.exists()


def test_accumulated_sequential_run_writes_and_announces_once(
    tmp_path, monkeypatch, capsys
):
    loader, output = _make_loader(
        tmp_path, monkeypatch, [("chapter.xhtml", ["one", "two"])]
    )
    loader.accumulated_num = 200
    writes = []
    write_epub = epub.write_epub

    def count_write(path, book, options):
        writes.append(path)
        return write_epub(path, book, options)

    monkeypatch.setattr(epub, "write_epub", count_write)
    loader.make_bilingual_book()

    assert len(writes) == 1
    assert (
        capsys.readouterr().out.splitlines().count(f"Bilingual book saved: {output}")
        == 1
    )
    assert "&lt;T&gt;two&lt;/T&gt;" in _document_texts(output)["chapter.xhtml"]


def test_epub_parallel_checkpoint_order_is_deterministic(tmp_path, monkeypatch):
    OrderedCompletionModel.a_started.clear()
    OrderedCompletionModel.b_finished.clear()
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["chapter A"]), ("b.xhtml", ["chapter B"])],
        model=OrderedCompletionModel,
        parallel_workers=2,
    )

    loader.make_bilingual_book()

    assert loader.p_to_save == ["<T>chapter A</T>", "<T>chapter B</T>"]


def test_epub_parallel_rejects_legacy_completion_order_checkpoint(
    tmp_path, monkeypatch
):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["chapter A"]), ("b.xhtml", ["chapter B"])],
        parallel_workers=2,
    )
    with open(loader.bin_path, "wb") as checkpoint:
        pickle.dump(["<T>chapter B</T>", "<T>chapter A</T>"], checkpoint)

    with pytest.raises(ValueError, match="Legacy EPUB resume checkpoints"):
        _make_loader(
            tmp_path,
            monkeypatch,
            [("a.xhtml", ["chapter A"]), ("b.xhtml", ["chapter B"])],
            resume=True,
            parallel_workers=2,
        )


def test_epub_parallel_saves_when_committed_prefix_crosses_interval(
    tmp_path, monkeypatch
):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("one.xhtml", ["one"])],
        parallel_workers=2,
    )
    saved_lengths = []
    monkeypatch.setattr(
        loader, "_save_progress", lambda: saved_lengths.append(len(loader.p_to_save))
    )

    for index in range(1, 22):
        loader._record_translation_result(index, str(index))
    assert saved_lengths == []

    loader._record_translation_result(0, "0")

    assert len(loader.p_to_save) == 22
    assert saved_lengths == [22]


def test_epub_resume_rejects_changed_source_job_identity(tmp_path, monkeypatch):
    chapters = [("one.xhtml", ["one", "two"])]
    loader, _ = _make_loader(tmp_path, monkeypatch, chapters)
    document_items = list(loader.origin_book.get_items_of_type(ITEM_DOCUMENT))
    plans = loader._build_translation_plan(document_items, ["p"])
    loader._planned_job_ids = [job.job_id for plan in plans for job in plan.jobs]
    loader.p_to_save = ["<T>one</T>"]
    loader._save_progress()

    _write_epub(tmp_path / "book.epub", [("one.xhtml", ["changed", "two"])])
    resumed, _ = _make_loader(tmp_path, monkeypatch, chapters, resume=True)

    with pytest.raises(ValueError, match="EPUB or translation filters changed"):
        resumed.make_bilingual_book()


@pytest.mark.parametrize("fault", ["dump", "replace"])
def test_failed_checkpoint_save_still_resumes_the_base_checkpoint(
    tmp_path, monkeypatch, fault
):
    chapters = [("one.xhtml", ["one", "two"])]
    _write_epub(tmp_path / "book.epub", chapters)
    checkpoint = tmp_path / ".book.temp.bin"
    # Actual checkpoint from interrupting the in-place writer after "one".
    original = (Path(__file__).parent / "fixtures/epub-progress-v3.pickle").read_bytes()
    checkpoint.write_bytes(original)
    loader, output = _make_loader(tmp_path, monkeypatch, chapters, resume=True)
    assert loader.p_to_save == ["<T>one</T>"]
    attempted = []
    dump = pickle.dump
    replace = os.replace

    def interrupted_dump(payload, stream):
        if len(payload["translations"]) == 2 and not attempted:
            attempted.append(stream.name)
            stream.write(b"incomplete pickle")
            raise OSError("interrupted dump")
        dump(payload, stream)

    def interrupted_replace(src, dst):
        if Path(dst) == checkpoint and not attempted:
            payload = pickle.loads(Path(src).read_bytes())
            if len(payload["translations"]) == 2:
                attempted.append(src)
                raise OSError("interrupted replace")
        replace(src, dst)

    with monkeypatch.context() as inject:
        if fault == "dump":
            inject.setattr(pickle, "dump", interrupted_dump)
        else:
            inject.setattr(os, "replace", interrupted_replace)
        with pytest.raises(SystemExit) as stopped:
            loader.make_bilingual_book()

    assert stopped.value.code == 1
    (candidate,) = map(Path, attempted)
    assert candidate.parent == checkpoint.parent and not candidate.exists()
    assert checkpoint.read_bytes() == original
    assert loader._last_saved_progress == 1
    assert not output.exists()

    resumed, _ = _make_loader(tmp_path, monkeypatch, chapters, resume=True)
    resumed.make_bilingual_book()
    assert resumed.translate_model.calls == ["two"]
    content = _document_texts(output)["one.xhtml"]
    for text in ("one", "two"):
        assert content.count(f"&lt;T&gt;{text}&lt;/T&gt;") == 1


def test_epub_temp_book_replays_the_filtered_translation_plan(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("skip.xhtml", ["skip me"]), ("keep.xhtml", ["translate me"])],
        parallel_workers=2,
    )
    loader.exclude_filelist = "skip.xhtml"
    loader.p_to_save = ["<T>translate me</T>"]

    loader._save_temp_book()

    documents = _document_texts(tmp_path / "book_bilingual_temp.epub")
    assert "&lt;T&gt;translate me&lt;/T&gt;" not in documents["skip.xhtml"]
    assert "&lt;T&gt;translate me&lt;/T&gt;" in documents["keep.xhtml"]


def test_epub_parallel_interrupt_resumes_from_contiguous_prefix(tmp_path, monkeypatch):
    ParallelInterruptingModel.first_finished.clear()
    chapters = [("a.xhtml", ["chapter A"]), ("b.xhtml", ["chapter B"])]
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        chapters,
        model=ParallelInterruptingModel,
        parallel_workers=2,
    )

    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()
    assert exc.value.code == 130
    assert loader.p_to_save == ["<T>chapter A</T>"]

    resumed, output = _make_loader(
        tmp_path,
        monkeypatch,
        chapters,
        model=RecordingModel,
        resume=True,
        parallel_workers=2,
    )
    resumed.make_bilingual_book()

    assert resumed.translate_model.calls == ["chapter B"]
    documents = _document_texts(output)
    assert documents["a.xhtml"].count("&lt;T&gt;chapter A&lt;/T&gt;") == 1
    assert documents["b.xhtml"].count("&lt;T&gt;chapter B&lt;/T&gt;") == 1


def test_epub_parallel_honors_excluded_files(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("keep.xhtml", ["translate me"]), ("skip.xhtml", ["do not translate"])],
        parallel_workers=2,
    )
    loader.exclude_filelist = "skip.xhtml"

    loader.make_bilingual_book()

    assert loader.translate_model.calls == ["translate me"]


def test_epub_parallel_test_num_limits_requests(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["one", "two"]), ("b.xhtml", ["three", "four"])],
        parallel_workers=2,
        is_test=True,
        test_num=1,
    )

    loader.make_bilingual_book()

    assert len(loader.translate_model.calls) == 1


def test_epub_parallel_creates_an_isolated_translator_per_chapter(
    tmp_path, monkeypatch
):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["one"]), ("b.xhtml", ["two"])],
        parallel_workers=2,
        context_flag=True,
    )

    first = loader._create_chapter_translator()
    second = loader._create_chapter_translator()

    assert first is not loader.translate_model
    assert second is not loader.translate_model
    assert first is not second


@pytest.mark.xfail(
    strict=True,
    reason="parallel chapter errors are swallowed and the original chapter is emitted",
)
def test_epub_parallel_propagates_chapter_failures(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["one"]), ("b.xhtml", ["two"])],
        model=FailingModel,
        parallel_workers=2,
    )

    with pytest.raises(RuntimeError, match="cannot translate"):
        loader.make_bilingual_book()


@pytest.mark.xfail(
    strict=True,
    reason="parallel EPUB processing still bypasses block_size batch translation",
)
def test_epub_parallel_honors_block_size(tmp_path, monkeypatch):
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [("a.xhtml", ["one", "two"]), ("b.xhtml", ["three", "four"])],
        parallel_workers=2,
    )
    loader.block_size = 2

    loader.make_bilingual_book()

    assert sorted(loader.translate_model.list_calls) == [
        ["one", "two"],
        ["three", "four"],
    ]
    assert sorted(loader.translate_model.calls) == ["four", "one", "three", "two"]


# --------------------------------------------- EPUB validity of the output
# Three defects the 45-book corpus gate caught with epubcheck. Pinned here
# too: the corpus gate is slow and opt-in, and these are cheap to check.


def _bilingual_soup(html, **loader_kwargs):
    from bs4 import BeautifulSoup as bs

    from book_maker.loader.epub_loader import EPUBBookLoader
    from book_maker.loader.helper import EPUBBookLoaderHelper
    from book_maker.loader.plan import DisplayResolver, partition_soup

    soup = bs(html, "html.parser")
    fp = partition_soup(soup, DisplayResolver([]), "x.xhtml")
    loader = EPUBBookLoader.__new__(EPUBBookLoader)
    loader.translate_model = type("M", (), {})()
    loader.exclude_translate_tags = "sup,code"
    loader.helper = EPUBBookLoaderHelper(loader.translate_model, 1, "", False)
    for unit in fp.units:
        loader._insert_plan_translation(unit, f"T[{unit.text}]", "", False)
    return soup


def test_bilingual_copy_does_not_duplicate_ids():
    # epubcheck RSC-005: two elements answering to one fragment identifier,
    # and an internal link that may land on the translation instead of the
    # passage it cites
    soup = _bilingual_soup(
        '<html><body><p id="p1">Hello <span id="s1">world</span></p></body></html>'
    )
    for attr in ("p1", "s1"):
        assert len(soup.find_all(id=attr)) == 1, f"duplicate id {attr}"
    assert "T[Hello world]" in soup.get_text()


def test_nav_translations_go_inside_their_element():
    # an EPUB 3 nav document allows one heading before its <ol> and nothing
    # but <a>/<span> inside an <li>; a translated sibling is invalid there
    soup = _bilingual_soup(
        "<html><body><nav epub:type='toc'><h2>Contents</h2>"
        "<ol><li><a href='c1.xhtml'>Chapter 1</a></li></ol></nav></body></html>"
    )
    nav = soup.find("nav")
    assert len(nav.find_all("h2")) == 1, "a second heading breaks nav grammar"
    assert len(nav.find_all("li")) == 1
    assert nav.find("li").find_all(True, recursive=False) == nav.find("li").find_all(
        ["a", "span"], recursive=False
    )
    assert "T[Contents]" in nav.h2.get_text()
    assert "T[Chapter 1]" in nav.find("a").get_text()


def test_figcaption_translation_stays_inside_the_caption():
    # <figure> accepts exactly one <figcaption>
    soup = _bilingual_soup(
        "<html><body><figure><img src='x.png'/>"
        "<figcaption>A tree</figcaption></figure></body></html>"
    )
    assert len(soup.find_all("figcaption")) == 1
    assert "T[A tree]" in soup.find("figcaption").get_text()


# The NCX-item and OPF-<link> defects this file used to pin are covered by
# test_epub_output_validity.py, whose `_rebuilder` gives `_make_new_book` the
# source book, language and mode its derived identity now needs.


def test_a_failed_final_write_exits_nonzero(tmp_path, monkeypatch):
    """A run whose output cannot be written has failed; exiting 0 tells
    every caller the opposite, with no artifact to contradict it."""
    loader, output = _make_loader(
        tmp_path, monkeypatch, [("chapter.xhtml", ["Chapter body"])]
    )
    writes = []

    def failing_write(name, book, options=None):
        writes.append(name)
        raise OSError("synthetic write failure")

    monkeypatch.setattr("book_maker.loader.epub_loader.epub.write_epub", failing_write)

    with pytest.raises(SystemExit) as excinfo:
        loader.make_bilingual_book()

    assert writes, "the failure must come from the final write, not earlier"
    assert excinfo.value.code == 1
    assert not output.exists()


def test_the_bar_shows_usage_once_a_request_reported_it():
    # the meter replaces the old "no cached token after 10 requests" guard:
    # the operator watches cached= on the bar instead of being warned
    from book_maker.loader.epub_loader import EPUBBookLoader

    loader = EPUBBookLoader.__new__(EPUBBookLoader)

    class Bar:
        postfix = None

        def set_postfix(self, postfix, refresh=True):
            self.postfix = postfix

    class Silent:
        pass

    loader.translate_model = Silent()  # a translator without a meter
    bar = Bar()
    loader._show_usage(bar)
    assert bar.postfix is None and loader._usage_suffix() == ""

    class Metered:
        def usage_postfix(self):
            return {"in": "2.0k", "out": "400", "cached": "1.0k"}

    loader.translate_model = Metered()
    loader._show_usage(bar)
    assert bar.postfix == {"in": "2.0k", "out": "400", "cached": "1.0k"}
    assert loader._usage_suffix() == " in=2.0k out=400 cached=1.0k"


def test_a_broken_meter_never_stops_the_bar():
    """The bar hooks decorate; a meter that raises must not end a paid run."""
    from book_maker.loader.epub_loader import EPUBBookLoader

    loader = EPUBBookLoader.__new__(EPUBBookLoader)

    class Broken:
        def usage_postfix(self):
            raise RuntimeError("meter")

        def usage_summary(self):
            raise RuntimeError("meter")

    class Bar:
        def set_postfix(self, postfix, refresh=True):
            raise RuntimeError("bar")

    loader.translate_model = Broken()
    loader._show_usage(Bar())
    assert loader._usage_suffix() == ""
    loader._print_usage()
