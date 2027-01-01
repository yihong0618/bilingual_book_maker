"""An interrupted bundle translation resumed on another endpoint.

A quota spent on one endpoint, the rest of the book on another (lead
261130): the saved batches are cut from the source alone and the session
window starts fresh on every resume, so an interrupted bundle resumes when
only the endpoint -- format, model, address, key, proxy, headers, provider
-- changed. Everything the model is asked must still match, a finished
translation is reused even on another model, and a credential is never
shown. The real bundle, CLI, Markdown loader and Pandoc; only the two
models are fixed, each answering in its own words so a book shows which one
translated each block.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from pipeline_helpers import (  # noqa: E402
    FIXTURE,
    FakeTranslator,
    pandoc_or_skip,
    register_fake_format,
    write_fixture,
)

from book_maker.pipeline.bundle import (
    TRANSLATE_RESULT,
    TRANSLATE_STATE,
    Bundle,
)  # noqa: E402
from book_maker.pipeline.errors import PipelineError  # noqa: E402
from book_maker.pipeline.importer import import_markdown  # noqa: E402
from book_maker.pipeline.messages import (  # noqa: E402
    MESSAGE_BATCHES_PENDING,
    EARLIER_PROMPT_UNFINISHED,
    SETTINGS_CHANGED,
)
from book_maker.pipeline.translate import translate_bundle  # noqa: E402


class ModelTranslator(FakeTranslator):
    """The suite's fake, taking a model as the LLM formats do."""

    instances = []

    def set_model_list(self, names):
        self.model_name = names[0]


class OtherTranslator(ModelTranslator):
    """The second endpoint: the same rule, its own mark."""

    instances = []

    def _answer(self, text):
        return super()._answer(text).replace("译:", "另:")


class ThirdTranslator(ModelTranslator):
    instances = []

    def _answer(self, text):
        return super()._answer(text).replace("译:", "三:")


# One block per batch, so an interruption lands on a batch boundary.
COMMON = ["--language", "zh-hans", "--batch_size", "1"]
FIRST = [
    "--api_format",
    "faketest",
    "--model",
    "model-a",
    "--api_base",
    "http://a.example/v1",
    "--key",
    "key-a-secret",
] + COMMON
# A quota switch: another format, model and key, no address.
SECOND = [
    "--api_format",
    "fakeother",
    "--model",
    "model-b",
    "--key",
    "key-b-secret",
] + COMMON
THIRD = ["--api_format", "fakethird", "--model", "model-c"] + COMMON


@pytest.fixture
def pandoc():
    return pandoc_or_skip()


@pytest.fixture
def formats(monkeypatch):
    from book_maker import cli

    register_fake_format(monkeypatch, "faketest", ModelTranslator)
    register_fake_format(monkeypatch, "fakeother", OtherTranslator)
    register_fake_format(monkeypatch, "fakethird", ThirdTranslator)
    # Formats that take --model and --api_base, as the endpoints a quota
    # sends a book between do.
    monkeypatch.setattr(
        cli, "LLM_FORMATS", cli.LLM_FORMATS + ("faketest", "fakeother", "fakethird")
    )
    monkeypatch.setattr("book_maker.compat.LLM_FORMATS", cli.LLM_FORMATS)


def prepared(tmp_path, pandoc):
    book = write_fixture(tmp_path / "src", FIXTURE)
    bundle = Bundle(tmp_path / "bundle").create()
    import_markdown(bundle, book, pandoc=pandoc)
    return bundle


def translated(cls):
    return [text for instance in cls.instances for text in instance.translated]


def interrupted(bundle, options, pandoc, cls, after):
    cls.fail_after = after
    with pytest.raises(PipelineError) as stopped:
        translate_bundle(bundle, options, pandoc=pandoc)
    assert "stopped before finishing" in stopped.value.detail
    cls.fail_after = None
    assert bundle.work_file(TRANSLATE_STATE).is_file()


def manifest_text(bundle):
    return bundle.manifest_path.read_text(encoding="utf-8")


