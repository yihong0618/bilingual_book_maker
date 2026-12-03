"""Full-width punctuation in the reading edition of a Chinese translation.

For a Chinese target the PDF reading edition writes ASCII marks next to
Chinese text full-width as it assembles `book_bilingual.md`: every pair the
book is made of, resumed batches included, while the saved translation keeps
what the model wrote and the translation identity does not change.
`--no-zh-punctuation` keeps the model's marks; another target is untouched.

A bundle finished before (or with the opt-out) is repaired by the harness's
`punctuation` command: the translation blocks only, nothing translated, the
previous file kept, and the bundle left as an operator's edit leaves it.

Real Pandoc and the real CLI; only the model is fixed. The model's answers
are two lines a zh-hant book was delivered with.
"""

import json
import shlex
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from pipeline_helpers import (  # noqa: E402
    FakeTranslator,
    pandoc_or_skip,
    register_fake_format,
    write_fixture,
)

from book_maker.pipeline import cli as pipeline_cli
from book_maker.pipeline.bundle import TRANSLATE_STATE, Bundle  # noqa: E402
from book_maker.pipeline.errors import PipelineError  # noqa: E402
from book_maker.pipeline.importer import import_markdown  # noqa: E402
from book_maker.pipeline.messages import (  # noqa: E402
    BILINGUAL_EDITED,
    BILINGUAL_EDITED_EXPORT,
    ZH_PUNCTUATION_WRITTEN,
)
from book_maker.pipeline.reading_edition import full_width_translations  # noqa: E402
from book_maker.pipeline.translate import translate_bundle  # noqa: E402

HEADING_RAW = "變體:偽服務層(Fake Service Layer)"
HEADING_WIDE = "變體：偽服務層（Fake Service Layer）"
PROSE_RAW = (
    "測試更簡短(假設我們使用的是預期行為的精簡表示法),而且只要我們願意,"
    "也可以讓測試在第一次偏離預期行為時就失敗。"
)
PROSE_WIDE = (
    "測試更簡短（假設我們使用的是預期行為的精簡表示法），而且只要我們願意，"
    "也可以讓測試在第一次偏離預期行為時就失敗。"
)
# The shared fake answers this one `译:<source>`: code and a link come back
# through the protection, and only the colon after `译` is next to Chinese.
CODE_LINE = "Keep `f(a,b)` and the [link](https://example.com/a(b)) as they are."
CODE_WIDE = f"译：{CODE_LINE}"

BOOK = f"""# Variation: Fake Service Layer

Make the tests shorter.

{CODE_LINE}
"""
ANSWERS = {
    "# Variation: Fake Service Layer": f"# {HEADING_RAW}",
    "Make the tests shorter.": PROSE_RAW,
}
# heading: a colon and a pair; prose: a pair and two commas; `译:`: a colon
WRITTEN = 6


class ChineseFake(FakeTranslator):
    """The shared fake, but two blocks come back as the book's own lines."""

    instances = []
    fail_after = None

    def _answer(self, text):
        return ANSWERS.get(text.strip()) or super()._answer(text)


@pytest.fixture
def pandoc():
    return pandoc_or_skip()


@pytest.fixture
def chinese_format(monkeypatch):
    return register_fake_format(monkeypatch, "zhfake", ChineseFake)


def prepared(root, pandoc):
    book = write_fixture(root / "src", BOOK)
    bundle = Bundle(root / "bundle").create()
    import_markdown(bundle, book, pandoc=pandoc)
    return bundle


def options(fmt, language="zh-hant", *extra):
    return ["--api_format", fmt, "--language", language, *extra]


def bilingual(bundle):
    return bundle.bilingual_markdown.read_text(encoding="utf-8")


def saved_translations(bundle):
    state = json.loads(bundle.work_file(TRANSLATE_STATE).read_text(encoding="utf-8"))
    return json.dumps(state["results"], ensure_ascii=False)


