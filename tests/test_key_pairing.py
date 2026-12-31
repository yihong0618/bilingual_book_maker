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


@pytest.mark.parametrize("fmt", ["openai", "anthropic"])
def test_sdk_environment_is_the_actual_address(fmt, monkeypatch, capsys):
    name = fmt.upper() + "_BASE_URL"
    monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.setenv(fmt.upper() + "_API_KEY", "vendor")

    def resolve(*args):
        return endpoints.resolve_run_endpoint(
            cli.parse_args(["--api_format", fmt, *args])
        )

    original = resolve().identity_fields(False)
    base = "https://user:password@gateway.example/v1"
    monkeypatch.setenv(name, base)
    choice = resolve()
    assert choice.identity_fields(False) == original
    assert "gateway.example" in choice.api_base
    assert choice.bind_run_key(None).key == "vendor"
    line = capsys.readouterr().out
    assert name in line and "gateway.example" in line and "password" not in line
    assert resolve("--api_base", base).bind_run_key(None).key == "vendor"
    with pytest.raises(SystemExit):
        resolve("--api_base", "https://other.example").bind_run_key(None)
    # the pair holds on this machine too, and only at the address it names
    monkeypatch.setenv(name, "http://localhost:8080")
    assert resolve().bind_run_key(None).key == "vendor"
    moved = resolve("--api_base", "http://localhost:9090")
    assert moved.bind_run_key(None).key == "local"


def test_a_litellm_key_is_read_at_the_proxy_s_default_address(monkeypatch):
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.delenv("BBM_LITELLM_API_KEY", raising=False)
    monkeypatch.setenv("LITELLM_MASTER_KEY", "proxy")

    def key(*args):
        options = cli.parse_args(["--api_format", "litellm", "--model", "m", *args])
        return endpoints.resolve_run_endpoint(options).bind_run_key(None).key

    assert key() == "proxy"
    assert key("--api_base", "http://localhost:5000") == "local"
    with pytest.raises(SystemExit):
        key("--api_base", "https://proxy.example")


@pytest.mark.parametrize("kind", ["img", "classify"])
def test_environment_pair_for_a_sidecar(kind, monkeypatch):
    base = "https://side.example/v1"
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    monkeypatch.setenv("OPENAI_API_KEY", "paired")
    opts = cli.parse_args([f"--{kind}-model", "side", f"--{kind}-base-url", base])
    run = endpoints.run_choice("m", "https://other.example", "run", "openai")
    resolve = (
        endpoints.resolve_image_endpoint
        if kind == "img"
        else endpoints.resolve_classify_endpoint
    )
    assert resolve(opts, run, None).key == "paired"


def test_environment_does_not_move_an_entry_key(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bbm_providers.json").write_text(
        '{"providers":{"p":{"api_style":"openai","env_key":"ENTRY"}}}'
    )
    monkeypatch.setenv("ENTRY", "not-for-gateway")
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("OPENAI_API_KEY", "gateway")
    choice = endpoints.resolve_run_endpoint(cli.parse_args(["--provider", "p"]))
    assert choice.bind_run_key(None).key == "gateway"


def test_retyping_a_vendor_url_preserves_legacy_identity_and_pairs_the_entry(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bbm_providers.json").write_text(
        '{"providers":{"p":{"api_style":"openai","env_key":"ENTRY"}}}'
    )
    monkeypatch.setenv("ENTRY", "paired")
    choice = endpoints.resolve_run_endpoint(
        cli.parse_args(["--provider", "p", "--api_base", "https://api.openai.com/v1"])
    )
    assert "ENTRY" not in choice.identity_fields(False)["key_variables"]
    assert choice.bind_run_key(None).key == "paired"


@pytest.mark.parametrize("kind", ["img", "classify"])
def test_sidecar_vendor_is_determined_by_address(kind, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    monkeypatch.setenv("BBM_GROQ_API_KEY", "paired")
    opts = cli.parse_args(
        [
            f"--{kind}-model",
            "side",
            f"--{kind}-base-url",
            "https://api.groq.com/openai/v1",
        ]
    )
    run = endpoints.run_choice("m", "https://other.example", "run", "openai")
    resolve = (
        endpoints.resolve_image_endpoint
        if kind == "img"
        else endpoints.resolve_classify_endpoint
    )
    assert resolve(opts, run, None).key == "paired"


def test_a_local_gemini_gateway_gets_the_key_paired_with_it(monkeypatch):
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "http://localhost:8201")
    monkeypatch.setenv("GEMINI_API_KEY", "vendor")
    choice = endpoints.resolve_run_endpoint(cli.parse_args(["--api_format", "gemini"]))
    assert choice.bind_run_key(None).key == "vendor"


@pytest.mark.parametrize(
    "fmt,host",
    [
        ("caiyun", "api.interpreter.caiyunai.com"),
        ("deepl", "dpl-translator.p.rapidapi.com"),
    ],
)
def test_missing_fixed_engine_credential_names_the_recipient(fmt, host, monkeypatch):
    for name in endpoints.FORMAT_ENV_KEYS[fmt]:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit) as stopped:
        endpoints.resolve_api_key(fmt, None, "")
    assert host in str(stopped.value) and "--key" in str(stopped.value)


@pytest.mark.parametrize("fmt", ["openai", "anthropic", "gemini"])
def test_sdk_gateway_key_is_not_a_vendor_fallback(monkeypatch, fmt):
    variable, key = endpoints._SDK_PAIRS[fmt]
    for name in endpoints.FORMAT_ENV_KEYS[fmt]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, "https://gateway.example")
    monkeypatch.setenv(key, "gateway-only")
    official = endpoints._VENDOR_BASES[fmt]
    args = cli.parse_args(["--api_format", fmt, "--api_base", official])
    with pytest.raises(SystemExit, match="--key"):
        endpoints.resolve_run_endpoint(args).bind_run_key(None)

    with pytest.raises(SystemExit, match="--key"):
        endpoints.resolve_api_key(fmt, None, official, (key,))
    if fmt == "anthropic":
        return  # Sidecars with their own base require the OpenAI wire.
    run = endpoints.run_choice("m", "https://gateway.example", "gateway-only", fmt)
    for kind, resolve in [
        ("img", endpoints.resolve_image_endpoint),
        ("classify", endpoints.resolve_classify_endpoint),
    ]:
        args = cli.parse_args(
            [f"--{kind}-model", "judge", f"--{kind}-base-url", official]
        )
        with pytest.raises(SystemExit, match=f"--{kind}-key"):
            resolve(args, run, None)