def test_an_interrupted_translation_resumes_on_another_endpoint(
    tmp_path, pandoc, formats, capsys
):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    first = translated(ModelTranslator)
    assert len(first) == 2
    capsys.readouterr()

    translate_bundle(bundle, SECOND, pandoc=pandoc)

    second = translated(OtherTranslator)
    assert second, "the resumed run translated nothing"
    assert not set(first) & set(second), "already-translated blocks were repaid"
    body = bundle.bilingual_markdown.read_text(encoding="utf-8")
    # The kept batches are the first endpoint's words, the rest the second's
    # (each mark's colon written full-width for the Chinese target).
    assert body.count("译：") == 2
    assert "另：" in body
    assert bundle.stage_status("translate") == "completed"

    out = capsys.readouterr().out
    assert "Resuming on another endpoint" in out
    assert "api_format: faketest -> fakeother" in out
    assert "model: model-a -> model-b" in out
    # An address and a key are named, never shown.
    assert "api_base changed" in out and "a.example" not in out
    assert "key changed" in out
    assert "key-a-secret" not in out and "key-b-secret" not in out

    translation = json.loads(manifest_text(bundle))["translation"]
    entry, last = translation["endpoint_history"]
    assert entry["count"] == 2 and entry["first_part"] == [0, 0]
    assert all("parts" not in row for row in translation["endpoint_history"])
    state = json.loads(bundle.work_file(TRANSLATE_STATE).read_bytes())
    assert state["endpoint_history"][0]["parts"] == [[0, 0], [0, 1]]
    assert last["model"] == "model-b"
    assert "Translated by model-a, model-b," in body
    result = json.loads(bundle.work_file(TRANSLATE_RESULT).read_text())
    assert result["endpoint_history"] == translation["endpoint_history"]
    assert result["translator"] == "model-a, model-b"
    endpoint = dict(entry["endpoint"])
    assert endpoint["api_format"] == "faketest"
    assert endpoint["model"] == "model-a"
    assert endpoint["api_base"].startswith("sha256:")
    assert endpoint["key"].startswith("sha256:")
    assert "a.example" not in manifest_text(bundle)
    assert "key-a-secret" not in manifest_text(bundle)
    assert "key-b-secret" not in manifest_text(bundle)
    assert dict(map(tuple, translation["options"]))["model"] == "model-b"


def test_a_second_interruption_keeps_the_history_and_repays_nothing(
    tmp_path, pandoc, formats, capsys
):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    interrupted(bundle, SECOND, pandoc, OtherTranslator, after=2)
    capsys.readouterr()

    # The same endpoint again: a plain resume, no new history entry. (The
    # count is cumulative, so it stops before its first text: an interruption
    # inside a batch loses that batch whatever the endpoint.)
    interrupted(bundle, SECOND, pandoc, OtherTranslator, after=2)
    assert "Resuming on another endpoint" not in capsys.readouterr().out
    history = json.loads(manifest_text(bundle))["translation"]["endpoint_history"]
    assert [e["model"] for e in history] == ["model-a", "model-b"]

    translate_bundle(bundle, THIRD, pandoc=pandoc)

    a, b, c = (
        translated(cls) for cls in (ModelTranslator, OtherTranslator, ThirdTranslator)
    )
    assert len(a) == 2 and len(b) == 2 and c
    assert len(set(a + b + c)) == len(a) + len(b) + len(c), "a block was repaid"
    body = bundle.bilingual_markdown.read_text(encoding="utf-8")
    assert body.count("译：") == 2 and "另：" in body and "三：" in body
    history = json.loads(manifest_text(bundle))["translation"]["endpoint_history"]
    assert [e["model"] for e in history] == ["model-a", "model-b", "model-c"]


