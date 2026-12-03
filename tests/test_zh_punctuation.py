"""ASCII punctuation next to Chinese text, written full-width.

The function edits characters in place and never re-serializes Markdown, so
each case states the whole output. Every case is also run a second time on
its own output, which must change nothing: twice is once.

The two reported lines come from a zh-hant book whose second half one model
wrote with ASCII commas and parentheses after Chinese text.
"""

import pytest

from book_maker.zh_punctuation import (
    COLON,
    COMMA,
    PARENTHESIS,
    chinese_target,
    full_width,
)

# The book's own lines, as the model wrote them.
REPORTED = [
    (
        "測試更簡短(假設我們使用的是預期行為的精簡表示法),而且只要我們願意,"
        "也可以讓測試在第一次偏離預期行為時就失敗。",
        "測試更簡短（假設我們使用的是預期行為的精簡表示法），而且只要我們願意，"
        "也可以讓測試在第一次偏離預期行為時就失敗。",
    ),
    ("變體:偽服務層(Fake Service Layer)", "變體：偽服務層（Fake Service Layer）"),
]

CHANGED = [
    # a comma after a Chinese closing mark is judged after its `）` was written
    ("甲(乙),而且", "甲（乙），而且"),
    # emphasis between the Han character and the mark, either side
    ("**粗體**,而且", "**粗體**，而且"),
    ("_斜體_:說明", "_斜體_：說明"),
    ("Service Layer,**而且**", "Service Layer，**而且**"),
    # a comma before a Han character, after Latin text
    ("Service Layer,而且", "Service Layer，而且"),
    ("真的?好!對;", "真的？好！對；"),
    ("「引文」:說明,「另一」,完", "「引文」：說明，「另一」，完"),
    ("（甲）(乙),好", "（甲）（乙），好"),
    # after a full-width stop the text is still Chinese
    ("完了。(見下文)然後", "完了。（見下文）然後"),
    ("如下：(a)甲、(b)乙", "如下：（a）甲、（b）乙"),
    ("真的！?", "真的！？"),
    # nested: an inner pair next to Chinese text is written too
    ("外(內(中文)外)後", "外（內（中文）外）後"),
    # ... an inner pair next to Latin text stays ASCII inside a written one
    ("外(Fake Service Layer(FSL))後", "外（Fake Service Layer(FSL)）後"),
    # a code span inside the parentheses is opaque, not a parenthesis
    ("代碼(`f(x)`與`g)`)後", "代碼（`f(x)`與`g)`）後"),
    # a table cell's prose is eligible; a pair never spans two cells
    (
        "| 中文(說明) | 值,好 |\n| --- | :---: |\n| 甲(乙 | 丙) |",
        "| 中文（說明） | 值，好 |\n| --- | :---: |\n| 甲(乙 | 丙) |",
    ),
    # a pair is matched within one paragraph across a soft line break
    ("中文(說明\n續行)後", "中文（說明\n續行）後"),
]

UNCHANGED = [
    # not next to Chinese text
    "C:資料",
    "下午3:00",
    "1,000",
    "比例1:2",
    "English text, (and more): fine; yes! no?",
    # the period is never changed
    "中文.句號。",
    # only after: a colon before a Han character
    "path C:資料夾",
    # the `(` after a space is not next to Chinese text
    "中文 (English)",
    # unbalanced: without its match, neither parenthesis is written
    "未配對(中文",
    "未配對中文)後",
    "甲(乙(丙",
    # a pair never spans two blocks or two list items
    "中文(說明\n\n續段)後",
    "- 項目(一\n- 項目二)",
]

