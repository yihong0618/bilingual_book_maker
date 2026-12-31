"""Run impossible commands through the PDF route, up to its paid boundaries."""

from unittest.mock import Mock

import pytest

from make_book import main
from book_maker.pipeline import cli as pipeline_cli
from book_maker.pipeline import datalab, docling_parser, to_epub
from pipeline_helpers import FakeTranslator, register_fake_format, write_pdf


@pytest.mark.parametrize(
    "flags,sentence",
    [
        (
            "--api_format codex --parallel-workers 2",
            "not supported on the codex format",
        ),
        (
            "--api_format google --use_context session",
            "not implemented for the google format",
        ),
        ("--img-base-url https://vision.example", "no --img-model was given"),
        (
            "--classify-base-url https://classifier.example",
            "no --classify-model was given",
        ),
        (
            "--api_format openai --use_context session --parallel-workers 2",
            "one history is the context",
        ),
        (
            "--api_format google --use_context --parallel-workers 2",
            "keeps no per-chapter context",
        ),
        ("--ocr-replace-layer", "so it needs --pdf-ocr"),
        ("--pages 2,1", "List pages from first to last."),
        ("--api_format openai", "No API key for the openai endpoint."),
        ("--batch", "Drop the flag to translate live."),
        ("--plan-classify model", "requires an epub book"),
        ("--api_format anthropic", "--model is required"),
        ("--api_format google --model nonexistent", "has no model to choose"),
        ("--api_format qwen --model other", "unknown qwen model"),
        ("--extra_headers []", "--extra_headers must be a JSON object"),
        (
            "--api_format caiyun --key dummy --language zh-hant",
            "Caiyun does not support",
        ),
        ("--api_format tencent --language de", "TranSmart does not support"),
        ("--api_format deeplfree --language invalid", "DeepL do not support"),
        ("--api_format customapi", "customapi needs"),
        ("--api_format google --api_base https://gw.example", "fixed address"),
        ("--prompt literal", "prompt must contain"),
    ],
)
@pytest.mark.parametrize("command", ["book", "pipeline"])
def test_impossible_translation_does_not_extract_or_submit(
    tmp_path, monkeypatch, capsys, flags, sentence, command
):
    from book_maker.endpoints import FORMAT_ENV_KEYS

    for name in FORMAT_ENV_KEYS["openai"]:
        monkeypatch.delenv(name, raising=False)
    pdf = tmp_path / "book.pdf"
    write_pdf(pdf)
    extract = Mock(side_effect=AssertionError("unexpected extraction"))
    submit = Mock(side_effect=AssertionError("unexpected hosted submission"))
    monkeypatch.setattr(docling_parser, "extract_pdf", extract)
    monkeypatch.setattr(datalab, "extract_pdf", extract)
    monkeypatch.setattr(datalab, "_submit", submit)
    monkeypatch.setattr(to_epub, "find_pandoc", lambda path: "pandoc")
    if command == "book":
        with pytest.raises(SystemExit) as stopped:
            main(
                [
                    "--book_name",
                    str(pdf),
                    "--to-epub",
                    "--pdf-parser",
                    "datalab",
                    *flags.split(),
                ]
            )
        code = stopped.value.code
    else:
        monkeypatch.setattr(pipeline_cli, "find_pandoc", lambda path: "pandoc")
        args = [
            "run",
            str(pdf),
            "--output",
            str(tmp_path / "bundle"),
            "--pdf-parser",
            "datalab",
        ]
        if flags.split()[0] not in ("--img-base-url", "--pages", "--ocr-replace-layer"):
            args.append("--")
        code = pipeline_cli.main([*args, *flags.split()])
    output = " ".join(capsys.readouterr().out.split())
    assert code != 0
    assert sentence in output
    extract.assert_not_called()
    submit.assert_not_called()
    assert list(tmp_path.iterdir()) == [pdf]


@pytest.mark.parametrize("suffix", ["md", "txt", "srt", "pdf"])
@pytest.mark.parametrize("flag", ["--batch", "--batch-use"])
def test_plain_book_does_not_turn_a_batch_into_live_requests(
    tmp_path, monkeypatch, capsys, suffix, flag
):
    class BatchCapable(FakeTranslator):
        SUPPORTS_BATCH_API = True

    fmt = register_fake_format(monkeypatch, cls=BatchCapable)
    source = tmp_path / f"book.{suffix}"
    source.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello.\n", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        main(["--book_name", str(source), "--api_format", fmt, flag])
    assert stopped.value.code == 1
    assert "Drop the flag to translate live." in " ".join(
        capsys.readouterr().out.split()
    )
    assert not BatchCapable.instances
    assert list(tmp_path.iterdir()) == [source]
