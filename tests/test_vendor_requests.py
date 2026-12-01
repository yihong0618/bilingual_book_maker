"""The vendor translators' requests, measured at the HTTP boundary.

Qwen, DeepL, DeepL free and Gemini each run their own client library for
real; only the transport under it answers, from a script. Waits are
recorded instead of slept. What is pinned is the contract: `translate`
returns the provider's translation or raises — never the source, a marker,
"None" or "" for a failed request — a transient failure is waited out and
asked again for as long as it lasts, and a refusal stops the run at once.
"""

import json
from http import HTTPStatus
from types import SimpleNamespace

import httpx
import pytest
import requests
from google import genai

from book_maker import cli
from book_maker.loader.epub_loader import EPUBBookLoader
from book_maker.loader.helper import translate_list_or_singles
from book_maker.loader.txt_loader import TXTBookLoader
from book_maker.request_retry import RequestRefused
from book_maker.translator import deepl_free_translator, deepl_translator
from book_maker.translator import qwen_translator
from book_maker.translator.base_translator import BatchMismatch
from book_maker.translator.deepl_free_translator import DeepLFree
from book_maker.translator.deepl_translator import DeepL
from book_maker.translator.gemini_translator import Gemini
from book_maker.translator.qwen_translator import QwenTranslator
from book_maker.vendor import deeplx

# Long enough for the run to register it as a secret, so an endpoint that
# echoes it back is what is being tested.
KEY = "vendor-test-key-5f3a9c"

# More failures than any of the four used to tolerate: Qwen gave up after
# 6 attempts, Gemini after 7, DeepL after 2 and DeepL free after 1.
WEATHER = [
    ("status", 429),
    ("status", 503),
    ("drop", None),
    ("status", 500),
    ("status", 429),
    ("status", 502),
    ("drop", None),
    ("status", 503),
]
WEATHER_WAITS = [1, 2, 4, 8, 16, 32, 64, 128]


def ok(text):
    return ("ok", text)


class Wire:
    """The script one endpoint answers from, and what it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.sent = []
        self.timeouts = []

    def take(self, payload, timeout):
        self.sent.append(payload)
        self.timeouts.append(timeout)
        if not self.script:
            # not an Exception: no retry may swallow it
            pytest.fail(f"a request past the script: {payload!r}")
        return self.script.pop(0)


def refusal_detail(code, keyed):
    # an endpoint that quotes the key back, the way OpenAI's 401 does
    return f"status {code}: bad key {KEY}" if keyed else f"status {code}: no"


# ------------------------------------------------------- httpx-based vendors


def openai_completion(text):
    return {
        "id": "test",
        "object": "chat.completion",
        "model": "qwen-mt-turbo",
        "created": 0,
        "choices": [
            {
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
                "index": 0,
            }
        ],
    }


def gemini_reply(text, finish="STOP"):
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": finish,
                    "index": 0,
                }
            ],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2},
        },
    )


def gemini_error(code, message="try later"):
    status = HTTPStatus(code).name
    return httpx.Response(
        code, json={"error": {"code": code, "message": message, "status": status}}
    )


def gemini_contents(request):
    """The turns one request carried: the chat's history, then the new one."""
    return [
        "".join(part.get("text", "") for part in turn["parts"])
        for turn in json.loads(request.content)["contents"]
    ]


def _httpx_answer(request, step, success, failure, keyed):
    kind, value = step
    if kind == "response":
        return value
    if kind == "ok":
        return success(value)
    if kind == "status":
        return failure(value, refusal_detail(value, keyed))
    if kind == "drop":
        raise httpx.ConnectError("connection reset by peer", request=request)
    raise value


def install_qwen(monkeypatch, wire):
    real = qwen_translator.OpenAI

    def send(request):
        body = json.loads(request.content)
        return _httpx_answer(
            request,
            wire.take(body["messages"][-1]["content"], request.extensions["timeout"]),
            lambda text: httpx.Response(200, json=openai_completion(text)),
            lambda code, detail: httpx.Response(
                code, json={"error": {"message": detail, "code": str(code)}}
            ),
            keyed=True,
        )

    def offline(**kwargs):
        transport = httpx.Client(transport=httpx.MockTransport(send))
        return real(http_client=transport, **kwargs)

    monkeypatch.setattr(qwen_translator, "OpenAI", offline)


