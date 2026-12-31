"""`--batch-api`: Anthropic Message Batches under the Markdown loader.

A stand-in Anthropic client, no network. What is asserted is what costs
money or a book if it is wrong: one batch per book, nothing sent live that
the batch answered, a replay that finds every request it recorded, the
repair of a bad reply sent live, a rerun that polls instead of submitting
again, and a create whose outcome is unknown that refuses to repeat itself.
"""

import json
import random
import re
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from anthropic import APIConnectionError, BadRequestError
from anthropic.types import Message

from book_maker.cli import attach_message_batches, message_batch_state_path
from book_maker.loader.md_loader import MarkdownBookLoader
from book_maker.translator import reasoning
from book_maker.translator.base_translator import BATCH_DELIMITER, PriceTable
from book_maker.translator.claude_batch import (
    PARALLEL_SET_ASIDE,
    BatchFailed,
    BatchPending,
    ClaudeBatchQueue,
    effective_body,
    request_key,
)
from book_maker.translator.claude_translator import Claude

PARAGRAPHS = [f"Paragraph number {n} of the book, in English." for n in range(1, 8)]
BOOK = "# A Chapter\n\n" + "\n\n".join(PARAGRAPHS) + "\n"


def message(text, stop_reason="end_turn", tokens=(10, 5)):
    return Message.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "text", "text": text},
            ],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]},
        }
    )


def translate_content(content):
    """What a perfect model answers: every segment, marked, in order.

    The source is what follows the built-in template's `Text:` line.
    """
    body = content.split("Text:\n\n", 1)[1]
    return BATCH_DELIMITER.join(
        f"ZH<{part.strip()}>" for part in body.split(BATCH_DELIMITER)
    )


class FakeAnthropic:
    """The parts of the SDK client the translator and the queue touch."""

    def __init__(self, answer=None):
        self.api_key = "sk-test"
        self.answer = answer or (
            lambda params: message(translate_content(params["messages"][-1]["content"]))
        )
        self.live = []
        self.created = []
        self.options = []
        self.retrieved = 0
        self.processing_polls = 1
        self.create_error = None
        self.batches_store = {}
        self.messages = SimpleNamespace(
            create=self._create,
            batches=SimpleNamespace(
                create=self._batch_create,
                retrieve=self._retrieve,
                results=self._results,
            ),
        )

    def with_options(self, **options):
        self.options.append(options)
        return self

    def _create(self, **params):
        self.live.append(params)
        return self.answer(params)

    def _batch_create(self, requests):
        self.created.append(requests)
        if self.create_error is not None:
            raise self.create_error
        batch_id = f"msgbatch_{len(self.created)}"
        self.batches_store[batch_id] = requests
        return SimpleNamespace(id=batch_id, processing_status="in_progress")

    def _retrieve(self, batch_id):
        self.retrieved += 1
        if self.processing_polls > 0:
            self.processing_polls -= 1
            counts = SimpleNamespace(processing=1, succeeded=0, errored=0)
            return SimpleNamespace(
                processing_status="in_progress", request_counts=counts
            )
        counts = SimpleNamespace(processing=0, succeeded=1, errored=0)
        return SimpleNamespace(processing_status="ended", request_counts=counts)

    def _results(self, batch_id):
        entries = [
            SimpleNamespace(
                custom_id=request["custom_id"],
                result=SimpleNamespace(
                    type="succeeded", message=self.answer(request["params"])
                ),
            )
            for request in self.batches_store[batch_id]
        ]
        random.Random(7).shuffle(entries)  # results come back in any order
        return iter(entries)


@pytest.fixture
def fake():
    return FakeAnthropic()


def make_loader(tmp_path, fake, text=BOOK):
    book = tmp_path / "book.md"
    book.write_text(text, encoding="utf-8")
    with patch("book_maker.translator.claude_translator.Anthropic", return_value=fake):
        loader = MarkdownBookLoader(
            str(book),
            Claude,
            key="sk-test",
            resume=False,
            language="Simplified Chinese",
        )
    loader.batch_size = 3
    loader.translate_model.set_model_list(["claude-sonnet-5-5"])
    with patch("book_maker.translator.claude_batch.time.sleep", lambda seconds: None):
        attach_message_batches(loader)
    loader.translate_model.batch_queue.sleep = lambda seconds: None
    return loader


