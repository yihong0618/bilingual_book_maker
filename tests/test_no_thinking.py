"""`--no-thinking`: the field is negotiated, then remembered.

The flag cannot know what a given endpoint calls "do not reason" — every
vendor spells it differently and rejects the others — so the mechanism under
test is a conversation: send a spelling, read the endpoint's own validation
error, move on only when that error is about the field just sent. These pin
both halves of that: what makes the negotiation advance, and what must never
make it advance, since every wrong advance is a paid request spent on a
field the endpoint was never going to take.

Hermetic throughout. The endpoint is a dummy `create` that records the
request body and answers from a script, in the style of the `--extra_body`
tests next door; nothing here opens a socket. The anthropic route's dummy
answers in the words api.anthropic.com used when it was asked live.
"""

import logging
import threading
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from openai import BadRequestError, UnprocessableEntityError

from book_maker.request_retry import patient_retry
from book_maker.translator import reasoning
from book_maker.translator.capabilities import ModelUnavailable
from book_maker.translator.chatgptapi_translator import ChatGPTAPI
from book_maker.translator.claude_batch import (
    BatchPending,
    ClaudeBatchQueue,
    effective_body,
    request_key,
)
from book_maker.translator.claude_translator import Claude
from book_maker.translator.reasoning import (
    ANTHROPIC_NO_THINKING_CONTROLS,
    NO_THINKING_CONTROLS,
    ThinkingOff,
    rejected_parameter,
    rejected_thinking_type,
)

BASE = "https://gateway.test/v1"
REQUEST = httpx.Request("POST", f"{BASE}/chat/completions")

# The ladder, spelled out here rather than imported into the assertions: a
# reordering of the module's tuple is a change in what every run sends, and
# it should have to be made twice.
LADDER = [
    {"reasoning_effort": "none"},
    {"reasoning": {"effort": "none"}},
    {"reasoning": {"enabled": False}},
    {"enable_thinking": False},
    {"chat_template_kwargs": {"enable_thinking": False}},
    {"thinking": {"type": "disabled"}},
    {},
]


def test_the_ladder_is_what_the_tests_below_assume():
    assert list(NO_THINKING_CONTROLS) == LADDER


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    """A process-wide cache is the point; a shared one between tests is not."""
    monkeypatch.setattr(reasoning, "CONTROLS", ThinkingOff())
    monkeypatch.setattr(reasoning, "ANTHROPIC_CONTROLS", reasoning.anthropic_controls())


def _completion(content="ok"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
        model="test-model",
    )


def _rejects(field, status=400, code="unknown_parameter", message="Rejected"):
    """The endpoint refusing the field named, the way a provider spells it."""
    cls = BadRequestError if status == 400 else UnprocessableEntityError
    return cls(
        f"Error code: {status}",
        response=httpx.Response(status, request=REQUEST),
        body={"message": message, "param": field, "code": code},
    )


def _error(status, body):
    cls = BadRequestError if status == 400 else UnprocessableEntityError
    return cls(
        f"Error code: {status}",
        response=httpx.Response(status, request=REQUEST),
        body=body,
    )


class Endpoint:
    """A `create` that records each body and answers from a script."""

    def __init__(self, *script):
        self.script = list(script)
        self.bodies = []

    def __call__(self, **kwargs):
        self.bodies.append(kwargs.get("extra_body"))
        answer = self.script.pop(0) if self.script else _completion()
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def controls(self):
        """The reasoning control on each request, `{}` where there was none."""
        return [body or {} for body in self.bodies]


def _translator(endpoint, no_thinking=True, extra_body=None):
    t = ChatGPTAPI("sk-test", "Chinese", api_base=BASE)
    t.model = "test-model"
    t.no_thinking = no_thinking
    if extra_body:
        t.set_request_extras(extra_body=extra_body)
    t.openai_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=endpoint))
    )
    return t


# ------------------------------------------------------- the negotiation