def install_gemini(monkeypatch, wire, requests_seen=None):
    """Every client the translator builds talks to the script, offline.

    The translator builds its own clients (one per key rotation); each gets
    the scripted transport and keeps whatever options the translator chose.
    """
    for name in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    real = genai.Client

    def send(request):
        if requests_seen is not None:
            requests_seen.append(request)
        return _httpx_answer(
            request,
            wire.take(gemini_contents(request)[-1], request.extensions["timeout"]),
            gemini_reply,
            gemini_error,
            keyed=True,
        )

    def offline(api_key=None, http_options=None, **rest):
        transport = httpx.Client(transport=httpx.MockTransport(send))
        options = (
            http_options.model_copy(update={"httpx_client": transport})
            if http_options is not None
            else genai.types.HttpOptions(httpx_client=transport)
        )
        return real(api_key=api_key, http_options=options, **rest)

    monkeypatch.setattr(genai, "Client", offline)


# ---------------------------------------------------- requests-based vendors


def http_response(status, body):
    """A real `requests.Response`, so `.json()` and `.text` behave."""
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode("utf-8")
    response.encoding = "utf-8"
    response.headers["Content-Type"] = "application/json"
    response.reason = HTTPStatus(status).phrase
    response.url = "https://provider.test/translate"
    return response


def _requests_answer(step, success, keyed):
    kind, value = step
    if kind == "ok":
        return http_response(200, success(value))
    if kind == "status":
        return http_response(value, {"message": refusal_detail(value, keyed)})
    if kind == "drop":
        raise requests.ConnectionError("connection reset by peer")
    raise value


def install_deepl(monkeypatch, wire):
    def request(method, url, data=None, headers=None, timeout=None, **kwargs):
        return _requests_answer(
            wire.take(json.loads(data)["text"], timeout),
            lambda text: {"text": text},
            keyed=True,
        )

    monkeypatch.setattr(deepl_translator.requests, "request", request)


def install_deepl_free(monkeypatch, wire):
    def post(url, data=None, headers=None, proxies=None, timeout=None, **kwargs):
        body = json.loads(data)
        return _requests_answer(
            wire.take(body["params"]["texts"][0]["text"], timeout),
            lambda text: {
                "jsonrpc": "2.0",
                "result": {"texts": [{"text": text, "alternatives": []}]},
            },
            keyed=False,
        )

    monkeypatch.setattr(deeplx.requests, "post", post)
    # the route's own pause between paragraphs, which is not a retry wait
    monkeypatch.setattr(
        deepl_free_translator, "random", SimpleNamespace(choice=lambda _: 0)
    )


# --------------------------------------------------------------- the vendors


def build_qwen(monkeypatch, wire, **kwargs):
    install_qwen(monkeypatch, wire)
    return QwenTranslator(KEY, "Chinese", request_interval=0, **kwargs)


def build_gemini(monkeypatch, wire, **kwargs):
    install_gemini(monkeypatch, wire)
    model = Gemini(KEY, "Chinese", **kwargs)
    model.set_model_list(["gemini-test"])
    model.set_interval(0)
    return model


def build_deepl(monkeypatch, wire, **kwargs):
    install_deepl(monkeypatch, wire)
    return DeepL(KEY, "Chinese")


def build_deepl_free(monkeypatch, wire, **kwargs):
    install_deepl_free(monkeypatch, wire)
    return DeepLFree("", "Chinese")


VENDORS = {
    "qwen": SimpleNamespace(
        build=build_qwen,
        install=install_qwen,
        argv=["--api_format", "qwen"],
        env="BBM_QWEN_API_KEY",
    ),
    "gemini": SimpleNamespace(
        build=build_gemini,
        install=install_gemini,
        argv=["--api_format", "gemini", "--model", "gemini-test", "--interval", "0"],
        env="BBM_GOOGLE_GEMINI_KEY",
    ),
    "deepl": SimpleNamespace(
        build=build_deepl,
        install=install_deepl,
        argv=["--api_format", "deepl"],
        env="BBM_DEEPL_API_KEY",
    ),
    # a public endpoint: no key to leak, none to send
    "deeplfree": SimpleNamespace(
        build=build_deepl_free,
        install=install_deepl_free,
        argv=["--api_format", "deeplfree"],
        env=None,
    ),
}
vendors = pytest.mark.parametrize("vendor", sorted(VENDORS))


@pytest.fixture
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    return slept


def retry_lines(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if "retrying after" in record.getMessage()
    ]


def a_finite_timeout(timeout):
    """Every HTTP attempt has to end: requests' tuple or httpx's dict."""
    if isinstance(timeout, dict):
        return all(value is not None and value > 0 for value in timeout.values())
    if isinstance(timeout, tuple):
        return all(value is not None and value > 0 for value in timeout)
    return timeout is not None and timeout > 0


# ------------------------------------------------- the contract, per vendor


