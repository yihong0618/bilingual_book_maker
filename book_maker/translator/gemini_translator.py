import json
from copy import copy
import re
import time
from os import environ
from itertools import cycle

from google import genai
from google.genai import types, errors
from rich import print

# pydantic, which the SDK builds the reply schema with, takes only this
# TypedDict before Python 3.12.
from typing_extensions import TypedDict

from .destination import check_destination
from .contributions import record_model
from .base_translator import BUILTIN_PROMPT, Base, BatchMismatch, resolve_prompt
from ..request_retry import (
    RequestRefused,
    is_refusal,
    raise_if_refused,
    request_attempts,
)
from ..structured import RungRejected, extract_json_object, unwrap_schema_echo

# Each attempt's limit, in milliseconds (the SDK's unit). The SDK sets none,
# so a connection that stops answering would hold the run for ever; this is
# the openai route's 300 seconds.
REQUEST_TIMEOUT_MS = 300_000


def _openapi_schema(schema):
    """JSON Schema -> the OpenAPI subset `response_schema` accepts.

    Gemini's schema dialect has no `additionalProperties` and no `strict`, and
    spells its types in upper case. Anything it does not understand is a 400,
    which only costs a rung — but converting is cheap and keeps the strongest
    rung reachable for the classify schema, whose properties are built at run
    time from signature names and so can never be a TypedDict.
    """
    body = schema.get("schema", schema)
    return _openapi_node(body)


def _openapi_node(node):
    if not isinstance(node, dict):
        return node
    out = {}
    if node.get("type"):
        out["type"] = str(node["type"]).upper()
    for key in ("description", "enum", "required"):
        if key in node:
            out[key] = node[key]
    if isinstance(node.get("properties"), dict):
        out["properties"] = {
            name: _openapi_node(spec) for name, spec in node["properties"].items()
        }
    if "items" in node:
        out["items"] = _openapi_node(node["items"])
    return out


def _finish_reason(response):
    """The first candidate's finish reason, or None when there is none."""
    candidates = getattr(response, "candidates", None) or []
    return getattr(candidates[0], "finish_reason", None) if candidates else None


# The finish reasons by which the provider says it will not answer this text,
# from the SDK's `FinishReason`: the content was blocked, or (LANGUAGE) the
# model does not support the language, which asking again cannot change
# either. Not OTHER: it does not say the text was refused.
BLOCK_FINISH_REASONS = frozenset(
    {
        types.FinishReason.SAFETY,
        types.FinishReason.RECITATION,
        types.FinishReason.BLOCKLIST,
        types.FinishReason.PROHIBITED_CONTENT,
        types.FinishReason.SPII,
        types.FinishReason.LANGUAGE,
        types.FinishReason.IMAGE_SAFETY,
        types.FinishReason.IMAGE_PROHIBITED_CONTENT,
        types.FinishReason.IMAGE_RECITATION,
    }
)


def _reason_name(reason):
    """`SAFETY`, not `FinishReason.SAFETY`."""
    return getattr(reason, "value", reason)


def _block_reason(response):
    """Why the provider blocked this reply, or None when it did not.

    A prompt it refused outright (`prompt_feedback.block_reason`, any value
    but unspecified), or a candidate stopped for a `BLOCK_FINISH_REASONS`.
    """
    feedback = getattr(response, "prompt_feedback", None)
    blocked = getattr(feedback, "block_reason", None)
    if blocked and blocked != types.BlockedReason.BLOCKED_REASON_UNSPECIFIED:
        return _reason_name(blocked)
    finish = _finish_reason(response)
    if finish in BLOCK_FINISH_REASONS:
        return _reason_name(finish)
    return None


class _Blocked(Exception):
    """A reply without text that the provider blocked: an answer, not weather.

    `model` is the model that blocked it, filled in by the attempt.
    """

    def __init__(self, reason):
        super().__init__(f"the reply was blocked (finish reason: {reason})")
        self.reason = reason
        self.model = None


generation_config = types.GenerateContentConfig(
    temperature=1.0,
    top_p=1,
    top_k=1,
    max_output_tokens=8192,
)

safety_settings = [
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
]

PROMPT_ENV_MAP = {
    "user": "BBM_GEMINIAPI_USER_MSG_TEMPLATE",
    "system": "BBM_GEMINIAPI_SYS_MSG",
}


BATCH_REPLY_SHAPE = "the reply did not contain a list of translated paragraphs"


class TranslationResponse(TypedDict):
    """Schema for batch translation response."""

    translated_paragraphs: list[str]