class TestNegotiation:
    def test_the_first_spelling_accepted_is_the_one_every_request_uses(self):
        # nothing to negotiate: one request, one control, and the next
        # request repeats it without re-asking
        endpoint = Endpoint()
        t = _translator(endpoint)

        t.create_chat_completion("hello")
        t.create_chat_completion("again")

        assert endpoint.controls == [LADDER[0], LADDER[0]]

    def test_a_rejection_naming_the_field_moves_to_the_next_spelling(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t.create_chat_completion("hello")

        assert endpoint.controls == [LADDER[0], LADDER[1]]

    def test_the_accepted_spelling_is_cached_so_the_retry_happens_once(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t.create_chat_completion("hello")
        t.create_chat_completion("again")
        t.create_chat_completion("and again")

        # one retry in total, not one per request
        assert endpoint.controls == [LADDER[0], LADDER[1], LADDER[1], LADDER[1]]

    def test_the_cache_is_per_endpoint_and_model(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)
        t.create_chat_completion("hello")

        # a gateway serves generations of models behind one address; what the
        # last one took says nothing about this one
        t.model = "other-model"
        t.create_chat_completion("hello")

        assert endpoint.controls[-1] == LADDER[0]

    def test_a_spelling_rejected_later_moves_on_again(self):
        # the endpoint took it once and refuses it now (a model swap behind
        # the gateway, a deployment change); the ladder carries on from where
        # it was rather than starting over
        endpoint = Endpoint(_rejects("reasoning_effort"), None, _rejects("reasoning"))
        endpoint.script[1] = _completion()
        t = _translator(endpoint)

        t.create_chat_completion("hello")
        t.create_chat_completion("again")

        assert endpoint.controls == [LADDER[0], LADDER[1], LADDER[1], LADDER[2]]

    def test_every_spelling_rejected_warns_once_and_carries_on(self, capsys):
        endpoint = Endpoint(*(_rejects(next(iter(c))) for c in LADDER[:-1]))
        t = _translator(endpoint)

        t.create_chat_completion("hello")
        out = capsys.readouterr().out
        t.create_chat_completion("again")
        t.create_chat_completion("and again")
        rest = capsys.readouterr().out

        # every rung tried once, then nothing, and no further retries
        assert endpoint.controls == LADDER + [{}, {}]
        assert out.count("rejected every known reasoning control") == 1
        assert rest == ""

    def test_the_warning_is_the_sentence_the_operator_gets(self, capsys):
        endpoint = Endpoint(*(_rejects(next(iter(c))) for c in LADDER[:-1]))
        t = _translator(endpoint)

        t.create_chat_completion("hello")

        # flattened: rich wraps a long line to the terminal, and the
        # sentence is the last thing said either way
        out = " ".join(capsys.readouterr().out.split())
        assert out.endswith(
            "--no-thinking: this endpoint rejected every known reasoning "
            "control; requests continue without one."
        )

    def test_each_move_says_which_field_it_moved_to(self, capsys):
        # a negotiation nobody can see is one nobody can debug: a run that
        # paid for a refusal must not look like one that took the first field
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t.create_chat_completion("hello")

        out = " ".join(capsys.readouterr().out.split())
        # the whole control, not the field name: two rungs write `reasoning`
        # and differ only inside it
        assert 'rejected {"reasoning_effort": "none"}' in out
        assert 'asking with {"reasoning": {"effort": "none"}} instead' in out

    def test_a_settled_endpoint_says_nothing_at_all(self, capsys):
        t = _translator(Endpoint())

        t.create_chat_completion("hello")

        assert capsys.readouterr().out == ""

    def test_a_400_about_something_else_propagates_untouched(self):
        # the flag must not turn an unrelated refusal into a silent retry on
        # the operator's bill, nor swallow what the endpoint actually said
        refusal = _rejects("temperature")
        endpoint = Endpoint(refusal)
        t = _translator(endpoint)

        with pytest.raises(BadRequestError) as raised:
            t.create_chat_completion("hello")

        assert raised.value is refusal
        assert endpoint.controls == [LADDER[0]]

    def test_a_message_naming_a_neighbouring_field_is_not_a_rejection(self):
        # "reasoning_content" is another field entirely, and a control that
        # was never refused must not be spent on it
        endpoint = Endpoint(
            _error(
                400,
                {
                    "message": "Unknown parameter: 'reasoning_content'.",
                    "param": None,
                    "code": None,
                },
            )
        )
        t = _translator(endpoint)

        with pytest.raises(BadRequestError):
            t.create_chat_completion("hello")

        assert endpoint.controls == [LADDER[0]]

    def test_the_flag_off_sends_no_control_and_negotiates_nothing(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint, no_thinking=False)

        with pytest.raises(BadRequestError):
            t.create_chat_completion("hello")

        assert endpoint.controls == [{}]


class TestOperatorPrecedence:
    def test_a_field_set_in_extra_body_wins_over_the_flag(self):
        endpoint = Endpoint()
        t = _translator(endpoint, extra_body={"reasoning_effort": "high"})

        t.create_chat_completion("hello")

        assert endpoint.controls == [{"reasoning_effort": "high"}]

    def test_the_operators_field_is_not_negotiated_away(self):
        # their field, their refusal to read: the ladder must not answer a
        # rejection of something the flag did not send
        refusal = _rejects("reasoning_effort")
        endpoint = Endpoint(refusal)
        t = _translator(endpoint, extra_body={"reasoning_effort": "high"})

        with pytest.raises(BadRequestError) as raised:
            t.create_chat_completion("hello")

        assert raised.value is refusal
        assert endpoint.controls == [{"reasoning_effort": "high"}]

    def test_an_unrelated_extra_body_field_rides_along(self):
        endpoint = Endpoint()
        t = _translator(endpoint, extra_body={"seed": 7})

        t.create_chat_completion("hello")

        assert endpoint.controls == [{"reasoning_effort": "none", "seed": 7}]


class TestEveryRequestCarriesIt:
    """A probe graded on a request the run never makes grades another run."""

    def test_the_route_probe_carries_the_control(self):
        endpoint = Endpoint()
        t = _translator(endpoint)

        t._route_probe(t.openai_client, "test-model")

        assert endpoint.controls == [LADDER[0]]

    def test_the_route_probe_negotiates_before_the_run_spends(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t._route_probe(t.openai_client, "test-model")
        t._completion_text("test-model", "hello")

        assert endpoint.controls == [LADDER[0], LADDER[1], LADDER[1]]

    def test_a_route_probe_rejection_about_the_model_still_refuses(self):
        endpoint = Endpoint(
            _error(404, {"message": "model_not_found", "code": "model_not_found"})
        )
        t = _translator(endpoint)

        with pytest.raises(ModelUnavailable):
            t._route_probe(t.openai_client, "nope")

    def test_the_schema_probe_carries_the_control(self):
        endpoint = Endpoint(_completion('{"probe": "schema_ok"}'))
        t = _translator(endpoint)

        t._probe("test-model")

        assert endpoint.controls == [LADDER[0]]

    def test_a_translate_call_carries_the_control(self):
        endpoint = Endpoint()
        t = _translator(endpoint)

        t.create_chat_completion("hello")

        assert endpoint.controls == [LADDER[0]]

    def test_a_translate_call_negotiates_too(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t.create_chat_completion("hello")

        assert endpoint.controls == [LADDER[0], LADDER[1]]

    # Port 260923 (port/260920-batch): the image path (`_probe_vision`,
    # `_vision_completion_text`) arrived on the PDF feature branch after
    # --no-thinking was built, reading `self.extra_body` directly; these pin
    # that it is one of "every request" too.
    def test_the_image_probe_carries_the_control(self):
        pytest.importorskip("PIL")  # the probe draws its challenge with Pillow
        endpoint = Endpoint()
        t = _translator(endpoint)

        t._probe_vision("test-model")

        assert endpoint.controls == [LADDER[0]]

    def test_the_image_probe_negotiates_rather_than_grading_the_refusal(self):
        pytest.importorskip("PIL")  # the probe draws its challenge with Pillow
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t._probe_vision("test-model")

        assert endpoint.controls == [LADDER[0], LADDER[1]]

    def test_an_image_request_carries_the_control(self):
        endpoint = Endpoint()
        t = _translator(endpoint)

        t._vision_completion_text("test-model", [{"type": "text", "text": "q"}])

        assert endpoint.controls == [LADDER[0]]

    def test_an_image_request_negotiates_too(self):
        endpoint = Endpoint(_rejects("reasoning_effort"))
        t = _translator(endpoint)

        t._vision_completion_text("test-model", [{"type": "text", "text": "q"}])

        assert endpoint.controls == [LADDER[0], LADDER[1]]

    def test_an_image_request_keeps_the_operator_body_over_the_flag(self):
        endpoint = Endpoint()
        t = _translator(endpoint, extra_body={"reasoning_effort": "low"})

        t._vision_completion_text("test-model", [{"type": "text", "text": "q"}])

        assert endpoint.controls == [{"reasoning_effort": "low"}]


# ------------------------------------------------------- the anthropic route

ANTHROPIC = "https://api.anthropic.com"
ANTHROPIC_REQUEST = httpx.Request("POST", f"{ANTHROPIC}/v1/messages")
SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"

DISABLED = {"type": "disabled"}
BETWEEN_TOOLS = {"type": "between_tools"}

# Spelled out for the same reason as `LADDER` above.
ANTHROPIC_LADDER = [{"thinking": DISABLED}, {"thinking": BETWEEN_TOOLS}, {}]

# The `message` of each 400 api.anthropic.com answered with when asked live
# (261201), verbatim. The rule reads nothing else, so these are its evidence.
SONNET_REFUSES_DISABLED = (
    'To turn thinking off on this model, send "thinking": {"type": '
    '"between_tools"} instead of {"type": "disabled"}. The model does not '
    "think before responding. The short updates it writes between tool calls "
    "come back as thinking blocks."
)
OPUS_REFUSES_DISABLED = (
    '"thinking.type.disabled" is not supported for this model. Use '
    '"thinking.type.adaptive" and "output_config.effort" to control thinking '
    "behavior."
)
OPUS_REFUSES_BETWEEN_TOOLS = (
    '"thinking.type.between_tools" is not supported for this model.'
)

# Which `thinking.type` each model refuses, in its own words. Haiku and the
# older models take `disabled`.
REFUSALS = {
    SONNET: {"disabled": SONNET_REFUSES_DISABLED},
    OPUS: {
        "disabled": OPUS_REFUSES_DISABLED,
        "between_tools": OPUS_REFUSES_BETWEEN_TOOLS,
    },
    HAIKU: {},
}

# 400s that mention thinking, or come with it, and are about something else.
# Representative wording, not captured live.
UNRELATED_400S = [
    # the history: a thinking block missing where the endpoint wants one
    "messages.1.content.0.type: Expected `thinking` or `redacted_thinking`, "
    "but found `text`. When `thinking` is enabled, a final `assistant` "
    "message must start with a thinking block.",
    # a token limit
    "max_tokens: 64001 > 64000, which is the maximum allowed number of output "
    "tokens for claude-sonnet-5-5",
    # another parameter
    "temperature: range: 0..1",
    # a value this run did not send
    '"thinking.type.enabled" is not supported for this model.',
]


def _anthropic_error(message, status=400):
    """An error as the anthropic SDK raises it, around the API's own body."""
    cls = {
        400: anthropic.BadRequestError,
        404: anthropic.NotFoundError,
        422: anthropic.UnprocessableEntityError,
    }.get(status, anthropic.APIStatusError)
    error_type = "not_found_error" if status == 404 else "invalid_request_error"
    return cls(
        f"Error code: {status}",
        response=httpx.Response(status, request=ANTHROPIC_REQUEST),
        body={"type": "error", "error": {"type": error_type, "message": message}},
    )


class AnthropicEndpoint:
    """`messages.create`, answering as the models above do.

    `script` holds errors raised, in order, before anything else is looked
    at. `gate(call)` runs before a refusal is raised, so a test can hold
    refusals back until other requests are in flight.
    """

    def __init__(self, *script, gate=None):
        self.script = list(script)
        self.gate = gate
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.script:
            raise self.script.pop(0)
        thinking = (kwargs.get("extra_body") or {}).get("thinking") or {}
        refusal = REFUSALS.get(kwargs["model"], {}).get(thinking.get("type"))
        if refusal is not None:
            if self.gate is not None:
                self.gate(kwargs)
            raise _anthropic_error(refusal)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="译文")], usage=None
        )

    @property
    def thinking(self):
        """The `thinking` each request carried, None where there was none."""
        return [(call.get("extra_body") or {}).get("thinking") for call in self.calls]


def _claude(
    endpoint, model=SONNET, no_thinking=True, extra_body=None, api_base=None, **kw
):
    c = Claude("sk-test", "Chinese", api_base=api_base, **kw)
    c.model = model
    c.no_thinking = no_thinking
    if extra_body:
        c.set_request_extras(extra_body=extra_body)
    c.client = SimpleNamespace(
        api_key="sk-test", messages=SimpleNamespace(create=endpoint)
    )
    return c


def _in_parallel(work, *texts):
    """`work(text)` on one thread per text; returns (results, errors)."""
    results, errors = [], []

    def run(text):
        try:
            results.append(work(text))
        except Exception as error:  # the assertion reads them
            errors.append(error)

    threads = [threading.Thread(target=run, args=(text,)) for text in texts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    return results, errors


class TestTheAnthropicRoute:
    """The anthropic format's `thinking`: one field, a value per model."""

    def test_the_ladder_is_what_the_tests_below_assume(self):
        assert list(ANTHROPIC_NO_THINKING_CONTROLS) == ANTHROPIC_LADDER

    def test_the_first_request_carries_thinking_disabled(self):
        c = _claude(AnthropicEndpoint())
        assert c.request_extra_body() == {"thinking": DISABLED}

    def test_the_operators_thinking_field_wins(self):
        body = {"thinking": {"type": "enabled", "budget_tokens": 1024}}
        assert _claude(AnthropicEndpoint(), extra_body=body).request_extra_body() == (
            body
        )

    def test_the_flag_off_changes_nothing(self):
        c = _claude(AnthropicEndpoint(), no_thinking=False)
        assert c.request_extra_body() is None

    def test_a_model_that_takes_disabled_is_unchanged(self, capsys):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=HAIKU)

        c.translate("one")
        c.translate("two")

        assert endpoint.thinking == [DISABLED, DISABLED]
        assert capsys.readouterr().out == ""

    def test_a_model_that_refuses_disabled_takes_between_tools_from_then_on(
        self, capsys
    ):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=SONNET)

        assert c.translate("one") == "译文"
        c.translate("two")
        c.translate("three")

        # one refused request in the whole run, and not a word about it
        assert endpoint.thinking == [
            DISABLED,
            BETWEEN_TOOLS,
            BETWEEN_TOOLS,
            BETWEEN_TOOLS,
        ]
        assert capsys.readouterr().out == ""

    def test_a_model_with_no_off_continues_without_one_after_one_warning(self, capsys):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=OPUS)

        assert c.translate("one") == "译文"
        c.translate("two")
        c.translate("three")

        assert endpoint.thinking == [DISABLED, BETWEEN_TOOLS, None, None, None]
        out = " ".join(capsys.readouterr().out.split())
        assert out.count("rejected every known reasoning control") == 1
        # nothing in its place: no effort setting, no body at all
        assert [call["extra_body"] for call in endpoint.calls[2:]] == [None] * 3
        assert not any("output_config" in str(call) for call in endpoint.calls)

    @pytest.mark.parametrize("message", UNRELATED_400S)
    def test_a_400_about_something_else_propagates_and_the_ladder_stays(self, message):
        refusal = _anthropic_error(message)
        endpoint = AnthropicEndpoint(refusal)
        c = _claude(endpoint, model=SONNET)

        with pytest.raises(anthropic.BadRequestError) as raised:
            c.translate("one")
        assert raised.value is refusal
        assert endpoint.thinking == [DISABLED]

        # still at the first rung: the next request is what this one was
        c.translate("two")
        assert endpoint.thinking[1] == DISABLED

    def test_a_model_that_does_not_exist_propagates(self):
        missing = _anthropic_error("model: claude-nope", status=404)
        endpoint = AnthropicEndpoint(missing)
        c = _claude(endpoint, model="claude-nope")

        with pytest.raises(anthropic.NotFoundError) as raised:
            c.translate("one")
        assert raised.value is missing
        assert len(endpoint.calls) == 1
        assert reasoning.ANTHROPIC_CONTROLS.control(ANTHROPIC, "claude-nope") == {
            "thinking": DISABLED
        }

    def test_after_the_omission_an_unrelated_error_is_not_sent_again(self):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=OPUS)
        c.translate("one")
        unrelated = _anthropic_error("temperature: range: 0..1")
        endpoint.script.append(unrelated)

        with pytest.raises(anthropic.BadRequestError) as raised:
            c.translate("two")

        assert raised.value is unrelated
        assert endpoint.thinking == [DISABLED, BETWEEN_TOOLS, None, None]

    def test_the_operators_thinking_is_sent_as_written_and_never_stepped(self, capsys):
        # even when it is the very value the ladder starts with: it is the
        # operator's, and so is the refusal
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=SONNET, extra_body={"thinking": DISABLED})

        for text in ("one", "two"):
            with pytest.raises(anthropic.BadRequestError):
                c.translate(text)

        assert endpoint.thinking == [DISABLED, DISABLED]
        assert capsys.readouterr().out == ""

    def test_the_operators_other_value_rides_as_written(self):
        body = {"thinking": {"type": "enabled", "budget_tokens": 1024}, "seed": 7}
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=OPUS, extra_body=body)

        c.translate("one")

        assert endpoint.calls[0]["extra_body"] == body

    def test_the_flag_off_sends_what_it_always_sent(self):
        endpoint = AnthropicEndpoint(_anthropic_error(SONNET_REFUSES_DISABLED))
        c = _claude(endpoint, model=SONNET, no_thinking=False, extra_body={"seed": 7})

        with pytest.raises(anthropic.BadRequestError):
            c.translate("one")
        c.translate("two")

        # nothing added, nothing negotiated, a refusal not stepped on
        assert [call["extra_body"] for call in endpoint.calls] == [{"seed": 7}] * 2

    def test_a_refused_control_is_sent_again_at_once_without_a_retry_line(
        self, monkeypatch, caplog, capsys
    ):
        # through the patient retry, as the loader calls it: the refusal never
        # reaches it, so it neither waits nor says it is retrying
        slept = []
        monkeypatch.setattr("tenacity.nap.time.sleep", slept.append)
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=SONNET)

        with caplog.at_level(logging.DEBUG):
            assert patient_retry()(c.translate)("one") == "译文"

        assert endpoint.thinking == [DISABLED, BETWEEN_TOOLS]
        assert slept == []
        assert not [r for r in caplog.records if "retrying" in r.getMessage()]
        assert capsys.readouterr().out == ""

    def test_two_models_on_one_translator_keep_two_positions(self):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=SONNET)

        c.translate("one")
        c._chat_completion("question", model=HAIKU)
        c.translate("two")

        assert [call["model"] for call in endpoint.calls] == [
            SONNET,
            SONNET,
            HAIKU,
            SONNET,
        ]
        assert endpoint.thinking == [DISABLED, BETWEEN_TOOLS, DISABLED, BETWEEN_TOOLS]

    def test_two_endpoints_keep_two_positions(self):
        official, gateway = AnthropicEndpoint(), AnthropicEndpoint()
        _claude(official, model=SONNET).translate("one")
        _claude(gateway, model=SONNET, api_base="https://gateway.test").translate("one")

        assert gateway.thinking == [DISABLED, BETWEEN_TOOLS]

    def test_what_one_translator_learned_the_next_one_uses(self):
        first, second = AnthropicEndpoint(), AnthropicEndpoint()
        _claude(first, model=SONNET).translate("one")
        _claude(second, model=SONNET).translate("two")

        assert second.thinking == [BETWEEN_TOOLS]

    @pytest.mark.parametrize(
        "request_path",
        [
            pytest.param(lambda c: c.translate("one"), id="translate"),
            pytest.param(lambda c: c._chat_completion("question"), id="classify"),
            pytest.param(
                lambda c: (c.save_context("one", "一"), c._compact_session()),
                id="compact",
            ),
        ],
    )
    def test_every_request_path_negotiates(self, request_path):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=SONNET, context_flag=True, context_mode="session")
        c.quiet = True

        request_path(c)

        assert endpoint.thinking == [DISABLED, BETWEEN_TOOLS]
        # the compact turn in particular was answered, not counted as failed
        assert c._compact_failures == 0

    def test_two_requests_refused_together_move_the_ladder_once(self, capsys):
        # Parallel workers share the translator. Both requests carry
        # `disabled`, and both refusals are held until both are in flight;
        # the later one is read against what it carried, not against the
        # rung the earlier one has just moved to.
        both_sent = threading.Barrier(2, timeout=10)
        endpoint = AnthropicEndpoint(gate=lambda call: both_sent.wait())
        c = _claude(endpoint, model=SONNET)

        results, errors = _in_parallel(c.translate, "one", "two")

        assert errors == []
        assert results == ["译文", "译文"]
        assert sorted(t["type"] for t in endpoint.thinking) == [
            "between_tools",
            "between_tools",
            "disabled",
            "disabled",
        ]
        assert reasoning.ANTHROPIC_CONTROLS.control(ANTHROPIC, SONNET) == {
            "thinking": BETWEEN_TOOLS
        }
        assert capsys.readouterr().out == ""

    def test_a_model_with_no_off_is_warned_about_once_by_parallel_workers(self, capsys):
        both_sent = threading.Barrier(2, timeout=10)

        def gate(call):
            if call["extra_body"]["thinking"] == DISABLED:
                both_sent.wait()

        endpoint = AnthropicEndpoint(gate=gate)
        c = _claude(endpoint, model=OPUS)

        results, errors = _in_parallel(c.translate, "one", "two")

        assert errors == []
        assert results == ["译文", "译文"]
        assert endpoint.thinking.count(None) == 2
        out = " ".join(capsys.readouterr().out.split())
        assert out.count("rejected every known reasoning control") == 1

    def test_a_batch_item_refused_for_its_thinking_is_negotiated_live(self, tmp_path):
        endpoint = AnthropicEndpoint()
        c = _claude(endpoint, model=SONNET)
        c.batch_queue = ClaudeBatchQueue(
            tmp_path / "batch.json", endpoint=c.api_url, model=c.model
        )
        queue = c.batch_queue

        # collection: built with what is known then, the first rung
        with pytest.raises(BatchPending):
            c.translate("one")
        ((key, body),) = queue.pending.items()
        assert body["thinking"] == DISABLED

        # the batch answers it with the model's refusal, which is no
        # translation; the replay sends it live, where the ladder is
        queue.state["results"][key] = {
            "type": "errored",
            "error": {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": SONNET_REFUSES_DISABLED,
                },
            },
        }
        queue.pending = {}
        queue.mode = queue.REPLAY

        assert c.translate("one") == "译文"
        assert endpoint.thinking == [DISABLED, BETWEEN_TOOLS]
        bodies = [effective_body(call) for call in endpoint.calls]
        # Apart from its live reply budget the first body is the batch's own.
        assert request_key(dict(bodies[0], max_tokens=body["max_tokens"])) == key
        assert request_key(bodies[1]) not in queue.state["results"]
        assert bodies[1]["thinking"] == BETWEEN_TOOLS


