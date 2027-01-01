"""The vendor translators' requests, measured at the HTTP boundary.

Qwen, DeepL, DeepL free, Gemini, Google, Caiyun, TranSmart and customapi
each run their own client library for real; only the transport under it
answers, from a script. Waits are recorded instead of slept. What is pinned
is the contract: `translate` returns the provider's translation or raises —
never the source, a marker, "None" or "" for a failed request — a transient
failure is waited out and asked again for as long as it lasts, and a
refusal stops the run at once.
"""

import json
from http import HTTPStatus
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
import requests
from google import genai

from book_maker import cli
from book_maker.loader.epub_loader import EPUBBookLoader
from book_maker.loader.helper import translate_list_or_singles
from book_maker.loader.txt_loader import TXTBookLoader
from book_maker.request_retry import RequestRefused
from book_maker.translator import caiyun_translator, custom_api_translator
from book_maker.translator import deepl_free_translator, deepl_translator
from book_maker.translator import qwen_translator
from book_maker.translator.base_translator import BatchMismatch
from book_maker.translator.caiyun_translator import Caiyun
from book_maker.translator.custom_api_translator import CustomAPI
from book_maker.translator.deepl_free_translator import DeepLFree
from book_maker.translator.deepl_translator import DeepL
from book_maker.translator.gemini_translator import Gemini
from book_maker.translator.google_translator import Google
from book_maker.translator.qwen_translator import QwenTranslator
from book_maker.translator.tencent_transmart_translator import TencentTranSmart
from book_maker.vendor import deeplx

# Long enough for the run to register it as a secret, so an endpoint that
# echoes it back is what is being tested.
KEY = "vendor-test-key-5f3a9c"

# More failures than any route used to tolerate: Qwen gave up after 6
# attempts, Gemini after 7, Google after 4, DeepL and Caiyun after 2, DeepL
# free, TranSmart and customapi after 1.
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


def gemini_blocked(finish="SAFETY", text=None):
    """A 200 the provider stopped for `finish`, with no text unless given."""
    candidate = {"finishReason": finish, "index": 0}
    if text is not None:
        candidate["content"] = {"role": "model", "parts": [{"text": text}]}
    return httpx.Response(200, json={"candidates": [candidate]})


def gemini_prompt_blocked(reason="PROHIBITED_CONTENT"):
    """A 200 refusing the prompt itself: no candidate at all."""
    return httpx.Response(200, json={"promptFeedback": {"blockReason": reason}})


def gemini_model(request):
    """The model a request was sent to, from `…/models/<model>:generateContent`."""
    return request.url.path.rsplit("/", 1)[-1].split(":")[0]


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


def install_google(monkeypatch, wire):
    def post(self, url, data=None, headers=None, timeout=None, **kwargs):
        return _requests_answer(
            wire.take(unquote(data[len("q=") :]), timeout),
            lambda text: {"sentences": [{"trans": text}]},
            keyed=False,
        )

    monkeypatch.setattr(requests.Session, "post", post)


def install_caiyun(monkeypatch, wire):
    def request(method, url, data=None, headers=None, timeout=None, **kwargs):
        return _requests_answer(
            wire.take(json.loads(data)["source"], timeout),
            lambda text: {"target": text},
            keyed=True,
        )

    monkeypatch.setattr(caiyun_translator.requests, "request", request)


def install_tencent(monkeypatch, wire, analysis=None):
    """The translation request answers from `wire`; the analysis request
    before it from `analysis`, or always well when there is none."""

    def post(self, url, **kwargs):
        body, timeout = kwargs["json"], kwargs.get("timeout")
        if body["header"]["fn"] == "text_analysis":
            if analysis is None:
                wire.timeouts.append(timeout)
                step = ok(None)
            else:
                step = analysis.take(body["text"], timeout)
            return _requests_answer(
                step,
                lambda _: {
                    "sentence_list": [{"tgt_str": body["text"]}],
                    "language": "en",
                },
                keyed=False,
            )
        return _requests_answer(
            wire.take("".join(body["source"]["text_list"]), timeout),
            lambda text: {"auto_translation": [text]},
            keyed=False,
        )

    monkeypatch.setattr(requests.Session, "post", post)


def install_customapi(monkeypatch, wire):
    def post(url=None, data=None, timeout=None, **kwargs):
        return _requests_answer(
            wire.take(json.loads(data)["text"], timeout),
            lambda text: {"data": text},
            keyed=False,
        )

    monkeypatch.setattr(custom_api_translator.requests, "post", post)
    # the route's own pause between paragraphs, which is not a retry wait
    monkeypatch.setattr(
        custom_api_translator, "time", SimpleNamespace(sleep=lambda _: None)
    )


