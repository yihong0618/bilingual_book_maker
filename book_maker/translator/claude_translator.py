import re
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

import httpx
from rich import print
from anthropic import (
    Anthropic,
    omit,
    APIStatusError,
    BadRequestError,
    UnprocessableEntityError,
)

from . import reasoning
from .destination import guard_client
from .base_translator import BUILTIN_PROMPT, HANDOFF_DECLINED, Base, BatchMismatch
from .capabilities import REASONING_ALLOWANCE_TOKENS
from .claude_batch import usable_reply
from ..request_retry import RequestRefused, request_attempts
from ..config import config
from ..session_context import (
    SEED_MAX_TOKENS,
    SessionHistory,
    compact_budget_for,
    estimate_tokens,
    handoff_prompt,
    before_translation_request,
    seed_cap,
)
from ..redaction import public_address, redact, remember

REPLY_TOKEN_CEILING = 8192
# Slow gateways may produce only four output tokens per second, including thinking.
SECONDS_PER_REPLY_TOKEN = 0.25
TRANSPORT_TIMEOUT_SECONDS = 20
CAP_REJECTED = "The endpoint rejected a reply cap of {cap}; using {accepted} instead for {model} for this run."
INITIAL_REPLY_FLOOR = 4096
BATCH_REPLY_TOKENS = (
    INITIAL_REPLY_FLOOR  # Part of the durable Message Batch request key.
)
CUT_REPLY = "the reply was cut at {cap} tokens, after {output} output tokens"
WRONG_WIRE = (
    "{address} does not answer the anthropic shape at /v1/messages ({reason}). "
    "If it is an OpenAI-compatible endpoint, pass --api_format openai."
)
CUT_GROWING = "{detail}; asking again with a reply cap of {cap}."
EXPLICIT_CUT = CUT_REPLY + " (cap from --extra_body)"
REFUSED_REPLY = (
    "The model declined this text (stop reason: refusal), so the run stops here. "
    "Run again to try it once more, or continue with another model."
)


def reply_timeout(cap):
    return httpx.Timeout(
        TRANSPORT_TIMEOUT_SECONDS,
        read=max(TRANSPORT_TIMEOUT_SECONDS, cap * SECONDS_PER_REPLY_TOKEN),
    )


def thinking_budget(extra_body):
    thinking = (extra_body or {}).get("thinking")
    budget = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
    return budget if type(budget) is int and budget > 0 else 0


def batch_budget(extra_body):
    return BATCH_REPLY_TOKENS + thinking_budget(extra_body)


def reply_budget(source, extra_body=None):
    estimated = 2 * estimate_tokens(source) + REASONING_ALLOWANCE_TOKENS
    translation_room = max(INITIAL_REPLY_FLOOR, min(REPLY_TOKEN_CEILING, estimated))
    return translation_room + thinking_budget(extra_body)


# The window this route falls back to when the CLI hands it a limit of 0.
# Borrowed from the openai route deliberately: how many pairs are worth
# re-sending is a property of the mode, not of the endpoint serving it, and
# two numbers for one question is how they drift apart.
DEFAULT_CONTEXT_PARAGRAPH_LIMIT = config["translator"]["chatgptapi"][
    "context_paragraph_limit"
]


def _sdk_base_url(api_base):
    """Trim the request path the SDK is going to add back.

    `Anthropic(base_url=...)` appends `/v1/messages` itself, so a URL copied
    from a gateway's docs (`https://host/v1`, or the whole
    `https://host/v1/messages`) produces `/v1/v1/messages` and a 403 whose
    text — "HTTP node only allows access to inference API paths" — points
    nowhere near the cause.
    """
    if not api_base:
        return None
    base = api_base.strip().rstrip("/")
    trimmed = False
    if base.endswith("/messages"):
        base = base[: -len("/messages")].rstrip("/")
        trimmed = True
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
        trimmed = True
    if trimmed:
        print(
            f"[dim]using anthropic base_url {public_address(base)} (the SDK adds /v1)[/dim]"
        )
    return base


def _text_blocks(message):
    """The text of a reply: its `text` blocks joined, other blocks skipped.

    A model with extended thinking answers with a `thinking` block before
    its text, so `content[0]` is not the reply. Empty when no block is text.
    """
    return "".join(
        block.text for block in message.content if getattr(block, "type", "") == "text"
    )