def output(tmp_path):
    return (tmp_path / "book_bilingual.md").read_text(encoding="utf-8")


def test_one_batch_answers_the_whole_book_and_nothing_is_sent_live(tmp_path, fake):
    loader = make_loader(tmp_path, fake)
    loader.make_bilingual_book()

    assert len(fake.created) == 1, "one book, one batch"
    assert fake.live == [], "a request the batch answered was also sent live"
    book = output(tmp_path)
    for paragraph in PARAGRAPHS:
        assert paragraph in book
        assert f"ZH<{paragraph}>" in book
    # The create went out once, with the SDK's own retries off.
    assert {"max_retries": 0, "timeout": 600} in fake.options
    state = json.loads(message_batch_state_path(loader).read_text(encoding="utf-8"))
    assert state["submitting"] is None
    assert [batch["id"] for batch in state["batches"]] == ["msgbatch_1"]


def test_each_batch_request_is_the_body_the_live_call_would_send(tmp_path, fake):
    loader = make_loader(tmp_path, fake)
    loader.make_bilingual_book()
    for request in fake.created[0]:
        params = request["params"]
        assert request["custom_id"] == request_key(params)
        assert params["model"] == "claude-sonnet-5-5"
        assert params["max_tokens"] == 4096
        assert "extra_body" not in params


def test_a_misaligned_reply_is_repaired_live_and_the_rest_replayed(tmp_path):
    def answer(params):
        content = params["messages"][-1]["content"]
        if "Paragraph number 1 " in content and BATCH_DELIMITER in content:
            return message("one block where three were asked for")
        return message(translate_content(content))

    fake = FakeAnthropic(answer)
    loader = make_loader(tmp_path, fake)
    loader.make_bilingual_book()

    assert len(fake.created) == 1
    # Only the misaligned group went live, one paragraph at a time.
    assert fake.live, "the bad reply was accepted"
    assert all(BATCH_DELIMITER not in p["messages"][-1]["content"] for p in fake.live)
    assert len(fake.live) <= 3
    book = output(tmp_path)
    assert "one block where three" not in book
    for paragraph in PARAGRAPHS:
        assert f"ZH<{paragraph}>" in book


def test_a_reply_cut_off_at_max_tokens_is_sent_again_live(tmp_path):
    batched = []

    def answer(params):
        content = params["messages"][-1]["content"]
        text = translate_content(content)
        if "Paragraph number 4 " in content and not batched:
            batched.append(True)
            return message(text, stop_reason="max_tokens")
        return message(text)

    fake = FakeAnthropic(answer)
    loader = make_loader(tmp_path, fake)
    loader.make_bilingual_book()
    assert len(fake.created) == 1
    assert len(fake.live) == 1
    assert "Paragraph number 4 " in fake.live[0]["messages"][-1]["content"]
    assert "ZH<Paragraph number 4 of the book, in English.>" in output(tmp_path)


def test_a_rerun_after_the_batch_ended_buys_nothing(tmp_path, fake):
    make_loader(tmp_path, fake).make_bilingual_book()
    first = output(tmp_path)

    again = FakeAnthropic()
    make_loader(tmp_path, again).make_bilingual_book()
    assert again.created == [] and again.live == []
    assert output(tmp_path) == first


def test_a_rerun_polls_the_batch_it_submitted_instead_of_submitting_again(
    tmp_path, fake
):
    loader = make_loader(tmp_path, fake)

    def interrupted(self, client, batch):
        raise KeyboardInterrupt

    with patch.object(ClaudeBatchQueue, "_wait", interrupted):
        with pytest.raises(SystemExit):
            loader.make_bilingual_book()
    assert len(fake.created) == 1

    # The same account, a new process: the batch is still there.
    resumed = FakeAnthropic()
    resumed.batches_store = fake.batches_store
    make_loader(tmp_path, resumed).make_bilingual_book()
    assert resumed.created == [], "a resumed run submitted the book again"
    assert resumed.live == []
    assert resumed.retrieved >= 1
    for paragraph in PARAGRAPHS:
        assert f"ZH<{paragraph}>" in output(tmp_path)