class TestReadingWhatWasSent:
    """`ThinkingOff.rejected(..., sent=...)`: a refusal names what it refused."""

    def test_a_late_refusal_asks_again_without_moving_the_ladder(self):
        ladder = reasoning.anthropic_controls()
        disabled = ladder.control(ANTHROPIC, SONNET)
        refusal = _anthropic_error(SONNET_REFUSES_DISABLED)

        assert ladder.rejected(ANTHROPIC, SONNET, refusal, sent=disabled)
        # a second worker's refusal of the same request shape
        assert ladder.rejected(ANTHROPIC, SONNET, refusal, sent=disabled)

        assert ladder.control(ANTHROPIC, SONNET) == {"thinking": BETWEEN_TOOLS}

    def test_a_late_refusal_after_the_omission_asks_again_and_warns_no_more(
        self, capsys
    ):
        ladder = reasoning.anthropic_controls()
        disabled = ladder.control(ANTHROPIC, OPUS)
        assert ladder.rejected(
            ANTHROPIC, OPUS, _anthropic_error(OPUS_REFUSES_DISABLED), sent=disabled
        )
        between = ladder.control(ANTHROPIC, OPUS)
        assert ladder.rejected(
            ANTHROPIC, OPUS, _anthropic_error(OPUS_REFUSES_BETWEEN_TOOLS), sent=between
        )
        assert ladder.control(ANTHROPIC, OPUS) == {}
        capsys.readouterr()

        # a worker whose `disabled` request is refused only now
        assert ladder.rejected(
            ANTHROPIC, OPUS, _anthropic_error(OPUS_REFUSES_DISABLED), sent=disabled
        )
        assert ladder.control(ANTHROPIC, OPUS) == {}
        assert capsys.readouterr().out == ""

    def test_a_request_that_carried_nothing_is_never_refused(self):
        ladder = reasoning.anthropic_controls()
        assert not ladder.rejected(
            ANTHROPIC, OPUS, _anthropic_error(OPUS_REFUSES_DISABLED), sent={}
        )
        assert ladder.control(ANTHROPIC, OPUS) == {"thinking": DISABLED}

    def test_a_refusal_of_another_value_is_not_this_ones(self):
        ladder = reasoning.anthropic_controls()
        disabled = ladder.control(ANTHROPIC, OPUS)
        ladder.rejected(
            ANTHROPIC, OPUS, _anthropic_error(OPUS_REFUSES_DISABLED), sent=disabled
        )
        between = ladder.control(ANTHROPIC, OPUS)

        # the request carried `between_tools`; a refusal of `disabled` is not
        # an answer about it
        assert not ladder.rejected(
            ANTHROPIC, OPUS, _anthropic_error(OPUS_REFUSES_DISABLED), sent=between
        )
        assert ladder.control(ANTHROPIC, OPUS) == {"thinking": BETWEEN_TOOLS}