def test_a_chinese_translation_is_written_full_width(
    tmp_path, pandoc, chinese_format, capsys
):
    bundle = prepared(tmp_path, pandoc)
    translate_bundle(bundle, options(chinese_format), pandoc=pandoc)

    text = bilingual(bundle)
    # the heading's translation, the prose, and the code and link untouched
    assert f'::: {{.bbm-translation lang="zh-hant"}}\n{HEADING_WIDE}\n:::' in text
    assert f'::: {{.bbm-translation lang="zh-hant"}}\n{PROSE_WIDE}\n:::' in text
    assert f'::: {{.bbm-translation lang="zh-hant"}}\n{CODE_WIDE}\n:::' in text
    # the source blocks are the source's
    assert "# Variation: Fake Service Layer {#variation-fake-service-layer}" in text
    assert f"\n{CODE_LINE}\n" in text

    # one line, at the end of the stage, counting a pair once
    out = capsys.readouterr().out
    line = ZH_PUNCTUATION_WRITTEN.format(count=WRITTEN)
    assert line == (
        "Chinese punctuation: 6 ASCII marks next to Chinese text were written "
        "full-width (--no-zh-punctuation keeps them)."
    )
    assert out.count("Chinese punctuation:") == 1 and line in out

    # the checkpoint keeps what the model wrote
    saved = saved_translations(bundle)
    assert HEADING_RAW in saved and PROSE_RAW in saved
    assert HEADING_WIDE not in saved and PROSE_WIDE not in saved


def test_the_opt_out_keeps_the_model_s_marks(tmp_path, pandoc, chinese_format, capsys):
    bundle = prepared(tmp_path, pandoc)
    translate_bundle(
        bundle, options(chinese_format), pandoc=pandoc, zh_punctuation=False
    )

    text = bilingual(bundle)
    assert HEADING_RAW in text and PROSE_RAW in text and f"译:{CODE_LINE}" in text
    assert "（" not in text and "，" not in text
    assert "Chinese punctuation:" not in capsys.readouterr().out


@pytest.mark.parametrize("language", ["ja", "en", "japanese"])
def test_another_target_is_left_byte_for_byte(
    tmp_path, pandoc, chinese_format, capsys, language
):
    # Japanese is written with Han characters too: the language decides.
    on = prepared(tmp_path / "on", pandoc)
    off = prepared(tmp_path / "off", pandoc)
    translate_bundle(on, options(chinese_format, language), pandoc=pandoc)
    translate_bundle(
        off, options(chinese_format, language), pandoc=pandoc, zh_punctuation=False
    )

    assert on.bilingual_markdown.read_bytes() == off.bilingual_markdown.read_bytes()
    assert HEADING_RAW in bilingual(on) and PROSE_RAW in bilingual(on)
    assert "Chinese punctuation:" not in capsys.readouterr().out


def test_a_resumed_run_assembles_the_same_book_as_a_fresh_one(
    tmp_path, pandoc, chinese_format
):
    # one block per batch, so the interruption lands between two of them
    run = options(chinese_format, "zh-hant", "--batch_size", "1")
    fresh = prepared(tmp_path / "fresh", pandoc)
    translate_bundle(fresh, run, pandoc=pandoc)

    resumed = prepared(tmp_path / "resumed", pandoc)
    ChineseFake.instances = []
    ChineseFake.fail_after = 2
    with pytest.raises(PipelineError):
        translate_bundle(resumed, run, pandoc=pandoc)
    first = [text for i in ChineseFake.instances for text in i.translated]
    assert len(first) == 2  # the heading's batch and the prose's are saved

    ChineseFake.fail_after = None
    ChineseFake.instances = []
    translate_bundle(resumed, run, pandoc=pandoc)
    second = [text for i in ChineseFake.instances for text in i.translated]
    assert second and not set(first) & set(second)

    # the saved batches were written full-width as well as the new one
    assert (
        resumed.bilingual_markdown.read_bytes() == fresh.bilingual_markdown.read_bytes()
    )
    assert PROSE_WIDE in bilingual(resumed)