def test_a_create_whose_outcome_is_unknown_is_never_repeated(tmp_path, fake):
    fake.create_error = APIConnectionError(
        request=httpx.Request("POST", "https://api.anthropic.com/v1/messages/batches")
    )
    loader = make_loader(tmp_path, fake)
    with pytest.raises(BatchFailed) as unknown:
        loader.make_bilingual_book()
    assert "outcome is unknown" in str(unknown.value)
    assert len(fake.created) == 1
    state = json.loads(message_batch_state_path(loader).read_text(encoding="utf-8"))
    assert state["submitting"]["keys"]

    again = FakeAnthropic()
    with pytest.raises(BatchFailed):
        make_loader(tmp_path, again).make_bilingual_book()
    assert again.created == [] and again.live == []


def test_the_recovery_the_unknown_message_describes_polls_the_found_batch(
    tmp_path, fake
):
    fake.create_error = APIConnectionError(
        request=httpx.Request("POST", "https://api.anthropic.com/v1/messages/batches")
    )
    loader = make_loader(tmp_path, fake)
    with pytest.raises(BatchFailed):
        loader.make_bilingual_book()

    # The console shows the batch was created after all: the steps the
    # message names, done by hand.
    found = FakeAnthropic()
    found.processing_polls = 0
    found.batches_store["msgbatch_found"] = fake.created[0]
    path = message_batch_state_path(loader)
    state = json.loads(path.read_text(encoding="utf-8"))
    state["batches"].append(
        {"id": "msgbatch_found", "keys": state["submitting"]["keys"]}
    )
    state["submitting"] = None
    path.write_text(json.dumps(state), encoding="utf-8")

    make_loader(tmp_path, found).make_bilingual_book()
    assert found.created == [] and found.live == []
    for paragraph in PARAGRAPHS:
        assert f"ZH<{paragraph}>" in output(tmp_path)


def test_a_batch_is_split_by_its_size_in_bytes(tmp_path, monkeypatch):
    from book_maker.translator import claude_batch

    queue = ClaudeBatchQueue(tmp_path / "state.json", endpoint="e", model="m")
    # Thirty characters, ninety bytes each: counted in characters, all
    # three would fit under this limit; in bytes, two do.
    queue.pending = {key: {"text": "字" * 30} for key in "abc"}
    limit = 3 * (len('{"text": ""}') + 30 + 100)
    monkeypatch.setattr(claude_batch, "MAX_BYTES_PER_BATCH", limit)
    assert list(queue._chunks(list("abc"))) == [["a", "b"], ["c"]]


def test_a_refused_create_is_final_and_leaves_no_marker(tmp_path, fake):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages/batches")
    fake.create_error = BadRequestError(
        "bad", response=httpx.Response(400, request=request), body=None
    )
    loader = make_loader(tmp_path, fake)
    with pytest.raises(BatchFailed) as refused:
        loader.make_bilingual_book()
    assert "refused" in str(refused.value)
    state = json.loads(message_batch_state_path(loader).read_text(encoding="utf-8"))
    assert state["submitting"] is None and state["batches"] == []


def test_usage_is_counted_once_when_the_batch_is_read(tmp_path, fake):
    loader = make_loader(tmp_path, fake)
    meter = loader.translate_model.usage
    meter.prices = PriceTable({loader.translate_model.model: {"input": 1, "output": 2}})
    loader.make_bilingual_book()
    count = sum(len(batch) for batch in fake.created)
    assert (meter.prompt, meter.completion) == (10 * count, 5 * count)
    assert meter.spent == pytest.approx(count * 20 / 2_000_000)
    loader.translate_model._note_usage(message("live"))
    assert meter.spent == pytest.approx((count * 10 + 20) / 1_000_000)

    again = make_loader(tmp_path, FakeAnthropic())
    again.make_bilingual_book()
    assert not again.translate_model.usage.summary(), "a replay was billed again"


