"""Where a problem the Markdown check finds is: the line its block starts on.

Pandoc's `markdown` reader reports no source positions, so the check knows a
block by its count ("block 14130"), which nobody can find in a file of tens
of thousands of lines. `place_problems` gives each problem the line of the
file its block starts on, and gives none where it cannot be certain. What is
refused, and in what order, does not change.

Real Pandoc; the documents are written here.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from pipeline_helpers import pandoc_or_skip  # noqa: E402

from book_maker.pipeline import preflight  # noqa: E402
from book_maker.pipeline.errors import PipelineError  # noqa: E402
from book_maker.pipeline.preflight import inspect, place_problems  # noqa: E402


@pytest.fixture
def pandoc():
    return pandoc_or_skip()


def placed(tmp_path, pandoc, text):
    """`(kind, where)` of each problem the export's check finds in `text`."""
    report = inspect(text, root=tmp_path, pandoc=pandoc)
    place_problems(text, report, root=tmp_path, pandoc=pandoc)
    return [(problem.kind, problem.where) for problem in report.problems]


def test_each_problem_gets_its_block_s_line_in_the_check_s_order(tmp_path, pandoc):
    text = (
        "# Book\n"  # 1
        "\n"
        "Opening \x01 prose.\n"  # 3
        "\n"
        '::: {.bbm-translation lang="zh-hans"}\n'  # 5
        "译:见 [甲](missing-a.md)。\n"  # 6
        ":::\n"
        "\n"
        "See [later](#nowhere) and ![gone](assets/gone.png).\n"  # 9
        "\n"
        "- an item\n"  # 11
        "- another with [b](missing-b.md)\n"
    )
    # The raw-text checks first, then the blocks in order, then the anchors,
    # as the check has always reported them.
    assert placed(tmp_path, pandoc, text) == [
        ("control character U+0001", "line 3"),
        ("missing link target 'missing-a.md'", "line 6"),
        ("missing image 'assets/gone.png'", "line 9"),
        ("missing link target 'missing-b.md'", "line 11"),
        ("link to unknown anchor #nowhere", "line 9"),
    ]


def test_the_same_target_twice_is_placed_twice(tmp_path, pandoc):
    text = "# Notes\n\nFirst [x](gone.md).\n\nSecond [x](gone.md).\n"
    assert placed(tmp_path, pandoc, text) == [
        ("missing link target 'gone.md'", "line 3"),
        ("missing link target 'gone.md'", "line 5"),
    ]


def test_a_paragraph_straight_after_a_heading_has_its_own_line(tmp_path, pandoc):
    assert placed(tmp_path, pandoc, "# H\ntext [x](gone.md)\n") == [
        ("missing link target 'gone.md'", "line 2")
    ]


def test_code_and_definitions_do_not_move_a_line(tmp_path, pandoc):
    # A marker inside either code block would change it, and the paragraph
    # between them could then not be placed.
    text = (
        "# Book\n"
        "\n"
        "```\n"
        "x = 1\n"
        "\n"
        "y = 2\n"
        "```\n"
        "\n"
        "[ref]: https://example.com\n"
        "\n"
        "[^1]: A note.\n"
        "\n"
        "Text with a note[^1] and [z](gone.md).\n"  # 13
        "\n"
        "```\n"
        "a = 1\n"
        "\n"
        "b = 2\n"
        "```\n"
    )
    assert placed(tmp_path, pandoc, text) == [
        ("missing link target 'gone.md'", "line 13")
    ]


def test_a_block_after_a_link_definition_is_not_given_its_line(tmp_path, pandoc):
    # The definition starts no block, so the paragraph under it cannot be
    # placed by a marker; it keeps the check's own location.
    text = "# T\n\n[ref]: https://example.com\nText [z](gone.md).\n"
    assert placed(tmp_path, pandoc, text) == [
        ("missing link target 'gone.md'", 'block 2 under heading "T"')
    ]


def test_a_block_the_markers_would_change_keeps_its_location(tmp_path, pandoc):
    # A marker between two items of a loose list splits it in two: the
    # list cannot be placed for certain, the paragraph after it can.
    text = "# Book\n\n- ordinary text\n\n- [x](missing.md)\n\nLater [y](gone.md).\n"
    assert placed(tmp_path, pandoc, text) == [
        ("missing link target 'missing.md'", 'block 2 under heading "Book"'),
        ("missing link target 'gone.md'", "line 7"),
    ]


def test_without_a_second_reading_every_problem_keeps_its_location(
    tmp_path, pandoc, monkeypatch
):
    real = preflight.parse_markdown

    def no_marked_reading(executable, text):
        if "<!-- bbm-line" in text:
            raise PipelineError("pandoc exited 64: no")
        return real(executable, text)

    monkeypatch.setattr(preflight, "parse_markdown", no_marked_reading)
    text = "# Book\n\nBad \x02 byte.\n\nOne [a](gone-a.md).\n"
    assert placed(tmp_path, pandoc, text) == [
        ("control character U+0002", "line 3"),
        ("missing link target 'gone-a.md'", 'block 3 under heading "Book"'),
    ]


def test_the_source_check_s_words_are_unchanged(tmp_path, pandoc):
    report = inspect("# T\n\nSee [x](gone.md).\n", root=tmp_path, pandoc=pandoc)
    with pytest.raises(PipelineError) as refused:
        report.raise_if_problems("translate")
    assert refused.value.detail == (
        "Unsupported Markdown structure: missing link target 'gone.md' at "
        'block 2 under heading "T". Normalize the source before translation.'
    )