PROTECTED = [
    # the `!` that opens an image right after Chinese text, and its alt
    "中文![替代,文字](image.png)",
    # a reference label that ends in a colon, and its definition
    "見[術語:]。\n\n[術語:]: https://example.com/a,b",
    # a citation and a link's text
    "[PEAA] 與[連結:文字](#target)",
    # code spans of two and three backticks
    "程式``a(中文,b)``與```x`中文,y```",
    # a tilde fence and a backtick fence
    "~~~\n中文,代碼(說明)\n~~~",
    "```python\n中文,代碼(說明)\n```",
    # indented code
    "前文\n\n    中文,縮排(代碼)",
    # a link destination with parentheses, and its title
    '[文字](https://例子.com/a(中文),c "標題(一)")',
    # an autolink and a bare URL
    "<https://example.com/中,文>",
    "見https://example.com/a(b),c",
    # an attribute block
    "標題{#id .class key=中,文}",
    # what <code> holds, and an HTML comment
    "用<code>中文,x(y)</code>與<!-- 中文,註(一) -->",
    "<pre>\n中文,代碼(說明)\n</pre>",
    # inline and display maths
    "數學$中,文$",
    "$$\n中,文(x)\n$$",
    # an escaped parenthesis and an escaped comma
    "轉義\\(中文\\)",
    "轉義\\,中",
    # the colon of a definition list
    "術語\n:   中文定義",
    # a table's delimiter row
    "| 甲 | 乙 |\n|:---|---:|",
    # a grid table is laid out by display width: left as it is
    "+------+------+\n| 中文(一) | 乙,丙 |\n+------+------+",
]


def _changes(text, expected):
    once = full_width(text)
    assert once.text == expected
    assert len(once.text) == len(text)  # in place, one for one
    assert full_width(once.text).text == once.text  # twice is once
    return once


@pytest.mark.parametrize("text,expected", REPORTED)
def test_the_reported_lines(text, expected):
    _changes(text, expected)


def test_the_reported_lines_are_counted_by_kind():
    first = full_width(REPORTED[0][0])
    assert first.counts == {PARENTHESIS: 1, COMMA: 2}
    assert first.total == 3  # a pair counts once
    second = full_width(REPORTED[1][0])
    assert second.counts == {COLON: 1, PARENTHESIS: 1}


@pytest.mark.parametrize("text,expected", CHANGED)
def test_marks_next_to_chinese_text_are_written_full_width(text, expected):
    _changes(text, expected)


@pytest.mark.parametrize("text", UNCHANGED)
def test_marks_not_next_to_chinese_text_stay(text):
    result = _changes(text, text)
    assert result.total == 0


@pytest.mark.parametrize("text", PROTECTED)
def test_markdown_syntax_is_never_touched(text):
    result = _changes(text, text)
    assert result.total == 0


def test_prose_around_protected_syntax_is_still_written():
    text = "連結[文字](https://例子.com/a(b),c)之後,好;代碼`x,y`後:完"
    _changes(text, "連結[文字](https://例子.com/a(b),c)之後，好；代碼`x,y`後：完")


def test_an_unclosed_fence_protects_the_rest():
    text = "前文,好\n\n```\n中文,代碼\n\n後文,也是代碼"
    _changes(text, "前文，好\n\n```\n中文,代碼\n\n後文,也是代碼")


def test_windows_line_endings_are_kept():
    text = "中文,好\r\n\r\n```\r\n代碼,(x)\r\n```\r\n後文,好\r\n"
    _changes(text, "中文，好\r\n\r\n```\r\n代碼,(x)\r\n```\r\n後文，好\r\n")


def test_only_a_newline_ends_a_line():
    # A form feed inside a paragraph is not a line break, so the `- ` after
    # it opens no list item and the pair around it still matches.
    feed = chr(0x0C)
    _changes(f"中文(說明{feed}- 續)後", f"中文（說明{feed}- 續）後")


def test_nothing_to_change_is_the_same_text():
    for text in ("", "plain English.", "全形，標點：已經（正確）。"):
        result = full_width(text)
        assert result.text == text and result.total == 0


@pytest.mark.parametrize(
    "language",
    [
        "zh",
        "zh-hans",
        "zh-hant",
        "zh-TW",
        "zh-Hant-TW",
        "ZH-HANS",
        "simplified chinese",
        "Traditional Chinese",
        "chinese",
        "cantonese",
    ],
)
def test_every_spelling_of_a_chinese_target_is_chinese(language):
    assert chinese_target(language)


@pytest.mark.parametrize(
    "language", ["ja", "japanese", "ko", "en", "English", "lzh", "", None, "x:y"]
)
def test_other_targets_are_not_chinese(language):
    # Japanese is written with Han characters too: the language decides
    assert not chinese_target(language)