def test_a_state_file_from_another_endpoint_is_refused(tmp_path):
    path = tmp_path / "state.claude-batch.json"
    ClaudeBatchQueue(path, endpoint="https://a.example", model="m")._save()
    with pytest.raises(BatchFailed):
        ClaudeBatchQueue(path, endpoint="https://b.example", model="m")


def test_the_body_is_the_sdk_merge_and_its_key_ignores_key_order():
    params = {
        "model": "m",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "x"}],
        "extra_body": {"output_config": {"effort": "low"}},
        "system": None,
    }
    body = effective_body(params)
    assert body == {
        "model": "m",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "x"}],
        "output_config": {"effort": "low"},
    }
    reordered = dict(reversed(list(body.items())))
    assert request_key(reordered) == request_key(body)
    assert re.fullmatch(r"[0-9a-f]{64}", request_key(body))


def test_the_collection_pass_records_and_never_sends(tmp_path):
    queue = ClaudeBatchQueue(tmp_path / "s.json", endpoint="e", model="m")
    with pytest.raises(BatchPending):
        queue.request({"model": "m", "messages": [], "max_tokens": 1})
    assert len(queue.pending) == 1
    # BatchPending is not an Exception: no `except Exception` can swallow it.
    assert not issubclass(BatchPending, Exception)


def test_parallel_workers_do_not_replay_the_batch_concurrently(
    tmp_path, fake, monkeypatch, capsys
):
    """The shared translator swaps its prompt per request: a worker entering
    mid-swap builds a body the batch never saw and pays for it live. The run
    says that the flag was set aside."""

    class NoPool:
        def __init__(self, *args, **kwargs):
            raise AssertionError("a batch replay ran on worker threads")

    monkeypatch.setattr("book_maker.loader.md_loader.run_parallel", NoPool)
    loader = make_loader(tmp_path, fake)
    loader.parallel_workers = 2
    loader.make_bilingual_book()
    assert len(fake.created) == 1 and fake.live == []
    out = " ".join(capsys.readouterr().out.split())
    assert " ".join(PARALLEL_SET_ASIDE.split()) in out


class RefusesThinkingDisabled(FakeAnthropic):
    """A model that turns thinking off only with `between_tools`.

    The batch expires; live repair refuses disabled with a 400.
    """

    REFUSAL = (
        'To turn thinking off on this model, send "thinking": {"type": '
        '"between_tools"} instead of {"type": "disabled"}.'
    )

    @staticmethod
    def _refused(body):
        return (body.get("thinking") or {}).get("type") == "disabled"

    def _error_body(self):
        return {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": self.REFUSAL},
        }

    def _create(self, **params):
        self.live.append(params)
        if self._refused(params.get("extra_body") or {}):
            raise BadRequestError(
                "Error code: 400",
                response=httpx.Response(
                    400,
                    request=httpx.Request(
                        "POST", "https://api.anthropic.com/v1/messages"
                    ),
                ),
                body=self._error_body(),
            )
        return self.answer(params)

    def _results(self, batch_id):
        entries = []
        for request in self.batches_store[batch_id]:
            if self._refused(request["params"]):
                result = SimpleNamespace(type="expired")
            else:
                result = SimpleNamespace(
                    type="succeeded", message=self.answer(request["params"])
                )
            entries.append(
                SimpleNamespace(custom_id=request["custom_id"], result=result)
            )
        return iter(entries)


def test_no_thinking_is_negotiated_when_repairing_expired_batch_items(
    tmp_path, monkeypatch
):
    """`--no-thinking` with `--batch-api` on a model that refuses `disabled`.

    The batch is built before anything is known, so it asks with the first
    rung and every item expires. The replay sends each live: the
    first refusal moves the ladder and that request goes again with
    `between_tools`; every later one is built with it.
    """
    monkeypatch.setattr(reasoning, "ANTHROPIC_CONTROLS", reasoning.anthropic_controls())
    fake = RefusesThinkingDisabled()
    loader = make_loader(tmp_path, fake)
    loader.translate_model.no_thinking = True
    loader.make_bilingual_book()

    assert len(fake.created) == 1
    assert all(
        request["params"]["thinking"] == {"type": "disabled"}
        for request in fake.created[0]
    )
    live = [(params["extra_body"] or {}).get("thinking") for params in fake.live]
    assert live[0] == {"type": "disabled"}
    assert live[1:] and all(t == {"type": "between_tools"} for t in live[1:])
    # one live request per batch item, plus the one refusal
    assert len(live) == len(fake.created[0]) + 1
    book = output(tmp_path)
    for paragraph in PARAGRAPHS:
        assert f"ZH<{paragraph}>" in book