class Gemini(Base):
    """
    Google gemini translator
    """

    # The built-in user template; its system message is `BUILTIN_PROMPT`'s
    # too, sent under the conditions `resolve_prompt` sets out.
    DEFAULT_PROMPT = BUILTIN_PROMPT["user"]

    # Configuration constants
    DEFAULT_INTERVAL = 3
    DEFAULT_CONTEXT_PARAGRAPH_LIMIT = 5

    # `translate` and `translate_list` wait out their own failures
    # (`request_retry`) and return translations or raise, so no loader wraps
    # them in a second wait.
    owns_request_retries = True

    # This route's context is the chat object, and
    # `_clone_translator_for_context` gives each worker a fresh one — that
    # branch was written for this class.
    SUPPORTS_PARALLEL_CONTEXT = True

    # Regex patterns
    TAG_PATTERN = r"<step3_refined_translation>(.*?)</step3_refined_translation>"

    # `--prompt`'s style section. Class-level so an instance built without
    # __init__ — a subclass, a test double — still answers.
    style_note = None

    @staticmethod
    def translation_prompt(user, system):
        return resolve_prompt(
            (user, environ.get(PROMPT_ENV_MAP["user"])),
            (system, environ.get(PROMPT_ENV_MAP["system"])),
            no_system=None,  # Allow None, but not empty string
        )

    def __init__(
        self,
        key,
        language,
        api_base=None,
        prompt_template=None,
        prompt_sys_msg=None,
        context_flag=False,
        context_paragraph_limit=0,
        temperature=1.0,
        style_note=None,
        **kwargs,
    ) -> None:
        super().__init__(key, language)
        # `api_base` used to be swallowed by **kwargs and discarded, so
        # --api_base was a silent no-op for gemini and every request went to
        # generativelanguage.googleapis.com regardless.
        self.api_base = api_base
        self.context_flag = context_flag
        self.context_paragraph_limit = (
            context_paragraph_limit
            if context_paragraph_limit > 0
            else self.DEFAULT_CONTEXT_PARAGRAPH_LIMIT
        )
        self.prompt, self.prompt_sys_msg, _ = self.translation_prompt(
            prompt_template, prompt_sys_msg
        )
        # `--prompt`'s style section. It used to fall into **kwargs and be
        # discarded here, so a style this route was given was never sent.
        self.style_note = style_note
        self.interval = self.DEFAULT_INTERVAL
        self.client = self._new_client()
        generation_config.temperature = temperature

    def _new_client(self):
        # SDK retries stay off (its default): every retry is the shared
        # policy's, with its one line per wait.
        # The CLI passes "" for no --api_base; the SDK takes only None as
        # "use the default address".
        origin = (
            self.api_base
            or environ.get("GOOGLE_GEMINI_BASE_URL")
            or "https://generativelanguage.googleapis.com"
        )

        def check(request):
            check_destination(origin, request.url)

        http_options = types.HttpOptions(
            client_args={"event_hooks": {"request": [check]}},
            base_url=self.api_base or None,
            timeout=REQUEST_TIMEOUT_MS,
        )
        return genai.Client(api_key=next(self.keys), http_options=http_options)

    def _system_instruction(self):
        """The system slot's value, or None.

        `--prompt`'s system section and its style section fill it, with
        `{language}`/`{crlf}` resolved the way the other routes resolve them.
        None rather than "": this SDK takes an absent instruction, and an
        empty one is not the same request.
        """
        return self.standing_instructions() or None

    def _build_config_kwargs(
        self, response_mime_type: str | None = None, response_schema: type | None = None
    ) -> dict:
        """Build configuration kwargs for API calls."""
        config_kwargs = {
            "temperature": generation_config.temperature,
            "top_p": generation_config.top_p,
            "top_k": generation_config.top_k,
            "max_output_tokens": generation_config.max_output_tokens,
            "safety_settings": safety_settings,
            # `--source_lang` names the source; the note is fixed for a
            # run, so it belongs with the run's standing instructions.
            "system_instruction": self._system_instruction(),
        }

        if response_mime_type:
            config_kwargs["response_mime_type"] = response_mime_type

        if response_schema:
            config_kwargs["response_schema"] = response_schema

        return config_kwargs

    def _note_usage(self, response, model=None) -> None:
        """Record one response's tokens on the shared meter.

        Nothing else reads Gemini's `usage_metadata`, so without this a run
        reports no tokens and a provider entry's prices never apply. A
        response without the field (or with None counts, which the SDK does
        return) is skipped rather than counted as zero-cost.
        """
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return
        self.usage.note(
            prompt=getattr(meta, "prompt_token_count", 0) or 0,
            completion=getattr(meta, "candidates_token_count", 0) or 0,
            cached=getattr(meta, "cached_content_token_count", 0) or 0,
            # a classification request may name --plan-classify-model, and
            # pricing it as the translation model would be wrong
            model=model or getattr(self, "model", None),
        )

    def _user_content(self, text: str) -> str:
        """The turn's text: the user template, and nothing standing.

        Gemini's system slot is `system_instruction`, and `--prompt`'s system
        and style sections both go there — style is a standing instruction, so
        it is said once per window rather than with every paragraph. `{crlf}`
        is filled too: it is documented for `--prompt` and used to raise
        KeyError here.
        """
        return self._fold_standing_instructions(
            self.prompt.format(text=text, language=self.language, crlf="\n")
        )

    def _extract_translation_text(self, response_text: str) -> str:
        """Extract translation from response, handling custom tags if present."""
        text = response_text.strip()
        tag_match = re.search(self.TAG_PATTERN, text, re.DOTALL)
        if tag_match:
            text = tag_match.group(1).strip()
        return text

    def create_convo(self, history=None):
        """A new chat on the current client and model, holding `history`."""
        config_kwargs = self._build_config_kwargs()
        self.convo = self.client.chats.create(
            model=self.model,
            config=types.GenerateContentConfig(**config_kwargs),
            history=history,
        )

    def rotate_model(self):
        self.model = next(self.model_list)
        self.create_convo()

    def rotate_key(self):
        self.client = self._new_client()
        self.create_convo()

    def _manage_conversation_history(self, texts, result):
        history = self.convo.get_history()
        limit = 2 * self.context_paragraph_limit
        if texts:
            # One JSON exchange is several paragraphs. Keep aligned pairs so
            # a later request can include the tail of this group alone.
            history = history[:-2]
            for source, target in zip(
                texts[-self.context_paragraph_limit :],
                result[-self.context_paragraph_limit :],
            ):
                history.extend(
                    [
                        types.UserContent(parts=self._user_content(source)),
                        types.ModelContent(parts=target),
                    ]
                )
        if texts or len(history) > limit:
            self.create_convo(history[-limit:])

    def _ask(self, message, read, config=None, texts=None):
        """`read(reply)` for one message sent in the chat, asked until answered.

        Every failure but a fatal one and a `BatchMismatch` is waited out
        under the shared policy, one request at a time. An attempt is a
        transaction: the SDK records a turn as soon as HTTP succeeds, so a
        failed attempt — an HTTP error, a reply `read` rejects, an interrupt
        — puts the chat back as it was before `message`. Neither the next
        attempt nor the next paragraph sees it, and the turns before it
        survive the key or model the failure rotated to. The full history
        is the snapshot: a chat built from it derives the curated one the
        SDK sends, as the original did.

        A reply the provider blocked is not weather either: the message
        moves at once to the next configured model that has not blocked it,
        and is refused when none is left. The count is this message's; the
        next one may use every model again.
        """
        owner = self
        if not self.context_flag:
            # Only the SDK connection pool is shared, never a mutable chat.
            self = copy(self)
            self.create_convo()
        history = list(self.convo.get_history())
        blocked = set()
        while True:
            try:
                result = self._attempts(message, read, config, history, blocked)
                break
            except _Blocked as block:
                self._move_past_block(block, blocked, history)
        if self.context_flag:
            self._manage_conversation_history(texts, result)
        else:
            # Start later requests with the last successful fallback, not its history.
            owner.model = self.model
        time.sleep(self.interval)
        return result

    def _attempts(self, message, read, config, history, blocked):
        """`read(reply)` from one model, transient failures waited out."""
        for attempt in request_attempts(unless=(BatchMismatch, _Blocked)):
            with attempt:
                model = self.model
                try:
                    chat = self.convo
                    response = chat.send_message(message, config=config)
                    self._note_usage(response)
                    result = read(response)
                    record_model(
                        getattr(chat, "_model", model),
                        len(result) if isinstance(result, list) else 1,
                    )
                    return result
                except BaseException as error:
                    if isinstance(error, _Blocked):
                        error.model = model
                    self._undo_attempt(error, history, blocked)
                    raise

    def _move_past_block(self, block, blocked, history):
        """The next model that has not blocked this message, or the refusal."""
        blocked.add(block.model)
        following = self._next_model(blocked)
        if following is None:
            raise RequestRefused(
                f"Gemini blocked this text on every configured model "
                f"(finish reason: {block.reason})"
            ) from None
        print(
            f"[yellow]ℹ {block.model} blocked this text (finish reason: "
            f"{block.reason}); asking {following}[/yellow]"
        )
        self.model = following
        self.create_convo(history)

    def _next_model(self, avoid):
        """The configured model after the current one not in `avoid`, or None.

        Chosen from the configured names and the current model, not from
        the shared `model_list` cycle, which a parallel worker or a rotation
        may have moved: that could lead back to a model that blocked this
        message.
        """
        names = list(getattr(self, "_configured_model_names", None) or (self.model,))
        start = names.index(self.model) + 1 if self.model in names else 0
        for name in names[start:] + names[:start]:
            if name not in avoid:
                return name
        return None

    def _undo_attempt(self, error, history, blocked=frozenset()):
        """Rotate past a failed attempt and restore the chat to `history`.

        A refusal (a 4xx that is not weather) is raised as `RequestRefused`
        and rotates nothing: the run stops on it. Any other API or transport
        failure moves to the next key, or for an API error that says blocked
        or stop to the next model, as this route always has — never to one
        in `blocked`, the models that blocked this message. A reply that
        could not be used, a blocked reply (its caller picks the model), and
        an interrupt keep both.
        """
        refused = isinstance(error, errors.ClientError) and is_refusal(error.code)
        if (
            isinstance(error, Exception)
            and not isinstance(error, (ValueError, BatchMismatch, _Blocked))
            and not refused
        ):
            message = str(error).lower()
            if isinstance(error, errors.APIError) and (
                "blocked" in message or "stop" in message
            ):
                self.model = self._next_model(blocked | {self.model}) or self.model
            else:
                self.rotate_key()
        self.create_convo(history)
        if refused:
            raise_if_refused("Gemini", error.code, f"{error.status}: {error.message}")

    def _read_translation(self, response):
        """The reply's translation, or why there is none.

        A reply without text that the provider blocked is `_Blocked`; any
        other reply without text is ValueError, asked again. A reply with
        text is kept whatever its finish reason, as before.
        """
        t_text = self._extract_translation_text(response.text or "")
        reason = _block_reason(response)
        if t_text:
            return t_text, reason
        if reason:
            raise _Blocked(reason)
        raise ValueError(
            f"Gemini answered with no text (finish reason: "
            f"{_reason_name(_finish_reason(response))})"
        )

    def translate(self, text: str) -> str:
        """Gemini's translation of `text`, or the error that stopped it."""
        text_list = text.splitlines()
        paragraph_num = None
        if len(text_list) > 1 and text_list[0].isdigit():
            paragraph_num = text_list[0]

        t_text, blocked = self._ask(self._user_content(text), self._read_translation)
        # Restore paragraph number if present
        if paragraph_num and t_text.splitlines()[0].strip() != paragraph_num:
            t_text = f"{paragraph_num}\n{t_text}"
        if blocked:
            self._warn_translation(text, f"Gemini {blocked} fragment")
            return t_text
        return self._checked_translation(text, t_text)

    # ------------------------------------------------- plan classification

    def _generate(self, prompt: str, model=None, **config_kwargs) -> str:
        """One stateless request. Never `self.convo`.

        Classification must not enter the translation conversation: its
        question and answer would become context for the paragraphs that
        follow it.
        """
        config = types.GenerateContentConfig(
            safety_settings=safety_settings, **config_kwargs
        )
        try:
            response = request_attempts()(
                self.client.models.generate_content,
                model=model or getattr(self, "model", None),
                contents=prompt,
                config=config,
            )
        except errors.ClientError as e:
            detail = str(e).lower()
            if (
                e.code in (400, 422)
                and "response_schema" in config_kwargs
                and any(
                    field in detail
                    for field in (
                        "schema",
                        "response_mime_type",
                        "responsemimetype",
                        "application/json",
                    )
                )
            ):
                raise RungRejected(e) from e
            raise
        self._note_usage(response, model=model or getattr(self, "model", None))
        return response.text

    def _chat_completion(self, prompt, model=None):
        return self._generate(prompt, model)

    def _response_schema_rung(self, prompt, schema, model):
        text = self._generate(
            prompt,
            model,
            response_mime_type="application/json",
            response_schema=_openapi_schema(schema),
        )
        return unwrap_schema_echo(extract_json_object(text))

    def structured_rungs(self, prompt, schema, model=None):
        """Native constrained decoding first, a described schema underneath.

        No capability probe: with failure-driven descent there is nothing a
        verdict could decide that the first real request does not decide
        better, and a probe would cost a request per model to learn it.
        """
        target = model or getattr(self, "model", None)
        return [
            (
                "response_schema",
                lambda: self._response_schema_rung(prompt, schema, target),
            ),
            ("prompt", lambda: self._prompt_rung(prompt, schema, target)),
        ]

    def set_interval(self, interval):
        self.interval = interval

    def set_model_list(self, model_list):
        # keep the order of input
        model_list = sorted(list(set(model_list)), key=model_list.index)
        print(f"Using model list {model_list}")
        # `model_list` becomes an endless cycle, which the output file's
        # translation note cannot iterate; `_model_names` is the readable
        # copy it reads, and a rotation mid-book means every name here may
        # have translated part of the book.
        self._model_names = tuple(model_list)
        self._configured_model_names = tuple(model_list)
        self.model_list = cycle(model_list)
        self.rotate_model()

    def translate_list(self, text_list: list[str]) -> list[str]:
        """
        Translate multiple texts using JSON Schema for structured output.

        This method sends all paragraphs in a single batch request with JSON schema
        enforcement to ensure reliable parsing. It respects custom prompt templates
        and system messages if provided.

        Args:
            text_list: List of text strings to translate.

        Returns:
            List of translated text strings in the same order as input.

        Raises:
            BatchMismatch: the reply cannot be aligned with the batch; the
                loader divides it. Nothing else is repaired here, and a
                fatal error is raised as itself, never split.
        """
        if not text_list:
            return []

        if len(text_list) == 1:
            return [self.translate(str(text_list[0]).strip())]

        return self._batch_translate(text_list)

    def _send_batch(self, prompt: str, texts: list[str]) -> list[str]:
        """The batch request: `texts`' translations in order, or an error."""
        return self._ask(
            prompt,
            lambda response: self._read_batch(response, texts),
            texts=texts,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=TranslationResponse,
                temperature=generation_config.temperature,
                system_instruction=self._system_instruction(),
            ),
        )

    def _read_batch(self, response, texts: list[str]) -> list[str]:
        """The reply's translations aligned with `texts`, checked in full.

        Checked before the reply is accepted, so a misaligned one never
        joins the chat. A reply cut off by the output limit is a batch too
        big for one answer: `BatchMismatch`, so the loader divides it,
        because asking the same batch again would be cut off again. A
        blocked reply is one too, with or without text (a block cuts the
        JSON): divided, the blocked paragraph ends up alone, where the
        single request's rule for blocks decides.
        """
        reason = _block_reason(response)
        if reason:
            raise BatchMismatch(f"the reply was blocked (finish reason: {reason})")
        if _finish_reason(response) == types.FinishReason.MAX_TOKENS:
            raise BatchMismatch("the reply was cut off by the output token limit")
        translated = self._parse_batch_response(response.text or "", len(texts))
        # count is not alignment — an empty slot for a non-empty source
        # is the one symptom of a shifted batch
        self._check_batch(texts, translated)
        return translated

    def _batch_translate(self, text_list: list[str]) -> list[str]:
        """One request for the batch's non-empty paragraphs."""
        stripped_texts = [str(t).strip() for t in text_list]

        # The model silently drops empty/whitespace paragraphs, causing a bogus
        # "expected N, got N-1" mismatch. Send only the non-empty ones.
        non_empty_indices = [i for i, s in enumerate(stripped_texts) if s]
        non_empty_texts = [stripped_texts[i] for i in non_empty_indices]

        if not non_empty_texts:
            # Nothing to translate — return the originals unchanged.
            return list(text_list)

        expected_count = len(non_empty_texts)
        batch_text = "\n\n".join(non_empty_texts)

        prompt = self._user_content(batch_text)
        if "translated_paragraphs" not in prompt.lower():
            prompt += (
                f"\n\nReturn the translations as a JSON object with a 'translated_paragraphs' "
                f"field containing exactly {expected_count} translated texts in order."
            )

        result = self._send_batch(prompt, non_empty_texts)

        # Put each translation back at its original index; empty paragraphs stay as-is.
        merged = list(text_list)
        for idx, value in zip(non_empty_indices, result):
            merged[idx] = value
        return merged

    def _parse_batch_response(
        self, response_text: str, expected_count: int
    ) -> list[str]:
        """Only a list of strings in the requested object can align to the book."""
        try:
            result = json.loads(response_text)
        except json.JSONDecodeError:
            raise BatchMismatch(BATCH_REPLY_SHAPE) from None
        translated = (
            result.get("translated_paragraphs") if isinstance(result, dict) else None
        )
        if not isinstance(translated, list) or not all(
            isinstance(text, str) for text in translated
        ):
            raise BatchMismatch(BATCH_REPLY_SHAPE)

        if len(translated) != expected_count:
            raise BatchMismatch(
                f"expected {expected_count} translations, " f"got {len(translated)}"
            )

        return translated
