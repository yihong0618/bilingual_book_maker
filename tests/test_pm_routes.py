import os
from types import SimpleNamespace

import pytest

from test_translation_resume_endpoint import FIRST, formats, pandoc, prepared
from book_maker.pipeline import cli, docling_parser, translate, to_epub, messages
from book_maker.pipeline.errors import PipelineError


@pytest.mark.parametrize("flag", ["--to-epub", "--no-zh-punctuation"])
def test_trailing(flag):
    with pytest.raises(PipelineError, match=flag):
        translate.check_options([flag])


def test_key(monkeypatch):
    monkeypatch.setenv("BBM_API_KEY", "generic-key")
    monkeypatch.setenv("BBM_XAI_API_KEY", "vendor-key")
    monkeypatch.setattr(
        docling_parser, "_structure_ask", lambda choice, options: choice
    )
    image = SimpleNamespace(img_model="vision", img_base_url=None, img_key=None)
    choice = docling_parser.image_request(
        image, translate.parse_bbm_options(["--model", "xai"])
    )
    from book_maker.endpoints import resolve_run_endpoint
    from book_maker.legacy_cli import translate_legacy_argv

    args = ["--model", "xai"]
    run = resolve_run_endpoint(translate.parse_bbm_options(args))
    assert (
        choice.key == run.bind_run_key(None, translate_legacy_argv(args).env_keys).key
    )


def test_separate_image_key(monkeypatch):
    for key in ["BBM_API_KEY", "OPENAI_API_KEY", "BBM_OPENAI_API_KEY"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        docling_parser, "_structure_ask", lambda choice, options: choice
    )
    image = SimpleNamespace(
        img_model="vision", img_base_url="https://example.org/v1", img_key="private"
    )
    assert (
        docling_parser.image_request(image, translate.parse_bbm_options([])).key
        == "private"
    )


def test_proxy(tmp_path, pandoc):
    before = os.environ.get("https_proxy")

    def prepare(*args, **kwargs):
        assert os.environ.get("https_proxy") == "http://proxy.example"
        raise PipelineError("stop")

    with pytest.raises(PipelineError, match="stop"):
        to_epub.pdf_to_epub(
            tmp_path / "a.pdf",
            ["--proxy", "http://proxy.example"],
            prepare_stage=prepare,
            pandoc=pandoc,
        )
    assert os.environ.get("https_proxy") == before


def test_unknown_language(tmp_path, pandoc):
    def prepare(*args, **kwargs):
        kwargs["before_extract"]()
        pytest.fail("reached extraction")

    with pytest.raises(PipelineError, match="language"):
        to_epub.pdf_to_epub(
            tmp_path / "a.pdf",
            ["--language", "mystery tongue"],
            prepare_stage=prepare,
            pandoc=pandoc,
        )


def test_codex(tmp_path, pandoc, monkeypatch):
    from book_maker.translator import Codex

    def login(self):
        raise ValueError("not signed in")

    monkeypatch.setattr(Codex, "preflight", login)

    def prepare(*args, **kwargs):
        kwargs["before_extract"]()
        pytest.fail("no login check")

    with pytest.raises(PipelineError, match="not signed in"):
        to_epub.pdf_to_epub(
            tmp_path / "a.pdf",
            ["--model", "codex"],
            pdf_parser="datalab",
            prepare_stage=prepare,
            pandoc=pandoc,
        )


def test_repair_no_pandoc(tmp_path, pandoc, formats, monkeypatch):
    bundle = prepared(tmp_path, pandoc)
    translate.translate_bundle(bundle, FIRST, pandoc=pandoc)
    monkeypatch.setattr(
        cli, "find_pandoc", lambda path: pytest.fail("unnecessary Pandoc")
    )
    assert cli.main(["punctuation", str(bundle.root), "--dry-run"]) == 0


def test_bad_flag(capsys):
    with pytest.raises(SystemExit):
        cli.main(["translate", "B", "--img-keey", "sensitive-value"])
    assert "sensitive-value" not in capsys.readouterr().err


def test_installed_messages():
    assert "Raw HTML" not in messages.EXPORT_UNOWNED
    assert "see docs/en" not in messages.DEVICE_NO_CUDA_BUILD
    assert ".[pdf]" not in messages.OCR_ENGINE_INSTALL["rapidocr"]


def test_reuse_skips_ocr_vision_and_translation_preflights(
    tmp_path, pandoc, monkeypatch
):
    from book_maker.pipeline import stages

    def unexpected(*args, **kwargs):
        pytest.fail("bound a client on reuse")

    monkeypatch.setattr(stages, "_verdict", lambda *a: ("extract", None, []))
    monkeypatch.setattr(stages, "check_ocr_engine", unexpected)
    monkeypatch.setattr(docling_parser, "_structure_ask", unexpected)
    for key in [
        "OPENAI_BASE_URL",
        "BBM_API_KEY",
        "OPENAI_API_KEY",
        "BBM_OPENAI_API_KEY",
    ]:
        monkeypatch.delenv(key, raising=False)

    def stop(*a):
        raise PipelineError("reused")

    with pytest.raises(PipelineError, match="reused"):
        to_epub.pdf_to_epub(
            tmp_path / "a.pdf",
            ["--language", "mystery tongue"],
            img_model="vision",
            pdf_ocr=True,
            ocr_engine="easyocr",
            pandoc=pandoc,
            figure_stage=stop,
        )


@pytest.mark.parametrize("flags", [["--no-formula-images"], ["--pdf-image-dpi", "180"]])
def test_staged_markdown_rejects_pdf_only(tmp_path, pandoc, flags, capsys):
    assert cli.main(["run", "book.md", "--output", str(tmp_path), *flags]) == 1
    assert "apply only to PDF" in capsys.readouterr().out


def test_ocr_warnings(capsys):
    cli.check_pdf_options(
        "pdf",
        cli.build_parser().parse_args(
            [
                "extract",
                "a.pdf",
                "--output",
                "b",
                "--ocr-lang",
                "fr",
                "--ocr-engine",
                "easyocr",
            ]
        ),
    )
    warnings = capsys.readouterr().out
    for flag in ("--ocr-lang", "--ocr-engine"):
        assert flag + " has no effect without --pdf-ocr" in warnings


def test_trailing_secret():
    with pytest.raises(PipelineError, match="--img-keey") as refusal:
        translate.check_options(["--img-keey=sensitive-value"])
    assert "sensitive-value" not in refusal.value.detail