@pytest.mark.parametrize("mixed", [False, True])
def test_finished_endpoint_reuse_and_explicit_redo(
    tmp_path, pandoc, formats, capsys, mixed, monkeypatch
):
    from book_maker.pipeline.cli import main

    bundle = prepared(tmp_path, pandoc)
    if mixed:
        interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    translate_bundle(bundle, SECOND, pandoc=pandoc)
    finished = bundle.bilingual_markdown.read_text(encoding="utf-8")
    OtherTranslator.instances = []
    capsys.readouterr()

    translate_bundle(bundle, SECOND, pandoc=pandoc)
    assert "This book is already translated" in capsys.readouterr().out
    assert not translated(OtherTranslator)
    assert bundle.bilingual_markdown.read_text(encoding="utf-8") == finished

    before = manifest_text(bundle)
    with monkeypatch.context() as patch:

        def no_key(*args, **kwargs):
            pytest.fail("a finished book asked for a key")

        patch.setattr("book_maker.endpoints.resolve_api_key", no_key)
        assert main(["translate", str(bundle.root), "--", *THIRD]) == 0
    out = " ".join(capsys.readouterr().out.split())
    models = "model-a, model-b" if mixed else "model-b"
    assert (
        f"by {models}" in out
        and "Delete book_bilingual.md in the bundle to translate it again" in out
    )
    assert manifest_text(bundle) == before
    assert not ThirdTranslator.instances
    bundle.bilingual_markdown.unlink()
    assert main(["translate", str(bundle.root), "--", *THIRD]) == 0
    saved = json.loads(bundle.work_file(TRANSLATE_STATE).read_text())["results"]
    assert len(translated(ThirdTranslator)) == sum(map(len, saved))
    assert "三：" in bundle.bilingual_markdown.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "extra",
    [
        ["--language", "ja"],
        ["--batch_size", "3"],
        ["--use_context"],
        ["--extra_body", '{"reasoning_effort": "low"}'],
        ["--temperature", "0.3"],
    ],
    ids=["language", "chunking", "context", "extra-body", "temperature"],
)
def test_an_endpoint_change_with_anything_else_is_still_refused(
    tmp_path, pandoc, formats, extra
):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    before = manifest_text(bundle)
    state = bundle.work_file(TRANSLATE_STATE).read_bytes()

    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, SECOND + extra, pandoc=pandoc)
    assert refused.value.detail == SETTINGS_CHANGED
    assert manifest_text(bundle) == before
    assert bundle.work_file(TRANSLATE_STATE).read_bytes() == state
    assert not translated(OtherTranslator)


def test_an_endpoint_change_over_an_edited_source_is_refused(tmp_path, pandoc, formats):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    bundle.source.write_text(
        bundle.source.read_text(encoding="utf-8").replace("Chapter One", "Chapter Two"),
        encoding="utf-8",
    )
    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, SECOND, pandoc=pandoc)
    assert refused.value.detail == SETTINGS_CHANGED


def test_an_endpoint_change_over_an_edited_prompt_file_is_refused(
    tmp_path, pandoc, formats
):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Translate to {language}: {text}", encoding="utf-8")
    bundle = prepared(tmp_path, pandoc)
    interrupted(
        bundle, FIRST + ["--prompt", str(prompt)], pandoc, ModelTranslator, after=2
    )
    prompt.write_text("Render into {language}: {text}", encoding="utf-8")
    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, SECOND + ["--prompt", str(prompt)], pandoc=pandoc)
    assert refused.value.detail == SETTINGS_CHANGED


@pytest.mark.parametrize(
    "options",
    [None, "not a list", [["model", "model-a", "extra"]], [{"model": "model-a"}]],
    ids=["missing", "not-a-list", "bad-pair", "not-pairs"],
)
def test_recorded_options_that_prove_nothing_refuse_an_endpoint_change(
    tmp_path, pandoc, formats, options
):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    data = json.loads(manifest_text(bundle))
    if options is None:
        del data["translation"]["options"]
    else:
        data["translation"]["options"] = options
    bundle.manifest_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, SECOND, pandoc=pandoc)
    assert refused.value.detail == SETTINGS_CHANGED


def test_recorded_options_that_do_not_make_the_recorded_fingerprint_are_refused(
    tmp_path, pandoc, formats
):
    # A manifest whose options were rewritten to look like today's apart from
    # the endpoint proves nothing: they are checked against the fingerprint.
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    data = json.loads(manifest_text(bundle))
    data["translation"]["options"] = [
        entry for entry in data["translation"]["options"] if entry[0] != "batch_size"
    ]
    bundle.manifest_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, SECOND[:-2], pandoc=pandoc)
    assert refused.value.detail == SETTINGS_CHANGED


