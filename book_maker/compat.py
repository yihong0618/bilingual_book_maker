"""Flag compatibility for direct translation and the bundle pipeline."""

import argparse
from collections import namedtuple
from os import environ as env
from types import SimpleNamespace

from rich import print

from book_maker.endpoints import (
    IMG_BASE_WITHOUT_MODEL,
    MODEL_OPTIONAL_FORMATS,
    MODEL_EXAMPLES,
    request_extras,
    CLASSIFY_BASE_WITHOUT_MODEL,
    SOURCE_CLI,
    SOURCE_PROVIDER,
    JEV_FORMAT,
    resolve_run_endpoint,
)
from book_maker.glossary import Glossary
from book_maker.translator.qwen_translator import qwen_model_error
from book_maker.loader.classify import can_session_classify
from book_maker.loader.plan import GENERAL_GROUP_MAX_UNITS
from book_maker.pipeline.pdf_figures import FIGURE_POLICY_DEFAULT
from book_maker.pipeline.messages import OCR_REPLACE_NEEDS_OCR
from book_maker.prompt_options import read_prompt_config
from book_maker.translator import FORMAT_DICT, LLM_FORMATS
from book_maker.utils import LANGUAGES, parse_language_spec


def source_evidence(source_lang):
    """The source language a run states, or None.

    `--source_lang auto` is the default and states nothing: a note saying
    "translate from auto" is worse than no note. A code is spelled out, so
    `--source_lang en` reads "Translate from english" rather than
    "Translate from en".
    """
    text = (source_lang or "").strip()
    if not text or text.lower() == "auto":
        return None
    return LANGUAGES.get(text, text)


# The loaders that actually forward context settings into the translator. The
# others accept `context_flag` and drop it, so a session budget passed with
# them would silently do nothing.
CONTEXT_AWARE_BOOK_TYPES = ("epub", "md", "markdown", "pdf")

# What `--to-epub` takes: a PDF, read by docling or Datalab, or Markdown --
# Datalab's own output included -- imported as it is.
TO_EPUB_BOOK_TYPES = ("pdf", "md")


# The two plan-shaping flags default to None on the parser so that "typed"
# and "left alone" stay distinguishable (the no-op warning needs the
# difference); these are the values a run gets when they were left alone.
PLAN_MIN_COVERAGE_DEFAULT = 0.5
POETRY_GROUP_SIZE_DEFAULT = 8


def resolve_context_mode(options):
    """`(context_flag, context_mode)` from the parsed `--use_context` value.

    `--use_context` used to be a bare switch and still may be: absent means no
    context, bare means the window mode it has always meant, and only an
    explicit `session` selects cached history.
    """
    mode = getattr(options, "context_mode", None)
    return (mode is not None), mode


# The plan is built from LLM verdicts on a pinned JSON Schema, so it is only
# worth entering automatically where the schema is known to be applied. That
# is established by the capability probe, which speaks the OpenAI wire format
# and grades one endpoint; every other route (anthropic, google, deepl, codex,
# ...) has no such verdict to offer and stays in tag mode.
PLAN_AUTO_FORMAT = "openai"


def resolve_classify_mode(options, book_type=None):
    """`(classify mode, still-auto)` from --plan-classify and --classify-model.

    Pure: it resolves what the command asked for and refuses nothing.
    Naming a classifier on an epub is naming the mode it belongs to, unless
    the command chose one (`agent` hands the rows to the operator's agent,
    `all` asks nothing). On another book the classifier serves whatever that route
    classifies, and plan mode, which is epub-only, is not asked for.
    """
    mode = options.plan_classify
    plan_auto = mode == "auto"
    if plan_auto:
        # tag mode until the endpoint's probe settles it
        mode = "none"
    classify_model = getattr(options, "classify_model", "") or getattr(
        options, "plan_classify_model", ""
    )
    if classify_model and book_type in (None, "epub"):
        plan_auto = False
        if mode not in ("all", "agent"):
            mode = "model"
    return mode, plan_auto


# The name the compatibility tests import; `can_session_classify` takes the
# route's class as well as an instance.
_route_can_session_classify = can_session_classify


def plan_mode_expected(facts):
    """Whether this command will translate a plan rather than a tag selection.

    Decidable from the command alone in every case but one: `auto` on an
    OpenAI-shaped route is settled by the capability probe, and a probe that
    *fails* drops back to tag mode. Answering True there is the right guess —
    a failing probe is a broken run, not a mode.
    """
    if facts.book_type != "epub":
        return False
    if facts.classify_mode != "none":
        return True
    if not facts.plan_auto or facts.translate_tags_given:
        return False
    if facts.classifier_owner == "separate":
        return True  # the resolved classifier plans it, whatever the route
    if facts.api_format == PLAN_AUTO_FORMAT:
        return True
    return can_session_classify(facts.translate_model)


# ---------------------------------------------------------- flag compatibility
#
# One table, one pass, run after the endpoint is resolved and before any
# translator is built or any request is made. A row is
# `CompatRule(id, level, when, say)`:
#
#   id    the audit row it enforces, for the tests to name; never printed
#   level "stop" (red, exit 1) or "warn" (yellow, the run continues)
#   when  a predicate over the resolved `RunFacts` — options plus everything
#         the CLI has already worked out (book type, wire format, translator
#         class, whether a plan is coming)
#   say   the operator's sentence, built from the same facts
#
# Rows that need state only the loader has (how many signatures a plan asks
# about, how many requests a --test slice becomes) are not here: they print
# where that number exists, in the loader.
#
# Stops win outright: when any fires, only the stops are printed, because a
# warning about a run that is not going to happen is noise.

CompatRule = namedtuple("CompatRule", "id level when say")


def session_run_expected(facts):
    """Whether this run's context will be one growing history.

    `--use_context session` says so outright. The codex route is one without
    being asked — its thread *is* the history, with no windowed shape to
    fall back to — and since it is billed like a session run, both budgets a
    session run derives are derived for it too. `SESSION_CONTEXT_ALWAYS_ON`
    on the translator is the single fact behind that, in the loader
    (`_session_run`) and here, so the rows that talk about a session cannot
    disagree with the run that has one.
    """
    if facts.options.context_mode == "session":
        return True
    return bool(getattr(facts.translate_model, "SESSION_CONTEXT_ALWAYS_ON", False))


def _session_run_source(facts):
    """What to call the session in a warning: the flag, or the route."""
    if facts.options.context_mode == "session":
        return "--use_context session"
    return f"the {facts.api_format} route's one growing thread"


