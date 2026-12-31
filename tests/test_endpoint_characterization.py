"""The destinations, credential sources and bundle digests of existing commands."""

import json
import os
from unittest.mock import patch

import pytest

from book_maker import cli, endpoints, provider_loader
from book_maker.legacy_cli import translate_legacy_argv
from book_maker.pipeline.translate import provider_endpoint_digest


@pytest.fixture
def provider_files(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    example = tmp_path / "example.json"
    user = tmp_path / "user.json"
    monkeypatch.setattr(provider_loader, "EXAMPLE_CONFIG_PATH", example)
    monkeypatch.setattr(provider_loader, "GLOBAL_CONFIG_PATH", user)
    for i, (path, name) in enumerate(
        [
            (example, "example"),
            (user, "user"),
            (tmp_path / "bbm_providers.json", "project"),
        ]
    ):
        entry = {
            "api_style": "openai",
            "base_url": f"https://{name}.example/v1",
            "env_key": f"KEY_{i}",
            "default_models": [f"model-{i}", "second"],
        }
        path.write_text(json.dumps({"providers": {name: entry, "shared": entry}}))


@pytest.mark.parametrize(
    "command,expected",
    [
        (
            "",
            (
                "openai",
                "",
                ["gpt-6-luna"],
                "OPENAI_API_KEY",
                [],
                "85283c325b9bf221244c84cfd2e0e7b66b7e3e6e1e7ed70c82b24e0398aacae3",
            ),
        ),
        (
            "--model custom --api_base https://gw.example/v1/chat/completions --key typed",
            (
                "openai",
                "https://gw.example/v1",
                ["custom"],
                "typed",
                [],
                "804ece151c8113bdec58b8590da92554186dee528f5fdbb57bc7025649dbf5fc",
            ),
        ),
        (
            "--provider example",
            (
                "openai",
                "https://example.example/v1",
                ["model-0", "second"],
                "KEY_0",
                [],
                "d3d090d1d5a3c1707eb73f43d761829db2bfd155d2aa7a8b0ef01ab0b5d8df25",
            ),
        ),
        (
            "--provider user",
            (
                "openai",
                "https://user.example/v1",
                ["model-1", "second"],
                "KEY_1",
                [],
                "84e06cef25010111ef1aca5c7141e18e318799437f74606c5de15162653ca6b8",
            ),
        ),
        (
            "--provider shared",
            (
                "openai",
                "https://project.example/v1",
                ["model-2", "second"],
                "KEY_2",
                [],
                "ae5e404913bcebcc30b18fc6f87ca6404e2f3eec15df63f3ffc7498e2c3e941c",
            ),
        ),
        (
            "--provider project --api_base https://override.example",
            (
                "openai",
                "https://override.example",
                ["model-2", "second"],
                "BBM_API_KEY",
                [],
                "7ff737b461a2f4e3b5d2b65b7a1dcdda48d13f786b3d0fcc0fad7e2d5378480d",
            ),
        ),
        (
            "--model groq --model_list served --groq_key groq-flag",
            (
                "groq",
                "https://api.groq.com/openai/v1",
                ["served"],
                "groq-flag",
                [],
                "87d2bc30d345c09ffb20d7633d699755e8d48cfa22d6e2d4d832dd84cd0718e7",
            ),
        ),
        (
            "--model xai",
            (
                "xai",
                "https://api.x.ai/v1",
                ["grok-4.3"],
                "BBM_API_KEY",
                [],
                "7ddf997b275bf9ffe9f182e5804620e6de0b8130892cba1275d63d70c302a94c",
            ),
        ),
        (
            "--api_base http://localhost:8000/v1",
            (
                "openai",
                "http://localhost:8000/v1",
                ["gpt-6-luna"],
                "local",
                [],
                "cb19f4ef1395daf2763fc3ca106ebd43c8ffa80959c4851e55422f3d6f251e5f",
            ),
        ),
        (
            "--model google",
            (
                "google",
                "",
                [],
                "",
                [],
                "08d724296b66a93a42ad8dbc1e14d2713594e983d560d39cd7f4d176143714be",
            ),
        ),
        (
            "--model deepl",
            (
                "deepl",
                "",
                [],
                "BBM_DEEPL_API_KEY",
                [],
                "d0fa2231190c550db6ae37b06eb64a903784311203b64a66b057fc9fbaeb64a6",
            ),
        ),
        (
            "--model codex",
            (
                "codex",
                "",
                [],
                "",
                [],
                "1d5c44c5bad671a448eced6de1aca6375e6d78663f9ec26e94a4f9267f622c84",
            ),
        ),
        (
            "--model orcarouter",
            (
                "openai",
                "https://api.orcarouter.ai/v1",
                ["orcarouter"],
                "BBM_ORCAROUTER_API_KEY",
                [],
                "a198dc5a07eba290ec0bc114f1a7d7c952df30c7b4bd568b51b5f3e53553ce5f",
            ),
        ),
        (
            "--provider project --classify-model side",
            (
                "openai",
                "https://project.example/v1",
                ["model-2", "second"],
                "KEY_2",
                [("openai", "https://project.example/v1", "side", "KEY_2")],
                "ae5e404913bcebcc30b18fc6f87ca6404e2f3eec15df63f3ffc7498e2c3e941c",
            ),
        ),
        (
            "--provider project --classify-model side --classify-base-url https://elsewhere.example/v1 --classify-key paired",
            (
                "openai",
                "https://project.example/v1",
                ["model-2", "second"],
                "KEY_2",
                [("openai", "https://elsewhere.example/v1", "side", "paired")],
                "ae5e404913bcebcc30b18fc6f87ca6404e2f3eec15df63f3ffc7498e2c3e941c",
            ),
        ),
        (
            "--provider project --img-model side",
            (
                "openai",
                "https://project.example/v1",
                ["model-2", "second"],
                "KEY_2",
                [("openai", "https://project.example/v1", "side", "KEY_2")],
                "ae5e404913bcebcc30b18fc6f87ca6404e2f3eec15df63f3ffc7498e2c3e941c",
            ),
        ),
        (
            "--provider project --img-model side --img-base-url https://elsewhere.example/v1 --img-key paired",
            (
                "openai",
                "https://project.example/v1",
                ["model-2", "second"],
                "KEY_2",
                [("openai", "https://elsewhere.example/v1", "side", "paired")],
                "ae5e404913bcebcc30b18fc6f87ca6404e2f3eec15df63f3ffc7498e2c3e941c",
            ),
        ),
        (
            "--classify-model jev",
            (
                "openai",
                "",
                ["gpt-6-luna"],
                "OPENAI_API_KEY",
                [("jev", "https://api.typesafe.ai", "jev-latest", "JEV_API_KEY")],
                "85283c325b9bf221244c84cfd2e0e7b66b7e3e6e1e7ed70c82b24e0398aacae3",
            ),
        ),
        (
            "--classify-model other --classify-base-url https://api.typesafe.ai",
            (
                "openai",
                "",
                ["gpt-6-luna"],
                "OPENAI_API_KEY",
                [("jev", "https://api.typesafe.ai", "other", "JEV_API_KEY")],
                "85283c325b9bf221244c84cfd2e0e7b66b7e3e6e1e7ed70c82b24e0398aacae3",
            ),
        ),
        (
            "--classify-model other --classify-base-url https://gw.example/systemone --classify-key side-flag",
            (
                "openai",
                "",
                ["gpt-6-luna"],
                "OPENAI_API_KEY",
                [("jev", "https://gw.example/systemone", "other", "side-flag")],
                "85283c325b9bf221244c84cfd2e0e7b66b7e3e6e1e7ed70c82b24e0398aacae3",
            ),
        ),
    ],
)
def test_existing_endpoint(command, expected, provider_files):
    variables = {
        name: name
        for name in (
            "KEY_0",
            "KEY_1",
            "KEY_2",
            "OPENAI_API_KEY",
            "BBM_GROQ_API_KEY",
            "BBM_XAI_API_KEY",
            "BBM_DEEPL_API_KEY",
            "JEV_API_KEY",
            "BBM_ORCAROUTER_API_KEY",
        )
    }
    if command == "--model xai" or "override.example" in command:
        variables["BBM_API_KEY"] = "BBM_API_KEY"
    if "localhost" in command:
        variables.clear()
    with patch.dict(os.environ, variables, clear=True):
        legacy = translate_legacy_argv(command.split())
        options = cli.parse_args(legacy.argv)
        digest = provider_endpoint_digest(options)
        bound_options = cli.parse_args(legacy.argv)
        bound = endpoints.resolve_run_endpoint(bound_options).bind_run_key(
            bound_options.key, legacy.env_keys
        )
        assert (
            bound.api_format,
            bound.api_base,
            list(bound.models),
            bound.key,
        ) == expected[:4]
        models, fmt, names = cli.resolve_endpoint(options)
        source = cli.resolve_api_key(fmt, options.key, options.api_base, names)
        run = endpoints.run_choice(
            next(iter(models), ""), options.api_base, source, fmt
        )
        sidecars = []
        for resolve in (
            endpoints.resolve_classify_endpoint,
            endpoints.resolve_image_endpoint,
        ):
            choice = resolve(options, run, getattr(options, "provider_route", None))
            if choice is not None and choice != run:
                sidecars.append(
                    (choice.api_format, choice.api_base, choice.model, choice.key)
                )
        actual = (fmt, options.api_base, models, source, sidecars, digest)
        assert actual == expected


@pytest.mark.parametrize(
    "command,book_type,sentences",
    [
        (
            "--model m --model_list n",
            "md",
            [
                "Name the model once: --model for a single model, --model_list only to rotate across several."
            ],
        ),
        (
            "--img-base-url https://elsewhere.example",
            "pdf",
            [
                "--img-base-url names where --img-model is served, and no --img-model was given. Name the model too, or drop --img-base-url."
            ],
        ),
        (
            "--classify-base-url https://elsewhere.example",
            "md",
            [
                "--classify-base-url names where --classify-model is served, and no --classify-model was given. Name the model too, or drop --classify-base-url."
            ],
        ),
        (
            "--batch-api",
            "txt",
            [
                "--batch-api sends the translation through Anthropic's Message Batches, which the openai format does not have. Use --api_format anthropic (a Claude model), or drop --batch-api.",
                "--batch-api runs on EPUB and Markdown books and the --to-epub route only; the txt loader sends its requests one at a time. Drop --batch-api.",
            ],
        ),
        (
            "--to-epub",
            "srt",
            [
                "--to-epub is the PDF route: it reads a PDF (or takes Markdown such as Datalab's), translates the Markdown and builds the EPUB from that. A srt book is neither, and the flag changes which route the run takes rather than being ignored. Drop --to-epub."
            ],
        ),
    ],
)
def test_existing_stops(command, book_type, sentences):
    assert cli.compat_stops(cli.parse_args(command.split()), book_type) == sentences