def test_a_key_in_the_address_is_never_shown_or_kept(tmp_path, pandoc, formats, capsys):
    # A gateway that takes its key in the query string: the address is a
    # credential the user:password check does not see (Astra review 261130).
    first = list(FIRST)
    first[first.index("http://a.example/v1")] = "http://a.example/v1?api_key=topsecret"
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, first, pandoc, ModelTranslator, after=2)
    capsys.readouterr()

    translate_bundle(bundle, SECOND, pandoc=pandoc)

    assert "topsecret" not in capsys.readouterr().out
    assert "topsecret" not in manifest_text(bundle)


def test_an_equal_value_spelled_otherwise_is_not_an_endpoint_switch(
    tmp_path, pandoc, formats, capsys
):
    # 0.0 and -0.0 are equal numbers but different fingerprints: compared as
    # the fingerprint serializes them, and with no endpoint entry changed,
    # this is a settings change, not a switch with nothing in it.
    bundle = prepared(tmp_path, pandoc)
    interrupted(
        bundle, FIRST + ["--temperature", "0.0"], pandoc, ModelTranslator, after=2
    )
    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, FIRST + ["--temperature", "-0.0"], pandoc=pandoc)
    assert refused.value.detail == SETTINGS_CHANGED
    assert "Resuming on another endpoint" not in capsys.readouterr().out


@pytest.mark.parametrize("checkpoint", [True, False], ids=["checkpoint", "killed"])
@pytest.mark.parametrize(
    "retry", ["endpoint", "language", "same"], ids=["endpoint", "language", "same"]
)
def test_message_batches_from_the_old_settings_refuse_any_change(
    tmp_path, pandoc, formats, checkpoint, retry
):
    # `--batch-api` keeps its submitted batches beside the resume file, bound
    # to the settings that submitted them: collected with those, or given up.
    # A kill during the batch wait leaves no Markdown checkpoint, only the
    # batch file (Astra re-check 261130): refused all the same.
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    if not checkpoint:
        bundle.work_file(TRANSLATE_STATE).unlink()
    batches = bundle.work_file("translate.state.claude-batch.json")
    batches.write_text('{"endpoint": "a", "model": "model-a"}', encoding="utf-8")
    before = manifest_text(bundle)
    options = {
        "endpoint": SECOND,
        "language": FIRST[:-4] + ["--language", "ja", "--batch_size", "1"],
        "same": FIRST,
    }[retry]

    if retry == "same":
        # No queue is attached: even unchanged settings cannot safely
        # switch to live requests with an unverified receipt.
        with pytest.raises(PipelineError, match="--batch-api"):
            translate_bundle(bundle, options, pandoc=pandoc)
        assert not translated(OtherTranslator)
        return
    with pytest.raises(PipelineError) as refused:
        translate_bundle(bundle, options, pandoc=pandoc)
    assert refused.value.detail == MESSAGE_BATCHES_PENDING.format(path=batches)
    assert manifest_text(bundle) == before
    assert not translated(OtherTranslator)