def prompt_has_system(facts):
    """Whether `--prompt` carries a system message of its own.

    A user-only prompt is in no conflict with `$OPENAI_API_SYS_MSG`: the two
    fill different halves of the request. Read off the facts, which hold the
    single parse this run does — the file used to be opened again here, and
    announced nowhere, to answer this one question.
    """
    return bool((facts.prompt_config or {}).get("system"))


# Loaders that read the tag-selection flags: epub alone. Markdown reads
# neither the selections nor the exclusions; everything outside epub ignores
# the styling flags, outside epub and Markdown the worker count, and outside
# epub, Markdown and pdf the context switch.
TAG_AWARE_BOOK_TYPES = ("epub",)
EXCLUDE_AWARE_BOOK_TYPES = ("epub",)
# Loaders that group by `--accumulated_num`: epub (a token budget) and srt
# (a character count). txt, Markdown and the legacy pdf loader group by
# `--batch_size` and ignore it.
ACCUMULATED_AWARE_BOOK_TYPES = ("epub", "srt")
PARALLEL_AWARE_BOOK_TYPES = ("epub", "md", "markdown")

# Engines that detect the source language themselves, so `--source_lang`
# reaches nothing they send.
SOURCE_BLIND_FORMATS = ("google", "caiyun", "tencent")
DEEPL_FORMATS = ("deepl", "deeplfree")
FIXED_ADDRESS_FORMATS = SOURCE_BLIND_FORMATS + DEEPL_FORMATS


# Formats that read `--source_lang` off the options and put it in the request.
SOURCE_LANG_FORMATS = ("qwen", "customapi") + DEEPL_FORMATS

# The tag exclusion every run gets when the flag is untouched.
DEFAULT_EXCLUDE_TRANSLATE_TAGS = "sup,code"

# Codex's classifier thread opens with the sidecar's own instructions before
# it is asked anything (measured 260905: ~16.9k input tokens).
CODEX_CLASSIFIER_PREAMBLE_TOKENS = "~17k"


def _c7_ignored_tag_flags(f):
    """Tag-selection flags this book type will not read."""
    flags = []
    if f.book_type not in TAG_AWARE_BOOK_TYPES:
        if f.translate_tags_given:
            flags.append("--translate-tags")
        if f.options.allow_navigable_strings:
            flags.append("--allow_navigable_strings")
    if f.book_type not in EXCLUDE_AWARE_BOOK_TYPES and f.exclude_translate_tags_given:
        flags.append("--exclude-translate-tags")
    return flags


def _a8_grouped_session(f):
    """A8's premise: a history that grows, grouped by `--accumulated_num`.

    The history is the flag on a loader that forwards it, or a route whose
    thread is always one (codex); the grouping is the loader's, and only
    epub and srt read `--accumulated_num` — a Markdown or txt run groups by
    `--batch_size`, so neither half of the warning is true there.
    """
    if f.book_type not in ACCUMULATED_AWARE_BOOK_TYPES:
        return False
    if getattr(f.translate_model, "SESSION_CONTEXT_ALWAYS_ON", False):
        return True
    return (
        f.options.context_mode == "session" and f.book_type in CONTEXT_AWARE_BOOK_TYPES
    )


def _c35_ignoring_classifier(f):
    """Who ignores `--classify-min-confidence` this run, or None when a
    Jev-wire classifier reads it."""
    from book_maker.endpoints import is_jev_wire

    if getattr(f.options, "classify_min_confidence", None) is None:
        return None
    if f.classifier_owner is None:
        return "this run asks no classifier and"
    choice = f.classify_choice
    if choice is None:
        provider = getattr(f.options, "provider_route", None)
        typed = f.options.classify_model
        model = typed or getattr(provider, "classify_model", "")
        base = (
            f.options.classify_base_url
            if typed
            else getattr(provider, "classify_base_url", "")
        )
        return None if is_jev_wire(model, base) else model
    if is_jev_wire(choice.model, choice.api_base):
        return None
    model = choice.model or (f.model_names[0] if f.model_names else "")
    return model or "the run's model"


def _c8_ignored_style_flags(f):
    return [
        flag
        for flag, value in (
            ("--translation_style", f.options.translation_style),
            ("--translation_color", f.options.translation_color),
        )
        if value
    ]


def _b12_given_compact_flags(f):
    return [
        flag
        for flag, value in (
            ("--context-compact-at", f.options.context_compact_at),
            ("--no-context-compact", f.options.no_context_compact),
            ("--glossary-auto", f.options.glossary_auto),
        )
        if value
    ]


def _glossary_flag(f):
    """The spelling the operator typed: `--glossary` or `--terminology`."""
    return getattr(f.options, "glossary_flag", "--glossary")


PARALLEL_SESSION_REFUSAL = (
    "--parallel-workers is not supported with --use_context session: one "
    "history is the context, and a worker cannot share it. Use bare "
    "--use_context to keep the workers, or drop --parallel-workers to keep "
    "the session."
)
WORKERS_CODEX = (
    "--parallel-workers is not supported on the codex format: one thread is "
    "the context, and workers would interleave chapters into it. Drop --parallel-workers."
)
WORKERS_WINDOW = (
    "--parallel-workers is not supported with --use_context on the {fmt} format, "
    "which keeps no per-chapter context for a worker to carry. Drop "
    "--parallel-workers, or drop --use_context for this run."
)
SESSION_UNSUPPORTED = (
    "--use_context session is not implemented for the {fmt} format. "
    "Drop --use_context or choose a session-capable format."
)
PLAIN_BOOK_BATCH = (
    "--batch / --batch-use do not translate a {kind} book through the OpenAI Batch API. "
    "Drop the flag to translate live."
)
BATCH_UNSUPPORTED = (
    "--batch / --batch-use are the OpenAI Batch API, which the {fmt} format "
    "does not have. Drop the flag, or translate through an OpenAI-shaped endpoint."
)
PLAN_REQUIRES_EPUB = "--plan-classify {mode} requires an epub book (plan mode is epub-only); got a {kind} book"
MODEL_REQUIRED = "--model is required for the {fmt} format. Pass the model id the endpoint uses, e.g. --model {example}"
MODEL_UNSUPPORTED = (
    "the {fmt} format has no model to choose, so --model is not supported by it."
)


def read_glossary(options):
    if not options.glossary_path:
        return Glossary()
    try:
        return Glossary.from_file(options.glossary_path)
    except (OSError, ValueError) as err:
        raise SystemExit(f"Could not read {options.glossary_flag}: {err}") from err


