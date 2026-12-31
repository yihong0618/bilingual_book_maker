import httpx
import pytest

from book_maker.translator.claude_translator import Claude
from book_maker.translator.chatgptapi_translator import ChatGPTAPI
from book_maker.request_retry import refused_by_provider


def test_batch_credentials_and_results_origin(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-token")
    model = Claude("selected-key", "Chinese", api_base="https://chosen.invalid/v1")
    model.set_request_extras(extra_headers={"X-Provider": "local-value"})
    model.attach_batch_queue(None)
    requests = []

    def send(request):
        requests.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, request: send(request)
    )
    for client in [model.client, model.batch_client.with_options(max_retries=0)]:
        client.get("/local", cast_to=dict[str, str])
        assert requests[-1].url.host == "chosen.invalid"
        assert requests[-1].headers["x-api-key"] == "selected-key"
        assert "Authorization" not in requests[-1].headers
        with pytest.raises(Exception) as exc:
            client.get("https://other.invalid/results", cast_to=dict[str, str])
        assert refused_by_provider(exc.value)
    assert len(requests) == 2


@pytest.mark.parametrize(
    "destination,allowed",
    [
        ("http://chosen.invalid/here", True),
        ("https://chosen.invalid/here", True),
        ("https://chosen.invalid:8443/here", True),
        ("https://other.invalid/here", False),
        ("http://chosen.invalid:8888/here", False),
    ],
)
def test_redirect_at_transport(monkeypatch, destination, allowed):
    client = ChatGPTAPI(
        "selected-key", "Chinese", api_base="http://chosen.invalid"
    ).openai_client
    requests = []

    def send(self, request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(307, headers={"Location": destination})
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    if allowed:
        client.get("/start", cast_to=dict[str, str])
        assert len(requests) == 2
    else:
        with pytest.raises(Exception) as exc:
            client.get("/start", cast_to=dict[str, str])
        assert refused_by_provider(exc.value)
        assert len(requests) == 1


def test_probe_and_demotion_mask_secret(capsys):
    from openai import RateLimitError
    from unittest.mock import Mock
    from book_maker.translator.capabilities import probe_structured_output

    key = "secret-for-probe"
    t = ChatGPTAPI(key, "Chinese")
    client = Mock()
    client.chat.completions.create.side_effect = RateLimitError(
        key,
        response=httpx.Response(
            429, request=httpx.Request("POST", "https://chosen.invalid")
        ),
        body=None,
    )
    t.capabilities.ensure_verdict("m", lambda m: probe_structured_output(client, m))
    t.capabilities.demote("m", key)
    assert key not in capsys.readouterr().out


def test_an_echoed_image_probe_secret_is_masked_before_clipping(capsys):
    from unittest.mock import Mock
    from book_maker.translator.vision import probe_image
    from test_vision import _completion

    key = "not-a-credential-for-live-use"
    t = ChatGPTAPI(key, "Chinese")
    t.openai_client.chat.completions.create = Mock(
        return_value=_completion("text " * 5 + key)
    )
    probe_image(t.openai_client, "test")
    assert key[:12] not in capsys.readouterr().out


def test_gemini_sdk_does_not_forward_its_key(monkeypatch):
    from book_maker.translator.gemini_translator import Gemini
    from book_maker.request_retry import RequestRefused

    for name in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    seen = []

    def send(self, request):
        seen.append(request)
        if len(seen) > 1:
            pytest.fail("sent a request to the redirect target")
        return httpx.Response(
            307, headers={"Location": "https://other.invalid/results"}
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    model = Gemini("selected-key", "Chinese", api_base="https://chosen.invalid")
    with pytest.raises(RequestRefused):
        model.client.models.generate_content(model="gemini-test", contents="one")
    assert seen[0].headers["x-goog-api-key"] == "selected-key"


def test_requests_does_not_forward_vendor_key(monkeypatch):
    import requests
    from book_maker.translator.deepl_translator import DeepL
    from book_maker.request_retry import RequestRefused

    seen = []

    def send(self, request, **kwargs):
        seen.append(request)
        if len(seen) > 1:
            pytest.fail("sent a request to the redirect target")
        response = requests.Response()
        response.status_code = 307
        response.url = request.url
        response.headers["Location"] = "https://other.invalid/results"
        response._content = b""
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(RequestRefused):
        DeepL("selected-key", "Chinese").translate("hello")
    assert seen[0].headers["X-RapidAPI-Key"] == "selected-key"
