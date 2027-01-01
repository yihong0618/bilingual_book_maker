"""The subtitle loader: its own prompt, and `--prompt` on top of it.

The pair below traces to upstream PR #247, which borrowed a design from
jesselau76/srt-gpt-translator (MIT) and hard-coded the prompt that came with
it. Hard-coded is the part this fixes: the loader took `prompt_config` and
threw it away, so `--prompt` was accepted on an srt book and did nothing.

The two strings are pinned here because they are what a default run sends,
and because the timeline clause is the whole reason this loader has a prompt
of its own — a general translation prompt rewrites the block number and the
timestamps along with the line, and the file then does not parse as srt.
"""

import re

import pytest

from book_maker.loader.srt_loader import DEFAULT_PROMPT_CONFIG, SRTBookLoader

SRT = """1
00:00:01,000 --> 00:00:02,000
Hello there.

2
00:00:03,000 --> 00:00:04,000
General Kenobi.
"""


class FakeTranslator:
    """Records what the loader built it with."""

    def __init__(self, key, language, **kwargs):
        self.key = key
        self.language = language
        self.kwargs = kwargs

    def translate(self, text, needprint=True):  # pragma: no cover - unused here
        return text


@pytest.fixture
def srt_file(tmp_path):
    path = tmp_path / "subs.srt"
    path.write_text(SRT, encoding="utf-8")
    return path


def _loader(srt_file, prompt_config=None):
    return SRTBookLoader(
        str(srt_file),
        FakeTranslator,
        "k",
        False,
        "simplified chinese",
        prompt_config=prompt_config,
    )


class TestTheDefaultPrompt:
    def test_the_two_strings_are_what_a_default_run_sends(self, srt_file):
        kwargs = _loader(srt_file).translate_model.kwargs
        assert kwargs["prompt_sys_msg"] == "You are a srt subtitle file translator."
        assert kwargs["prompt_template"] == (
            "Translate the following subtitle text into {language}, but keep "
            "the subtitle number and timeline and newlines unchanged: \n{text}"
        )

    def test_the_default_is_a_usable_template(self, srt_file):
        # `{text}` and `{language}` and nothing else: the same contract the
        # CLI holds an operator's own template to
        rendered = DEFAULT_PROMPT_CONFIG["user"].format(text="x", language="zh")
        assert rendered.endswith("\nx")


class TestPromptReachesTheTranslator:
    def test_a_user_template_replaces_the_loader_default(self, srt_file):
        loader = _loader(srt_file, {"user": "Render {text} into {language}."})
        assert (
            loader.translate_model.kwargs["prompt_template"]
            == "Render {text} into {language}."
        )

    def test_a_section_the_prompt_omits_keeps_the_loader_default(self, srt_file):
        # a `--prompt` carrying only a user template must not silently drop
        # the subtitle system message with it
        loader = _loader(srt_file, {"user": "Render {text}."})
        assert (
            loader.translate_model.kwargs["prompt_sys_msg"]
            == DEFAULT_PROMPT_CONFIG["system"]
        )

    def test_a_style_section_travels_too(self, srt_file):
        loader = _loader(srt_file, {"user": "Render {text}.", "style": "Terse."})
        assert loader.translate_model.kwargs["style_note"] == "Terse."


class TestParsing:
    def test_blocks_keep_their_number_and_timeline(self, srt_file):
        loader = _loader(srt_file)
        blocks = loader._parse_srt(srt_file.read_text(encoding="utf-8"))
        assert [b["number"] for b in blocks] == ["1", "2"]
        assert blocks[0]["time"] == "00:00:01,000 --> 00:00:02,000"
        assert blocks[1]["text"] == "General Kenobi."

    def test_a_block_is_rebuilt_in_the_order_srt_wants(self, srt_file):
        loader = _loader(srt_file)
        block = loader._parse_srt(srt_file.read_text(encoding="utf-8"))[0]
        assert loader._get_block_text(block) == (
            "1\n00:00:01,000 --> 00:00:02,000\nHello there."
        )