def _fixed_route_error(f):
    from book_maker.translator.caiyun_translator import caiyun_trans_type
    from book_maker.translator.tencent_transmart_translator import transmart_target
    from book_maker.translator.deepl_translator import deepl_supported_target

    if f.api_format == "customapi":
        if not f.options.api_base:
            return "customapi needs an endpoint URL in --api_base."
        return None
    if f.api_format not in FIXED_ADDRESS_FORMATS:
        return None
    if f.options.api_base:
        return f"{f.api_format} uses a fixed address; remove --api_base or choose another format."
    check = {
        "caiyun": caiyun_trans_type,
        "tencent": transmart_target,
        "deepl": deepl_supported_target,
        "deeplfree": deepl_supported_target,
    }.get(f.api_format)
    if check:
        try:
            check(parse_language_spec(f.options.language).name)
        except Exception as error:
            return str(error)
    return None


def _window_error(f):
    if f.options.context_mode != "window":
        return None
    if f.book_type not in CONTEXT_AWARE_BOOK_TYPES:
        reason = f"the {f.book_type} loader does not forward paragraph history"
    elif f.api_format == "codex":
        reason = "codex uses its own thread instead of a paragraph window"
    elif f.api_format in (
        "google",
        "caiyun",
        "deepl",
        "deeplfree",
        "tencent",
        "customapi",
    ):
        reason = f"the {f.api_format} format cannot send paragraph history"
    elif f.options.parallel_workers > 1 and not getattr(
        f.translate_model, "SUPPORTS_PARALLEL_CONTEXT", False
    ):
        return WORKERS_WINDOW.format(fmt=f.api_format)
    else:
        return None
    return f"--use_context window is unavailable: {reason}. Drop --use_context."


# Auto can inherit a plan even on a fixed engine. Check it again when
# the loader has settled the saved mode, before a probe or request.
TAG_RESUME = CompatRule(
    "A4",
    "stop",
    lambda f: f.book_type == "epub"
    and f.options.resume
    and (f.options.accumulated_num or 0) > 1
    and not f.plan_mode
    and not (f.plan_auto and not f.translate_tags_given),
    lambda f: "In tag mode --accumulated_num above 1 cannot replay saved progress safely. Drop --accumulated_num to continue with --resume.",
)