def test_live_cli_discards_cut_groups_and_waits_out_cut_singles(
    tmp_path, monkeypatch, caplog, capsys
):
    from make_book import main
    from book_maker.translator import claude_translator as route
    from book_maker.request_retry import request_attempts

    src = tmp_path / "book.md"
    src.write_text("First paragraph.\n\nSecond paragraph.\n", encoding="utf-8")
    caps = []
    waits = []

    def answer(params):
        content = params["messages"][-1]["content"]
        if BATCH_DELIMITER in content:
            return message("CUT GROUP", stop_reason="max_tokens")
        if "First paragraph." in content:
            caps.append(params["max_tokens"])
            if caps.count(route.REPLY_TOKEN_CEILING) < 3:
                return message("CUT SINGLE", stop_reason="max_tokens", tokens=(10, 777))
        return message(translate_content(content))

    fake = FakeAnthropic(answer)
    monkeypatch.setattr(route, "Anthropic", lambda **kwargs: fake)
    monkeypatch.setattr(
        route, "request_attempts", lambda: request_attempts().copy(sleep=waits.append)
    )
    main(
        [
            "--book_name",
            str(src),
            "--api_format",
            "anthropic",
            "--model",
            "claude-test",
            "--key",
            "test-key",
            "--batch_size",
            "2",
        ]
    )
    book = output(tmp_path)
    assert "ZH<First paragraph.>" in book and "ZH<Second paragraph.>" in book
    assert len(fake.live) == len(caps) + 2  # one rejected group, one other single
    assert (
        caps == sorted(caps) and caps[0] == 4096 < caps[-1] == route.REPLY_TOKEN_CEILING
    )
    report = " ".join(capsys.readouterr().out.split())
    assert (
        report.count("cut at 4096 tokens, after 777 output tokens; asking again") == 1
    )
    assert waits == [1, 2]
    assert caplog.text.count(f"cut at {caps[-1]} tokens, after 777 output tokens") == 2
    assert all(b"CUT" not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())


@pytest.mark.parametrize("operation", ["retrieve", "results"])
def test_repeatable_batch_read_waits_then_stops_without_resubmitting(
    tmp_path, fake, operation
):
    from anthropic import APIStatusError

    loader = make_loader(tmp_path, fake)
    fake.processing_polls = 0
    calls = []
    waits = []

    def read(batch_id):
        calls.append(batch_id)
        response = httpx.Response(
            503 if len(calls) == 1 else 413,
            request=httpx.Request("GET", "https://batch.test"),
        )
        raise APIStatusError("batch read failed", response=response, body=None)

    setattr(fake.messages.batches, operation, read)
    loader.translate_model.batch_queue.sleep = waits.append
    with pytest.raises(BatchFailed):
        loader.make_bilingual_book()
    assert len(fake.created) == 1 and not fake.live
    assert calls == ["msgbatch_1"] * 2 and waits == [1]
    assert not (tmp_path / "book_bilingual.md").exists()


@pytest.mark.parametrize("batched", [True, False])
@pytest.mark.parametrize("reason", [None, "stop_sequence"])
def test_gateway_text_is_usable_without_end_turn(tmp_path, reason, batched):
    fake = FakeAnthropic(
        lambda params: message(
            translate_content(params["messages"][-1]["content"]), stop_reason=reason
        )
    )
    loader = make_loader(tmp_path, fake)
    if not batched:
        loader.translate_model.batch_queue = None
        loader.batch_api = False
    loader.make_bilingual_book()
    assert all(f"ZH<{paragraph}>" in output(tmp_path) for paragraph in PARAGRAPHS)
    assert bool(fake.live) != batched


