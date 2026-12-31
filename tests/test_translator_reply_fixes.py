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


def test_empty_schema_answer_retries_without_changing_format(monkeypatch):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    formats = []

    def send(request):
        formats.append(
            json.loads(request.content).get("response_format", {}).get("type")
        )
        if len(formats) > 2:
            pytest.fail("duplicate request")
        return reply(None if len(formats) == 1 else '{"chinese_translation":"done"}')

    model = endpoint(send, verdict="strict")
    assert model.translate("Hello") == "done"
    assert waits == [1] and formats == ["json_schema", "json_schema"]


def test_async_length_still_warns_and_uses_answer(monkeypatch, capsys):
    import asyncio
    from test_async_translator import _chatgpt_for_async_test, FakeAsyncClient

    model = _chatgpt_for_async_test()
    client = FakeAsyncClient("fragment")
    client.chat.completions.create.return_value.choices[0].finish_reason = "length"
    monkeypatch.setattr(model, "_get_async_client", lambda key: client)
    result = asyncio.run(model.translate_async("the source"))
    assert result.text == "fragment"
    assert "token limit" in capsys.readouterr().out