@vendors
def test_a_txt_run_waits_out_more_failures_than_the_old_cap(
    tmp_path, monkeypatch, caplog, waits, vendor
):
    wire = Wire([*WEATHER, ok("译文。")])
    model = VENDORS[vendor].build(monkeypatch, wire)
    source = tmp_path / "book.txt"
    source.write_text("A paragraph.\n", encoding="utf-8")
    loader = TXTBookLoader(str(source), lambda *a, **k: model, KEY, False, "Chinese")

    loader.make_bilingual_book()

    book = (tmp_path / "book_bilingual.txt").read_text(encoding="utf-8")
    assert book.count("译文。") == 1
    assert len(wire.sent) == len(WEATHER) + 1
    assert len(set(wire.sent)) == 1 and "A paragraph." in wire.sent[0]
    assert [wait for wait in waits if wait] == WEATHER_WAITS
    assert len(retry_lines(caplog)) == len(WEATHER)
    assert all(a_finite_timeout(timeout) for timeout in wire.timeouts)


@vendors
def test_a_refusal_stops_the_run_before_the_next_unit(
    tmp_path, monkeypatch, caplog, capsys, vendor
):
    route = VENDORS[vendor]
    wire = Wire([ok("第一。"), ("status", 401)])
    route.install(monkeypatch, wire)
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    if route.env:
        monkeypatch.setenv(route.env, KEY)
    # pacing between paragraphs may sleep; a retry would log its wait
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    book = tmp_path / "book.txt"
    book.write_text("One.\nTwo.\nThree.\n", encoding="utf-8")

    with pytest.raises(Exception) as caught:
        cli.main(
            [
                "--book_name",
                str(book),
                "--language",
                "zh-hans",
                "--batch_size",
                "1",
                *route.argv,
            ]
        )

    # an exception out of `main` is make_book.py's non-zero exit
    refused = caught.value.__cause__
    assert isinstance(refused, RequestRefused)
    reason = refusal_detail(401, keyed=route.env is not None)
    assert "HTTP 401" in str(refused)
    assert reason.replace(KEY, "<redacted>") in str(refused)
    assert KEY not in str(refused) and KEY not in capsys.readouterr().out
    assert len(wire.sent) == 2
    assert not any("Three." in sent for sent in wire.sent)
    assert retry_lines(caplog) == []
    progress = json.loads((tmp_path / ".book.temp.bin").read_text(encoding="utf-8"))
    assert progress == ["第一。"]
    assert not (tmp_path / "book_bilingual.txt").exists()


@vendors
def test_a_translation_equal_to_its_source_is_kept(monkeypatch, waits, vendor):
    wire = Wire([ok("OK.")])
    model = VENDORS[vendor].build(monkeypatch, wire)
    assert model.translate("OK.") == "OK."
    assert len(wire.sent) == 1


@vendors
def test_an_empty_answer_is_asked_again_not_returned(
    monkeypatch, caplog, waits, vendor
):
    wire = Wire([ok(""), ok("译文。")])
    model = VENDORS[vendor].build(monkeypatch, wire)
    assert model.translate("A paragraph.") == "译文。"
    assert len(wire.sent) == 2
    assert len(retry_lines(caplog)) == 1


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
@vendors
def test_an_interrupt_during_a_request_stops_at_once(
    monkeypatch, waits, vendor, interrupt
):
    raised = interrupt()
    wire = Wire([("raise", raised)])
    model = VENDORS[vendor].build(monkeypatch, wire)
    with pytest.raises(interrupt) as caught:
        model.translate("A paragraph.")
    assert caught.value is raised
    assert len(wire.sent) == 1
    assert waits == []


# ------------------------------------------- an interrupt is never retried


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("texts", [["one"], ["one", "two"]], ids=["single", "batch"])
def test_an_interrupt_in_a_gemini_request_stops_at_once(
    monkeypatch, waits, interrupt, texts
):
    raised = interrupt()
    wire = Wire([("raise", raised)])
    model = build_gemini(monkeypatch, wire)
    with pytest.raises(interrupt) as caught:
        model.translate_list(texts)
    assert caught.value is raised
    assert len(wire.sent) == 1
    assert waits == []


# ------------------------------------------------ gemini: division and chat


def batch_json(*items):
    return ok(json.dumps({"translated_paragraphs": list(items)}))


def aligned(model):
    loader = EPUBBookLoader.__new__(EPUBBookLoader)
    loader.translate_model = model
    return loader


@pytest.mark.parametrize("where", ["whole batch", "after a split"])
def test_a_gemini_refusal_is_never_divided_or_sent_again(monkeypatch, waits, where):
    # trap 1: the ladder divides a BatchMismatch, and only that
    script = [("status", 403)]
    if where == "after a split":
        script = [batch_json("only one"), ok("First"), ("status", 403)]
    wire = Wire(script)
    model = build_gemini(monkeypatch, wire)
    loader = aligned(model)
    with pytest.raises(RequestRefused, match="403"):
        loader._translate_texts_aligned(["one", "two"])
    assert len(wire.sent) == len(script)
    assert [wait for wait in waits if wait] == []
    assert model._fatal_error_detected is False


