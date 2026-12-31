"""Local decisions made before a translation can spend money."""

import json

import pytest

from book_maker import cli, compat, endpoints, provider_loader
from book_maker.legacy_cli import translate_legacy_argv


@pytest.mark.parametrize("kind", ["img", "classify"])
def test_explicit_sidecar_matches_binding(kind, monkeypatch):
    base = "https://gateway.example/v1"
    run = endpoints.run_choice("m", base, "run", "openai")
    resolve = getattr(
        endpoints, "resolve_" + ("image" if kind == "img" else kind) + "_endpoint"
    )
    args = cli.parse_args(
        [f"--{kind}-model", "judge", f"--{kind}-base-url", base + "/"]
    )
    assert not resolve(args, run, None).own_base
    entry = provider_loader.ProviderRoute("openai", base, [], None)
    other = "https://other.example/v1"
    setattr(entry, kind + "_model", "judge")
    setattr(entry, kind + "_base_url", other)
    setattr(entry, kind + "_env_key", "SIDE_KEY")
    monkeypatch.setenv("SIDE_KEY", "bound")
    setattr(args, kind + "_base_url", other)
    assert resolve(args, run, entry).key == "bound"


@pytest.mark.parametrize(
    "flags", ["--test_num -1", "--interval nan", "--interval -1", "--model_list ,,,"]
)
def test_bad_value(flags):
    with pytest.raises(SystemExit):
        endpoints.resolve_run_endpoint(cli.parse_args(flags.split()))


def test_malformed_tag():
    with pytest.raises(SystemExit):
        cli.parse_args(["--language", "bad tag:Name"])


def test_dangling_key_does_not_eat_test():
    with pytest.raises(SystemExit):
        translate_legacy_argv(["--key", "modern", "--openai_key", "--test"])


@pytest.mark.parametrize("value", [None, [], {"providers": None}, {"provider": {}}])
def test_invalid_config_cannot_reveal_a_fallback(tmp_path, monkeypatch, value):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bbm_providers.json").write_text(json.dumps(value))
    with pytest.raises(ValueError):
        provider_loader.load_provider_config()


def test_blank_provider_base():
    with pytest.raises(ValueError):
        provider_loader.validate_provider("p", {"api_style": "openai", "base_url": " "})


def test_no_secret_in_parser_or_route_error(capsys):
    with pytest.raises(SystemExit):
        cli.parse_args(["--ke", "password-sentinel"])
    assert "password-sentinel" not in capsys.readouterr().err
    with pytest.raises(ValueError) as err:
        provider_loader.validate_provider(
            "p",
            {
                "api_style": "bad",
                "base_url": "https://user:password-sentinel@example.org?key=query-sentinel",
            },
        )
    assert "sentinel" not in str(err.value)


def test_bad_prompt(tmp_path, monkeypatch):
    from pipeline_helpers import register_fake_format

    fmt = register_fake_format(monkeypatch)
    text = tmp_path / "a.txt"
    text.write_text("Words")
    for prompt in ("missing.json", '{"user":"{text}","style":5}'):
        with pytest.raises(SystemExit):
            cli.main(
                ["--book_name", str(text), "--api_format", fmt, "--prompt", prompt]
            )


@pytest.mark.parametrize("fmt", ["deepl", "deeplfree"])
def test_deepl_accepts_source_and_still_checks_destination(fmt, capsys):
    def check(*flags):
        opts = cli.parse_args(["--api_format", fmt, "--source_lang", "fr", *flags])
        facts = compat.run_facts(
            opts, compat.normalize_options(opts), book_type="txt", api_format=fmt
        )
        compat.check_compatibility(facts)

    check()
    assert "--source_lang" not in capsys.readouterr().out
    assert fmt in compat.SOURCE_LANG_FORMATS
    for flags, reason in [
        (["--api_base", "https://other.example"], "fixed address"),
        (["--language", "invalid"], "do not support"),
    ]:
        with pytest.raises(SystemExit):
            check(*flags)
        assert reason in capsys.readouterr().out


def test_extra_body_and_proxy_are_not_public(monkeypatch, tmp_path, capsys):
    from pipeline_helpers import register_fake_format, FakeTranslator
    from book_maker.redaction import public_argv

    args = [
        "-p",
        "http://secret-sentinel:pw@a",
        "-phttp://x:secret-sentinel@b",
        "--extra_body",
        '{"key":"secret-sentinel"}',
    ]
    assert "secret-sentinel" not in str(list(public_argv(args)))

    class Local(FakeTranslator):
        SUPPORTS_REQUEST_EXTRAS = True

        def set_request_extras(self, **kwargs):
            pass

    source = tmp_path / "a.txt"
    source.write_text("Text.")
    cli.main(
        [
            "--book_name",
            str(source),
            "--api_format",
            register_fake_format(monkeypatch, cls=Local),
            *args[-2:],
        ]
    )
    assert "secret-sentinel" not in capsys.readouterr().out


def test_missing_epub_checkpoint_is_a_command_error(tmp_path, monkeypatch):
    from pathlib import Path
    from pipeline_helpers import register_fake_format

    book = tmp_path / "progress.epub"
    book.write_bytes(
        (Path(__file__).parents[1] / "test_books" / "animal_farm.epub").read_bytes()
    )
    with pytest.raises(SystemExit, match="No saved EPUB progress"):
        cli.main(
            [
                "--api_format",
                register_fake_format(monkeypatch),
                "--book_name",
                str(book),
                "--resume",
            ]
        )


@pytest.mark.parametrize(
    "flag",
    [
        "--provider",
        "--key",
        "--img-model",
        "--img-base-url",
        "--img-key",
        "--classify-model",
        "--classify-base-url",
        "--classify-key",
        "--plan-classify-model",
    ],
)
@pytest.mark.parametrize("value", ["", "  "])
def test_blank_flags_never_revert_to_an_implicit_destination(flag, value):
    with pytest.raises(SystemExit):
        cli.parse_args([flag, value])


@pytest.mark.parametrize("kind", ["img", "classify"])
def test_a_sidecar_base_cannot_collapse_to_the_sdk_default(kind):
    args = cli.parse_args(
        [
            f"--{kind}-model",
            "judge",
            f"--{kind}-base-url",
            "/",
            f"--{kind}-key",
            "explicit",
        ]
    )
    run = endpoints.run_choice("m", "https://book.example/v1", "run", "openai")
    resolve = (
        endpoints.resolve_image_endpoint
        if kind == "img"
        else endpoints.resolve_classify_endpoint
    )
    with pytest.raises(SystemExit, match=f"--{kind}-base-url"):
        resolve(args, run, None)
