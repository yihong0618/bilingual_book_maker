"""Translation retries measured at the HTTP boundary, through the book loaders."""

import json
from zipfile import ZipFile

import httpx
import pytest
from openai import AuthenticationError

from book_maker.loader.epub_loader import EPUBBookLoader
from book_maker.loader.md_loader import MarkdownBookLoader
from book_maker.loader.txt_loader import TXTBookLoader
from book_maker.translator.chatgptapi_translator import ChatGPTAPI
from test_epub_loader_correctness import _write_epub


def endpoint(handler, *, verdict=False, **kwargs):
    model = ChatGPTAPI("test-key", "Chinese", **kwargs)
    model.model = "model"
    model.capabilities.record(model.model, verdict)
    model.openai_client = model.openai_client.with_options(
        http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    return model


def reply(content):
    return httpx.Response(
        200,
        json={
            "id": "test",
            "object": "chat.completion",
            "model": "model",
            "created": 0,
            "choices": [
                {
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                    "index": 0,
                }
            ],
        },
    )


def book_loader(tmp_path, model, route):
    def factory(*args, **kwargs):
        return model

    if route in ("tag", "plan"):
        source = tmp_path / "book.epub"
        _write_epub(source, [("chapter.xhtml", ["A paragraph."])])
        loader = EPUBBookLoader(str(source), factory, "", False, "Chinese")
        if route == "plan":
            loader.plan_mode = True
            loader.plan_classify = "all"
            loader.translate_tags = "auto"
    else:
        source = tmp_path / f"book.{route}"
        source.write_text("A paragraph.\n")
        loader_cls = TXTBookLoader if route == "txt" else MarkdownBookLoader
        loader = loader_cls(str(source), factory, "", False, "Chinese")
    return loader, source.with_stem("book_bilingual")


@pytest.mark.parametrize(
    "route,status", [("txt", 429), ("md", 503), ("tag", 503), ("plan", 429)]
)
def test_book_waits_out_one_unit(tmp_path, monkeypatch, caplog, route, status):
    monkeypatch.chdir(tmp_path)
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    requests = []

    def send(request):
        requests.append(request.content)
        if len(requests) <= 7:
            return httpx.Response(status, json={"error": {"message": "try later"}})
        return reply("Translated paragraph.")

    loader, output = book_loader(tmp_path, endpoint(send), route)
    loader.make_bilingual_book()
    if route in ("tag", "plan"):
        with ZipFile(output) as book:
            translated = book.read("EPUB/chapter.xhtml").decode()
    else:
        translated = output.read_text()
    assert "Translated paragraph." in translated
    assert len(requests) == 8 and len(set(requests)) == 1
    assert waits == [1, 2, 4, 8, 16, 32, 64]
    assert sum(
        "retrying after" in record.getMessage() for record in caplog.records
    ) == len(waits)


@pytest.mark.parametrize("verdict", [False, "strict", "json"])
def test_fatal_batch_never_sweeps_singles(monkeypatch, verdict):
    sent = []

    def send(request):
        sent.append(request.content)
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("fatal error waited"))
    model = endpoint(send, verdict=verdict)
    with pytest.raises(AuthenticationError):
        model.translate_list(["one", "two"])
    assert len(sent) == 1


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_interrupt_during_request_wait_escapes(monkeypatch, interrupt):
    sent = []

    def send(request):
        sent.append(request.content)
        return httpx.Response(429, json={"error": {"message": "slow"}})

    def stop(_):
        raise interrupt

    monkeypatch.setattr("time.sleep", stop)
    with pytest.raises(interrupt):
        endpoint(send, verdict="strict").translate_list(["one", "two"])
    assert len(sent) == 1


