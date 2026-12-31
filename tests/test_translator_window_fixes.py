import json
from unittest.mock import Mock
import pytest
from book_maker.translator.deepl_translator import DeepL
from book_maker.translator.deepl_free_translator import DeepLFree
from book_maker.translator.claude_translator import Claude
from book_maker.translator.qwen_translator import QwenTranslator
from book_maker.session_context import trim_handoff_prose
from test_vendor_requests import (
    Wire,
    build_gemini,
    batch_json,
    gemini_contents,
    ok,
    build_caiyun,
)
from test_translation_requests import endpoint, reply
from test_claude_message_batches import message


def test_exact_language():
    assert QwenTranslator("fixture", "malayalam").target_lang == "Malayalam"


@pytest.mark.parametrize("source,expected", [("French", "FR"), ("auto", "auto")])
def test_source_on_both_wires(monkeypatch, source, expected):
    from book_maker.translator import deepl_translator, deepl_free_translator

    monkeypatch.setattr("time.sleep", lambda _: None)
    paid = Mock(return_value=Mock(status_code=200, json=lambda: {"text": "done"}))
    free = Mock(return_value="done")
    monkeypatch.setattr(deepl_translator.requests, "request", paid)
    monkeypatch.setattr(deepl_free_translator.deeplx, "translate", free)
    for cls in (DeepL, DeepLFree):
        assert (
            cls("fixture", "Chinese", source_lang=source).translate("bonjour") == "done"
        )
    assert json.loads(paid.call_args.kwargs["data"])["source"] == expected
    assert free.call_args.args[1] == expected


@pytest.mark.parametrize("build", [build_gemini, build_caiyun])
def test_cue_number(monkeypatch, build):
    assert build(monkeypatch, Wire([ok("7\nYes")])).translate("7\nOui") == "7\nYes"


def test_gemini_group_window(monkeypatch):
    seen = []
    model = build_gemini(
        monkeypatch,
        Wire([batch_json("A", "B"), batch_json("C", "D")]),
        seen=seen,
        context_flag=True,
        context_paragraph_limit=1,
    )
    model.translate_list(["first", "second"])
    model.translate_list(["third", "fourth"])
    previous = gemini_contents(seen[1])[:-1]
    assert "second" in previous[0] and "first" not in previous[0] and previous[1] == "B"


def test_stateless_overlap(monkeypatch):
    seen = []
    model = build_gemini(monkeypatch, Wire([ok("A"), ok("B")]), seen=seen)
    read = model._read_translation

    def overlap(response):
        if len(seen) == 1:
            assert model.translate("second") == "B"
        return read(response)

    monkeypatch.setattr(model, "_read_translation", overlap)
    assert model.translate("first") == "A"
    assert len(gemini_contents(seen[1])) == 1


@pytest.mark.parametrize("route", ["openai", "claude"])
def test_window_groups(route):
    kwargs = dict(
        context_flag=True, context_paragraph_limit=1, prompt_template="{text}"
    )
    seen = []
    if route == "claude":
        model = Claude("fixture", "Chinese", **kwargs)

        def send(**params):
            seen.append(params["messages"])
            return message("A @@ B")

        model.client.messages.create = send
    else:

        def send(request):
            seen.append(json.loads(request.content)["messages"][1:])
            return reply("A @@ B")

        model = endpoint(send, **kwargs)
    model.translate_list(["first", "second"])
    model.translate_list(["third", "fourth"])
    assert [m["content"] for m in seen[-1][:-1]] == ["second", "B"]


def test_compact_prefix():
    seen = []

    def send(request):
        seen.append(json.loads(request.content)["messages"])
        return reply("Translation.")

    model = endpoint(
        send,
        context_flag=True,
        context_mode="session",
        context_compact_at=1,
        prompt_sys_msg="Standing.",
    )
    model.translate("one paragraph")
    assert seen[1][0] == seen[0][0]


@pytest.mark.parametrize(
    "text", ["The index maps key → byte offset.", "The index maps key → byte offset …"]
)
def test_arrow_in_sentence(text):
    assert trim_handoff_prose(text + "\nBoxer → 拳击手") == text