@pytest.mark.parametrize("cap", [32, 10000])
def test_explicit_cap_remains_in_force_after_a_cut(tmp_path, monkeypatch, caplog, cap):
    from book_maker.translator import claude_translator as route
    from book_maker.request_retry import request_attempts

    fake = FakeAnthropic()
    loader = make_loader(tmp_path, fake, text="A short paragraph.")
    loader.translate_model.batch_queue = None
    loader.translate_model.extra_body = {"max_tokens": cap}
    waits = []
    monkeypatch.setattr(
        route, "request_attempts", lambda: request_attempts().copy(sleep=waits.append)
    )
    fake.answer = lambda params: message(
        "partial" if len(fake.live) == 1 else "complete",
        stop_reason="max_tokens" if len(fake.live) == 1 else "end_turn",
    )
    loader.make_bilingual_book()
    assert [p["max_tokens"] for p in fake.live] == [cap, cap]
    assert waits == [1] and "cap from --extra_body" in caplog.text
    assert "complete" in output(tmp_path) and "partial" not in output(tmp_path)


@pytest.mark.parametrize("batched", [True, False])
def test_derived_cap_exceeds_an_explicit_thinking_budget(tmp_path, fake, batched):
    loader = make_loader(tmp_path, fake)
    loader.translate_model.extra_body = {
        "thinking": {"type": "enabled", "budget_tokens": 9000}
    }
    if not batched:
        loader.translate_model.batch_queue = None
    loader.make_bilingual_book()
    requests = [r["params"] for r in fake.created[0]] if batched else fake.live
    assert requests and all(r["max_tokens"] == 9000 + 4096 for r in requests)


@pytest.mark.parametrize("thinking", [0, 2000])
def test_grown_cap_survives_a_transient_error_and_learns_the_gateway_limit(
    tmp_path, monkeypatch, capsys, thinking
):
    from anthropic import APIStatusError
    from book_maker.translator import claude_translator as route
    from book_maker.request_retry import request_attempts

    waits = []
    monkeypatch.setattr(
        route, "request_attempts", lambda: request_attempts().copy(sleep=waits.append)
    )
    actions = iter(["cut", 503, 400, "ok", "cut", "ok"])

    def answer(params):
        action = next(actions)
        if isinstance(action, int):
            response = httpx.Response(
                action, request=httpx.Request("POST", "https://gateway.invalid")
            )
            raise APIStatusError(
                "cap rejected or unavailable", response=response, body=None
            )
        return message(
            "partial" if action == "cut" else "complete",
            stop_reason="max_tokens" if action == "cut" else "end_turn",
        )

    fake = FakeAnthropic(answer)
    loader = make_loader(tmp_path, fake, text="First.\n\nSecond.")
    loader.batch_size = 1
    loader.translate_model.batch_queue = None
    if thinking:
        loader.translate_model.extra_body = {
            "thinking": {"type": "enabled", "budget_tokens": thinking}
        }
    loader.make_bilingual_book()
    floor, grown = 4096 + thinking, 8192 + thinking
    assert [p["max_tokens"] for p in fake.live] == [
        floor,
        grown,
        grown,
        floor,
        floor,
        floor,
    ]
    assert all(p["timeout"] == route.reply_timeout(p["max_tokens"]) for p in fake.live)
    assert waits == [1, 1]
    assert f"using {floor} instead" in capsys.readouterr().out
    assert "partial" not in output(tmp_path)


def test_first_derived_cap_can_fall_back_to_the_historical_limit(tmp_path):
    from anthropic import APIStatusError

    def answer(params):
        if len(fake.live) == 1:
            response = httpx.Response(
                400, request=httpx.Request("POST", "https://gateway.invalid")
            )
            raise APIStatusError("cap rejected", response=response, body=None)
        return message("complete")

    fake = FakeAnthropic(answer)
    loader = make_loader(tmp_path, fake, text="A long paragraph. " * 1500)
    loader.translate_model.batch_queue = None
    loader.make_bilingual_book()
    caps = [call["max_tokens"] for call in fake.live]
    assert len(caps) == 2 and caps[0] > 4096 and caps[1] == 4096
    assert "complete" in output(tmp_path)