def test_later_piece_of_json_batch_waits_without_rebuying_first(monkeypatch, caplog):
    sent = []

    def send(request):
        content = json.loads(request.content)["messages"][-1]["content"]
        sent.append(content)
        if 1 < len(sent) < 7:
            return httpx.Response(503, json={"error": {"message": "try later"}})
        pair = ["A", "B"] if len(sent) == 1 else ["C", "D"]
        return reply(
            json.dumps(
                {
                    "chinese_paragraphs": [
                        {"id": i, "chinese_translation": text}
                        for i, text in enumerate(pair)
                    ]
                }
            )
        )

    monkeypatch.setattr("time.sleep", lambda _: None)
    model = endpoint(send, verdict="json")
    model.substrict_batch_cap = 2
    assert model.translate_list(["a", "b", "c", "d"]) == ["A", "B", "C", "D"]
    assert len(sent) == 7 and len(set(sent[1:])) == 1 and sent[0] != sent[1]
    assert (
        sum("retrying after" in record.getMessage() for record in caplog.records) == 5
    )


def test_divided_group_retries_only_its_last_single(monkeypatch):
    sent = []

    def send(request):
        sent.append(request.content)
        if len(sent) == 1:
            return reply("misaligned")
        if len(sent) == 2:
            return reply("First")
        if len(sent) <= 6:
            return httpx.Response(503)
        return reply("Second")

    monkeypatch.setattr("time.sleep", lambda _: None)
    model = endpoint(send)
    loader = EPUBBookLoader.__new__(EPUBBookLoader)
    loader.translate_model = model
    assert loader._translate_texts_aligned(["one", "two"]) == ["First", "Second"]
    assert len(sent) == 7 and len(set(sent[2:])) == 1
    assert len(set(sent[:3])) == 3


def test_a_paid_schema_refusal_is_not_replayed_when_plain_waits(monkeypatch):
    sent = []

    def send(request):
        body = json.loads(request.content)
        sent.append(body)
        if "response_format" in body:
            data = reply("").json()
            data["choices"][0]["message"]["refusal"] = "no"
            return httpx.Response(200, json=data)
        if len(sent) <= 5:
            return httpx.Response(503)
        return reply("Translated")

    monkeypatch.setattr("time.sleep", lambda _: None)
    model = endpoint(send, verdict="strict", context_flag=True)
    assert model.translate("source") == "Translated"
    assert len(sent) == 6
    assert sum("response_format" in body for body in sent) == 1
    assert model.context_translated_list == ["Translated"]


def test_unauthorized_txt_run_does_not_send_the_next_line(tmp_path, monkeypatch):
    sent = []

    def send(request):
        sent.append(request.content)
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("fatal error waited"))
    loader, output = book_loader(tmp_path, endpoint(send), "txt")
    loader.origin_book.append("Another paragraph.")
    loader.batch_size = 1
    with pytest.raises(Exception) as caught:
        loader.make_bilingual_book()
    assert isinstance(caught.value, AuthenticationError)
    assert len(sent) == 1 and not output.exists()