class TestAnthropicRefusalMatching:
    """What the anthropic ladder reads as "this model does not take that value"."""

    @pytest.mark.parametrize(
        "message,refused",
        [
            (SONNET_REFUSES_DISABLED, "disabled"),
            (OPUS_REFUSES_DISABLED, "disabled"),
            (OPUS_REFUSES_BETWEEN_TOOLS, "between_tools"),
        ],
    )
    @pytest.mark.parametrize("sent", ["disabled", "between_tools"])
    def test_each_live_refusal_names_only_the_value_it_refused(
        self, message, refused, sent
    ):
        verdict = rejected_thinking_type(
            _anthropic_error(message), {"thinking": {"type": sent}}
        )
        assert verdict is (sent == refused)

    @pytest.mark.parametrize(
        "status,message",
        [
            # right words, wrong status
            (500, OPUS_REFUSES_DISABLED),
            (401, OPUS_REFUSES_DISABLED),
            (404, "model: claude-nope"),
            *((400, message) for message in UNRELATED_400S),
            # a complaint about the field as such: no live answer has this
            # shape, so it is not read as one and propagates
            (400, "Unknown parameter: thinking"),
        ],
    )
    def test_these_are_not(self, status, message):
        error = _anthropic_error(message, status)
        assert not rejected_thinking_type(error, {"thinking": DISABLED})

    @pytest.mark.parametrize(
        "body",
        [
            None,
            "<html>Bad request</html>",
            [],
            {"type": "error", "error": "Invalid request"},
            {"type": "error", "error": {"type": "invalid_request_error"}},
        ],
    )
    def test_an_unreadable_body_is_no_evidence(self, body):
        error = anthropic.BadRequestError(
            "Error code: 400",
            response=httpx.Response(400, request=ANTHROPIC_REQUEST),
            body=body,
        )
        assert not rejected_thinking_type(error, {"thinking": DISABLED})

    def test_the_omission_rung_can_never_be_rejected(self):
        error = _anthropic_error(OPUS_REFUSES_DISABLED)
        assert not rejected_thinking_type(error, {})

    def test_a_422_counts(self):
        error = _anthropic_error(OPUS_REFUSES_DISABLED, status=422)
        assert rejected_thinking_type(error, {"thinking": DISABLED})