def test_turning_it_off_on_a_finished_book_reuses_the_translation(
    tmp_path, pandoc, chinese_format, capsys
):
    # Not part of the identity: a finished bundle is not translated (and paid
    # for) again because the flag changed.
    bundle = prepared(tmp_path, pandoc)
    translate_bundle(bundle, options(chinese_format), pandoc=pandoc)
    fingerprint = bundle.read_manifest()["translation"]["fingerprint"]
    written = bundle.bilingual_markdown.read_bytes()
    capsys.readouterr()

    ChineseFake.instances = []
    translate_bundle(
        bundle, options(chinese_format), pandoc=pandoc, zh_punctuation=False
    )

    assert [t for i in ChineseFake.instances for t in i.translated] == []
    assert "This book is already translated" in capsys.readouterr().out
    assert bundle.read_manifest()["translation"]["fingerprint"] == fingerprint
    assert bundle.bilingual_markdown.read_bytes() == written


def test_a_single_translation_heading_is_written_full_width(tmp_path, chinese_format):
    # The reading-edition loader on its own, through the CLI's md seam: with
    # --single_translate a heading's translation becomes the heading itself.
    from book_maker import cli
    from book_maker.pipeline.reading_edition import ReadingEditionMarkdownLoader

    book = write_fixture(tmp_path, BOOK)
    cli.main(
        ["--book_name", str(book), "--single_translate", *options(chinese_format)],
        markdown_loader_class=ReadingEditionMarkdownLoader,
    )

    written = (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")
    assert f"# {HEADING_WIDE} {{#variation-fake-service-layer}}" in written
    assert PROSE_WIDE in written
    assert HEADING_RAW not in written and "Variation:" not in written


def test_the_harness_translate_command_takes_the_opt_out(
    tmp_path, pandoc, chinese_format
):
    bundle = prepared(tmp_path, pandoc)
    code = pipeline_cli.main(
        [
            "--pandoc",
            pandoc,
            "translate",
            str(bundle.root),
            "--no-zh-punctuation",
            "--",
            *options(chinese_format),
        ]
    )
    assert code == 0
    assert PROSE_RAW in bilingual(bundle)


# --------------------------------------------------------------------------
# A finished bundle: tools/pdf_to_book.py punctuation
# --------------------------------------------------------------------------
BACKUP = ".work/book_bilingual.before-punctuation.md"
# An operator's edit outside the translation blocks, with the very marks the
# pass writes full-width inside them: it must survive as typed.
OPERATOR_NOTE = "編者註:保留(原樣),不改。"


def harness(*argv):
    return pipeline_cli.main(list(argv))


def ascii_book(root, pandoc, fmt, language="zh-hant", *, route_pdf=None, note=True):
    """A bundle finished with the model's ASCII marks, as one written before
    the pass existed, plus an operator's note outside the translations."""
    if route_pdf is None:
        bundle = prepared(root, pandoc)
    else:
        from book_maker.pipeline.to_epub import bundle_path

        book = write_fixture(root / "src", BOOK)
        bundle = Bundle(bundle_path(route_pdf)).create()
        import_markdown(bundle, book, pandoc=pandoc, origin=route_pdf, kind="pdf")
    translate_bundle(
        bundle, options(fmt, language), pandoc=pandoc, zh_punctuation=False
    )
    text = bilingual(bundle)
    if not note:
        return bundle, text
    assert text.count("Make the tests shorter.") == 1
    edited = text.replace(
        "Make the tests shorter.", f"Make the tests shorter. {OPERATOR_NOTE}"
    )
    bundle.bilingual_markdown.write_text(edited, encoding="utf-8")
    return bundle, edited


def untouched(bundle):
    """The bytes the pass must leave alone: the source, the checkpoint, the
    manifest."""
    return {
        name: path.read_bytes()
        for name, path in (
            ("source", bundle.source),
            ("checkpoint", bundle.work_file(TRANSLATE_STATE)),
            ("manifest", bundle.manifest_path),
        )
    }


@pytest.fixture
def nothing_translates(monkeypatch):
    """Any translator built or translation run fails the test."""

    def refuse(*args, **kwargs):
        raise AssertionError("the punctuation pass built a translator or ran one")

    monkeypatch.setattr(ChineseFake, "__init__", refuse)
    monkeypatch.setattr("book_maker.cli.main", refuse)


def test_the_pass_repairs_a_finished_bundle_and_nothing_else(
    tmp_path, pandoc, chinese_format, capsys, request
):
    bundle, edited = ascii_book(tmp_path, pandoc, chinese_format)
    before = untouched(bundle)
    request.getfixturevalue("nothing_translates")
    capsys.readouterr()

    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0

    # the translation blocks, and nothing else, byte for byte
    assert bilingual(bundle) == (
        edited.replace(HEADING_RAW, HEADING_WIDE)
        .replace(PROSE_RAW, PROSE_WIDE)
        .replace(f"译:{CODE_LINE}", CODE_WIDE)
    )
    assert f"Make the tests shorter. {OPERATOR_NOTE}" in bilingual(bundle)
    assert untouched(bundle) == before
    assert (bundle.root / BACKUP).read_text(encoding="utf-8") == edited
    out = " ".join(capsys.readouterr().out.split())
    assert (
        f"Chinese punctuation: 6 ASCII marks written full-width in "
        f"{bundle.bilingual_markdown} (2 commas, 2 parentheses, 2 others). "
        f"Rebuild the EPUB with: python -m book_maker.pipeline export {bundle.root}"
    ) in out

    # the export the message names builds the book from the repaired file
    assert harness("--pandoc", pandoc, "export", str(bundle.root)) == 0
    with zipfile.ZipFile(bundle.epub) as archive:
        book = "".join(
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.endswith(".xhtml")
        )
    assert PROSE_WIDE in book and OPERATOR_NOTE in book and PROSE_RAW not in book


def test_a_second_pass_keeps_the_first_backup(tmp_path, pandoc, chinese_format, capsys):
    bundle, edited = ascii_book(tmp_path, pandoc, chinese_format)
    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0
    capsys.readouterr()

    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert out == (
        f"Chinese punctuation: nothing to change in {bundle.bilingual_markdown}."
    )

    # an operator's later edit inside a translation, then a pass again
    repaired = bilingual(bundle)
    bundle.bilingual_markdown.write_text(
        repaired.replace(PROSE_WIDE, PROSE_WIDE + "補充:完"), encoding="utf-8"
    )
    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0
    assert PROSE_WIDE + "補充：完" in bilingual(bundle)
    assert (bundle.root / BACKUP).read_text(encoding="utf-8") == edited


def test_a_dry_run_counts_and_changes_nothing(tmp_path, pandoc, chinese_format, capsys):
    bundle, edited = ascii_book(tmp_path, pandoc, chinese_format)
    capsys.readouterr()

    assert (
        harness("--pandoc", pandoc, "punctuation", str(bundle.root), "--dry-run") == 0
    )

    assert bilingual(bundle) == edited
    assert not (bundle.root / BACKUP).exists()
    out = " ".join(capsys.readouterr().out.split())
    assert out == (
        f"Chinese punctuation: 6 ASCII marks would be written full-width in "
        f"{bundle.bilingual_markdown} (2 commas, 2 parentheses, 2 others)."
    )


@pytest.mark.parametrize("language", ["ja", "en"])
def test_another_target_is_refused(tmp_path, pandoc, chinese_format, capsys, language):
    bundle, edited = ascii_book(tmp_path, pandoc, chinese_format, language)
    capsys.readouterr()

    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 1

    out = " ".join(capsys.readouterr().out.split())
    assert (
        f"This bundle's target language is {language}; the punctuation pass is "
        f"for Chinese targets."
    ) in out
    assert bilingual(bundle) == edited
    assert not (bundle.root / BACKUP).exists()


def test_paths_with_a_space_are_quoted(tmp_path, pandoc, chinese_format, capsys):
    bundle, _ = ascii_book(tmp_path / "my books", pandoc, chinese_format)
    capsys.readouterr()
    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0
    out = capsys.readouterr().out
    assert f"in {shlex.quote(str(bundle.bilingual_markdown))} (" in out
    assert out.rstrip().endswith(f"export {shlex.quote(str(bundle.root))}")


def test_after_the_pass_a_rerun_refuses_as_after_an_edit(
    tmp_path, pandoc, chinese_format, capsys
):
    from book_maker.pipeline.to_epub import pdf_to_epub

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.7\n%not parsed by these tests\n")
    bundle, _ = ascii_book(tmp_path, pandoc, chinese_format, route_pdf=pdf, note=False)
    # untouched, the finished translation is reused, whatever the flag says
    translate_bundle(bundle, options(chinese_format), pandoc=pandoc)
    assert "This book is already translated" in capsys.readouterr().out

    assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0
    repaired = bilingual(bundle)
    assert PROSE_WIDE in repaired

    # the staged harness's translate names the export
    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, options(chinese_format), pandoc=pandoc)
    assert refused.value.detail == BILINGUAL_EDITED_EXPORT.format(
        bundle=shlex.quote(str(bundle.root))
    )
    # the route's rerun names the export and the copy beside the PDF
    with pytest.raises(PipelineError) as refused:
        pdf_to_epub(
            pdf,
            ["--book_name", str(pdf), "--to-epub", *options(chinese_format)],
            pandoc=pandoc,
            prepare_stage=lambda *a, **k: None,
            figure_stage=lambda *a, **k: None,
        )
    assert refused.value.stage == "translate"
    assert refused.value.detail == BILINGUAL_EDITED.format(
        bundle=shlex.quote(str(bundle.root)),
        bundle_epub=shlex.quote(str(bundle.epub)),
        copy=shlex.quote(str(tmp_path / "paper_bilingual.epub")),
    )
    assert bilingual(bundle) == repaired


