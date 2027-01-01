import pytest

from test_translation_resume_endpoint import (
    FIRST,
    ModelTranslator,
    formats,
    interrupted,
    pandoc,
    prepared,
)
from book_maker.pipeline import cli, translate
from book_maker.pipeline.errors import PipelineError
from book_maker.pipeline.epub_export import export_epub
from book_maker.pipeline.importer import import_markdown


def test_reused_after_resuming(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    translate.translate_bundle(bundle, FIRST, pandoc=pandoc)
    other = FIRST[:-4] + ["--language", "ja", "--batch_size", "1"]
    translate.translate_bundle(bundle, other, pandoc=pandoc)
    assert bundle.read_manifest()["translation"]["language_tag"] == "ja"


def test_stale_book(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    translate.translate_bundle(
        bundle, FIRST + ["--test", "--test_num", "2"], pandoc=pandoc
    )
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=1)
    with pytest.raises(PipelineError, match="resume"):
        export_epub(bundle, pandoc=pandoc)
    with pytest.raises(PipelineError, match="resume"):
        cli.punctuate(bundle)


def test_protect_edited_before_import(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    translate.translate_bundle(bundle, FIRST, pandoc=pandoc)
    bundle.bilingual_markdown.write_text("edited")
    old = bundle.source.read_bytes()
    other = tmp_path / "other.md"
    other.write_text("# Other\n\nNew text.")
    with pytest.raises(PipelineError):
        import_markdown(bundle, other, pandoc=pandoc)
    assert bundle.source.read_bytes() == old


def test_hide_url(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    args = list(FIRST)
    args[args.index("--api_base") + 1] = "https://example.org/v1?token=hidden-value"
    translate.translate_bundle(bundle, args, pandoc=pandoc)
    assert "hidden-value" not in bundle.manifest_path.read_text()


def test_old_address_reuse(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    translate.translate_bundle(bundle, FIRST, pandoc=pandoc)
    identity = bundle.read_manifest()["translation"]["options"]
    for pair in identity:
        if pair[0] == "api_base":
            pair[1] = "https://private-token@example.org/v1"
    bundle.update_manifest(
        translation={
            "options": identity,
            "fingerprint": translate._fingerprint(bundle, identity),
        }
    )
    translate.translate_bundle(
        bundle, FIRST, pandoc=pandoc, main=lambda *a, **k: pytest.fail("rebilled")
    )
    assert "private-token" not in bundle.manifest_path.read_text()


def test_no_live_dispatch_over_receipts(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=1)
    path = translate.state_path_beside(bundle.work_file(translate.TRANSLATE_STATE))
    path.write_text('{"batches":[{"id":"submitted"}]}')
    before = bundle.manifest_path.read_bytes()
    with pytest.raises(PipelineError, match="--batch-api"):
        translate.translate_bundle(
            bundle, FIRST, pandoc=pandoc, main=lambda *a, **k: pytest.fail("live")
        )
    assert before == bundle.manifest_path.read_bytes()


def test_edit_during_prepare_stops_before_figure_redraw(tmp_path, pandoc, formats):
    from book_maker.pipeline import to_epub

    def prepare(bundle, *args, **kwargs):
        bundle.create()
        bundle.bilingual_markdown.write_text("edited during extraction")

    with pytest.raises(PipelineError, match="Bilingual Markdown was edited"):
        to_epub.pdf_to_epub(
            tmp_path / "book.pdf",
            FIRST,
            pandoc=pandoc,
            prepare_stage=prepare,
            figure_stage=lambda *args: pytest.fail("redrew figures for an edited book"),
        )
