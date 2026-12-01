"""The vendor translators' requests, measured at the HTTP boundary.

Each provider's own client library runs for real; only the transport under
it answers from a script. Waits are recorded instead of slept.
"""

import json

import httpx
import pytest
from google import genai

from book_maker.translator.gemini_translator import Gemini


def gemini_reply(text):
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": "STOP",
                    "index": 0,
                }
            ],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2},
        },
    )


def gemini_error(code, status, message="try later"):
    return httpx.Response(
        code, json={"error": {"code": code, "message": message, "status": status}}
    )


def gemini_contents(request):
    """The turns one request carried: the chat's history, then the new one."""
    return [
        "".join(part.get("text", "") for part in turn["parts"])
        for turn in json.loads(request.content)["contents"]
    ]


@pytest.fixture
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    return slept


@pytest.fixture
def gemini(monkeypatch):
    """A Gemini translator whose every client talks to `send`, offline.

    The translator builds its own clients (one per key rotation); each one
    gets the scripted transport and keeps whatever options the translator
    gave it.
    """
    for name in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    real_client = genai.Client

    def build(send, **kwargs):
        def offline(api_key=None, http_options=None, **rest):
            transport = httpx.Client(transport=httpx.MockTransport(send))
            options = (
                http_options.model_copy(update={"httpx_client": transport})
                if http_options is not None
                else genai.types.HttpOptions(httpx_client=transport)
            )
            return real_client(api_key=api_key, http_options=options, **rest)

        monkeypatch.setattr(genai, "Client", offline)
        model = Gemini("test-key", "Chinese", **kwargs)
        model.set_model_list(["gemini-test"])
        model.set_interval(0)
        return model

    return build


# ------------------------------------------- an interrupt is never retried


def _interrupting(interrupt, sent):
    def send(request):
        sent.append(request)
        raise interrupt

    return send


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), SystemExit(1)])
@pytest.mark.parametrize("texts", [["one"], ["one", "two"]], ids=["single", "batch"])
def test_an_interrupt_in_a_gemini_request_stops_at_once(
    gemini, waits, interrupt, texts
):
    sent = []
    model = gemini(_interrupting(interrupt, sent))
    with pytest.raises(BaseException) as caught:
        model.translate_list(texts)
    assert caught.value is interrupt
    assert len(sent) == 1
    assert waits == []