@pytest.mark.parametrize("status", [401, 402, 413, 404])
def test_startup_refusal_does_not_probe_a_second_model(
    tmp_path, monkeypatch, status, capsys
):
    from make_book import main

    book = tmp_path / "book.epub"
    _write_epub(book, [("chapter.xhtml", ["First.", "Second."])])
    sent = []

    def send(_client, request, **kwargs):
        sent.append(request.url.path)
        return httpx.Response(
            status,
            request=request,
            json={"error": {"message": "refused [red] offline-key"}},
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("wait on refusal"))
    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "--book_name",
                str(book),
                "--key",
                "offline-key",
                "--model_list",
                "first,second",
            ],
            markdown_loader_class=MarkdownBookLoader,
        )
    assert stopped.value.code == 1
    assert len(sent) == 1 and sent[0].endswith("/chat/completions")
    output = capsys.readouterr().out
    assert output.count("refused [red]") == 1 and "offline-key" not in output
    assert not (tmp_path / "book_bilingual.epub").exists()


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413, 422, 200])
@pytest.mark.parametrize("fmt", ["openai", "anthropic"])
def test_handoff_weather_and_refusal_never_buy_the_next_unit(
    tmp_path, monkeypatch, fmt, status, capsys
):
    from make_book import main
    from book_maker.session_context import handoff_prompt
    from book_maker.translator.capabilities import ROUTE_PROBE_PROMPT
    from test_claude_message_batches import message

    book = tmp_path / "book.md"
    book.write_text("First paragraph. " * 500 + "\n\nNext paragraph.\n")
    handoffs = []
    history_lengths = []
    units = []
    waits = []

    def send(_client, request, **kwargs):
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        if handoff_prompt()[:40] in prompt:
            handoffs.append(prompt)
            assert json.loads((tmp_path / ".book.temp.bin").read_text())["results"][
                0
            ] == ["Translated."]
            if len(handoffs) > 1 and status == 200:
                if fmt == "anthropic":
                    body = message("").model_dump(mode="json")
                    body["stop_reason"] = "refusal"
                else:
                    body = reply("").json()
                    body["choices"][0]["message"]["refusal"] = "declined"
                return httpx.Response(200, request=request, json=body)
            return httpx.Response(
                503 if len(handoffs) == 1 else status,
                request=request,
                json={"error": {"message": "refused"}},
            )
        if prompt == ROUTE_PROBE_PROMPT or "response_format" in body:
            answer = reply("no schema")
        else:
            history_lengths.append(len(body["messages"]))
            units.append(prompt)
            answer = (
                reply("Translated.")
                if fmt == "openai"
                else httpx.Response(
                    200, json=message("Translated.").model_dump(mode="json")
                )
            )
        answer.request = request
        return answer

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr("time.sleep", waits.append)
    from contextlib import nullcontext

    fatal = status in (401, 402, 403, 404)
    with pytest.raises(SystemExit) if fatal else nullcontext():
        main(
            [
                "--book_name",
                str(book),
                "--api_format",
                fmt,
                "--key",
                "offline-key",
                "--model",
                "model",
                "--batch_size",
                "1",
                "--use_context",
                "session",
                "--context-compact-at",
                "1500",
            ]
        )
    state = json.loads((tmp_path / ".book.temp.bin").read_text())
    assert state["results"] == [["Translated."], None if fatal else ["Translated."]]
    assert len(handoffs) >= 2 and handoffs[0] == handoffs[1]
    assert len(units) == (1 if fatal else 2) and "First paragraph." in units[0]
    assert waits == [1]
    assert (tmp_path / "book_bilingual.md").exists() != fatal
    out = " ".join(capsys.readouterr().out.split())
    if status == 200:
        assert (
            "the model declined the handoff report" in out
            and "the run stops here" not in out
        )
    if status in (400, 413, 422):
        assert history_lengths[1] == history_lengths[0]
        assert "starting the next context window without a summary" in out


def test_claude_retries_the_live_unit_but_not_a_wrong_wire(
    tmp_path, monkeypatch, capsys
):
    from make_book import main

    book = tmp_path / "book.epub"
    _write_epub(book, [("chapter.xhtml", ["First.", "Second."])])
    sent = []
    waits = []
    key = "offline-secret-key"

    def send(_client, request, **kwargs):
        sent.append(request.content)
        status = 503 if len(sent) < 4 else 405
        return httpx.Response(
            status, request=request, json={"error": {"message": f"no route for {key}"}}
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr("time.sleep", waits.append)
    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "--book_name",
                str(book),
                "--api_format",
                "anthropic",
                "--api_base",
                "https://gateway.test",
                "--model",
                "model",
                "--key",
                key,
                "--translate-tags",
                "p",
            ]
        )
    assert stopped.value.code == 1
    assert len(sent) == 4 and len(set(sent)) == 1 and waits == [1, 2, 4]
    text = capsys.readouterr().out
    assert "--api_format openai" in " ".join(text.split()) and key not in text
    assert not (tmp_path / "book_bilingual.epub").exists()