@pytest.mark.parametrize(
    "failure,status", [(KeyboardInterrupt(), 130), (ValueError("refused"), 1)]
)
@pytest.mark.parametrize("bom", [False, True])
def test_srt_partial_resume_keeps_one_line_cue(
    srt_file, monkeypatch, failure, status, bom
):
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    srt_file.write_text(SRT, encoding="utf-8-sig" if bom else "utf-8")

    class Subtitles(FakeTranslator):
        replies = iter(
            [
                "2\nWrong order\n\n1\nAlso wrong",
                "Translated one.",
                failure,
                "2\nTranslated two.",
            ]
        )

        def translate(self, text):
            self.translated.append(text)
            reply = next(self.replies)
            if isinstance(reply, BaseException):
                raise reply
            return reply

    fmt = register_fake_format(monkeypatch, cls=Subtitles)
    argv = [
        "--book_name",
        str(srt_file),
        "--api_format",
        fmt,
        "--accumulated_num",
        "100",
    ]
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == status
    partial = srt_file.with_name("subs_bilingual_temp.srt").read_text()
    assert partial.startswith("\ufeff") == bom
    assert "Hello there.\nTranslated one." in partial and "Wrong order" not in partial
    assert len(Subtitles.instances[0].translated) == 3
    main([*argv, "--resume"])
    assert Subtitles.instances[-1].translated == ["2\nGeneral Kenobi."]
    out = srt_file.with_name("subs_bilingual.srt").read_text()
    assert out.startswith("\ufeff") == bom
    assert out.removeprefix("\ufeff") == SRT.strip().replace(
        "there.", "there.\nTranslated one."
    ).replace("Kenobi.", "Kenobi.\nTranslated two.")


def test_bom_subtitles_accept_one_answer_per_cue(srt_file, monkeypatch):
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    srt_file.write_text(SRT, encoding="utf-8-sig")

    class Answers(FakeTranslator):
        def translate(self, text):
            self.translated.append(text)
            number = text.splitlines()[0]
            return number + "\nA line.\n\nAnother line."

    fmt = register_fake_format(monkeypatch, cls=Answers)
    main(["--book_name", str(srt_file), "--api_format", fmt, "--accumulated_num", "1"])
    assert Answers.instances[-1].translated == ["1\nHello there.", "2\nGeneral Kenobi."]
    out = srt_file.with_name("subs_bilingual.srt").read_text()
    assert out.startswith("\ufeff1") and out.count("A line.\nAnother line.") == 2


@pytest.mark.parametrize("echo", [False, True])
def test_empty_and_number_only_subtitles(srt_file, monkeypatch, echo):
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    timeline = "00:00:01,000 --> 00:00:02,000"
    source = f"1\n{timeline}\n\n2\n{timeline}\n2\n\n7\n{timeline}\n1984"
    srt_file.write_text(source)

    class Answers(FakeTranslator):
        def translate(self, text):
            self.translated.append(text)
            assert len(self.translated) <= 2
            return text if echo else text.splitlines()[-1]

    fmt = register_fake_format(monkeypatch, cls=Answers)
    main(["--book_name", str(srt_file), "--api_format", fmt, "--single_translate"])
    assert Answers.instances[-1].translated == ["2\n2", "7\n1984"]
    assert srt_file.with_name("subs_bilingual.srt").read_text() == source


def test_an_empty_cue_splits_two_groups_without_buying_singles(srt_file, monkeypatch):
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    timeline = "00:00:01,000 --> 00:00:02,000"
    source = "\n\n".join(
        f"{n}\n{timeline}" + ("\nLine." if n != 3 else "") for n in range(1, 6)
    )
    srt_file.write_text(source)

    class Answers(FakeTranslator):
        def translate(self, text):
            self.translated.append(text)
            return text.replace("Line.", "Translated.")

    fmt = register_fake_format(monkeypatch, cls=Answers)
    main(
        [
            "--book_name",
            str(srt_file),
            "--api_format",
            fmt,
            "--accumulated_num",
            "500",
            "--single_translate",
        ]
    )
    assert Answers.instances[-1].translated == [
        "1\nLine.\n\n2\nLine.",
        "4\nLine.\n\n5\nLine.",
    ]
    assert srt_file.with_name("subs_bilingual.srt").read_text() == source.replace(
        "Line.", "Translated."
    )