COMPAT_RULES = (
    CompatRule(
        "fixed-route", "stop", lambda f: bool(_fixed_route_error(f)), _fixed_route_error
    ),
    # ---------------------------------------------------------------- stops
    CompatRule(
        "workers-session",
        "stop",
        lambda f: f.options.parallel_workers > 1
        and f.options.context_mode == "session",
        lambda f: PARALLEL_SESSION_REFUSAL,
    ),
    CompatRule(
        "workers-thread",
        "stop",
        lambda f: f.options.parallel_workers > 1 and f.api_format == "codex",
        lambda f: WORKERS_CODEX,
    ),
    CompatRule("window", "stop", lambda f: bool(_window_error(f)), _window_error),
    CompatRule(
        "session-format",
        "stop",
        lambda f: f.options.context_mode == "session"
        and not getattr(f.translate_model, "SUPPORTS_SESSION_CONTEXT", False),
        lambda f: SESSION_UNSUPPORTED.format(fmt=f.api_format),
    ),
    CompatRule(
        "plain-book-batch",
        "stop",
        lambda f: f.book_type in ("txt", "srt", "pdf", "md", "markdown")
        and (f.options.batch_flag or f.options.batch_use_flag),
        lambda f: PLAIN_BOOK_BATCH.format(kind=f.book_type),
    ),
    CompatRule(
        "batch-format",
        "stop",
        lambda f: (f.options.batch_flag or f.options.batch_use_flag)
        and not getattr(f.translate_model, "SUPPORTS_BATCH_API", False),
        lambda f: BATCH_UNSUPPORTED.format(fmt=f.api_format),
    ),
    CompatRule(
        "plan-book",
        "stop",
        lambda f: f.classify_mode != "none" and f.book_type != "epub",
        lambda f: PLAN_REQUIRES_EPUB.format(mode=f.classify_mode, kind=f.book_type),
    ),
    CompatRule(
        "model-required",
        "stop",
        lambda f: not f.model_names
        and f.api_format in LLM_FORMATS
        and f.api_format not in MODEL_OPTIONAL_FORMATS,
        lambda f: MODEL_REQUIRED.format(
            fmt=f.api_format, example=MODEL_EXAMPLES.get(f.api_format, "gpt-5-mini")
        ),
    ),
    CompatRule(
        "fixed-engine",
        "stop",
        lambda f: bool(f.model_names) and f.api_format not in LLM_FORMATS,
        lambda f: MODEL_UNSUPPORTED.format(fmt=f.api_format),
    ),
    CompatRule(
        "qwen-model",
        "stop",
        lambda f: f.api_format == "qwen"
        and f.model_names
        and qwen_model_error(f.model_names[0]),
        lambda f: qwen_model_error(f.model_names[0]),
    ),
    CompatRule(
        "A1",
        "stop",
        lambda f: f.book_type == "epub"
        and (f.options.batch_flag or f.options.batch_use_flag),
        lambda f: (
            "--batch / --batch-use are broken on epub: queueing lives on a "
            "path the epub loader never takes, so the run translates the "
            "whole book live at full price and then submits an empty batch "
            "job — and --batch never writes the book at all. Drop the flag."
        ),
    ),
    TAG_RESUME,
    CompatRule(
        "A7",
        "stop",
        lambda f: len(f.model_names) > 1 and f.options.context_mode == "session",
        lambda f: (
            f"--model_list rotates a different model into every request "
            f"while --use_context session keeps one growing history. Prompt "
            f"caching is per model, so every request would re-read the whole "
            f"history at full price, and one conversation would be written "
            f"by {len(f.model_names)} different models. Name one model with "
            f"--model, or drop --use_context session."
        ),
    ),
    CompatRule(
        "A13",
        "stop",
        lambda f: f.options.to_epub and f.book_type not in TO_EPUB_BOOK_TYPES,
        lambda f: (
            f"--to-epub is the PDF route: it reads a PDF (or takes Markdown "
            f"such as Datalab's), translates the Markdown and builds the EPUB "
            f"from that. A {f.book_type} book is neither, and the flag "
            f"changes which route the run takes rather than being ignored. "
            f"Drop --to-epub."
        ),
    ),
    CompatRule(
        "A14",
        "stop",
        lambda f: bool(getattr(f.options, "img_base_url", None))
        and not getattr(f.options, "img_model", None),
        lambda f: IMG_BASE_WITHOUT_MODEL,
    ),
    CompatRule(
        "A15",
        "stop",
        lambda f: bool(getattr(f.options, "classify_base_url", None))
        and not getattr(f.options, "classify_model", None),
        lambda f: CLASSIFY_BASE_WITHOUT_MODEL,
    ),
    # The PDF route's own flag, so it is checked by the route before a page
    # is read (`pdf_route_stops`, from `run_to_epub`): the flag is stripped
    # from the inner translation run, whose table never sees it.
    CompatRule(
        "A16",
        "stop",
        lambda f: getattr(f.options, "ocr_replace_layer", False)
        and f.options.to_epub
        and not f.options.pdf_ocr,
        lambda f: OCR_REPLACE_NEEDS_OCR,
    ),
    # `--batch-api` (Anthropic Message Batches, `claude_batch`): the replay
    # answers a request from the batch by its body, so it must not depend
    # on another reply, and only the Markdown loader walks the book twice.
    CompatRule(
        "A17",
        "stop",
        lambda f: getattr(f.options, "batch_api", False)
        and f.translate_model is not None
        and not getattr(f.translate_model, "SUPPORTS_MESSAGE_BATCHES", False),
        lambda f: (
            f"--batch-api sends the translation through Anthropic's Message "
            f"Batches, which the {f.api_format} format does not have. Use "
            f"--api_format anthropic (a Claude model), or drop --batch-api."
        ),
    ),
    CompatRule(
        "A18",
        "stop",
        lambda f: getattr(f.options, "batch_api", False)
        and f.options.context_mode in ("window", "session"),
        lambda f: (
            "--batch-api sends every request at once, and with --use_context "
            "each request carries the replies before it, which do not exist "
            "yet. Drop one of them."
        ),
    ),
    CompatRule(
        "A19",
        "stop",
        lambda f: getattr(f.options, "batch_api", False)
        and f.book_type not in ("epub", "md"),
        lambda f: (
            f"--batch-api runs on EPUB and Markdown books and the --to-epub "
            f"route only; the {f.book_type} loader sends its requests one at a "
            f"time. Drop --batch-api."
        ),
    ),
    CompatRule(
        "A21",
        "stop",
        lambda f: getattr(f.options, "batch_api", False)
        and bool(f.options.retranslate),
        lambda f: (
            "--retranslate redoes a stretch of a finished bilingual book one "
            "request at a time; --batch-api has nothing to collect there. "
            "Drop --batch-api."
        ),
    ),
    CompatRule(
        "A20",
        "stop",
        lambda f: getattr(f.options, "batch_api", False)
        and (f.options.batch_flag or f.options.batch_use_flag),
        lambda f: (
            "--batch-api is Anthropic's Message Batches in one run; --batch / "
            "--batch-use are the OpenAI Batch API in two. Use one of them."
        ),
    ),
    CompatRule(
        "A10",
        "stop",
        lambda f: f.book_type == "epub"
        and f.classify_mode == "model"
        and f.api_format not in LLM_FORMATS
        # a resolved classifier (cli or provider) is asked instead of this
        # format (lead ruling 260923, Codex finding 4)
        and f.classifier_owner != "separate",
        lambda f: (
            f"{f.classify_flag} asks an LLM to rule on every plan "
            f"signature, and the "
            f"{f.api_format} format translates through one fixed engine with "
            f"no model to ask. The run would parse the whole book and write "
            f"a plan file nothing had decided before failing. Use "
            f"--plan-classify agent to decide the plan yourself, "
            f"--plan-classify all to translate the whole partition, or "
            f"translate through an LLM route."
        ),
    ),
    CompatRule(
        "A12",
        "stop",
        lambda f: f.api_format == "codex" and f.options.no_thinking,
        lambda f: (
            "--no-thinking has no request to travel in on the codex route: "
            "the route drives the codex CLI as a subprocess, which owns its "
            "own reasoning settings."
        ),
    ),
    CompatRule(
        "C9",
        "stop",
        lambda f: bool(f.options.retranslate) and f.book_type != "epub",
        lambda f: (
            f"--retranslate is implemented by the epub loader only; on a "
            f"{f.book_type} book it would be accepted and do nothing."
        ),
    ),
    # ---------------------------------------------------------------- warns
    CompatRule(
        "A8",
        "warn",
        lambda f: _a8_grouped_session(f)
        and not f.plan_mode
        and (f.options.accumulated_num or 1) <= 1,
        lambda f: (
            f"{_session_run_source(f)} outside plan mode leaves grouping "
            f"off, so every paragraph is its own request and each one "
            f"re-reads the whole history. Raise --accumulated_num to put "
            f"several paragraphs in one request; only plan mode derives that "
            f"budget for you."
        ),
    ),
    CompatRule(
        "A9",
        "warn",
        lambda f: bool(f.env.get("OPENAI_API_SYS_MSG"))
        and hasattr(f.translate_model, "_probe_verdict"),
        lambda f: (
            "$OPENAI_API_SYS_MSG is exported and is ignored this run: the "
            'system message from --prompt wins now. Drop the "system" key '
            "from --prompt to use the variable instead."
            if prompt_has_system(f)
            else "$OPENAI_API_SYS_MSG is exported and is this run's system "
            "message. The variable is deprecated — write it as "
            "$BBM_CHATGPTAPI_SYS_MSG, or pass it as --prompt's `system` "
            "section, which outranks both."
        ),
    ),
    CompatRule(
        "A11",
        "warn",
        # Only when the codex route's own model will classify the plan:
        # `agent` and `all` ask no model, and a separate classifier asks
        # another one (lead 260925, skill field test).
        lambda f: f.api_format == "codex"
        and f.plan_mode
        and f.classify_mode not in NEVER_CLASSIFIES
        and f.classifier_owner != "separate",
        lambda f: (
            f"the codex route classifies the plan in a thread of its own, "
            f"and codex sends {CODEX_CLASSIFIER_PREAMBLE_TOKENS} tokens of "
            f"its own preamble before the first question is asked. "
            f"--plan-classify none skips that."
        ),
    ),
    CompatRule(
        "B6",
        "warn",
        lambda f: f.plan_auto
        and f.book_type == "epub"
        and not f.translate_tags_given
        and f.api_format in LLM_FORMATS
        and f.api_format != PLAN_AUTO_FORMAT
        and f.classifier_owner != "separate"
        and not can_session_classify(f.translate_model),
        lambda f: (
            f"the {f.api_format} route does not plan automatically: it "
            f"offers no JSON-schema verdict and holds no classifier "
            f"conversation, so this run translates the --translate-tags "
            f"selection. "
            + (
                "Name a model on another endpoint with --classify-model"
                if f.api_format == "qwen"
                else "Pass --plan-classify model"
            )
            + " to plan the whole book here — the same book comes out quite "
            "differently with it."
        ),
    ),
    CompatRule(
        "B8",
        "warn",
        lambda f: f.book_type == "epub"
        and f.options.sentence_mode
        and (f.options.accumulated_num or 0) > 1,
        lambda f: (
            "--sentence_mode is ignored while --accumulated_num is above 1: "
            "the accumulating path never reaches the sentence one."
        ),
    ),
    CompatRule(
        "B9",
        "warn",
        lambda f: f.book_type == "epub"
        and f.options.block_size > 0
        and (f.options.accumulated_num or 0) > 1,
        lambda f: (
            "--block_size is ignored while --accumulated_num is above 1: the "
            "accumulating path never reaches block batching."
        ),
    ),
    CompatRule(
        "B10",
        "warn",
        lambda f: bool(f.options.only_filelist) and bool(f.options.exclude_filelist),
        lambda f: (
            "--only_filelist already names every document to translate, so "
            "--exclude_filelist is ignored when both are given."
        ),
    ),
    CompatRule(
        "B11",
        "warn",
        lambda f: f.options.context_paragraph_limit
        and f.options.context_mode == "session",
        lambda f: (
            "--context_paragraph_limit sizes the re-sent window of bare "
            "--use_context; session mode keeps one append-only history "
            "instead and ignores it."
        ),
    ),
    CompatRule(
        "B12",
        "warn",
        lambda f: f.api_format == "codex"
        and f.book_type not in CONTEXT_AWARE_BOOK_TYPES
        and bool(_b12_given_compact_flags(f)),
        lambda f: (
            f"{' and '.join(_b12_given_compact_flags(f))} reach the "
            f"translator for epub, markdown, and pdf books only; on a "
            f"{f.book_type} book the codex thread keeps its own default "
            f"budget."
        ),
    ),
    CompatRule(
        "C1",
        "warn",
        lambda f: f.batch_units_given and not f.plan_mode,
        lambda f: (
            "--max-batch-units caps the units one plan request may carry; "
            "nothing reads it outside plan mode."
        ),
    ),
    CompatRule(
        "C2",
        "warn",
        lambda f: f.book_type not in ACCUMULATED_AWARE_BOOK_TYPES
        and f.accumulated_num_given,
        lambda f: (
            f"--accumulated_num is read by the epub and srt loaders only; a "
            f"{f.book_type} run groups with --batch_size."
        ),
    ),
    CompatRule(
        "C3",
        "warn",
        lambda f: f.book_type == "epub" and bool(f.options.batch_size),
        lambda f: (
            "--batch_size is not read by the epub loader; group with "
            "--accumulated_num (a token budget) instead."
        ),
    ),
    CompatRule(
        "C4",
        "warn",
        lambda f: f.book_type == "srt" and bool((f.prompt_config or {}).get("user")),
        lambda f: (
            "--prompt's user template replaces the subtitle loader's own, "
            "which is what tells the model to leave each block's number and "
            "timeline alone. Say that in your template too, or the output "
            "will not parse as srt."
        ),
    ),
    CompatRule(
        "C6",
        "warn",
        lambda f: f.options.parallel_workers > 1
        and f.book_type not in PARALLEL_AWARE_BOOK_TYPES,
        lambda f: (
            f"--parallel-workers is used by the epub and markdown loaders "
            f"only; a {f.book_type} run stays serial."
        ),
    ),
    CompatRule(
        "C7",
        "warn",
        lambda f: bool(_c7_ignored_tag_flags(f)),
        lambda f: (
            f"{', '.join(_c7_ignored_tag_flags(f))} select markup inside an "
            f"epub; a {f.book_type} book has none, and they will be ignored."
        ),
    ),
    CompatRule(
        "C8",
        "warn",
        lambda f: f.book_type != "epub" and bool(_c8_ignored_style_flags(f)),
        lambda f: (
            f"{' and '.join(_c8_ignored_style_flags(f))} style the "
            f"translation inside epub markup; {f.book_type} output carries "
            f"no styling and will ignore them."
        ),
    ),
    CompatRule(
        "C10",
        "warn",
        lambda f: bool(f.options.retranslate) and f.options.test,
        lambda f: (
            "--retranslate ignores --test / --test_num: it retranslates the "
            "whole range it was given, writes the book and stops."
        ),
    ),
    CompatRule(
        "C11",
        "warn",
        lambda f: f.options.quiet
        and f.book_type not in ("epub", "md", "txt", "srt")
        and not f.options.to_epub,
        lambda f: (
            f"--quiet is implemented by the epub, Markdown, txt and srt "
            f"loaders and --to-epub only; a {f.book_type} run prints its "
            f"progress as usual."
        ),
    ),
    CompatRule(
        "C12",
        "warn",
        lambda f: f.api_format == "codex" and (f.api_base_given or f.key_given),
        lambda f: (
            f"{' and '.join(f.codex_ignored_flags)} "
            f"{'is' if len(f.codex_ignored_flags) == 1 else 'are'} ignored on "
            f"the codex route: it drives the local codex sidecar, which "
            f"reaches its own server and authenticates with your stored "
            f"ChatGPT session."
        ),
    ),
    CompatRule(
        "C16",
        "warn",
        lambda f: f.source_language is not None
        and f.api_format in SOURCE_BLIND_FORMATS,
        lambda f: (
            f"the {f.api_format} engine detects the source language itself, "
            f"so --source_lang ({f.source_language}) reaches nothing on this "
            f"route."
        ),
    ),
    CompatRule(
        "C18",
        "warn",
        lambda f: not f.plan_mode
        and (f.plan_min_coverage_given or f.poetry_group_size_given),
        lambda f: (
            f"{' and '.join(f.plan_only_flags)} "
            f"{'shapes' if len(f.plan_only_flags) == 1 else 'shape'} a plan; "
            f"this run translates the --translate-tags selection and will "
            f"ignore "
            f"{'it' if len(f.plan_only_flags) == 1 else 'them'}."
        ),
    ),
    CompatRule(
        "C19",
        "warn",
        lambda f: bool(f.options.glossary_path)
        and f.book_type in CONTEXT_AWARE_BOOK_TYPES
        and not getattr(f.translate_model, "SUPPORTS_GLOSSARY", False),
        lambda f: (
            f"{_glossary_flag(f)} is carried by the openai-shaped routes and "
            f"codex, which state the pins alongside the text they send. The "
            f"{f.api_format} route does not, so the file will be read and "
            f"then ignored."
        ),
    ),
    CompatRule(
        "C25",
        "warn",
        lambda f: f.options.no_thinking
        and f.api_format != "codex"
        and not getattr(f.translate_model, "SUPPORTS_REQUEST_EXTRAS", False),
        lambda f: (
            f"--no-thinking is carried by the openai-shaped routes and "
            f"anthropic, which merge the field into a request body built "
            f"here. The {f.api_format} route builds its own, so the flag "
            f"reaches nothing and this run is unchanged by it."
        ),
    ),
    CompatRule(
        "C20",
        "warn",
        lambda f: f.options.glossary_auto == "on" and not session_run_expected(f),
        lambda f: (
            "--glossary-auto on learns renderings from the handoff report a "
            "session writes when it compacts, and this run keeps no session "
            "to compact. Pass --use_context session to get one; "
            f"{_glossary_flag(f)} pins terms on this path without needing "
            "one."
        ),
    ),
    CompatRule(
        "C21",
        "warn",
        lambda f: bool(f.options.glossary_path)
        and f.book_type not in CONTEXT_AWARE_BOOK_TYPES,
        lambda f: (
            f"{_glossary_flag(f)} is forwarded by the epub, markdown, and "
            f"pdf loaders only; a {f.book_type} run sends the model no glossary "
            f"block, and the file will be ignored."
        ),
    ),
    CompatRule(
        "C22",
        "warn",
        lambda f: f.options.translation_metadata and f.book_type != "epub",
        lambda f: (
            f"--translation-metadata writes a record file into the book, and "
            f"only the epub format carries one; on a {f.book_type} book it is "
            f"accepted and --translation-metadata records nothing."
        ),
    ),
    CompatRule(
        "C23",
        "warn",
        lambda f: f.options.translation_metadata
        and f.book_type == "epub"
        and not f.options.disclosure,
        lambda f: (
            "--no_disclosure turns off everything the file says about the run, "
            "the translation metadata included, so --translation-metadata records nothing. "
            "Drop one of the two."
        ),
    ),
    CompatRule(
        "C24",
        "warn",
        lambda f: f.options.glossary_auto == "on"
        and session_run_expected(f)
        and not getattr(f.translate_model, "SUPPORTS_GLOSSARY", False),
        lambda f: (
            f"--glossary-auto on learns renderings from the compact turn's "
            f"handoff report, and the {f.api_format} route never asks its "
            f"report for one; the setting is accepted and learns nothing."
        ),
    ),
    CompatRule(
        "C26",
        "warn",
        lambda f: bool(f.options.device) and not f.options.to_epub,
        lambda f: (
            "--device chooses where the PDF's extraction models run, and they "
            "only run on the --to-epub route; this run reads it and does "
            "nothing with it."
        ),
    ),
    CompatRule(
        "C27",
        "warn",
        lambda f: f.options.pdf_ocr and not f.options.to_epub,
        lambda f: (
            "--pdf-ocr reads the PDF's pages that carry no text layer, and "
            "that route only runs with --to-epub; this run reads it and does "
            "nothing with it."
        ),
    ),
    CompatRule(
        "C28",
        "warn",
        lambda f: bool(f.options.pages) and not f.options.to_epub,
        lambda f: (
            "--pages selects the pages the PDF route reads, and that route only "
            "runs with --to-epub; this run reads it and translates the whole file."
        ),
    ),
    CompatRule(
        "C29",
        "warn",
        lambda f: bool(f.options.ocr_lang)
        and not (f.options.to_epub and f.options.pdf_ocr),
        lambda f: (
            "--ocr-lang names the languages the PDF's OCR models read, and "
            "they only run on the --to-epub route with --pdf-ocr; this run "
            "reads it and does nothing with it."
        ),
    ),
    CompatRule(
        "C36",
        "warn",
        lambda f: (getattr(f.options, "ocr_engine", None) or "auto") != "auto"
        and not (f.options.to_epub and f.options.pdf_ocr),
        lambda f: (
            f"--ocr-engine {f.options.ocr_engine} chooses the engine the PDF's "
            f"OCR reads with, and it only runs on the --to-epub route with "
            f"--pdf-ocr; this run reads it and does nothing with it."
        ),
    ),
    CompatRule(
        "C30",
        "warn",
        lambda f: not f.options.formula_images and not f.options.to_epub,
        lambda f: (
            "--no-formula-images turns off the pictures the PDF route keeps "
            "of display formulas, and that route only runs with --to-epub; "
            "this run reads it and does nothing with it."
        ),
    ),
    CompatRule(
        "C39",
        "warn",
        lambda f: not getattr(f.options, "zh_punctuation", True)
        and not f.options.to_epub,
        lambda f: (
            "--no-zh-punctuation keeps the ASCII punctuation the model wrote "
            "next to Chinese text, which only the --to-epub route rewrites; "
            "this run reads it and does nothing with it."
        ),
    ),
    CompatRule(
        "C37",
        "warn",
        lambda f: getattr(f.options, "pdf_image_dpi", FIGURE_POLICY_DEFAULT.value)
        != FIGURE_POLICY_DEFAULT.value
        and not f.options.to_epub,
        lambda f: (
            f"--pdf-image-dpi {f.options.pdf_image_dpi} sets how sharp a PDF's "
            f"figures are drawn, and it only runs on the --to-epub route; this "
            f"run reads it and does nothing with it."
        ),
    ),
    CompatRule(
        "C38",
        "warn",
        lambda f: (getattr(f.options, "pdf_parser", None) or "docling") != "docling"
        and not f.options.to_epub,
        lambda f: (
            f"--pdf-parser {f.options.pdf_parser} chooses the engine that reads "
            f"a PDF on the --to-epub route; this run reads it and does nothing "
            f"with it."
        ),
    ),
    CompatRule(
        "C34",
        "warn",
        lambda f: getattr(f.options, "ocr_replace_layer", False)
        and not f.options.to_epub,
        lambda f: (
            "--ocr-replace-layer has the PDF route's OCR engine re-read pages "
            "that carry a text layer, and that route only runs with --to-epub; "
            "this run reads it and does nothing with it."
        ),
    ),
    CompatRule(
        "C31",
        "warn",
        lambda f: any(
            getattr(f.options, dest, None)
            for dest in ("img_model", "img_base_url", "img_key")
        ),
        lambda f: (
            "--img-model, --img-base-url and --img-key choose the vision model "
            "for the steps that look at a page image, and only the PDF route "
            "(--to-epub on a PDF) has one; this run reads them and does "
            "nothing with them."
        ),
    ),
    CompatRule(
        "C32",
        "warn",
        lambda f: f.book_type == "epub"
        and f.classify_mode in NEVER_CLASSIFIES
        and any(
            getattr(f.options, dest, None)
            for dest in ("classify_model", "classify_base_url", "classify_key")
        ),
        lambda f: (
            f"{_typed_classify_flag(f.options)} names a classifier, and "
            f"--plan-classify {f.classify_mode} "
            + (
                "translates the whole partition without classifying anything"
                if f.classify_mode == "all"
                # owner 260924: agent mode never pre-fills; a pre-filled plan
                # makes the agent less accurate
                else "leaves every row to your agent and asks no model"
            )
            + "; it is ignored this run."
        ),
    ),
    CompatRule(
        "C35",
        "warn",
        lambda f: _c35_ignoring_classifier(f) is not None,
        lambda f: (
            f"--classify-min-confidence applies only to a Jev-compatible "
            f"classifier; {_c35_ignoring_classifier(f)} ignores it."
        ),
    ),
    CompatRule(
        "C33",
        "warn",
        lambda f: f.book_type != "epub" and _ignored_classifier(f.options) is not None,
        lambda f: (
            f"Nothing on this route classifies yet, so "
            f"{_ignored_classifier(f.options)} is ignored on a {f.book_type} book."
        ),
    ),
)