# A reply whose whole content sits inside one symmetric pair of triple-backtick
# fences. The opening fence may carry a markdown info string ("```zh"), but only
# when it owns its line — otherwise "```Animal Farm```" would read "Animal" as a
# language tag and lose the first word of the translation. `(?P=fence)` pins the
# closing run to the same length as the opening one, and the trailing `\s*\Z`
# makes it the *last* fence in the reply, not the first one found.
_OUTER_FENCE = re.compile(
    r"""\A\s*
        (?P<fence>`{3,})
        (?:(?P<tag>[A-Za-z0-9_+.#-]*)[ \t]*\r?\n)?
        (?P<body>.*?)
        (?P=fence)\s*\Z
    """,
    re.DOTALL | re.VERBOSE,
)


def _strip_outer_fence(text, source=None):
    """Unwrap a translation the model handed back inside a code fence.

    This route's built-in prompt used to delimit the source with triple
    backticks ("...the text within triple backticks..."), and models mirrored
    the delimiter back around their answer. Nothing downstream removes it, so
    the fences were written into the book: `<p>```动物庄园```</p>` on every
    paragraph of a default anthropic run (seen live 260905, plain and
    `--use_context session` alike). The built-in prompt has fenced nothing
    since 261125 (`BUILTIN_PROMPT`); the unwrap still runs under it, so a
    reply that comes back fenced anyway is still read as what is inside.

    The fix is here, on the reply, and only under the built-in prompt: a
    custom `--prompt` owns its reply format. Only a *symmetric outer* wrap is
    removed:

    * no wrap, or an opening fence with no closing one, and the text comes
      back byte-identical — a half-fenced reply is a damaged reply, and
      quietly half-repairing it hides that;
    * a fence run inside the body means the reply is a document with code
      blocks in it rather than a wrapped translation, so it is left alone;
    * a wrap around nothing is left alone too, rather than manufacturing an
      empty translation out of a garbage reply;
    * and when the *source* passage is itself one fenced block, a fenced
      reply is a faithful translation of it, not a mirrored delimiter — it
      keeps its fence.
    """
    if source is not None and _OUTER_FENCE.match(source):
        return text
    match = _OUTER_FENCE.match(text or "")
    if not match:
        return text
    body = match.group("body")
    # Anything as long as the outer fence, inside it, and this is not a wrap.
    if match.group("fence") in body:
        return text
    body = body.strip()
    return body if body else text


def _empty_handoff_reason(message, cap):
    """Why a handoff reply carried no text, as the failure line says it.

    A reply cut at `max_tokens` before its first text block spent the cap on
    something else first (thinking, on the models that think by default),
    and the line says so with the numbers; any other empty reply keeps the
    general words.
    """
    if getattr(message, "stop_reason", None) != "max_tokens":
        return "the endpoint returned an empty reply"
    usage = getattr(message, "usage", None)
    output = getattr(usage, "output_tokens", None) if usage is not None else None
    return (
        f"the reply was cut at max_tokens ({cap}) before any text, after "
        f"{'?' if output is None else output} output tokens"
    )


def _reply_text(message):
    """`_text_blocks`, but a reply with no text at all is an error, not ""."""
    text = _text_blocks(message)
    if not text.strip():
        kinds = ", ".join(getattr(b, "type", "?") for b in message.content) or "none"
        raise ValueError(f"the reply carried no text block (blocks: {kinds})")
    return text