@pytest.mark.parametrize("legacy", ["none", "unknown", "older_history"])
def test_only_saved_work_is_attributed_after_a_switch(
    tmp_path, pandoc, formats, legacy
):
    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    path = bundle.work_file(TRANSLATE_STATE)
    checkpoint = json.loads(path.read_bytes())
    manifest = bundle.read_manifest()
    if legacy != "none":
        # The old format saved results without the model that produced them.
        checkpoint.pop("endpoint_history")
        path.write_text(json.dumps(checkpoint), encoding="utf-8")
    # A manifest can lag a successful checkpoint replacement.
    manifest["translation"].pop("endpoint_history", None)
    if legacy == "older_history":
        manifest["translation"]["endpoint_history"] = [
            {"endpoint": [["model_list", "first,second"]], "replaced_at": "earlier"}
        ]
    bundle.write_manifest(manifest)
    interrupted(bundle, SECOND, pandoc, OtherTranslator, after=0)
    translate_bundle(bundle, THIRD, pandoc=pandoc)
    result = json.loads(bundle.work_file(TRANSLATE_RESULT).read_text())
    producers = [e["model"] for e in result["endpoint_history"] if "model" in e]
    assert producers == (["model-a", "model-c"] if legacy == "none" else ["model-c"])
    expected = {
        "none": "model-a, model-c",
        "unknown": "model-c",
        "older_history": "first, second, model-c",
    }[legacy]
    assert result["translator"] == expected
    assert f"Translated by {expected}," in bundle.bilingual_markdown.read_text()
    assert not set(translated(ModelTranslator)) & set(translated(ThirdTranslator))


def test_a_failed_checkpoint_replacement_does_not_publish_a_model(
    tmp_path, pandoc, formats, monkeypatch
):
    import os

    bundle = prepared(tmp_path, pandoc)
    replace = os.replace

    def fail_at_checkpoint(source, target):
        if Path(target) == bundle.work_file(TRANSLATE_STATE):
            raise OSError("injected checkpoint failure")
        return replace(source, target)

    monkeypatch.setattr(os, "replace", fail_at_checkpoint)
    with pytest.raises(PipelineError, match="injected checkpoint failure"):
        translate_bundle(bundle, FIRST, pandoc=pandoc)
    assert translated(ModelTranslator)
    assert not bundle.work_file(TRANSLATE_STATE).is_file()
    assert bundle.read_manifest()["translation"]["endpoint_history"] == []


@pytest.mark.parametrize("missing_image", [False, True])
def test_settings_refusal_precedes_preflight_and_any_manifest_write(
    tmp_path, pandoc, formats, monkeypatch, capsys, missing_image
):
    from book_maker.pipeline.cli import main

    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    if missing_image:
        (bundle.assets / "plate.png").unlink()
    before = manifest_text(bundle)

    def unexpected(*args, **kwargs):
        pytest.fail("refusal ran preflight or wrote the manifest")

    monkeypatch.setattr("book_maker.pipeline.translate.inspect", unexpected)
    monkeypatch.setattr(Bundle, "write_manifest", unexpected)
    assert main(["translate", str(bundle.root), "--", *SECOND, "--language", "ja"]) == 1
    assert SETTINGS_CHANGED in " ".join(capsys.readouterr().out.split())
    assert manifest_text(bundle) == before and not OtherTranslator.instances


def test_finished_implicit_gateway_bundle_reuses_the_historical_digest(
    tmp_path, pandoc, monkeypatch
):
    from book_maker.endpoints import ROUTE_DICT
    from book_maker.pipeline.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "bbm_providers.json").write_text(
        json.dumps(
            {
                "providers": {
                    "implicit": {
                        "api_style": "openai",
                        "default_models": ["orcarouter"],
                        "env_key": "KEY_3",
                    }
                }
            }
        )
    )
    monkeypatch.setitem(ROUTE_DICT, "orcarouter", ModelTranslator)
    monkeypatch.setenv("KEY_3", "fixture")
    bundle = prepared(tmp_path, pandoc)
    args = ["translate", str(bundle.root), "--", "--provider", "implicit"]
    assert main(args) == 0
    manifest = bundle.read_manifest()
    options = dict(manifest["translation"]["options"])
    assert (
        options["provider_config"]
        == "10de36a613ca29ca970004be6162c0353d3328cc226403ade8dbb5601cc04770"
    )
    before = list(translated(ModelTranslator))
    assert before
    monkeypatch.delenv("KEY_3")
    assert main(args) == 0
    assert translated(ModelTranslator) == before
    assert bundle.read_manifest()["translation"] == manifest["translation"]