@pytest.mark.parametrize("route", ["md", "sections", "bundle", "epub"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_parallel_run_wakes_a_waiting_sibling(
    tmp_path, monkeypatch, caplog, capsys, route, interrupt
):
    import os
    import signal
    import threading
    from make_book import main
    from book_maker.translator.capabilities import ROUTE_PROBE_PROMPT
    from book_maker.pipeline.bundle import Bundle, TRANSLATE_STATE
    from book_maker.pipeline.to_epub import bundle_path
    from pipeline_helpers import pandoc_or_skip

    words = ["Done.", "Wait.", "Stop.", "Last."]
    sent = []
    waiting = threading.Event()

    class NoticeWait:
        def filter(self, record):
            if "retrying after" in record.getMessage():
                waiting.set()
            return True

    notice = NoticeWait()
    caplog.handler.addFilter(notice)

    def send(_client, request, **kwargs):
        data = json.loads(request.content)
        content = data["messages"][-1]["content"]
        if content == ROUTE_PROBE_PROMPT or "response_format" in data:
            answer = reply("not structured")
        else:
            word = next(w for w in words if w in content.split("Text:")[-1])
            sent.append(word)
            if word == "Wait.":
                answer = httpx.Response(503, json={"error": {"message": "weather"}})
            elif word == "Stop.":
                assert waiting.wait(3)
                if interrupt:
                    os.kill(os.getpid(), signal.SIGINT)
                    answer = httpx.Response(503, json={"error": {"message": "weather"}})
                else:
                    answer = httpx.Response(
                        402, json={"error": {"message": "refused [red] offline-secret"}}
                    )
            elif word == "Last.":
                pytest.fail("queued request after stop")
            else:
                answer = reply("Accepted.")
        answer.request = request
        return answer

    monkeypatch.setattr(httpx.Client, "send", send)
    book = tmp_path / ("book.epub" if route == "epub" else "book.md")
    extra = []
    if route == "epub":
        _write_epub(book, [(f"{i}.xhtml", [word]) for i, word in enumerate(words)])
        extra = ["--translate-tags", "p"]
    else:
        book.write_text("\n\n".join(words))
        if route == "bundle":
            pandoc_or_skip()
            extra = ["--to-epub"]
        elif route == "sections":
            extra = ["--use_context", "window"]
    with pytest.raises((SystemExit, Exception)) as stopped:
        main(
            [
                "--book_name",
                str(book),
                "--key",
                "offline-secret",
                "--model",
                "test-model",
                "--api_format",
                "openai",
                "--parallel-workers",
                "2",
                "--batch_size",
                "1",
                *extra,
            ]
        )
    caplog.handler.removeFilter(notice)
    assert stopped.value.code == (130 if interrupt else 1)
    if not interrupt:
        capture = capsys.readouterr()
        assert capture.out.count("refused [red]") == 1
        if route == "bundle":
            assert any(
                "Error:" in line and "refused [red]" in line
                for line in capture.out.splitlines()
            )
        assert "offline-secret" not in capture.out and "Traceback" not in capture.err
    assert sorted(sent) == sorted(words[:3])
    if route == "epub":
        import pickle

        state = pickle.loads((tmp_path / ".book.temp.bin").read_bytes())
        assert "Accepted." in str(state)
    else:
        state = (
            Bundle(bundle_path(book)).work_file(TRANSLATE_STATE)
            if route == "bundle"
            else tmp_path / ".book.temp.bin"
        )
        assert json.loads(state.read_text())["results"] == [
            ["Accepted."],
            None,
            None,
            None,
        ]
    assert not book.with_stem("book_bilingual").exists()


def test_interrupt_exits_with_a_provider_call_still_in_flight(tmp_path):
    import subprocess
    import sys
    from textwrap import dedent

    book = tmp_path / "book.md"
    book.write_text("One.\n\nTwo.\n")
    program = dedent("""
        import os, signal, sys, threading
        from unittest.mock import patch
        from make_book import main
        from book_maker.translator.chatgptapi_translator import ChatGPTAPI
        started=threading.Barrier(2,action=lambda: os.kill(os.getpid(),signal.SIGINT))
        def blocked(*args,**kwargs):
            started.wait(timeout=3)
            threading.Event().wait()
        with patch.object(ChatGPTAPI,'translate',blocked), patch.object(ChatGPTAPI,'_probe_verdict',return_value=False):
            main(['--book_name',sys.argv[1],'--key','fixture','--batch_size','1','--parallel-workers','2'])
    """)
    result = subprocess.run(
        [sys.executable, "-c", program, str(book)], capture_output=True, timeout=8
    )
    assert result.returncode == 130, result.stderr
    assert not book.with_name("book_bilingual.md").exists()


@pytest.mark.parametrize("fmt", ["openai", "anthropic"])
@pytest.mark.parametrize("route", ["accumulated", "sentence", "md", "txt", "stand-in"])
def test_session_handoff_bounds_history_on_each_route(
    tmp_path, monkeypatch, fmt, route
):
    from make_book import main
    from book_maker.session_context import handoff_prompt
    from book_maker.translator.base_translator import BATCH_DELIMITER
    from book_maker.translator.capabilities import ROUTE_PROBE_PROMPT
    from test_claude_message_batches import message

    extension = {"sentence": "epub", "accumulated": "epub", "stand-in": "md"}.get(
        route, route
    )
    path = tmp_path / f"book.{extension}"
    paragraphs = [f"Paragraph {i}. " + "An ordinary sentence. " * 40 for i in range(18)]
    if extension == "epub":
        flags = ["--translate-tags", "p"]
        if route == "sentence":
            sentences = " ".join(
                f"Sentence number {i} is here to fill the window with text."
                for i in range(12)
            )
            paragraphs = [f"Paragraph {i}. {sentences}" for i in range(18)]
            flags += ["--sentence_mode"]
        else:
            flags += ["--accumulated_num", "50"]
        _write_epub(path, [("chapter.xhtml", paragraphs)])
    else:
        path.write_text(("\n\n" if extension == "md" else "\n").join(paragraphs))
        flags = ["--batch_size", "1"]

    class NoCheckpointLoader(MarkdownBookLoader):
        def make_bilingual_book(self):
            for paragraph in paragraphs:
                self.translate_model.translate(paragraph)

    histories = []
    handoffs = []

    def send(_client, request, **kwargs):
        body = json.loads(request.content)
        messages = body["messages"]
        prompt = messages[-1]["content"]
        if handoff_prompt()[:40] in prompt:
            handoffs.append(len(messages))
            answer = "Continue the same voice."
        elif prompt == ROUTE_PROBE_PROMPT or "response_format" in body:
            answer = "no schema"
        else:
            histories.append(len(messages))
            segments = (
                max(1, prompt.count(BATCH_DELIMITER)) if route == "sentence" else 1
            )
            answer = BATCH_DELIMITER.join(["Translated."] * segments)
        result = (
            reply(answer)
            if fmt == "openai"
            else httpx.Response(200, json=message(answer).model_dump(mode="json"))
        )
        result.request = request
        return result

    monkeypatch.setattr(httpx.Client, "send", send)
    main(
        [
            "--book_name",
            str(path),
            "--api_format",
            fmt,
            "--model",
            "model",
            "--key",
            "offline-key",
            "--use_context",
            "session",
            "--context-compact-at",
            "1500",
            *flags,
        ],
        markdown_loader_class=NoCheckpointLoader if route == "stand-in" else None,
    )
    assert len(histories) == 18
    if extension == "txt":
        # The compatibility row explicitly sets session context aside on TXT.
        assert not handoffs and len(set(histories)) == 1
    elif route == "sentence":
        assert len(handoffs) == 3
        assert max(histories) <= (11 if fmt == "openai" else 10)
    else:
        assert len(handoffs) == 2
        assert max(histories + handoffs) <= 18
    if route != "stand-in":
        assert path.with_stem("book_bilingual").exists()


def test_sentence_refusal_stops_before_paragraph_fallback(
    tmp_path, monkeypatch, capsys
):
    from make_book import main

    path = tmp_path / "sentences.epub"
    _write_epub(
        path, [("chapter.xhtml", ["First sentence. Another sentence.", "Last."])]
    )
    sent = []

    def send(_client, request, **kwargs):
        sent.append(json.loads(request.content))
        return httpx.Response(
            402,
            request=request,
            json={"error": {"message": "declined [red] offline-secret"}},
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    with pytest.raises(SystemExit) as caught:
        main(
            [
                "--book_name",
                str(path),
                "--api_format",
                "openai",
                "--key",
                "offline-secret",
                "--sentence_mode",
                "--translate-tags",
                "p",
            ]
        )
    out = capsys.readouterr().out
    assert caught.value.code == 1 and len(sent) == 1
    assert out.count("declined [red]") == 1 and "offline-secret" not in out
    assert "Sentence translation error:" not in out


@pytest.mark.parametrize("fmt", ["openai", "anthropic"])
@pytest.mark.parametrize(
    "kind,expected_sends,expected_saved", [("epub", 22, 12), ("md", 15, 5)]
)
def test_refused_handoff_follows_the_misaligned_groups_checkpoint(
    tmp_path, monkeypatch, fmt, kind, expected_sends, expected_saved
):
    import pickle
    from make_book import main
    from book_maker.session_context import handoff_prompt
    from book_maker.translator.capabilities import ROUTE_PROBE_PROMPT, PROBE_PROMPT
    from test_claude_message_batches import message

    source = tmp_path / f"book.{kind}"
    paragraph = " ".join(
        f"Sentence number {i} is here to fill the window with text." for i in range(12)
    )
    if kind == "epub":
        _write_epub(
            source,
            [
                (
                    f"c{c}.xhtml",
                    [f"Chapter {c} paragraph {i}. {paragraph}" for i in range(6)],
                )
                for c in range(3)
            ],
        )
        flags = ["--plan-classify", "all", "--context-compact-at", "1500"]
    else:
        source.write_text(
            "\n\n".join(f"Paragraph {i}. {paragraph}" for i in range(18)) + "\n"
        )
        flags = ["--batch_size", "2", "--context-compact-at", "1600"]
    checkpoint = tmp_path / ".book.temp.bin"

    def saved():
        if not checkpoint.exists():
            return 0
        if kind == "epub":
            return len(pickle.loads(checkpoint.read_bytes())["translations"])
        return sum(
            value is not None for value in json.loads(checkpoint.read_text())["results"]
        )

    sends, handoffs = [], []

    def send(_client, request, **kwargs):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        assert not handoffs, "sent another request after the refused handoff"
        if handoff_prompt()[:40] in prompt:
            handoffs.append(saved())
            return httpx.Response(
                401, request=request, json={"error": {"message": "handoff refused"}}
            )
        if prompt == ROUTE_PROBE_PROMPT:
            answer = "PONG"
        elif prompt == PROBE_PROMPT:
            answer = "no schema"
        else:
            sends.append(prompt)
            answer = "Translated."  # every group misaligns; every single succeeds
        response = (
            reply(answer)
            if fmt == "openai"
            else httpx.Response(200, json=message(answer).model_dump(mode="json"))
        )
        response.request = request
        return response

    monkeypatch.setattr(httpx.Client, "send", send)
    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "--book_name",
                str(source),
                "--api_format",
                fmt,
                "--model",
                "model",
                "--key",
                "fixture",
                "--use_context",
                "session",
                *flags,
            ]
        )
    assert stopped.value.code == 1
    assert handoffs == [expected_saved]
    assert len(sends) == expected_sends
    assert saved() == expected_saved
    assert not source.with_stem("book_bilingual").exists()