class Claude(Base):
    # The built-in user template; its system message is `BUILTIN_PROMPT`'s
    # too, sent under the conditions `resolve_prompt` sets out.
    DEFAULT_PROMPT = BUILTIN_PROMPT["user"]

    SUPPORTS_SESSION_CONTEXT = True
    SUPPORTS_PARALLEL_CONTEXT = True
    SUPPORTS_REQUEST_EXTRAS = True
    SUPPORTS_MESSAGE_BATCHES = True

    # `--batch-api`: a `claude_batch.ClaudeBatchQueue` every translation
    # request goes through (`_create`); None sends each one live.
    batch_queue = None

    # Session-mode state, declared here so the window-mode path is well
    # defined on any instance — including the test fixtures that build one
    # without running __init__. `session is None` means window mode
    # everywhere in this class.
    session = None
    handoff_path = None
    context_compact_at = None
    no_context_compact = False
    context_mode = "window"

    # Set by the CLI from --quiet. Suppresses this class's own echoes.
    quiet = False
    style_note = None

    def __init__(
        self,
        key,
        language,
        api_base=None,
        prompt_template=None,
        prompt_sys_msg=None,
        temperature=1.0,
        context_flag=False,
        context_paragraph_limit=5,
        context_mode="window",
        context_compact_at=None,
        no_context_compact=False,
        style_note=None,
        handoff_path=None,
        **kwargs,
    ) -> None:
        super().__init__(key, language)
        base_url = _sdk_base_url(api_base)
        self.api_url = base_url or "https://api.anthropic.com"
        # One key, not the whole comma-separated list; rotate_key advances it.
        self.client = guard_client(
            Anthropic(
                default_headers={"Authorization": omit},
                base_url=base_url,
                api_key=next(self.keys),
                timeout=TRANSPORT_TIMEOUT_SECONDS,
                max_retries=0,
            )
        )
        self.model = "claude-haiku-4-5-20251001"  # default it for now
        self.language = language
        # `_uses_stock_prompt` is construction-time intent, because
        # batch prompts have extra instructions but a stock-prompt batch must
        # still unwrap a fence.
        self.prompt_template, self.prompt_sys_msg, self._uses_stock_prompt = (
            self.translation_prompt(prompt_template, prompt_sys_msg)
        )
        self.temperature = temperature
        self.context_flag = context_flag
        self.context_list = []
        self.context_translated_list = []
        # The CLI's default is 0, and 0 here meant the window kept nothing at
        # all: save_context appended a pair and popped it again on the same
        # call, so --use_context bought a request-shaped no-op.
        self.context_paragraph_limit = (
            context_paragraph_limit
            if context_paragraph_limit > 0
            else DEFAULT_CONTEXT_PARAGRAPH_LIMIT
        )
        # Session mode replaces the window entirely; `session is None` is the
        # single test for "are we in window mode" everywhere below.
        self.context_mode = context_mode or "window"
        self.session = (
            SessionHistory()
            if context_flag and self.context_mode == "session"
            else None
        )
        self.context_compact_at = context_compact_at
        self.no_context_compact = no_context_compact
        self.style_note = style_note
        self.handoff_path = Path(handoff_path) if handoff_path else None
        self._compact_failures = 0

    # Both of these turn off exactly what session mode cannot afford, and both
    # are the same question — is a byte-stable prefix being maintained? — so
    # they answer it the same way. Window mode is untouched by either.

    @property
    def BATCH_SYS_MSG_PER_REQUEST(self):
        """False while a session is open: the system message is part of the prefix.

        Anthropic caches the system message together with the history, so
        borrowing `prompt_sys_msg` for the length of one grouped request moves
        the prefix for that request and leaves the next one no longer extending
        it. Every poetry group would then cost a full-price re-read of the
        whole accumulated history — the one expense session mode exists to
        avoid. The batch contract is not lost by this: `_build_batch_prompt`
        also puts it at the head of the user prompt, and that rides with the
        request rather than in front of it.
        """
        return self.session is None

    @property
    def BATCH_CONTEXT_PER_LINE(self):
        """False while a session is open: the history replays what was sent.

        A window keeps paragraphs, so it wants one pair per line. A session
        keeps requests, and the grouped request was a single exchange — split
        into per-line pairs, the history stops matching what the endpoint
        actually saw, and the prefix breaks a second way. Off, `context_flag`
        is left alone for the batch request and `translate` records the
        joined exchange itself — verbatim by construction, since it saves
        the very content it just sent.
        """
        return self.session is None

    # ---- --no-thinking ----------------------------------------------------

    def _no_thinking_control(self, model=None):
        """The `thinking` value `--no-thinking` sends to this model now, or {}.

        `thinking` is part of the anthropic wire format, so every endpoint
        that speaks it knows the field, but not every model takes the same
        value: the endpoint is asked over `reasoning.ANTHROPIC_CONTROLS`.
        Empty when the flag is off, when the ladder has run out for this
        endpoint and model (the run was told once), and when `--extra_body`
        sets `thinking` itself: the operator said what to send, and it is
        sent as written and never stepped.
        """
        if not self.no_thinking or reasoning.ANTHROPIC_NO_THINKING_FIELDS & set(
            self.extra_body
        ):
            return {}
        return reasoning.ANTHROPIC_CONTROLS.control(self.api_url, model or self.model)

    def _extra_body_with(self, control):
        """The request's `extra_body` around `control`; `--extra_body` wins."""
        return {**control, **self.extra_body} or None

    def request_extra_body(self, model=None):
        """See `Base.request_extra_body`."""
        return self._extra_body_with(self._no_thinking_control(model))

    def _negotiating(self, send, model=None):
        """`send(extra_body)`, sent again at once when the `thinking` is refused.

        A refusal of the control is an answer, not weather: the same request
        goes straight back with the next value, with no wait and no retry
        line, and the patient retry never sees it (to which a 400 is final).
        Anything else — a refused history, a token limit, another parameter,
        a model that does not exist — propagates exactly as before, and so
        does every error when no control was sent. `send` gets a fresh body
        each time round; it must not build its own.
        """
        model = model or self.model
        while True:
            control = self._no_thinking_control(model)
            try:
                return request_attempts()(send, self._extra_body_with(control))
            except (BadRequestError, UnprocessableEntityError) as error:
                if not control or not reasoning.ANTHROPIC_CONTROLS.rejected(
                    self.api_url, model, error, sent=control
                ):
                    raise

    def set_request_extras(self, extra_body=None, extra_headers=None):
        """See `Base.set_request_extras`. Headers ride on the client."""
        self.extra_body = extra_body or {}
        self.extra_headers = extra_headers or {}
        remember(*self.extra_headers.values())
        if self.extra_headers:
            self.client = self.client.with_options(default_headers=self.extra_headers)

    def rotate_key(self):
        """Advance to the next key, as the comma-separated form promises.

        `Anthropic.api_key` is writable, so this needs no new client. Without
        it a multi-key run sent the literal string "a,b" as the credential
        and failed authentication.
        """
        self.client.api_key = next(self.keys)

    def set_model_list(self, model_list):
        """Take the model to use. Any id the endpoint serves is accepted.

        Claude has no model rotation, so when several are named the first
        wins — announced, not silently.
        """
        models = [m.strip() for m in model_list if m and m.strip()]
        if not models:
            raise ValueError("--model_list is empty")
        if len(models) > 1:
            print(
                f"[yellow]ℹ claude uses one model per run; taking "
                f"'{models[0]}' and ignoring {len(models) - 1} more[/yellow]"
            )
        self.model = models[0]

    def _explain_wrong_shape(self, error):
        """Re-raise `error`, naming the fix when a gateway does not serve this shape.

        A 404 or 405 from a host other than Anthropic's own usually means the
        endpoint speaks the OpenAI shape only. On api.anthropic.com a 404 is
        about the model, so it is passed through untouched.
        """
        host = (urlparse(self.api_url).hostname or "").lower()
        status = getattr(error, "status_code", None)
        official = host == "anthropic.com" or host.endswith(".anthropic.com")
        if official or status not in (404, 405):
            raise error
        address = public_address(self.api_url)
        raise RequestRefused(
            WRONG_WIRE.format(
                address=address,
                reason=redact(str(error).replace(self.api_url, address)),
            )
        ) from None

    def _user_content(self, text, template=None):
        """The user message for one unit.

        Deterministic for a given text, which is what lets session mode store
        exactly what it sent without threading the string around — the
        functional preambles included, since they are a function of the text
        too.
        """
        template = self.prompt_template if template is None else template
        return self._fold_standing_instructions(
            self._functional_preamble(text)
            + template.format(
                # `{crlf}` is documented for `--prompt` and was filled on the
                # openai and codex routes only; here the same template raised
                # KeyError mid-book.
                text=text,
                language=self.language,
                crlf="\n",
            )
        )

    def create_messages(self, text, intermediate_messages=None):
        """Create messages for the current translation request"""
        current_msg = {"role": "user", "content": self._user_content(text)}

        messages = []
        if intermediate_messages:
            messages.extend(intermediate_messages)
        messages.append(current_msg)

        return messages

    def create_context_messages(self):
        """Create a message pair containing all context paragraphs"""
        if self.session is not None:
            # Session mode: the whole append-only history is the prefix. The
            # per-unit window below does not apply — that is the mode this
            # one replaces.
            return self.session.messages()
        if not self.context_flag or not self.context_list:
            return []

        # Create a single message pair for all previous context
        return [
            {
                "role": "user",
                "content": self.prompt_template.format(
                    text="\n\n".join(self.context_list),
                    language=self.language,
                    crlf="\n",
                ),
            },
            {"role": "assistant", "content": "\n\n".join(self.context_translated_list)},
        ]

    def save_context(self, text, t_text):
        """Save the current translation pair to context"""
        if not self.context_flag:
            return

        if self.session is not None:
            self._save_session_context(text, t_text)
            return

        self.context_list.append(text)
        self.context_translated_list.append(t_text)

        # Keep only the most recent paragraphs within the limit
        if len(self.context_list) > self.context_paragraph_limit:
            self.context_list.pop(0)
            self.context_translated_list.pop(0)

    # ---- session mode -----------------------------------------------------

    def _cache_kwargs(self):
        """The cache breakpoint session mode is built on, or nothing.

        Anthropic caches nothing unless it is asked to: without this the
        history is re-read at full input price on every request, which is
        strictly worse than the window mode session mode replaces. The
        top-level breakpoint marks the last block of the request, so each
        request writes the pair it just added and reads everything before it.

        Window mode asks for none — its prefix is three paragraphs and would
        only pay the write premium.
        """
        if self.session is None:
            return {}
        return {"cache_control": {"type": "ephemeral"}}

    def _note_usage(self, message, model=None, *, rate=1):
        """Add what the endpoint billed for this request to the meter.

        Anthropic's `input_tokens` leaves the cached part out, so the prompt
        total is the three input counts together; `cache_read_input_tokens`
        is the number a gateway that drops `cache_control` never reports.
        """
        try:
            usage = getattr(message, "usage", None)
            if usage is None:
                return
            read = getattr(usage, "cache_read_input_tokens", 0) or 0
            written = getattr(usage, "cache_creation_input_tokens", 0) or 0
            self.usage.note(
                (getattr(usage, "input_tokens", 0) or 0) + read + written,
                getattr(usage, "output_tokens", 0),
                read,
                model=model or self.model,
                rate=rate,
            )
        except Exception:
            # a readout, not a gate: a usage record shaped strangely by a
            # gateway is not a reason to stop a paid run
            return

    def _session_budget(self):
        """How large a window may grow before it rolls over."""
        if self.context_compact_at is None:
            return compact_budget_for(self.model)
        return self.context_compact_at

    def _compact_session(self):
        """Ask for a handoff report, then start the next window seeded with it.

        The report is requested on top of the existing history — that is the
        one turn where the whole window is worth re-reading, because it is
        being condensed into what replaces it.
        """
        budget = self._session_budget()
        # This route carries no glossary of its own (SUPPORTS_GLOSSARY is
        # False on it), so the compact turn is never asked for a renderings
        # block nobody would read.
        prompt = handoff_prompt(with_glossary=False, with_style=not self.style_note)
        messages = [
            *self.session.messages(),
            {"role": "user", "content": prompt},
        ]
        # Layer (b) of the seed bound: this route's native cap, a required
        # field, so there is no spelling to discover and nothing to fall back
        # to. The report's own size plus the openai route's thinking
        # allowance, because the current Claude models think by default (the
        # model decides per request how much) and the thinking counts against
        # this cap: seen live 261201, Haiku 5.5 answered a 200-token cap with
        # a thinking block only, cut at max_tokens, and on a Sonnet 5.5 run
        # about one handoff request in four came back empty at
        # SEED_MAX_TOKENS alone, the others with a report. The allowance
        # is as safe to be generous with here as there: `seed_cap` truncates
        # the seed whatever arrives, so the headroom costs some output tokens
        # on one request per window and cannot make the seed bigger.
        cap = SEED_MAX_TOKENS + REASONING_ALLOWANCE_TOKENS
        r = self._negotiating(
            lambda extra_body: self.client.messages.create(
                max_tokens=cap,
                timeout=reply_timeout(cap),
                messages=messages,
                # The same system message every other request on this
                # route sends, `--source_lang` note included: the compact
                # turn used the raw attribute and so ran under different
                # standing instructions than the window it was condensing.
                system=self.standing_instructions(),
                temperature=self.temperature,
                model=self.model,
                extra_body=extra_body,
                **self._cache_kwargs(),
            )
        )
        self._note_usage(r)
        if getattr(r, "stop_reason", None) == "refusal":
            self._compact_failed(HANDOFF_DECLINED, budget)
            return
        try:
            report_text = _text_blocks(r)
            if report_text and getattr(r, "stop_reason", None) == "max_tokens":
                self._compact_failed(
                    CUT_REPLY.format(
                        cap=cap,
                        output=getattr(getattr(r, "usage", None), "output_tokens", "?"),
                    ),
                    budget,
                )
                return
        except Exception as e:
            self._compact_failed(e, budget)
            return
        if not report_text.strip():
            # A 200 carrying nothing — an empty or tool-only content list,
            # which a gateway can answer with. Nothing was raised, so this
            # used to count as a successful compaction: the window was reset
            # and seeded with the empty string, throwing away the whole
            # accumulated context and buying nothing for it. Emptiness is the
            # only thing refused here (owner ruling 260913); a reply that is
            # merely poor is seeded, bounded by the cap.
            self._compact_failed(_empty_handoff_reason(r, cap), budget)
            return
        self._compact_failures = 0

        # This route never asks for renderings (`with_glossary=False` above),
        # so nothing is parsed out of the prose — only the split and the
        # shape-based tidy every route's seed gets.
        report = self._handoff_report(self.session.windows, report_text)
        self._show_handoff(report)
        if self.handoff_path:
            try:
                self._write_session_handoff(report)
            except OSError as e:
                # The paragraph is already translated and billed. Failing here
                # would lose it over a file that is not what was asked for.
                print(
                    f"[yellow]ℹ could not write {self.handoff_path} ({e}); "
                    f"the run continues without a saved handoff[/yellow]"
                )
        self.session.reset(seed=report.seed_text(seed_cap(budget)))

    def _chat_completion(self, prompt, model=None):
        """One question, one answer — the channel plan classification needs.

        No native structured-output rung on purpose: nobody here runs the
        official Anthropic API, so its schema feature cannot be tested, and
        the gateways that serve the anthropic shape drop schema fields
        anyway. Measured 260807 on api.b.ai: Claude ignores `response_format`
        entirely, and still answers 12 of 12 signatures with legal verdicts
        through this rung. The lint is what establishes that, not the request.

        Deliberately outside the translation flow: no context pairs, no
        prompt template, no saved history.
        """
        model = model or self.model
        try:
            return self._complete_text(
                prompt,
                dict(model=model, messages=[{"role": "user", "content": prompt}]),
            )
        except (BadRequestError, UnprocessableEntityError) as e:
            self.warn_if_extras_refused(e)
            raise
        except APIStatusError as e:
            self._explain_wrong_shape(e)

    def attach_batch_queue(self, queue):
        """Send translation requests through `queue` (`--batch-api`).

        The batch calls get a client of their own, pinned to the key in use
        now: a batch is read back with the credentials that created it, and
        `rotate_key` moves the translation client on. Longer timeout too --
        a create carries the whole book.
        """
        self.batch_queue = queue
        self.batch_client = self.client.with_options(
            api_key=self.client.api_key, timeout=600
        )

    def run_batch(self):
        """Submit what the collection pass recorded and wait for it."""
        self.batch_queue.run(
            self.batch_client, note_usage=partial(self._note_usage, rate=0.5)
        )

    def _complete_text(self, source, params, *, grouped=False, queue=None):
        """Keep the budget and any retry on this request, never on the translator."""
        model = params["model"]
        explicit_cap = (self.extra_body or {}).get("max_tokens")
        override_cap = type(explicit_cap) is int and explicit_cap > 0
        ceilings = self.__dict__.setdefault("_reply_ceilings", {})
        derived = reply_budget(source, self.extra_body)
        ceiling = ceilings.get(
            model, REPLY_TOKEN_CEILING + thinking_budget(self.extra_body)
        )
        cap = explicit_cap if override_cap else min(ceiling, derived)
        fallback_cap = (
            INITIAL_REPLY_FLOOR
            if not override_cap
            and thinking_budget(self.extra_body) < INITIAL_REPLY_FLOOR < cap
            else None
        )

        def send(extra_body):
            if queue is not None:
                # A previous live repair may have negotiated a new control.
                # Look up the body frozen at collection, not the live one.
                stored = queue.request(
                    dict(params, max_tokens=batch_budget(params["extra_body"]))
                )
                if stored is not None:
                    return stored, True
            extras = dict(extra_body or {})
            if override_cap:
                extras.pop("max_tokens", None)
            live = dict(
                params,
                max_tokens=cap,
                timeout=reply_timeout(cap),
                extra_body=extras or None,
            )
            return self.client.messages.create(**live), False

        for attempt in request_attempts():
            while True:
                try:
                    reply, replayed = self._negotiating(send, model)
                except APIStatusError as error:
                    if error.status_code != 400 or fallback_cap is None:
                        raise
                    ceiling = min(ceiling, fallback_cap)
                    ceilings[model] = ceiling
                    print(
                        CAP_REJECTED.format(
                            cap=cap, accepted=ceiling, model=redact(model)
                        )
                    )
                    cap = ceiling
                    fallback_cap = None
                    continue
                fallback_cap = None
                if not replayed:
                    self._note_usage(reply, model)
                reason = getattr(reply, "stop_reason", "end_turn")
                text = _text_blocks(reply)
                if usable_reply(reason, text):
                    return text
                if reason in ("pause_turn", "tool_use"):
                    raise RequestRefused(
                        f"Claude stopped at {reason} without completing the translation."
                    )
                if reason == "refusal":
                    raise RequestRefused(REFUSED_REPLY)
                if reason != "max_tokens":
                    if grouped:
                        raise BatchMismatch()
                    with attempt:
                        _reply_text(reply)
                    break
                output = getattr(getattr(reply, "usage", None), "output_tokens", "?")
                detail = (EXPLICIT_CUT if override_cap else CUT_REPLY).format(
                    cap=cap, output=output
                )
                if grouped:
                    raise BatchMismatch(detail)
                queue = None
                if override_cap or cap >= ceiling:
                    with attempt:
                        raise ValueError(detail)
                    break
                fallback_cap = cap
                cap = min(2 * cap, ceiling)
                print(CUT_GROWING.format(detail=detail, cap=cap))

    def translate(self, text, *, batch=None):
        before_translation_request()
        self.rotate_key()

        if batch is None:
            messages = self.create_messages(text, self.create_context_messages())
            system = self.standing_instructions()
        else:
            messages = batch.messages(self.create_context_messages())
            system = batch.system
        params = dict(
            messages=messages,
            system=system,
            temperature=self.temperature,
            model=self.model,
            extra_body=self.request_extra_body(),
            **self._cache_kwargs(),
        )

        # The EPUB loader's collection copy (`claude_batch`): every request
        # is recorded and answered with its own source, stored reply or not,
        # so the copy takes the same path through the book whatever the
        # store already holds. A grouped request's source is the joined
        # segments, which split back into exactly the segments sent.
        if self.batch_queue is not None:
            if self.batch_queue.mode == self.batch_queue.COLLECT:
                self.batch_queue.collected_extra_body = params["extra_body"]
            else:
                params["extra_body"] = self.batch_queue.collected_extra_body
        if self.batch_queue is not None and self.batch_queue.stand_in:
            self.batch_queue.collect(
                dict(params, max_tokens=batch_budget(params["extra_body"]))
            )
            return text

        try:
            t_text = self._complete_text(
                text, params, grouped=batch is not None, queue=self.batch_queue
            )
        except APIStatusError as e:
            self._explain_wrong_shape(e)
        # Blocks first, fences second: the strip has to see the final joined
        # text, or a reply split across two text blocks ("```" + "译文```")
        # keeps its wrapper. Everything downstream — the batch splitter, the
        # session history, the book — then sees the same unwrapped string.
        # Stock prompt only (`_strip_outer_fence` has the history): a custom
        # `--prompt` owns its reply format — one asking for fenced Markdown
        # must receive it.
        if self._uses_stock_prompt:
            t_text = _strip_outer_fence(t_text, source=text)

        if batch is None and self.context_flag:
            self.save_context(text, t_text)

        return t_text if batch is not None else self._checked_translation(text, t_text)

    def translate_list(self, text_list):
        """Translate a group of paragraphs in one request.

        Plan mode hands whole batches of short units here, and the batch is
        the point: consecutive short lines only survive if they are
        translated together, with their neighbours in view. The inherited
        default loops over `translate` and dissolves the group into isolated
        lines, which is the one thing `--poetry-group-size` exists to
        prevent.

        The delimiter contract and the count check come from the base, so
        this route and the openai one agree on what a batch looks like — and
        on raising `BatchMismatch` rather than repairing a bad reply here.
        The loader's ladder owns the repair.
        """
        return self._do_batch_translate(
            text_list, self.DEFAULT_PROMPT, self._user_content, self.translate
        )