def test_only_the_translation_blocks_outside_code_are_judged():
    text = (
        "# 標題 {#t}\n\n"
        "原文:不動(一)\n\n"
        '::: {.bbm-translation lang="zh-hant"}\n譯文:要改(一)\n:::\n\n'
        "```markdown\n"
        '::: {.bbm-translation lang="zh-hant"}\n代碼:不動(一)\n:::\n'
        "```\n\n"
        '::: {.bbm-translation lang="zh-hant"}\n未關閉:不動\n\n'
        "::: {.bbm-translation-credit}\n致謝:不動\n:::\n"
    )
    result = full_width_translations(text)
    assert result.text == text.replace("譯文:要改(一)", "譯文：要改（一）")
    assert result.total == 2
    assert full_width_translations(result.text).text == result.text


def test_a_longer_fence_and_windows_line_endings_are_kept():
    text = (
        "::::: {.bbm-translation}\r\n甲:乙\r\n:::: {.x}\r\n丙,丁\r\n::::\r\n:::::\r\n"
        "後,文\r\n"
    )
    result = full_width_translations(text)
    assert result.text == text.replace("甲:乙", "甲：乙").replace("丙,丁", "丙，丁")


@pytest.mark.parametrize("marker", ["```", "~~~"])
def test_render_and_repair_preserve_the_same_punctuation_spans(
    tmp_path, pandoc, monkeypatch, marker
):
    source = "Compare ~~~ fences."
    protected = (
        "https://example.test/資料,甲?文=乙:丙\n"
        '<span title="larger > 中文,值">內文</span>\n'
        f"> {marker}text\n> 甲,乙:丙\n> {marker}\n"
        f"- {marker}text\n{marker}\n\t甲,乙:丙\n\t{marker}\n"
        f"{marker}text\n> {marker}\n甲,乙:丙\n{marker}\n"
        "请访问https://example.com，然后,我们"
    )
    translation = f"前文,好\n{protected}\n後文,好"
    expected = translation.replace("文,好", "文，好").replace("后,我", "后，我")
    from book_maker.zh_punctuation import full_width

    assert full_width(expected).text == expected
    monkeypatch.setitem(ANSWERS, source, translation)
    fmt = register_fake_format(monkeypatch, "zhfake", ChineseFake)
    book = write_fixture(tmp_path / "src", source + "\n")
    for repair in [False, True]:
        bundle = Bundle(tmp_path / str(repair)).create()
        import_markdown(bundle, book, pandoc=pandoc)
        args = ["--pandoc", pandoc, "translate", str(bundle.root)]
        if repair:
            args.append("--no-zh-punctuation")
        assert harness(*args, "--", *options(fmt)) == 0
        count = len(ChineseFake.instances)
        if repair:
            assert translation in bilingual(bundle)
            assert harness("--pandoc", pandoc, "punctuation", str(bundle.root)) == 0
            assert len(ChineseFake.instances) == count
        assert expected in bilingual(bundle)
