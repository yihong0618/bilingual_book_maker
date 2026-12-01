"""Full-width punctuation in the reading edition of a Chinese translation.

For a Chinese target the PDF reading edition writes ASCII marks next to
Chinese text full-width as it assembles `book_bilingual.md`: every pair the
book is made of, resumed batches included, while the saved translation keeps
what the model wrote and the translation identity does not change.
`--no-zh-punctuation` keeps the model's marks; another target is untouched.

Real Pandoc and the real CLI; only the model is fixed. The model's answers
are two lines a zh-hant book was delivered with.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from pipeline_helpers import (  # noqa: E402
    FakeTranslator,
    pandoc_or_skip,
    register_fake_format,
    write_fixture,
)

from book_maker.pipeline.bundle import TRANSLATE_STATE, Bundle  # noqa: E402
from book_maker.pipeline.errors import PipelineError  # noqa: E402
from book_maker.pipeline.importer import import_markdown  # noqa: E402
from book_maker.pipeline.messages import ZH_PUNCTUATION_WRITTEN  # noqa: E402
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


HARNESS = Path(__file__).resolve().parent.parent / "tools" / "pdf_to_book.py"


def load_harness():
    spec = importlib.util.spec_from_file_location("pdf_to_book", HARNESS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    assert "Translation reused" in capsys.readouterr().out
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
    code = load_harness().main(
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
