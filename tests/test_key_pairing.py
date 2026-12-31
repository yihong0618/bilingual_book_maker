"""Local decisions made before a translation can spend money."""

import pytest

from book_maker import cli, endpoints
from book_maker.legacy_cli import translate_legacy_argv


@pytest.mark.parametrize(
    "args", ["--model gemini", "--model orcarouter", "--api_format gemini"]
)
def test_moved_route_avoids_vendor_key(args, monkeypatch):
    for key in ("BBM_GOOGLE_GEMINI_KEY", "GEMINI_API_KEY", "BBM_ORCAROUTER_API_KEY"):
        monkeypatch.setenv(key, "vendor")
    legacy = translate_legacy_argv(
        args.split() + ["--api_base", "https://gateway.example/v1"]
    )
    choice = endpoints.resolve_run_endpoint(cli.parse_args(legacy.argv))
    monkeypatch.setenv("BBM_API_KEY", "gateway")
    assert choice.bind_run_key(None, legacy.env_keys).key == "gateway"
    monkeypatch.delenv("BBM_API_KEY")
    with pytest.raises(SystemExit):
        choice.bind_run_key(None, legacy.env_keys)


@pytest.mark.parametrize("fmt", ["openai", "anthropic"])
def test_foreign_and_local_do_not_get_vendor_key(fmt, monkeypatch):
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.delenv(fmt.upper() + "_BASE_URL", raising=False)
    monkeypatch.setenv(fmt.upper() + "_API_KEY", "vendor")
    with pytest.raises(SystemExit, match="elsewhere.example"):
        endpoints.resolve_api_key(fmt, None, "https://elsewhere.example/v1")
    assert endpoints.resolve_api_key(fmt, None, "http://localhost:8000") == "local"


@pytest.mark.parametrize("kind", ["classify", "img"])
def test_neither_run_nor_vendor_environment_crosses_hosts(kind, monkeypatch):
    monkeypatch.setenv("BBM_API_KEY", "run")
    monkeypatch.setenv("OPENAI_API_KEY", "vendor")
    run = endpoints.run_choice("m", "https://a.example", "run", "openai")
    resolve = (
        endpoints.resolve_image_endpoint
        if kind == "img"
        else endpoints.resolve_classify_endpoint
    )
    args = cli.parse_args(
        [f"--{kind}-model", "judge", f"--{kind}-base-url", "https://b.example"]
    )
    with pytest.raises(SystemExit, match=f"--{kind}-key"):
        resolve(args, run, None)
