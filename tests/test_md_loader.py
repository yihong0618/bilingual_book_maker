import json
import os
import re
import threading
import time
from pathlib import Path

import pytest

from book_maker.loader.md_loader import MarkdownBookLoader, MarkdownCheckpointRefused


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


class ListModel(EchoModel):
    def __init__(
        self,
        key,
        language,
        api_base=None,
        temperature=1.0,
        source_lang="auto",
        **kwargs,
    ):
        super().__init__(key, language, api_base, temperature, source_lang, **kwargs)
        self.list_calls = []

    def translate(self, text):
        raise AssertionError("Markdown batches should use translate_list")

    def translate_list(self, texts):
        self.list_calls.append(list(texts))
        return [f"<T>{text}</T>" for text in texts]


class ContextListModel(ListModel):
    def __init__(
        self,
        key,
        language,
        api_base=None,
        temperature=1.0,
        source_lang="auto",
        context_flag=False,
        context_paragraph_limit=0,
        **kwargs,
    ):
        super().__init__(key, language, api_base, temperature, source_lang, **kwargs)
        self.context_flag = context_flag
        self.context_list = []
        self.context_translated_list = []
        self.contexts_at_call = []

    def translate_list(self, texts):
        self.contexts_at_call.append(list(self.context_list))
        return super().translate_list(texts)


class SlowListModel(ListModel):
    # Class-level counters observe concurrency across cloned translators
    # (clones bypass __init__, so instance counters can't see it).
    cls_lock = threading.Lock()
    cls_active = 0
    cls_max_active = 0

    def __init__(
        self,
        key,
        language,
        api_base=None,
        temperature=1.0,
        source_lang="auto",
        context_flag=False,
        context_paragraph_limit=0,
        **kwargs,
    ):
        super().__init__(key, language, api_base, temperature, source_lang, **kwargs)
        self.context_flag = context_flag
        self.context_list = []
        self.context_translated_list = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        SlowListModel.cls_active = 0
        SlowListModel.cls_max_active = 0

    def translate_list(self, texts):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        with SlowListModel.cls_lock:
            SlowListModel.cls_active += 1
            SlowListModel.cls_max_active = max(
                SlowListModel.cls_max_active, SlowListModel.cls_active
            )
        try:
            time.sleep(0.03)
            return super().translate_list(texts)
        finally:
            with self.lock:
                self.active -= 1
            with SlowListModel.cls_lock:
                SlowListModel.cls_active -= 1


class AccumulatingContextModel(ListModel):
    """Simulates a translator that accumulates context across calls (like
    ChatGPTAPI.save_context). Each translation records how many *real* context
    items (excluding the injected breadcrumb marker) were present, so tests can
    prove per-section context isolation."""

    def __init__(
        self,
        key,
        language,
        api_base=None,
        temperature=1.0,
        source_lang="auto",
        context_flag=False,
        context_paragraph_limit=0,
        **kwargs,
    ):
        super().__init__(key, language, api_base, temperature, source_lang, **kwargs)
        self.context_flag = context_flag
        self.context_list = []
        self.context_translated_list = []

    def translate_list(self, texts):
        self.list_calls.append(list(texts))
        out = []
        for text in texts:
            real_ctx = [
                c
                for c in self.context_list
                if not c.startswith("Markdown section context:")
            ]
            out.append(f"<T ctx={len(real_ctx)}>{text}</T>")
            self.context_list.append(text)
            self.context_translated_list.append(text)
        return out


class InterruptingListModel(ListModel):
    def translate_list(self, texts):
        self.list_calls.append(list(texts))
        if texts == ["Two."]:
            raise KeyboardInterrupt
        return [f"<T>{text}</T>" for text in texts]


class MultilineModel(EchoModel):
    def translate(self, text):
        self.calls.append(text)
        return f"<T>{text}\nsecond translated line</T>"


class InterruptingModel(EchoModel):
    def translate(self, text):
        self.calls.append(text)
        if len(self.calls) > 1:
            raise KeyboardInterrupt
        return f"<T>{text}</T>"