@pytest.mark.parametrize("switch_endpoint", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_earlier_prompt_work_is_preserved_without_a_key(
    tmp_path, monkeypatch, pandoc, capsys, switch_endpoint, interrupted
):
    from book_maker.pipeline import translate
    from book_maker.pipeline.cli import main
    from book_maker.pipeline.messages import FINISHED_EARLIER_PROMPT_REUSED
    from book_maker.translator import base_translator, claude_translator
    from test_claude_message_batches import FakeAnthropic, message, translate_content

    bundle = Bundle(tmp_path / "bundle").create()
    bundle.source.write_text(
        "# First\n\nA paragraph.\n\nAnother paragraph.\n", encoding="utf-8"
    )
    bundle.set_stage("import", "completed")
    args = [
        "translate",
        str(bundle.root),
        "--",
        "--api_format",
        "anthropic",
        "--model",
        "model-a",
        "--language",
        "zh-hans",
        "--batch_size",
        "1",
    ]
    current = base_translator.BUILTIN_PROMPT
    earlier = dict(
        current,
        system=current["system"].replace(
            "faithful and fluent", "accurate, faithful, and fluent"
        ),
    )

    def answer(params):
        if interrupted and len(fake.live) == 2:
            raise KeyboardInterrupt
        return message(translate_content(params["messages"][-1]["content"]))

    fake = FakeAnthropic(answer)
    monkeypatch.setattr(claude_translator, "Anthropic", lambda **kwargs: fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with monkeypatch.context() as previous:
        previous.setattr(translate, "IDENTITY_VERSION", 1)
        previous.setattr(base_translator, "BUILTIN_PROMPT", earlier)
        assert main(args) == (130 if interrupted else 0)
    assert fake.live and all(
        "accurate, faithful" in call["system"] for call in fake.live
    )
    assert bundle.read_manifest()["translation"]["fingerprint"] == (
        "b85f64b48dc7d4e130c5b258981c617b71a8b5e27b25597aba0f320ae3fdd025"
    )
    before = manifest_text(bundle)
    state = bundle.work_file(TRANSLATE_STATE).read_bytes()
    old_calls = list(fake.live)
    if not interrupted:
        book = bundle.bilingual_markdown.read_bytes()
        result = bundle.work_file(TRANSLATE_RESULT).read_bytes()
    if switch_endpoint:
        args[args.index("--model") + 1] = "model-b"
    capsys.readouterr()
    with monkeypatch.context() as reuse:
        reuse.delenv("ANTHROPIC_API_KEY")

        def no_key(*args, **kwargs):
            pytest.fail("checking a saved translation requested a credential")

        reuse.setattr("book_maker.endpoints.resolve_api_key", no_key)
        assert main(args) == (1 if interrupted else 0)
    out = " ".join(capsys.readouterr().out.split())
    assert fake.live == old_calls and manifest_text(bundle) == before
    assert bundle.work_file(TRANSLATE_STATE).read_bytes() == state
    if interrupted:
        import shlex

        assert (
            EARLIER_PROMPT_UNFINISHED.format(
                path=shlex.quote(str(bundle.work_file(TRANSLATE_STATE)))
            )
            in out
        )
        assert not bundle.bilingual_markdown.exists()
        return

    assert FINISHED_EARLIER_PROMPT_REUSED.format(models="model-a") in out
    assert out.count("Delete book_bilingual.md") == 1
    assert bundle.bilingual_markdown.read_bytes() == book
    assert bundle.work_file(TRANSLATE_RESULT).read_bytes() == result
    bundle.bilingual_markdown.unlink()
    fake.live.clear()
    assert main(args) == 0
    assert [call["messages"] for call in fake.live] == [
        call["messages"] for call in old_calls
    ]
    assert all(
        call["model"] == ("model-b" if switch_endpoint else "model-a")
        for call in fake.live
    )
    assert all(
        call["system"]
        == old["system"].replace(
            "accurate, faithful, and fluent", "faithful and fluent"
        )
        for call, old in zip(fake.live, old_calls)
    )
    saved = bundle.read_manifest()["translation"]
    assert dict(saved["options"])["identity_version"] == 2
    assert (
        saved["fingerprint"]
        != "b85f64b48dc7d4e130c5b258981c617b71a8b5e27b25597aba0f320ae3fdd025"
    )


@pytest.mark.parametrize("case", ["unchanged", "switch", "finished-resume", "earlier"])
def test_replacing_the_named_missing_asset_resumes_saved_work(
    tmp_path, pandoc, formats, capsys, monkeypatch, case
):
    from book_maker.pipeline.cli import main

    bundle = prepared(tmp_path, pandoc)
    interrupted(bundle, FIRST, pandoc, ModelTranslator, after=2)
    if case in ("finished-resume", "earlier"):
        with monkeypatch.context() as previous:
            if case == "earlier":
                # Produce a clean finish at the earlier identity.
                bundle.work_file(TRANSLATE_STATE).unlink()
                previous.setattr("book_maker.pipeline.translate.IDENTITY_VERSION", 1)
            translate_bundle(bundle, FIRST, pandoc=pandoc)
    asset = bundle.assets / "plate.png"
    original = asset.read_bytes()
    asset.unlink()
    manifest = manifest_text(bundle)
    prefix = translated(ModelTranslator)
    capsys.readouterr()
    args = [
        "translate",
        str(bundle.root),
        "--",
        *(FIRST if case == "unchanged" else SECOND),
    ]
    assert main(args) == 1
    out = capsys.readouterr().out
    assert "assets/plate.png" in out and "back to resume" in out
    assert manifest_text(bundle) == manifest and translated(ModelTranslator) == prefix
    asset.write_bytes(original)
    assert main(args) == 0
    assert not set(prefix) & set(translated(ModelTranslator)[len(prefix) :])


def test_provider_notices_print_once_per_bundle_run(
    tmp_path, pandoc, formats, monkeypatch, capsys
):
    from book_maker import provider_loader
    from book_maker.pipeline.cli import main

    monkeypatch.chdir(tmp_path)
    example = tmp_path / "example.json"
    example.write_text(
        json.dumps(
            {
                "providers": {
                    "fixture": {
                        "api_style": "openai",
                        "base_url": "https://producer.example",
                        "default_models": ["m"],
                        "env_key": "FIXTURE_KEY",
                    }
                }
            }
        )
    )
    monkeypatch.setattr(provider_loader, "EXAMPLE_CONFIG_PATH", example)
    monkeypatch.setitem(
        __import__("book_maker.translator", fromlist=["FORMAT_DICT"]).FORMAT_DICT,
        "openai",
        ModelTranslator,
    )
    bundle = prepared(tmp_path, pandoc)
    argv = [
        "translate",
        str(bundle.root),
        "--",
        "--provider",
        "fixture",
        "--api_base",
        "https://other.example",
        "--key",
        "fixture",
    ]
    for _ in range(2):
        assert main(argv) == 0
        output = " ".join(capsys.readouterr().out.split())
        assert (
            output.count("using the shipped") == 1
            and output.count("its key variable is not read") == 1
        )


@pytest.mark.parametrize("batches", [False, True])
def test_earlier_prompt_without_checkpoint_starts_fresh_unless_batches_pending(
    tmp_path, pandoc, formats, monkeypatch, capsys, batches
):
    from book_maker.pipeline.cli import main
    from book_maker.translator.claude_batch import state_path_beside

    bundle = prepared(tmp_path, pandoc)
    with monkeypatch.context() as older:
        older.setattr("book_maker.pipeline.translate.IDENTITY_VERSION", 1)
        interrupted(bundle, FIRST, pandoc, ModelTranslator, after=1)
    state = bundle.work_file(TRANSLATE_STATE)
    state.unlink()
    if batches:
        state_path_beside(state).write_text("{}")
    before = manifest_text(bundle)
    count = len(translated(ModelTranslator))
    capsys.readouterr()
    assert main(["translate", str(bundle.root), "--", *FIRST]) == (1 if batches else 0)
    if batches:
        assert (
            MESSAGE_BATCHES_PENDING.format(path=state_path_beside(state))
            in capsys.readouterr().out
        )
        assert (
            manifest_text(bundle) == before
            and len(translated(ModelTranslator)) == count
        )
    else:
        assert (
            translated(ModelTranslator)[count : count + 1]
            == translated(ModelTranslator)[:1]
        )
        assert (
            dict(bundle.read_manifest()["translation"]["options"])["identity_version"]
            == 2
        )


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize(
    "choice", ["file", "variables", "google", "empty user", "other route"]
)
def test_version_upgrade_depends_on_the_prompt_the_route_used(
    tmp_path, pandoc, formats, monkeypatch, capsys, choice, finished
):
    from book_maker.pipeline.cli import main
    from book_maker.translator import FORMAT_DICT

    fmt = "google" if choice == "google" else "openai"
    StandIn = ModelTranslator

    class OfflineRoute(FORMAT_DICT[fmt]):
        def __new__(cls, *args, **kwargs):
            return StandIn(*args, **kwargs)

    monkeypatch.setitem(FORMAT_DICT, fmt, OfflineRoute)
    options = ["--api_format", fmt, "--key", "fixture", *COMMON]
    if choice == "file":
        prompt = tmp_path / "pair.json"
        prompt.write_text(
            json.dumps({"user": "Custom: {text}", "system": "Custom system."})
        )
        options += ["--prompt", str(prompt)]
    elif choice == "empty user":
        monkeypatch.setenv("BBM_CHATGPTAPI_USER_MSG_TEMPLATE", "")
    elif choice == "other route":
        from book_maker.prompt_options import GEMINI_PROMPT_ENV_MAP

        monkeypatch.setenv(GEMINI_PROMPT_ENV_MAP["system"], "Other system.")
    elif choice == "variables":
        monkeypatch.setenv("BBM_CHATGPTAPI_USER_MSG_TEMPLATE", "Render: {text}")
        monkeypatch.setenv("BBM_CHATGPTAPI_SYS_MSG", "Fixture context.")
    bundle = prepared(tmp_path, pandoc)
    with monkeypatch.context() as older:
        older.setattr("book_maker.pipeline.translate.IDENTITY_VERSION", 1)
        if finished:
            translate_bundle(bundle, options, pandoc=pandoc)
        else:
            interrupted(bundle, options, pandoc, StandIn, after=2)
    before = list(translated(StandIn))
    capsys.readouterr()
    code = main(["translate", str(bundle.root), "--", *options])
    output = capsys.readouterr().out
    if choice in ("empty user", "other route"):
        assert code == (0 if finished else 1)
        assert "earlier built-in prompt" in output
        assert translated(StandIn) == before
        return
    assert code == 0
    assert (
        "earlier built-in prompt" not in output
        and "Resuming on another endpoint" not in output
    )
    after = translated(StandIn)[len(before) :]
    assert bool(after) != finished and not set(before) & set(after)


@pytest.mark.parametrize("different", ["source", "language", "glossary", "prompt"])
def test_finished_earlier_bundle_retranslates_another_difference(
    tmp_path, pandoc, formats, monkeypatch, capsys, different
):
    from book_maker.pipeline.cli import main

    bundle = prepared(tmp_path, pandoc)
    options = list(FIRST)
    with monkeypatch.context() as older:
        older.setattr("book_maker.pipeline.translate.IDENTITY_VERSION", 1)
        translate_bundle(bundle, options, pandoc=pandoc)
    before = list(translated(ModelTranslator))
    if different == "source":
        bundle.source.write_text(
            bundle.source.read_text() + "\n\nAn additional paragraph."
        )
    elif different == "language":
        options[options.index("--language") + 1] = "de"
    elif different == "glossary":
        glossary = tmp_path / "glossary.txt"
        glossary.write_text("Example → Sample\n")
        options += ["--glossary", str(glossary)]
    else:
        options += ["--prompt", "Render: {text}"]
    capsys.readouterr()
    assert main(["translate", str(bundle.root), "--", *options]) == 0
    assert "finished translation is reused" not in capsys.readouterr().out
    assert translated(ModelTranslator)[len(before) : len(before) + 1] == before[:1]
    assert (
        dict(bundle.read_manifest()["translation"]["options"])["identity_version"] == 2
    )