def _ignored_classifier(options):
    """What names a classifier this command carries, or None (row C33)."""
    if classify_flags_typed(options):
        return _typed_classify_flag(options)
    route = getattr(options, "provider_route", None)
    if getattr(route, "classify_model", ""):
        return "the provider entry's classify_model"
    return None


# The `--plan-classify` modes that never ask a classifier. `all` decides
# every row the same way; `agent` hands every row to a coding agent
# undecided. PIN (owner 260924): agent mode never pre-fills -- an agent
# given a plan with verdicts already in it judges less accurately. (The
# owner's exception, "unless the given context is not enough for
# judgement", is not built.)
NEVER_CLASSIFIES = ("all", "agent")


def is_separate_classifier(choice):
    """Whether `choice` is a classifier other than the run's translator:
    named (cli or provider) and on a route that can be asked."""
    return (
        choice is not None
        and choice.source in (SOURCE_CLI, SOURCE_PROVIDER)
        and (choice.api_format in LLM_FORMATS or choice.api_format == JEV_FORMAT)
    )


def classify_flags_typed(options):
    """The `--classify-*` flags the command typed (either spelling)."""
    return [
        flag
        for flag, dest in (
            ("--classify-model", "classify_model"),
            ("--classify-base-url", "classify_base_url"),
            ("--classify-key", "classify_key"),
        )
        if getattr(options, dest, None)
    ]