def make_loader(
    path,
    model=EchoModel,
    *,
    resume=False,
    is_test=False,
    test_num=5,
    context_flag=False,
    context_mode="window",
    parallel_workers=1,
):
    return MarkdownBookLoader(
        str(path),
        model,
        key="",
        resume=resume,
        language="en",
        is_test=is_test,
        test_num=test_num,
        context_flag=context_flag,
        context_mode=context_mode,
        parallel_workers=parallel_workers,
    )


def test_markdown_loader_writes_source_translation_pairs(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("First paragraph.\n\nSecond paragraph.\n\nThird paragraph.\n")

    loader = make_loader(book)
    loader.batch_size = 1
    loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert content.count("<T>") == 3
    assert "First paragraph.\n<T>First paragraph.</T>" in content
    assert "Second paragraph.\n<T>Second paragraph.</T>" in content
    assert "Third paragraph.\n<T>Third paragraph.</T>" in content


def test_markdown_resume_uses_saved_batches_without_duplication(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n\nThree.\n")

    loader = make_loader(book, InterruptingModel)
    loader.batch_size = 1
    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()
    assert exc.value.code == 130
    assert len(InterruptingModel.instances[-1].calls) == 2

    resume_loader = make_loader(book, EchoModel, resume=True)
    resume_loader.batch_size = 1
    resume_loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert content.count("<T>One.</T>") == 1
    assert content.count("<T>Two.</T>") == 1
    assert content.count("<T>Three.</T>") == 1
    assert EchoModel.instances[-1].calls == ["Two.", "Three."]


def test_markdown_test_num_limits_translated_paragraphs(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n\nThree.\n\nFour.\n")

    loader = make_loader(book, is_test=True, test_num=2)
    loader.batch_size = 10
    loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert "One." in content
    assert "Two." in content
    assert "Three." not in content
    assert "Four." not in content
    assert EchoModel.instances[-1].calls == ["One.", "Two."]


def test_markdown_resume_state_preserves_multiline_translations(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n")

    # The base format was a contiguous JSON list, also permitting a
    # multi-paragraph translation stored as a single string.
    checkpoint = tmp_path / ".book.temp.bin"
    first = "<T>One.\nsecond translated line</T>"
    checkpoint.write_text(json.dumps([first]), encoding="utf-8")
    loader = make_loader(book, MultilineModel, resume=True)
    loader.batch_size = 1
    with pytest.raises(SystemExit) as exc:
        loader.translate_model.translate = lambda text: (_ for _ in ()).throw(
            KeyboardInterrupt
        )
        loader.make_bilingual_book()
    assert exc.value.code == 130

    resumed = make_loader(book, EchoModel, resume=True)
    resumed.batch_size = 1
    resumed.make_bilingual_book()
    assert resumed.translate_model.calls == ["Two."]
    assert first in Path(resumed._output_path()).read_text(encoding="utf-8")


def test_markdown_structure_blocks_are_not_sent_to_translator(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "\n".join(
            [
                "---",
                "title: Keep Me",
                "---",
                "",
                "# Heading",
                "",
                "Paragraph with `inline_code()` and [a link](https://example.com/path).",
                "",
                "```python",
                "# not a heading",
                "",
                "print('keep')",
                "```",
                "",
                "| Name | Value |",
                "| ---- | ----- |",
                "| A    | 1     |",
                "",
                "![Alt text](image.png)",
                "",
                "{4}------------------------------------------------",
                "",
                "Final paragraph.",
            ]
        )
    )

    loader = make_loader(book)
    loader.batch_size = 1
    loader.make_bilingual_book()

    calls = EchoModel.instances[-1].calls
    assert calls[0] == "# Heading"
    assert calls[2] == "Final paragraph."
    assert "inline_code()" not in calls[1]
    assert "https://example.com/path" not in calls[1]

    output = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert "---\ntitle: Keep Me\n---" in output
    assert "```python\n# not a heading\n\nprint('keep')\n```" in output
    assert "| Name | Value |\n| ---- | ----- |\n| A    | 1     |" in output
    assert "![Alt text](image.png)" in output
    assert "`inline_code()`" in output
    assert "https://example.com/path" in output


def test_a_thematic_break_is_kept_and_never_translated(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "\n".join(
            [
                "First paragraph.",
                "",
                "---",
                "",
                "Second paragraph.",
                "* * *",
                "A Setext Title",
                "---",
                "",
                "Last paragraph.",
            ]
        )
    )

    loader = make_loader(book)
    loader.batch_size = 1
    loader.make_bilingual_book()

    calls = EchoModel.instances[-1].calls
    assert calls == [
        "First paragraph.",
        "Second paragraph.",
        "A Setext Title\n---",
        "Last paragraph.",
    ]
    output = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert "<T>---</T>" not in output and "<T>* * *</T>" not in output
    assert "\n---\n" in output and "\n* * *\n" in output


def test_quiet_echoes_no_translated_block(tmp_path, capsys):
    book = tmp_path / "book.md"
    book.write_text("First paragraph.\n\nSecond paragraph.\n")
    loader = make_loader(book)
    loader.quiet = True
    loader.make_bilingual_book()
    captured = capsys.readouterr()
    assert "First paragraph." not in captured.out
    assert "batch" not in captured.err, "the progress bar still printed"
    assert "<T>First paragraph.</T>" in (tmp_path / "book_bilingual.md").read_text(
        encoding="utf-8"
    )


def test_markdown_uses_translate_list_and_interleaves_per_block(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("# Heading\n\nFirst paragraph.\n\nSecond paragraph.\n")

    loader = make_loader(book, ListModel)
    loader.batch_size = 10
    loader.make_bilingual_book()

    model = ListModel.instances[-1]
    assert model.list_calls == [["# Heading", "First paragraph.", "Second paragraph."]]

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert "# Heading\n<T># Heading</T>" in content
    assert "First paragraph.\n<T>First paragraph.</T>" in content
    assert "Second paragraph.\n<T>Second paragraph.</T>" in content


def test_markdown_chunking_keeps_heading_with_body_and_honors_char_budget(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "# First\n\nBody one.\n\nBody two is longer.\n\n# Second\n\nBody three.\n"
    )

    loader = make_loader(book, ListModel)
    loader.batch_size = 1
    loader.md_chunk_char_budget = 25
    loader.make_bilingual_book()

    model = ListModel.instances[-1]
    assert model.list_calls == [
        ["# First", "Body one."],
        ["Body two is longer."],
        ["# Second", "Body three."],
    ]
    assert all(sum(len(item) for item in call) <= 25 for call in model.list_calls)


def test_markdown_use_context_injects_heading_breadcrumb_without_emitting_it(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("# Main\n\nIntro.\n\n## Detail\n\nBody.\n")

    loader = make_loader(book, ContextListModel, context_flag=True)
    loader.batch_size = 10
    loader.make_bilingual_book()

    model = ContextListModel.instances[-1]
    assert any(
        "Markdown section context: Main" in "\n".join(c) for c in model.contexts_at_call
    )
    assert any(
        "Markdown section context: Main > Detail" in "\n".join(c)
        for c in model.contexts_at_call
    )

    output = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert "Markdown section context:" not in output


def test_markdown_parallel_workers_preserve_sequential_output_order(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "\n\n".join(
            [
                "# One",
                "First body.",
                "# Two",
                "Second body.",
                "# Three",
                "Third body.",
            ]
        )
    )

    sequential = make_loader(book, ListModel, parallel_workers=1)
    sequential.batch_size = 1
    sequential.make_bilingual_book()
    sequential_output = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")

    parallel = make_loader(book, SlowListModel, parallel_workers=4)
    parallel.batch_size = 1
    parallel.make_bilingual_book()
    parallel_output = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")

    assert parallel_output == sequential_output
    assert SlowListModel.instances[-1].max_active > 1


def test_markdown_parallel_keeps_pass_through_blocks_untouched(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "\n".join(
            [
                "---",
                "title: Keep",
                "---",
                "",
                "# Heading",
                "",
                "Body.",
                "",
                "```",
                "code",
                "```",
                "",
                "| A | B |",
                "|---|---|",
                "| 1 | 2 |",
                "",
                "# Next",
                "",
                "More body.",
            ]
        )
    )

    loader = make_loader(book, SlowListModel, parallel_workers=4)
    loader.batch_size = 1
    loader.make_bilingual_book()

    output = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert "---\ntitle: Keep\n---" in output
    assert "```\ncode\n```" in output
    assert "| A | B |\n|---|---|\n| 1 | 2 |" in output
    assert SlowListModel.instances[-1].max_active > 1


def test_markdown_use_context_runs_sections_in_parallel(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("# One\n\nFirst body.\n\n# Two\n\nSecond body.\n")

    loader = make_loader(
        book,
        SlowListModel,
        context_flag=True,
        parallel_workers=4,
    )
    loader.batch_size = 1
    loader.make_bilingual_book()

    # Two independent H1 sections translate concurrently on isolated clones.
    assert SlowListModel.cls_max_active > 1

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert content.count("<T>") == 4
    assert content.index("<T>First body.</T>") < content.index("<T>Second body.</T>")


def test_markdown_use_context_isolates_context_per_section(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "# One\n\nOne body a.\n\nOne body b.\n\n# Two\n\nTwo body a.\n\nTwo body b.\n"
    )

    loader = make_loader(
        book,
        AccumulatingContextModel,
        context_flag=True,
        parallel_workers=4,
    )
    loader.batch_size = 1
    loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    ctx_values = sorted(int(m) for m in re.findall(r"<T ctx=(\d+)>", content))
    # Each section accumulates context independently across its 3 batches
    # (heading, body a, body b) -> ctx 0,1,2. Without isolation the second
    # section would continue at 3,4,5.
    assert ctx_values == [0, 0, 1, 1, 2, 2]


def test_markdown_context_single_h1_book_still_runs_parallel(tmp_path):
    # A book with one H1 used to collapse into a single section, so
    # --use_context ran fully sequential no matter how many workers.
    book = tmp_path / "book.md"
    book.write_text("# Book\n\n## One\n\nFirst body.\n\n## Two\n\nSecond body.\n")

    loader = make_loader(
        book,
        SlowListModel,
        context_flag=True,
        parallel_workers=4,
    )
    loader.batch_size = 1
    loader.make_bilingual_book()

    # The H2 subsections translate concurrently on isolated clones.
    assert SlowListModel.cls_max_active > 1

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert content.count("<T>") == 5
    assert content.index("<T>First body.</T>") < content.index("<T>Second body.</T>")


def test_markdown_context_isolation_holds_at_finest_heading_units(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "# Book\n\n## One\n\nOne body a.\n\nOne body b.\n\n"
        "## Two\n\nTwo body a.\n\nTwo body b.\n"
    )

    loader = make_loader(
        book,
        AccumulatingContextModel,
        context_flag=True,
        parallel_workers=4,
    )
    loader.batch_size = 1
    loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    ctx_values = sorted(int(m) for m in re.findall(r"<T ctx=(\d+)>", content))
    # Sections: [# Book] and one per H2 (heading, body a, body b -> ctx
    # 0,1,2). Without per-subsection isolation the later batches would
    # continue at 3,4,5.
    assert ctx_values == [0, 0, 0, 1, 1, 2, 2]


def test_markdown_context_sections_coalesce_to_worker_share(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(
        "# One\n\n## One A\n\nBody 1a.\n\n## One B\n\nBody 1b.\n\n"
        "# Two\n\n## Two A\n\nBody 2a.\n\n## Two B\n\nBody 2b.\n"
    )

    loader = make_loader(
        book,
        ListModel,
        context_flag=True,
        parallel_workers=2,
    )
    loader.batch_size = 1
    _, batches = loader._enumerate_render_items()
    pending = list(enumerate(batches))

    # Two workers, two same-size H1 halves: small heading units coalesce
    # back to one section per worker share instead of one per H2.
    sections = loader._group_sections(pending)
    assert len(sections) == 2
    # Sections stay contiguous and cover every batch exactly once.
    flat = [index for section in sections for index, _ in section]
    assert flat == list(range(len(batches)))


def test_markdown_context_headingless_book_windows_and_runs_parallel(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("One body.\n\nTwo body.\n\nThree body.\n\nFour body.\n")

    loader = make_loader(
        book,
        SlowListModel,
        context_flag=True,
        parallel_workers=2,
    )
    loader.batch_size = 1
    loader.make_bilingual_book()

    # No headings at all: the single breadcrumb-less run is windowed by
    # char share so workers are still occupied.
    assert SlowListModel.cls_max_active > 1

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert content.count("<T>") == 4
    assert content.index("<T>One body.</T>") < content.index("<T>Four body.</T>")


def test_markdown_context_section_interrupt_persists_partial_section(tmp_path):
    book = tmp_path / "book.md"
    book.write_text("# One\n\nOne a.\n\nTwo.\n\nThree.\n")

    loader = make_loader(
        book,
        InterruptingListModel,
        context_flag=True,
        parallel_workers=4,
    )
    loader.batch_size = 1
    with pytest.raises(SystemExit) as exc:
        loader.make_bilingual_book()
    assert exc.value.code == 130

    # Batches completed before the interrupt within the same section are
    # persisted, not just whole finished sections.
    resume_loader = make_loader(
        book, ListModel, resume=True, context_flag=True, parallel_workers=4
    )
    resume_loader.batch_size = 1
    resume_loader.make_bilingual_book()
    assert resume_loader.translate_model.list_calls == [["Two."], ["Three."]]

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    for chunk in ("<T># One</T>", "<T>One a.</T>", "<T>Two.</T>", "<T>Three.</T>"):
        assert content.count(chunk) == 1


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
def test_parallel_checkpoint_keeps_batches_behind_a_pending_first_batch(
    tmp_path, monkeypatch, failure
):
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n\nThree.\n")

    published = threading.Event()

    class PendingFirst(ListModel):
        def translate_list(self, texts):
            if texts == ["One."]:
                assert published.wait(timeout=10)
                raise failure("injected before batch one completes")
            return super().translate_list(texts)

    loader = make_loader(book, PendingFirst, parallel_workers=2)
    loader.batch_size = 1
    # Clock at start, on accepting Two, on accepting Three, after saving.
    times = iter((0, 10))
    monkeypatch.setattr(
        "book_maker.loader.md_loader.monotonic", lambda: next(times, 30)
    )
    publish = loader._save_progress

    def observe_checkpoint():
        publish()
        if not published.is_set():
            state = json.loads(Path(loader.bin_path).read_text(encoding="utf-8"))
            assert state["results"] == [None, ["<T>Two.</T>"], ["<T>Three.</T>"]]
            published.set()

    monkeypatch.setattr(loader, "_save_progress", observe_checkpoint)
    expected_error = SystemExit if failure is KeyboardInterrupt else Exception
    with pytest.raises(expected_error):
        loader.make_bilingual_book()

    resume_loader = make_loader(book, ListModel, resume=True, parallel_workers=2)
    resume_loader.batch_size = 1
    resume_loader.make_bilingual_book()

    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert resume_loader.translate_model.list_calls == [["One."]]
    assert content.splitlines() == [
        "One.",
        "<T>One.</T>",
        "Two.",
        "<T>Two.</T>",
        "Three.",
        "<T>Three.</T>",
    ]


@pytest.mark.parametrize(
    "damage", ["truncate", "empty", "version", "source", "grouping"]
)
def test_invalid_checkpoint_refuses_without_requests_or_replacement(tmp_path, damage):
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n", encoding="utf-8")
    writer = make_loader(book, ListModel)
    writer.batch_size = 1
    writer.make_bilingual_book()
    path = Path(writer.bin_path)
    if damage == "truncate":
        path.write_bytes(path.read_bytes()[:-3])
    elif damage == "empty":
        path.write_bytes(b"")
    elif damage == "source":
        book.write_text("Two.\n\nOne.\n", encoding="utf-8")
    elif damage == "version":
        state = json.loads(path.read_bytes())
        state["format"] = "unknown"
        path.write_text(json.dumps(state), encoding="utf-8")

    before = path.read_bytes()
    with pytest.raises(MarkdownCheckpointRefused, match="move the checkpoint aside"):
        loader = make_loader(book, ListModel, resume=True)
        loader.batch_size = 2 if damage == "grouping" else 1
        loader.make_bilingual_book()
    assert ListModel.instances[-1].list_calls == []
    assert path.read_bytes() == before


class AlwaysOnSessionModel(ListModel):
    SESSION_CONTEXT_ALWAYS_ON = True


@pytest.mark.parametrize("session", ["use_context session", "always-on route"])
def test_session_resume_fills_the_holes_a_parallel_run_left(tmp_path, session):
    # A parallel run saves batches behind ones still in flight. A resume
    # whose context is one session (asked for, or the route's own) starts
    # that session afresh anyway: it keeps every saved batch and sends only
    # the missing ones, in source order.
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n\nThree.\n\nFour.\n", encoding="utf-8")
    writer = make_loader(book, ListModel, parallel_workers=2)
    writer.batch_size = 1
    writer.make_bilingual_book()
    path = Path(writer.bin_path)
    state = json.loads(path.read_bytes())
    state["results"][0] = None
    state["results"][2] = None
    path.write_text(json.dumps(state), encoding="utf-8")

    if session == "always-on route":
        loader = make_loader(book, AlwaysOnSessionModel, resume=True, context_flag=True)
    else:
        loader = make_loader(
            book, ListModel, resume=True, context_flag=True, context_mode="session"
        )
    loader.batch_size = 1
    loader.make_bilingual_book()

    assert loader.translate_model.list_calls == [["One."], ["Three."]]
    content = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert content.splitlines() == [
        "One.",
        "<T>One.</T>",
        "Two.",
        "<T>Two.</T>",
        "Three.",
        "<T>Three.</T>",
        "Four.",
        "<T>Four.</T>",
    ]


def test_failure_before_atomic_replace_leaves_previous_checkpoint(
    tmp_path, monkeypatch
):
    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n", encoding="utf-8")
    loader = make_loader(book, InterruptingModel)
    loader.batch_size = 1
    with pytest.raises(SystemExit):
        loader.make_bilingual_book()
    checkpoint = Path(loader.bin_path)
    previous = checkpoint.read_bytes()
    resumed = make_loader(book, ListModel, resume=True)
    resumed.batch_size = 1

    def fail(candidate, destination):
        assert Path(candidate).parent == checkpoint.parent
        assert destination == checkpoint
        assert json.loads(Path(candidate).read_bytes())["results"][-1] == [
            "<T>Two.</T>"
        ]
        raise OSError("injected before replace")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match="injected before replace"):
            resumed.make_bilingual_book()
    assert checkpoint.read_bytes() == previous
    retry = make_loader(book, ListModel, resume=True)
    retry.batch_size = 1
    retry.make_bilingual_book()
    assert retry.translate_model.list_calls == [["Two."]]


def test_every_block_knows_the_source_line_it_starts_on(tmp_path):
    # PIN (lead 260925 with astra consult, docs/260925-docs-SKILL_FIELD_TEST_FRICTIONS.md):
    # a block's 1-based start line is its identity in what the run reports
    # back (the reading edition's echo warning names "line N" of source.md).
    book = tmp_path / "book.md"
    book.write_text(
        "---\ntitle: x\n---\n"  # 1-3
        "# Heading\n"  # 4
        "\n"
        "First line of a paragraph\nand its second line.\n"  # 6-7
        "```\ncode\n```\n"  # 8-10
        "| a | b |\n| --- | --- |\n| 1 | 2 |\n"  # 11-13
        "![img](x.png)\n"  # 14
        "Last paragraph.",  # 15, no trailing newline
        encoding="utf-8",
    )
    loader = make_loader(book)
    assert [(block.line, block.text.splitlines()[0]) for block in loader.md_blocks] == [
        (1, "---"),
        (4, "# Heading"),
        (6, "First line of a paragraph"),
        (8, "```"),
        (11, "| a | b |"),
        (14, "![img](x.png)"),
        (15, "Last paragraph."),
    ]
    _, batches = loader._enumerate_render_items()
    assert [line for batch in batches for line in batch.block_lines] == [4, 6, 15]
