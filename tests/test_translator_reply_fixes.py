import json
import pytest
from book_maker.request_retry import RequestRefused
from book_maker.translator.base_translator import BatchMismatch
from test_translation_requests import endpoint, reply


@pytest.mark.parametrize("degree", [False, "strict"])
def test_blank_retried_before_history(monkeypatch, degree):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    answers = iter(["  ", "done"])

    def send(request):
        answer = next(answers)
        return reply(json.dumps({"chinese_translation": answer}) if degree else answer)

    t = endpoint(send, verdict=degree, context_flag=True)
    assert t.translate("hello") == "done"
    assert waits == [1] and t.context_translated_list == ["done"]


@pytest.mark.parametrize(
    "degree,group",
    [(False, False), ("strict", False), ("strict", True), ("json", True)],
)
@pytest.mark.parametrize("reason", ["content_filter", "refusal"])
def test_refusal_stops_once(monkeypatch, degree, group, reason):
    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("retried"))
    calls = []

    def send(request):
        calls.append(request)
        if len(calls) > 1:
            pytest.fail("repaid")
        response = reply("partial")
        body = response.json()
        if reason == "refusal":
            body["choices"][0]["message"].update(refusal="no", content=None)
        else:
            body["choices"][0]["finish_reason"] = reason
        import httpx

        return httpx.Response(200, json=body)

    t = endpoint(send, verdict=degree)
    with pytest.raises(RequestRefused):
        if group:
            t.translate_list(["one", "two"])
        else:
            t.translate("one")
    assert len(calls) == 1


@pytest.mark.parametrize("bad", [[], {}, "++1", True])
def test_invalid_ids_are_alignment_failures(monkeypatch, bad):
    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("rebought group"))
    payload = {
        "chinese_paragraphs": [{"id": i, "chinese_translation": "T"} for i in [0, bad]]
    }
    t = endpoint(
        lambda request: reply(json.dumps(payload)),
        verdict="strict" if bad is True else "json",
    )
    with pytest.raises(BatchMismatch):
        t.translate_list(["one", "two"])