def _typed_classify_flag(options):
    """The classify flag the command typed first, for a message naming it."""
    if getattr(options, "classify_model_flag", ""):
        return options.classify_model_flag
    typed = classify_flags_typed(options)
    return typed[0] if typed else "--classify-model"


def dry_run_plan_divergence(facts):
    """How the real run's plan will differ from this preview, or None.

    The preview is built the way a JSON-classified plan-mode run is built,
    and `--plan-dry-run` returns before there is an endpoint to contradict
    it. Two things can: the run may not be in plan mode at all, or it may
    plan over a plain conversation rather than a schema.

    Both are `resolve_plan_mode`'s own branches, mirrored here from the
    command alone — the preview has to mirror the runtime derivation, or it
    forecasts a run nobody makes. It forecast one until now: every
    non-OpenAI route was called "plan mode off", which stopped being true
    for the chat-capable ones when the session classifier landed. The codex
    route plans on every run.

    The route itself is `facts.api_format`, which on a dry run is
    `preview_endpoint`'s answer rather than the raw `--api_format`: the
    branch below is only as right as the format it is asked about.
    """
    api_format = facts.api_format
    if (
        not api_format
        or facts.classifier_owner == "separate"
        or facts.classify_mode in NEVER_CLASSIFIES
    ):
        return None
    translator = facts.translate_model or FORMAT_DICT.get(api_format)
    if not facts.plan_mode:
        return (
            "this preview describes a plan-mode run. --translate-tags, "
            "--plan-classify none and a route that can neither be asked for "
            "JSON nor hold a conversation each turn plan mode off, and the "
            "real run then translates the --translate-tags selection instead "
            "of this plan."
        )
    if api_format == PLAN_AUTO_FORMAT:
        return None
    if translator is not None and hasattr(translator, "_probe_verdict"):
        # groq, xai, litellm: the OpenAI shape at another address, so the
        # probe decides at run time which channel carries the questions
        return (
            f"the {api_format} route's JSON-schema support is probed at run "
            f"time: the real run classifies this partition on the JSON path "
            f"where the probe holds, and over a plain session otherwise. The "
            f"partition itself is the same either way."
        )
    return (
        f"the {api_format} route has no JSON-schema verdict, so the real run "
        f"classifies this partition over a plain session — five signatures "
        f"a turn, fewer when the endpoint keeps missing the reply format, "
        f"replies checked verbatim. The partition below is what it "
        f"will be asked about; which rows come back skipped can differ from "
        f"a schema-classified run."
    )