def test_progress_bar_counts_the_cues_a_run_covers(srt_file, monkeypatch, capsys):
    from make_book import main
    from pipeline_helpers import FakeTranslator, register_fake_format

    timeline = "00:00:01,000 --> 00:00:02,000"
    # The empty cue is counted too: it is saved like any other.
    srt_file.write_text(
        "\n\n".join(
            f"{n}\n{timeline}" + ("\nLine." if n != 2 else "") for n in range(1, 7)
        )
    )

    class Answers(FakeTranslator):
        stop_at = "4"

        def translate(self, text):
            if text.startswith(self.stop_at):
                raise KeyboardInterrupt
            return text

    fmt = register_fake_format(monkeypatch, cls=Answers)
    argv = ["--book_name", str(srt_file), "--api_format", fmt]

    def progress(*flags):
        try:
            main([*argv, "--accumulated_num", "1", *flags])
        except SystemExit:
            pass
        return re.findall(r"\d/\d", capsys.readouterr().err)

    stopped = progress()
    assert (stopped[0], stopped[-1]) == ("0/6", "3/6")
    Answers.stop_at = "never"
    resumed = progress("--resume")
    assert (resumed[0], resumed[-1]) == ("3/6", "6/6")
    # A sample stops early, also over a checkpoint that already goes further.
    assert progress("--test", "--test_num", "2", "--resume")[0] == "2/2"
    assert progress("--test", "--test_num", "2")[0] == "0/2"
    assert progress("--quiet") == []


def test_single_framing_and_group_size(srt_file):
    loader = _loader(srt_file)
    loader.blocks = loader._parse_srt(SRT)
    cue = loader.blocks[:1]
    assert loader._aligned_reply("1\n1\nWords", cue) == ["Words"]
    assert loader._aligned_reply("1\n" + cue[0]["time"], cue) is None
    assert loader._aligned_reply("2\nOther", cue) is None
    assert loader._aligned_reply("1\nA\n\n2\nB", cue) is None
    loader.accumulated_num = (
        sum(len(loader._get_block_translate(c)) for c in loader.blocks) + 1
    )
    assert list(loader._cue_groups()) == [(0, 1), (1, 2)]


def test_interrupt_after_group_save_keeps_entire_reply(srt_file, monkeypatch):
    loader = _loader(srt_file)
    loader.accumulated_num = 100
    save = loader._save_progress

    def stop():
        save()
        loader._save_progress = save
        raise KeyboardInterrupt

    monkeypatch.setattr(loader, "_save_progress", stop)
    with pytest.raises(SystemExit):
        loader.make_bilingual_book()
    resumed = _loader(srt_file)
    resumed.resume = True
    resumed.accumulated_num = 100
    resumed.translate_model.translate = lambda text: pytest.fail("duplicate request")
    resumed.make_bilingual_book()


def test_incomplete_cue_is_a_command_error(srt_file):
    loader = _loader(srt_file)
    srt_file.write_text("1")
    with pytest.raises(SystemExit, match="cue 1"):
        loader.make_bilingual_book()


@pytest.mark.parametrize("invalid", ["", "   ", "1", "00:00:01,000 --> 00:00:02,000"])
def test_saved_empty_or_header_only_dialogue_is_not_replayed(srt_file, invalid):
    import json
    from book_maker.loader.plain_progress import PlainCheckpointRefused

    original = _loader(srt_file)
    original.make_bilingual_book()
    state = json.loads(original.bin_path.read_text())
    state["cues"][0]["text"] = invalid
    original.bin_path.write_text(json.dumps(state))
    resumed = _loader(srt_file)
    resumed.resume = True
    resumed.translate_model.translate = lambda text: pytest.fail("paid again")
    with pytest.raises(PlainCheckpointRefused):
        resumed.make_bilingual_book()


def test_adapter_echo_without_dialogue_is_retried(srt_file, monkeypatch):
    from book_maker import request_retry

    waits = []
    monkeypatch.setattr(request_retry, "_sleep", waits.append)
    loader = _loader(srt_file)
    replies = iter(["1\n1", "1\nFirst.", "2\nSecond."])
    loader.translate_model.translate = lambda text: next(replies)
    loader.make_bilingual_book()
    assert len(waits) == 1
    blocks = loader._parse_srt(srt_file.with_name("subs_bilingual.srt").read_text())
    assert [b["text"].splitlines()[-1] for b in blocks] == ["First.", "Second."]