# --------------------------------------------------------- the matcher


class TestRejectionMatching:
    """What counts as "the endpoint refused this field", and what does not.

    Ported from jev-ultrafast, whose four commits on this are the reason the
    rule is field-specific: a matcher that reads any 400 as a rejection
    spends the whole ladder on one unrelated complaint and then omits the
    control for a run that would have taken the first spelling.
    """

    CONTROL = {"reasoning": {"effort": "none"}}

    @pytest.mark.parametrize(
        "detail",
        [
            {"message": "Unknown parameter: 'reasoning'."},
            {"message": "Unsupported value: 'reasoning.effort' does not support none."},
            {"message": "'reasoning' is not supported with this model."},
            {"param": "reasoning.effort", "code": "unsupported_value"},
            {"message": "Unrecognized request argument supplied: reasoning"},
            # an unquoted field at the end of a sentence: the period is not
            # part of the path
            {"message": "Unknown parameter: reasoning."},
        ],
    )
    def test_these_are_rejections_of_the_field(self, detail):
        assert rejected_parameter(_error(400, detail), self.CONTROL)

    @pytest.mark.parametrize(
        "status,body",
        [
            # right words, wrong status: an auth or server failure is not a
            # verdict about a request field
            (401, {"message": "Unknown parameter: 'reasoning'."}),
            (500, {"param": "reasoning", "code": "unknown_parameter"}),
            # blames another field
            (
                400,
                {"param": "max_tokens", "message": "Unknown parameter: 'reasoning'."},
            ),
            # merely mentions it
            (400, {"message": "max_tokens is too small for reasoning"}),
            # a neighbouring field's name must not be swallowed
            (400, {"message": "Unknown parameter: 'reasoning_content'."}),
            (
                400,
                {"message": "Unrecognized request argument supplied: reasoning_effort"},
            ),
            # names the field but does not reject it
            (400, {"param": "reasoning", "message": "Internal processing failed"}),
            # nothing readable
            (400, {"message": None}),
            (400, {"error": "Invalid request"}),
            (400, []),
            (400, None),
            (400, "<html>Bad request</html>"),
            # a provider that puts something that is not a string in `code`
            # must not crash the matcher
            (400, {"param": "reasoning", "code": ["unknown_parameter"]}),
            (400, {"param": "reasoning", "code": {"kind": "unknown_parameter"}}),
        ],
    )
    def test_these_are_not(self, status, body):
        assert not rejected_parameter(_error(status, body), self.CONTROL)

    def test_the_envelope_form_is_read_too(self):
        # a gateway that hands the SDK `{"error": {...}}` unopened
        error = _error(400, {"error": {"param": "reasoning", "code": "invalid_value"}})
        assert rejected_parameter(error, self.CONTROL)

    def test_the_omission_rung_can_never_be_rejected(self):
        # it sends nothing, so nothing can be refused on its behalf — this is
        # what stops the ladder looping once it has run out
        assert not rejected_parameter(_error(400, {"param": "reasoning"}), {})

    def test_a_422_counts(self):
        assert rejected_parameter(
            _error(422, {"param": "reasoning", "code": "invalid_parameter"}),
            self.CONTROL,
        )
