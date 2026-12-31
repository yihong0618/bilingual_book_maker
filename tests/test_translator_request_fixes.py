from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock
from itertools import cycle

import pytest
from openai import RateLimitError, BadRequestError, APIConnectionError

from book_maker.translator import reasoning
from test_chatgptapi_translator import _translator, _api_error, _completion
from test_no_thinking import _translator as negotiating, _rejects, LADDER
from test_vision import _translator as vision, SCHEMA, PNG
from test_vendor_requests import build_gemini, Wire, ok


@pytest.mark.parametrize("session", [False, True])
def test_classifier_weather(monkeypatch, session):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    send = Mock(side_effect=[_api_error(RateLimitError, 429), _completion("yes")])
    model = _translator(create=send)
    answer = (
        model._classify_turn([], "m") if session else model._chat_completion("question")
    )
    assert answer == "yes" and waits == [1]


def test_gemini_weather(monkeypatch):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    model = build_gemini(monkeypatch, Wire([("status", 503), ok("yes")]))
    assert model._chat_completion("question") == "yes" and 1 in waits


def test_terminal_plain_classifier_rejection():
    model = _translator(
        create=Mock(side_effect=_api_error(BadRequestError, 400, "invalid input"))
    )
    with pytest.raises(BadRequestError):
        model._chat_completion("question")


def test_a_late_rejection_does_not_step_twice(monkeypatch):
    monkeypatch.setattr(reasoning, "CONTROLS", reasoning.ThinkingOff())
    bodies = []
    gate = Barrier(2, timeout=3)

    def send(**kwargs):
        body = kwargs["extra_body"]
        bodies.append(body)
        if body == LADDER[0]:
            gate.wait()
            raise _rejects("reasoning_effort")
        return _completion("done")

    model = negotiating(send)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(model.create_chat_completion, ["one", "two"]))
    assert bodies == [LADDER[0], LADDER[0], LADDER[1], LADDER[1]]


def test_model_survives_sibling_rotation(monkeypatch):
    gate = Barrier(2, timeout=3)
    model = _translator(create=lambda **kw: _completion(kw["model"]))
    model.model_list = cycle(["first", "second"])

    def aligned():
        gate.wait()
        return False

    monkeypatch.setattr(model, "_ensure_structured_support", aligned)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(model.translate, ["one", "two"])) == ["first", "second"]


def test_vision_weather(monkeypatch):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    send = Mock(side_effect=[_api_error(RateLimitError, 429), _completion("NONE")])
    assert vision(send).vision_verdict() == "unsupported"
    assert waits == [1] and send.call_count == 2


def test_deadline_does_not_send_again(monkeypatch):
    now = [0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setattr("time.sleep", lambda s: now.__setitem__(0, now[0] + s))
    from test_vision import REQUEST

    send = Mock(side_effect=APIConnectionError(request=REQUEST))
    with pytest.raises(APIConnectionError):
        vision(send).structured_json_with_image("read", SCHEMA, PNG, deadline=1)
    assert send.call_count == 1


def test_cold_probe_uses_the_question_budget(monkeypatch):
    monkeypatch.setattr("time.monotonic", lambda: 10.0)
    send = Mock(return_value=_completion('{"digits":"1"}'))
    t = vision(send, verdict=None)
    options = Mock(return_value=t.openai_client)
    t.openai_client.with_options = options
    t.structured_json_with_image("read", SCHEMA, PNG, deadline=13)
    assert options.call_args_list[0].kwargs == {"max_retries": 0, "timeout": 3}


def test_gemini_bad_input_does_not_descend(monkeypatch):
    from google.genai.errors import ClientError

    model = build_gemini(monkeypatch, Wire([("status", 400)]))
    with pytest.raises(ClientError):
        model._response_schema_rung("query", {"schema": {"type": "object"}}, "model")