# `--plan-dry-run` returns before an endpoint is resolved (it needs no
# credentials and builds no translator), so its own rows are checked there,
# against what the command typed rather than what a run would resolve.
DRY_RUN_RULES = (
    CompatRule(
        "B2",
        "warn",
        lambda f: dry_run_plan_divergence(f) is not None,
        dry_run_plan_divergence,
    ),
    CompatRule(
        "B3",
        "warn",
        lambda f: True,
        lambda f: (
            f"this preview groups at --max-batch-units {f.batch_units} units per "
            f"request, and at the schema-verified token budget. An endpoint "
            f"that verifies JSON mode but not a strict schema carries half of "
            f"each, so the real run can make more requests than these."
        ),
    ),
    # C31 and C32 read only the command, so the preview can say them as the
    # run would; the same predicate and sentence, under an id of their own.
    *(
        rule._replace(id=f"{rule.id}:dry-run")
        for rule in COMPAT_RULES
        if rule.id in ("C31", "C32")
    ),
)


def normalize_options(options, given=None):
    """Post-parse normalization, and a record of what the command typed.

    argparse cannot tell a typed default from silence, and several
    compatibility rows need exactly that difference — so every flag whose
    real default would hide it parses to None and is filled in here, with
    "it was typed" recorded alongside. Idempotent, and the only place the
    two facts are derived, so `main` and the table cannot disagree.
    """
    options.context_flag, options.context_mode = resolve_context_mode(options)
    given = given or SimpleNamespace()
    # `--plan-classify-model` is the old name of `--classify-model`; typed
    # together, the current name wins (lead 260923: the alias is kept for
    # old command lines, not to override new ones), and the message that
    # names the flag names the one that was typed.
    old_name = getattr(options, "plan_classify_model", "") or ""
    new_name = getattr(options, "classify_model", "") or ""
    if old_name and not new_name:
        options.classify_model = old_name
    options.classify_model_flag = (
        "--classify-model"
        if new_name
        else ("--plan-classify-model" if old_name else "")
    )
    given.accumulated_num = options.accumulated_num is not None
    given.batch_units = options.batch_units is not None
    given.plan_min_coverage = options.plan_min_coverage is not None
    given.poetry_group_size = options.poetry_group_size is not None
    # A named tag selection is an opt-out from the automatic plan; the
    # parser's None is the only way to tell one from the "p" default.
    given.translate_tags = options.translate_tags is not None
    given.exclude_translate_tags = (
        options.exclude_translate_tags != DEFAULT_EXCLUDE_TRANSLATE_TAGS
    )
    # `--api_base` and `--key` are filled in from --provider and the format's
    # own address later; whether the *command* named them is knowable only here.
    given.api_base = bool(options.api_base)
    given.key = bool(options.key)
    if not given.translate_tags:
        options.translate_tags = "p"
    if not given.plan_min_coverage:
        options.plan_min_coverage = PLAN_MIN_COVERAGE_DEFAULT
    if not given.poetry_group_size:
        options.poetry_group_size = POETRY_GROUP_SIZE_DEFAULT
    return given