# --------------------------------------------------------------- the vendors


def build_qwen(monkeypatch, wire, **kwargs):
    install_qwen(monkeypatch, wire)
    return QwenTranslator(KEY, "Chinese", request_interval=0, **kwargs)


def build_gemini(monkeypatch, wire, models=("gemini-test",), seen=None, **kwargs):
    install_gemini(monkeypatch, wire, seen)
    model = Gemini(KEY, "Chinese", **kwargs)
    model.set_model_list(list(models))
    model.set_interval(0)
    return model


def build_deepl(monkeypatch, wire, **kwargs):
    install_deepl(monkeypatch, wire)
    return DeepL(KEY, "Chinese")


def build_deepl_free(monkeypatch, wire, **kwargs):
    install_deepl_free(monkeypatch, wire)
    return DeepLFree("", "Chinese")


def build_google(monkeypatch, wire, **kwargs):
    install_google(monkeypatch, wire)
    return Google("", "Chinese")


def build_caiyun(monkeypatch, wire, **kwargs):
    install_caiyun(monkeypatch, wire)
    return Caiyun(KEY, "Chinese")


def build_tencent(monkeypatch, wire, **kwargs):
    install_tencent(monkeypatch, wire)
    return TencentTranSmart("", "Chinese")


CUSTOM_API = "https://custom.test/translate"