def test_a_gemini_refusal_in_tag_mode_is_not_swept_one_by_one(monkeypatch, waits):
    wire = Wire([("status", 401)])
    model = build_gemini(monkeypatch, wire)
    with pytest.raises(RequestRefused):
        translate_list_or_singles(model, ["one", "two", "three"])
    assert len(wire.sent) == 1


def test_a_failed_gemini_request_leaves_nothing_in_the_chat(monkeypatch, waits):
    # trap 2: the SDK records a turn as soon as HTTP succeeds, so a reply the
    # route rejects would otherwise become context for the next request
    seen = []
    wire = Wire(
        [
            ok("Zero"),
            ok("this is not json"),
            ("status", 503),
            batch_json("A", "B"),
        ]
    )
    install_gemini(monkeypatch, wire, seen)
    model = Gemini(KEY, "Chinese", context_flag=True)
    model.set_model_list(["gemini-test"])
    model.set_interval(0)

    assert model.translate("zero") == "Zero"
    before = gemini_contents(seen[0]) + ["Zero"]
    assert model.translate_list(["a", "b"]) == ["A", "B"]

    batch_prompt = gemini_contents(seen[1])[-1]
    # each retry carried the history as it was before the batch, no more
    assert gemini_contents(seen[2]) == before + [batch_prompt]
    assert gemini_contents(seen[3]) == before + [batch_prompt]
    history = [
        "".join(part.text for part in turn.parts) for turn in model.convo.get_history()
    ]
    reply = json.dumps({"translated_paragraphs": ["A", "B"]})
    assert history == before + [batch_prompt, reply]


def test_a_misaligned_gemini_reply_is_raised_and_forgotten(monkeypatch, waits):
    seen = []
    wire = Wire([ok("Zero"), batch_json("A", "B")])
    install_gemini(monkeypatch, wire, seen)
    model = Gemini(KEY, "Chinese", context_flag=True)
    model.set_model_list(["gemini-test"])
    model.set_interval(0)
    model.translate("zero")
    before = list(model.convo.get_history())

    with pytest.raises(BatchMismatch):
        model.translate_list(["a", "b", "c"])

    # sent once, not retried, and gone from both of the SDK's histories
    assert len(wire.sent) == 2
    assert model.convo.get_history() == before
    assert model.convo.get_history(curated=True) == before
    assert [wait for wait in waits if wait] == []


def test_a_later_division_waits_without_buying_the_earlier_one_again(
    monkeypatch, caplog, waits
):
    # trap 3: after a split, the second half's transient failures are waited
    # out on its own request; the first half's answer is kept and not re-sent
    seen = []
    wire = Wire(
        [
            batch_json("only one"),
            ok("First"),
            ("status", 503),
            ("drop", None),
            ("status", 429),
            ok("Second"),
        ]
    )
    install_gemini(monkeypatch, wire, seen)
    model = Gemini(KEY, "Chinese", context_flag=True)
    model.set_model_list(["gemini-test"])
    model.set_interval(0)

    assert aligned(model)._translate_texts_aligned(["Alpha.", "Omega."]) == [
        "First",
        "Second",
    ]

    assert len(wire.sent) == 6
    assert sum("Alpha." in sent and "Omega." not in sent for sent in wire.sent) == 1
    assert sum("Omega." in sent and "Alpha." not in sent for sent in wire.sent) == 4
    first_turn = gemini_contents(seen[1])[-1]
    for request in seen[2:]:
        assert gemini_contents(request)[:2] == [first_turn, "First"]
        assert len(gemini_contents(request)) == 3
    assert [wait for wait in waits if wait] == [1, 2, 4]
    assert len(retry_lines(caplog)) == 3


def test_a_gemini_batch_cut_off_by_the_output_limit_is_divided(monkeypatch, waits):
    # asking the same batch again would be cut off again, for ever
    cut = gemini_reply('{"translated_paragraphs": ["A", "B', finish="MAX_TOKENS")
    wire = Wire([("response", cut), ok("A"), ok("B")])
    model = build_gemini(monkeypatch, wire)

    assert aligned(model)._translate_texts_aligned(["one", "two"]) == ["A", "B"]
    assert len(wire.sent) == 3
    assert [wait for wait in waits if wait] == []


def test_gemini_asks_with_a_timeout_and_no_sdk_retry(monkeypatch, waits):
    wire = Wire([("status", 503), ok("译文。")])
    model = build_gemini(monkeypatch, wire)
    assert model.translate("A paragraph.") == "译文。"
    # one HTTP request per attempt: the SDK added none of its own
    assert len(wire.sent) == 2
    assert all(timeout["read"] == 300 for timeout in wire.timeouts)