def run_facts(options, given, **resolved):
    """Everything the table asks about, in one object.

    `options` as parsed and normalized, `given` from `normalize_options`,
    and `resolved` for what the CLI has since worked out — the book type,
    the wire format, the translator class, the classify mode.
    """
    facts = SimpleNamespace(
        options=options,
        env=env,
        book_type="",
        api_format="",
        translate_model=None,
        model_names=(),
        classify_mode="none",
        plan_auto=False,
        translate_tags_given=given.translate_tags,
        exclude_translate_tags_given=given.exclude_translate_tags,
        accumulated_num_given=given.accumulated_num,
        batch_units_given=given.batch_units,
        plan_min_coverage_given=given.plan_min_coverage,
        poetry_group_size_given=given.poetry_group_size,
        api_base_given=given.api_base,
        key_given=given.key,
        source_language=source_evidence(options.source_lang),
        batch_units=GENERAL_GROUP_MAX_UNITS,
        # set by a caller that knows a classifier other than the run's
        # translator is resolved without handing over its choice (the
        # compatibility tests); `main` passes the choice itself
        classifier_resolved=False,
        # the classify choice resolved without a key (see main); None where
        # nothing classifies (not an epub, or --plan-classify all/agent)
        classify_choice=None,
    )
    # The one parse of `--prompt` this run does. The rows below ask about it,
    # and `main` announces and re-raises from the same pair rather than
    # reading the file again.
    facts.prompt_config, facts.prompt_error = read_prompt_config(options.prompt_arg)
    facts.__dict__.update(resolved)
    # Who classifies this run's plan: None when nothing does, "separate" for
    # a classifier other than the run's translator (cli or provider), "run"
    # for the run's own translator. The rows read this one fact.
    if facts.classifier_resolved or is_separate_classifier(facts.classify_choice):
        facts.classifier_owner = "separate"
    elif facts.classify_choice is None:
        facts.classifier_owner = None
    else:
        facts.classifier_owner = "run"
    facts.plan_mode = plan_mode_expected(facts)
    facts.classify_flag = (
        getattr(options, "classify_model_flag", "")
        or f"--plan-classify {facts.classify_mode}"
    )
    facts.codex_ignored_flags = [
        flag
        for flag, given in (
            ("--api_base", facts.api_base_given),
            ("--key", facts.key_given),
        )
        if given
    ]
    facts.plan_only_flags = [
        flag
        for flag, given in (
            ("--plan-min-coverage", facts.plan_min_coverage_given),
            ("--poetry-group-size", facts.poetry_group_size_given),
        )
        if given
    ]
    return facts


def check_compatibility(facts, rules=COMPAT_RULES):
    """Run the table. Prints; exits 1 if any row stops the run."""
    tripped = [rule for rule in rules if rule.when(facts)]
    stops = [rule for rule in tripped if rule.level == "stop"]
    if stops:
        # Only the stops: the run is over, and advice about a run that is
        # not going to happen is noise in front of the reason it isn't.
        for rule in stops:
            print(f"[bold red]Error: {rule.say(facts)}[/bold red]")
        raise SystemExit(1)
    for rule in tripped:
        print(f"[bold yellow]Warning:[/bold yellow] {rule.say(facts)}")


# Stop rows about the PDF route's own flags. They read the options alone,
# and `translation_argv` strips those flags from the inner run, so the
# route asks these itself (`run_to_epub`), before anything is extracted.
PDF_ROUTE_STOP_ROWS = ("A14", "A15", "A16")


def pdf_route_stops(options):
    """The route-owned stop rows' sentences for a `--to-epub` PDF run."""
    facts = SimpleNamespace(options=options, book_type="pdf")
    return [
        rule.say(facts)
        for rule in COMPAT_RULES
        if rule.id in PDF_ROUTE_STOP_ROWS and rule.level == "stop" and rule.when(facts)
    ]


def compat_stops(options, book_type):
    """The stop rows' sentences for a parsed command line, without running it.

    For a caller that runs the translation later and cannot afford to hear
    a refusal then: the `--to-epub` route extracts a PDF before its inner
    run reaches `check_compatibility`. The endpoint is resolved on a copy of
    the options, as `main` resolves it; an endpoint that does not resolve is
    itself the refusal. Warn rows are left to the run that will print them.
    """
    copy = argparse.Namespace(**vars(options))
    given = normalize_options(copy)
    try:
        choice = resolve_run_endpoint(copy)
    except SystemExit as err:
        return [str(err)]
    classify_mode, plan_auto = resolve_classify_mode(copy, book_type)
    facts = run_facts(
        copy,
        given,
        book_type=book_type,
        api_format=choice.api_format,
        translate_model=choice.translator_class,
        model_names=list(choice.models),
        classify_mode=classify_mode,
        plan_auto=plan_auto,
    )
    stops = [
        rule.say(facts)
        for rule in COMPAT_RULES
        if rule.level == "stop" and rule.when(facts)
    ]
    if stops:
        return stops
    if facts.prompt_error is not None:
        return [str(facts.prompt_error)]
    try:
        if getattr(choice.translator_class, "SUPPORTS_REQUEST_EXTRAS", False):
            request_extras(copy)
        if copy.glossary_path:
            read_glossary(copy)
    except SystemExit as err:
        return [str(err)]
    return []