def build_customapi(monkeypatch, wire, **kwargs):
    install_customapi(monkeypatch, wire)
    return CustomAPI("", "Chinese", api_base=CUSTOM_API)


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
    "google": SimpleNamespace(
        build=build_google,
        install=install_google,
        argv=["--api_format", "google"],
        env=None,
    ),
    "caiyun": SimpleNamespace(
        build=build_caiyun,
        install=install_caiyun,
        argv=["--api_format", "caiyun"],
        env="BBM_CAIYUN_API_KEY",
    ),
    "tencent": SimpleNamespace(
        build=build_tencent,
        install=install_tencent,
        argv=["--api_format", "tencent"],
        env=None,
    ),
    "customapi": SimpleNamespace(
        build=build_customapi,
        install=install_customapi,
        argv=["--api_format", "customapi", "--api_base", CUSTOM_API],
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

    with pytest.raises(SystemExit) as caught:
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

    assert caught.value.code == 1
    output = capsys.readouterr().out
    reason = refusal_detail(401, keyed=route.env is not None)
    assert output.count("HTTP 401") == 1 and reason.replace(KEY, "<redacted>") in output
    assert KEY not in output
    assert len(wire.sent) == 2
    assert not any("Three." in sent for sent in wire.sent)
    assert retry_lines(caplog) == []
    progress = json.loads((tmp_path / ".book.txt.temp.bin").read_text(encoding="utf-8"))
    assert progress["paragraph_batches"] == ["第一。"]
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
    with pytest.raises(BatchMismatch):
        model.translate_list(["a", "b"])
    assert model.translate_list(["a", "b"]) == ["A", "B"]

    batch_prompt = gemini_contents(seen[1])[-1]
    # each retry carried the history as it was before the batch, no more
    assert gemini_contents(seen[2]) == before + [batch_prompt]
    assert gemini_contents(seen[3]) == before + [batch_prompt]
    history = [
        "".join(part.text for part in turn.parts) for turn in model.convo.get_history()
    ]
    assert history == before + [
        model._user_content("a"),
        "A",
        model._user_content("b"),
        "B",
    ]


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


# ------------------------------------- gemini: a blocked reply is an answer


def chat_turns(model):
    return [
        "".join(part.text or "" for part in turn.parts or [])
        for turn in model.convo.get_history()
    ]


def test_a_block_on_the_only_model_is_refused_at_once(monkeypatch, waits):
    wire = Wire([ok("Zero"), ("response", gemini_blocked("SAFETY"))])
    model = build_gemini(monkeypatch, wire, context_flag=True)
    model.translate("zero")
    before = chat_turns(model)

    with pytest.raises(RequestRefused) as refused:
        model.translate("A paragraph.")

    assert str(refused.value) == (
        "Gemini blocked this text on every configured model " "(finish reason: SAFETY)"
    )
    assert len(wire.sent) == 2
    assert [wait for wait in waits if wait] == []
    assert chat_turns(model) == before


def test_a_block_moves_to_the_next_model_at_once(monkeypatch, waits, capsys):
    seen = []
    wire = Wire([("response", gemini_blocked("RECITATION")), ok("译文。")])
    model = build_gemini(monkeypatch, wire, models=("gemini-a", "gemini-b"), seen=seen)

    assert model.translate("A paragraph.") == "译文。"

    assert [gemini_model(request) for request in seen] == ["gemini-a", "gemini-b"]
    assert [wait for wait in waits if wait] == []
    lines = [line for line in capsys.readouterr().out.splitlines() if "blocked" in line]
    assert len(lines) == 1
    assert "RECITATION" in lines[0] and "gemini-b" in lines[0]


def test_an_unsupported_language_is_refused_like_a_block(monkeypatch, waits):
    wire = Wire([("response", gemini_blocked("LANGUAGE"))])
    model = build_gemini(monkeypatch, wire)

    with pytest.raises(RequestRefused) as refused:
        model.translate("A paragraph.")

    assert "(finish reason: LANGUAGE)" in str(refused.value)
    assert len(wire.sent) == 1
    assert [wait for wait in waits if wait] == []


def test_a_text_every_model_blocks_is_refused(monkeypatch, waits):
    seen = []
    wire = Wire(
        [
            ("response", gemini_blocked("SAFETY")),
            ("response", gemini_prompt_blocked("PROHIBITED_CONTENT")),
        ]
    )
    model = build_gemini(monkeypatch, wire, models=("gemini-a", "gemini-b"), seen=seen)

    with pytest.raises(RequestRefused) as refused:
        model.translate("A paragraph.")

    assert str(refused.value) == (
        "Gemini blocked this text on every configured model "
        "(finish reason: PROHIBITED_CONTENT)"
    )
    assert [gemini_model(request) for request in seen] == ["gemini-a", "gemini-b"]
    assert [wait for wait in waits if wait] == []


def test_the_next_paragraph_starts_with_every_model_again(monkeypatch, waits):
    seen = []
    wire = Wire(
        [
            ("response", gemini_blocked("SAFETY")),
            ok("First"),
            ("response", gemini_blocked("SPII")),
            ok("Second"),
        ]
    )
    model = build_gemini(monkeypatch, wire, models=("gemini-a", "gemini-b"), seen=seen)

    assert model.translate("Alpha.") == "First"
    # gemini-a blocked the first paragraph, not this one
    assert model.translate("Omega.") == "Second"
    assert [gemini_model(request) for request in seen] == [
        "gemini-a",
        "gemini-b",
        "gemini-b",
        "gemini-a",
    ]


def test_a_rotation_on_an_api_error_skips_a_model_that_blocked(monkeypatch, waits):
    # the error's words ("blocked", "stop") move it to another model, as this
    # route always has; the shared cycle would lead back to gemini-a, which
    # has already blocked this message
    seen = []
    wire = Wire(
        [
            ("response", gemini_blocked("SAFETY")),
            ("response", gemini_error(503, "upstream stopped: blocked by load")),
            ok("译文。"),
        ]
    )
    model = build_gemini(monkeypatch, wire, models=("gemini-a", "gemini-b"), seen=seen)

    assert model.translate("A paragraph.") == "译文。"
    assert [gemini_model(request) for request in seen] == [
        "gemini-a",
        "gemini-b",
        "gemini-b",
    ]
    assert [wait for wait in waits if wait] == [1]


@pytest.mark.parametrize(
    "reply",
    [
        gemini_blocked("SAFETY"),
        gemini_blocked("SAFETY", text='{"translated_paragraphs": ["A"'),
        gemini_prompt_blocked("BLOCKLIST"),
    ],
    ids=["no text", "cut by the block", "prompt"],
)
def test_a_blocked_batch_is_divided_not_refused(monkeypatch, waits, reply):
    wire = Wire([("response", reply), ok("A"), ok("B")])
    model = build_gemini(monkeypatch, wire)
    assert aligned(model)._translate_texts_aligned(["one", "two"]) == ["A", "B"]
    assert len(wire.sent) == 3
    assert [wait for wait in waits if wait] == []


@pytest.mark.parametrize(
    "reply,named",
    [
        (gemini_blocked("STOP"), "STOP"),
        (gemini_blocked("MAX_TOKENS"), "MAX_TOKENS"),
        (gemini_blocked("OTHER"), "OTHER"),
        (httpx.Response(200, json={"candidates": []}), "None"),
        (gemini_prompt_blocked("BLOCKED_REASON_UNSPECIFIED"), "None"),
    ],
    ids=["stop", "max tokens", "other", "none", "unspecified prompt"],
)
def test_an_empty_reply_that_is_not_a_block_is_asked_again(
    monkeypatch, caplog, waits, reply, named
):
    wire = Wire([("response", reply), ok("译文。")])
    model = build_gemini(monkeypatch, wire, models=("gemini-a", "gemini-b"))
    assert model.translate("A paragraph.") == "译文。"
    lines = retry_lines(caplog)
    assert len(lines) == 1 and f"finish reason: {named}" in lines[0]
    assert model.model == "gemini-a"


def test_a_single_reply_with_text_is_kept_whatever_stopped_it(
    monkeypatch, waits, capsys
):
    wire = Wire([("response", gemini_blocked("SAFETY", text="部分译文"))])
    model = build_gemini(monkeypatch, wire)
    assert model.translate("A paragraph.") == "部分译文"
    assert len(wire.sent) == 1
    warnings = [
        line for line in capsys.readouterr().out.splitlines() if "SAFETY" in line
    ]
    assert len(warnings) == 1 and "A paragraph." in warnings[0]


# ------------------------------------------- TranSmart's analysis request


def test_a_failed_transmart_analysis_is_waited_out(monkeypatch, caplog, waits):
    # it used to hand the bare text back, which `translate` could not unpack
    analysis = Wire([("status", 503), ("drop", None), ok(None)])
    wire = Wire([ok("译文。")])
    install_tencent(monkeypatch, wire, analysis)

    assert TencentTranSmart("", "Chinese").translate("A paragraph.") == "译文。"

    assert len(analysis.sent) == 3 and len(wire.sent) == 1
    assert [wait for wait in waits if wait] == [1, 2]
    assert len(retry_lines(caplog)) == 2
    timeouts = analysis.timeouts + wire.timeouts
    assert all(a_finite_timeout(timeout) for timeout in timeouts)


def test_a_refused_transmart_analysis_stops(monkeypatch, waits):
    analysis = Wire([("status", 403)])
    wire = Wire([])
    install_tencent(monkeypatch, wire, analysis)

    with pytest.raises(RequestRefused, match="HTTP 403"):
        TencentTranSmart("", "Chinese").translate("A paragraph.")

    assert len(analysis.sent) == 1 and wire.sent == []
    assert [wait for wait in waits if wait] == []


def test_translation_retry_does_not_repeat_transmart_analysis(
    tmp_path, monkeypatch, waits
):
    analysis = Wire([ok(None)])
    translation = Wire([("status", 503), ok("Translated.")])
    install_tencent(monkeypatch, translation, analysis)
    source = tmp_path / "book.txt"
    source.write_text("A paragraph.")
    cli.main(["--book_name", str(source), "--api_format", "tencent"])
    assert len(analysis.sent) == 1
    assert translation.sent == analysis.sent * 2
    assert [wait for wait in waits if wait] == [1]
    assert "Translated." in (tmp_path / "book_bilingual.txt").read_text()


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        '```json\n{"translated_paragraphs":["A","B"]}\n```',
        '["A","B"]',
        '{"translated_paragraphs":[null,"B"]}',
        '{"translated_paragraphs":"AB"}',
    ],
)
def test_unaligned_gemini_book_group_goes_to_singles(
    tmp_path, monkeypatch, waits, reply
):
    source = tmp_path / "book.md"
    source.write_text("First paragraph.\n\nSecond paragraph.\n")
    wire = Wire([ok(reply), ok("First answer."), ok("Second answer.")])
    install_gemini(monkeypatch, wire)
    cli.main(["--book_name", str(source), "--key", KEY, *VENDORS["gemini"].argv])
    book = (tmp_path / "book_bilingual.md").read_text()
    assert book.index("First answer.") < book.index("Second answer.")
    assert len(wire.sent) == 3
    assert not any(waits)


def test_custom_retry_does_not_print_url_secrets(monkeypatch, waits, caplog):
    endpoint = "https://reader:private@test.example/translate?token=signed"
    sent = []

    def post(url, **kwargs):
        sent.append(url)
        if len(sent) == 1:
            raise requests.ConnectionError("Connection failed at " + url)
        if len(sent) == 2:
            response = http_response(503, {})
            response.url = url
            return response
        return http_response(200, {"data": "译文"})

    monkeypatch.setattr(requests, "post", post)
    assert CustomAPI("", "Chinese", api_base=endpoint).translate("Original") == "译文"
    assert sent == [endpoint] * 3
    assert len(retry_lines(caplog)) == 2
    assert "signed" not in caplog.text and "private" not in caplog.text