def test_persistent_rejection_at_the_last_accepted_cap_stops(tmp_path):
    from anthropic import APIStatusError

    def answer(params):
        if len(fake.live) == 1:
            return message("partial", stop_reason="max_tokens")
        assert len(fake.live) <= 3, "another request after the fallback was refused"
        response = httpx.Response(
            400, request=httpx.Request("POST", "https://gateway.invalid")
        )
        raise APIStatusError("bad request", response=response, body=None)

    fake = FakeAnthropic(answer)
    loader = make_loader(tmp_path, fake, text="Only paragraph.")
    loader.translate_model.batch_queue = None
    with pytest.raises(APIStatusError):
        loader.make_bilingual_book()
    assert [p["max_tokens"] for p in fake.live] == [4096, 8192, 4096]
    assert not (tmp_path / "book_bilingual.md").exists()


@pytest.mark.parametrize("budget", [4096, 8192])
def test_first_refusal_is_preserved_when_the_fallback_cannot_hold_thinking(
    tmp_path, budget
):
    from anthropic import APIStatusError

    def answer(params):
        assert len(fake.live) == 1
        response = httpx.Response(
            400, request=httpx.Request("POST", "https://gateway.invalid")
        )
        raise APIStatusError("initial cap rejected", response=response, body=None)

    fake = FakeAnthropic(answer)
    loader = make_loader(tmp_path, fake, text="Only paragraph.")
    loader.translate_model.batch_queue = None
    loader.translate_model.extra_body = {
        "thinking": {"type": "enabled", "budget_tokens": budget}
    }
    with pytest.raises(APIStatusError, match="initial cap rejected"):
        loader.make_bilingual_book()
    assert [p["max_tokens"] for p in fake.live] == [budget + 4096]


@pytest.mark.parametrize(
    "reason",
    ["refusal", "authentication_error", "invalid_request_error", "permission_error"],
)
def test_terminal_batch_result_stops_without_live_repair(tmp_path, reason):
    from book_maker.request_retry import RequestRefused

    class Rejected(FakeAnthropic):
        def _results(self, batch_id):
            rows = list(super()._results(batch_id))
            result = rows[-1].result
            if reason == "refusal":
                result.message = message("Rejected", stop_reason="refusal")
            else:
                result.type = "errored"
                result.error = SimpleNamespace(
                    model_dump=lambda mode: {
                        "type": "error",
                        "error": {"type": reason, "message": "Rejected"},
                    }
                )
            return rows

    fake = Rejected()
    loader = make_loader(tmp_path, fake)
    with pytest.raises(RequestRefused, match=reason):
        loader.make_bilingual_book()
    path = message_batch_state_path(loader)
    receipt = path.read_bytes()
    assert reason in receipt.decode()
    assert len(fake.created) == 1 and not fake.live

    again = FakeAnthropic()
    with pytest.raises(RequestRefused, match=reason):
        make_loader(tmp_path, again).make_bilingual_book()
    assert not again.created and not again.live and not again.retrieved
    assert path.read_bytes() == receipt


def test_batch_creation_retries_only_confirmed_rate_rejections(tmp_path, fake):
    from anthropic import RateLimitError

    loader = make_loader(tmp_path, fake)
    queue = loader.translate_model.batch_queue
    fake.processing_polls = 0
    attempts, waits = [], []

    def create(requests):
        attempts.append(requests)
        if len(attempts) <= 8:
            raise RateLimitError(
                "rate limited",
                response=httpx.Response(
                    429, request=httpx.Request("POST", "https://example.test")
                ),
                body=None,
            )
        return fake._batch_create(requests)

    def wait(seconds):
        waits.append(seconds)
        assert json.loads(queue.state_path.read_bytes())["submitting"] is None

    fake.messages.batches.create = create
    queue.sleep = wait
    loader.make_bilingual_book()
    assert len(waits) == 8 and min(waits) > 0
    assert len(fake.created) == 1 and attempts == fake.created * 9 and not fake.live
    assert all(f"ZH<{p}>" in output(tmp_path) for p in PARAGRAPHS)
