import argparse
import os
import sys
from os import environ as env
from pathlib import Path

from rich import print
from rich.markup import escape

from book_maker.compat import (
    COMPAT_RULES,
    CONTEXT_AWARE_BOOK_TYPES,
    DEFAULT_EXCLUDE_TRANSLATE_TAGS,
    DRY_RUN_RULES,
    NEVER_CLASSIFIES,
    PARALLEL_SESSION_REFUSAL,
    PLAN_AUTO_FORMAT,
    SOURCE_LANG_FORMATS,
    TO_EPUB_BOOK_TYPES,
    _route_can_session_classify,
    check_compatibility,
    compat_stops,
    dry_run_plan_divergence,
    normalize_options,
    parallel_session_conflict,
    pdf_route_stops,
    prompt_has_system,
    resolve_classify_mode,
    resolve_context_mode,
    run_facts,
    session_run_expected,
    source_evidence,
)
from book_maker.glossary import Glossary
from book_maker.loader import BOOK_LOADER_DICT
from book_maker.legacy_cli import translate_legacy_argv
from book_maker.loader.classify import can_session_classify
from book_maker.loader.ledger import PlanLedgerError
from book_maker.loader.plan import (
    GENERAL_GROUP_MAX_UNITS,
    SESSION_BUDGET_CEILING,
    SESSION_BUDGET_FLOOR,
    SUBSTRICT_BUDGET_FLOOR,
)
from book_maker.endpoints import (
    DEFAULT_MODELS,
    FORMAT_ENV_KEYS,
    FORMATS_REQUIRING_KEY,
    LOCAL_HOSTS,
    MODEL_OPTIONAL_FORMATS,
    MODEL_EXAMPLES,
    apply_provider,
    named_models,
    is_local_endpoint,
    normalize_api_base,
    infer_api_format,
    resolve_api_key,
    resolve_endpoint,
    resolve_run_endpoint,
    HELP_CLASSIFY_BASE_URL,
    HELP_CLASSIFY_KEY,
    HELP_CLASSIFY_MIN_CONFIDENCE,
    HELP_CLASSIFY_MODEL,
    HELP_IMG_BASE_URL,
    HELP_IMG_KEY,
    HELP_IMG_MODEL,
    JEV_FORMAT,
    apply_run_extras,
)
from book_maker.pipeline.messages import (
    HELP_OCR_ENGINE_CLI,
    HELP_OCR_REPLACE_LAYER,
    HELP_PDF_IMAGE_DPI_CLI,
    HELP_ZH_PUNCTUATION_CLI,
)
from book_maker.pipeline.pdf_figures import (
    FIGURE_POLICY_DEFAULT,
    parse_pdf_image_dpi,
)
from book_maker.pipeline.pdf_settings import OCR_ENGINES
from book_maker.prompt_options import (
    PROMPT_ENV_VARS,
    PROMPT_SECTIONS,
    check_user_placeholders,
    parse_prompt_arg,
    read_prompt_config,
)
from book_maker.session_context import DEFAULT_COMPACT_BUDGET, compact_budget_notice
from book_maker.translator import (
    FORMAT_DICT,
    LLM_FORMATS,
    ROUTE_DICT,
)
from book_maker.redaction import redact
from book_maker.translator.capabilities import ModelUnavailable
from book_maker.translator.claude_batch import BatchFailed
from book_maker.utils import LANGUAGES, TO_LANGUAGE_CODE, parse_language_spec


class LanguageChoices(list):
    """`--language` values: a language, or `TAG:NAME`.

    A list, so `--help` still prints the languages it knows; membership is
    open, because the tables cannot hold every language anyone will ask for
    and refusing what they miss is what `TAG:NAME` exists to undo. A value
    the tables do not know is not refused — it is narrated once, at the top
    of the run, by `language_guidance`.
    """

    def __contains__(self, value):
        return bool((value or "").strip())


def language_arg(value):
    """argparse `type` for `--language`: validates, returns the string.

    Only the shape is checked here, so `options.language` stays the string
    the rest of the CLI (and the rerun command a plan records) already
    treats it as. `parse_language_spec` is called again where the value is
    used; it is pure.
    """
    try:
        parse_language_spec(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError(str(err)) from err
    return value


def language_guidance(spec):
    """The one line a free-typed, unmatched `--language` earns, or None.

    Said once, before anything is paid for: a name the tables do not know
    drives the prompt but leaves the run with no tag, so the output markup
    and `dc:language` are stamped with nothing at all. Both ways out are in
    the line, because which one is right depends on whether the language has
    a tag we know.
    """
    if spec.pinned or spec.known:
        return None
    return (
        f"[bold yellow]Note:[/bold yellow] --language {escape(spec.name)} "
        f"matched no known language tag, so nothing is stamped on the "
        f"output markup. Use the tag (--language zh-hant) or state both "
        f'(--language "zh-hant:Traditional Chinese"); the tags are '
        f"listed in docs/en/languages.md."
    )


def get_book_type(book_name):
    return Path(book_name).suffix.lower().lstrip(".")


def prompt_adoption_line(prompt_config, translate_model, api_format):
    """One line saying which `--prompt` sections this run adopted, and where.

    Returned rather than printed so it can be tested without a run, and None
    when there is nothing to say — a run that passed no `--prompt` must print
    nothing new, which the noise guard pins.

    The "where" is the point. A section with no native slot on this route is
    not dropped: it is appended to whatever the route does send (the user
    message on the API routes, the thread instructions on codex), and a run
    that is quietly translating under a style the endpoint never saw is
    exactly what this line exists to make impossible. A route that builds no
    prompt at all can carry none of it, and says so.
    """
    adopted = [s for s in PROMPT_SECTIONS if (prompt_config or {}).get(s)]
    if not adopted:
        return None
    slots = getattr(translate_model, "PROMPT_SECTION_SLOTS", {})
    target = getattr(translate_model, "PROMPT_APPEND_TARGET", "the system message")
    appended = [s for s in adopted if slots.get(s, "native") == "appended"]
    ignored = [s for s in adopted if slots.get(s, "native") == "none"]

    notes = []
    if appended:
        notes.append(f"{' and '.join(appended)} appended to {target} on this route")
    if "user" in adopted and getattr(translate_model, "WRAPS_BATCH_JSON", False):
        # A grouped request does not put a paragraph in `{text}` — it puts a
        # JSON envelope of the whole group there, and appends a shape
        # instruction after the template. An operator whose template says
        # "translate the sentence below" is writing about something else than
        # what arrives, and nothing said so.
        notes.append("your `{text}` carries the batch JSON on a grouped request")
    if ignored:
        notes.append(
            f"{' and '.join(ignored)} ignored — the {api_format} route "
            f"builds no prompt to carry it"
        )
    line = f"prompt: {'+'.join(adopted)} from --prompt"
    if notes:
        line += f" ({'; '.join(notes)})"
    return line


# The smallest window this tool will run a session in. OWNER-SET (260913),
# raised from 500, and the honest case for it is geometry rather than price.
#
# Measured (260913 eval C, the low-budget cost curve on the pre-redesign
# tree): the curve is **flat** from 500 to 3000 — a run at 500 cost only
# 1.06-1.12x the same run at 2000 — so there is no measured cost knee here to
# point at, and nothing below claims one. What the curve does show is seams:
# 10 compactions at 500 against 6 at 3000, each one a place where the context
# is condensed and something can be lost.
#
# Chosen, from what a window is *for*: a window holds `budget` tokens minus
# the seed that opens it, and the seed is about 300 (SEED_TARGET_TOKENS). At
# 1500 that seed is a fifth of the window and four fifths are content; the
# ratio gets worse quickly below it, and as the budget approaches the seed
# size the per-content overhead diverges — every window pays for a handoff
# report to carry less and less book. 1500 is where the owner drew that line.
#
# An operator who wants a context shorter than this does not want session
# mode: window mode re-sends a few paragraphs and never compacts at all,
# which is what the refusal below says.
MIN_COMPACT_BUDGET = 1500


def compact_budget(value):
    """argparse type for --context-compact-at: a budget a window can work to."""
    try:
        budget = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}")
    if budget < MIN_COMPACT_BUDGET:
        raise argparse.ArgumentTypeError(
            f"a compact budget of {budget} is too small for a session; use at "
            f"least {MIN_COMPACT_BUDGET} estimated tokens. Most of a window "
            f"that short is the handoff report that opens it. If you want the "
            f"model to carry less context than that, do not use session mode "
            f"— plain --use_context re-sends the last few paragraphs and "
            f"never compacts"
        )
    return budget


def glossary_file(value):
    """argparse type for --glossary / --terminology: a file that is there.

    Checked at parse time, before an endpoint is resolved or a byte of the
    book is read: a mistyped path is the one glossary failure that costs
    nothing to catch, and catching it later would mean a whole book
    translated without the pins the operator asked for.
    """
    path = Path(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError(
            f"no glossary file at {value!r}; expected a text file of "
            f"'term -> translation' lines, one per line"
        )
    return value


class GlossaryPath(argparse.Action):
    """Store the path, and remember which of the two spellings was typed.

    `--glossary` and `--terminology` are one flag under two names, so a
    warning about it has to name the one the operator actually used.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        namespace.glossary_flag = option_string or "--glossary"


def glossary_auto_flag(value):
    """`--glossary-auto {on,off}` as the boolean the translator wants.

    Off unless the operator asked for it (owner ruling 260913). It used to
    default on wherever a session ran, on the reasoning that a session has a
    compact turn and the terms are free once it does. They are not free: the
    section costs output on every compaction, and harvesting names from a
    model's prose takes a model that can be trusted to answer with names.
    Most runs do not need it, so it is now something a run asks for.
    """
    return value == "on"


def batch_unit_cap(value):
    """argparse type for --max-batch-units: units one plan request may carry."""
    try:
        units = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}")
    if units < 1:
        raise argparse.ArgumentTypeError(
            f"a batch of {units} units is not a request; use at least 1 "
            f"(--accumulated_num 1 is how grouping is turned off)"
        )
    return units


class DeprecatedAlias(argparse.Action):
    """An old spelling of a flag: same dest, plus a record that it was typed.

    argparse has no notion of a deprecated *option string*, and giving one
    `add_argument` call both spellings would advertise both in `--help`. So
    the alias is its own `SUPPRESS`ed argument writing the same dest, and
    `main` prints the notice from the spelling recorded here.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, f"{self.dest}_deprecated_flag", option_string)


def accumulated_tokens(value):
    """argparse type for --accumulated_num: a token budget, 1 being "off".

    0 and negatives used to land silently as "grouping off", which is what 1
    already documents. A number below the off switch is a typo, not a
    quieter way to say the same thing.
    """
    try:
        budget = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}")
    if budget < 1:
        raise argparse.ArgumentTypeError(
            f"a token budget of {budget} is not a request; use at least 1 "
            f"(--accumulated_num 1 is how grouping is turned off)"
        )
    return budget


def poetry_group(value):
    """argparse type for --poetry-group-size: lines one request may carry."""
    try:
        lines = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {value!r}")
    if lines < 1:
        raise argparse.ArgumentTypeError(
            f"a poetry group of {lines} is not a request; use at least 1 "
            f"(1 gives every short line its own request)"
        )
    return lines


# Above this, a plan that passes the coverage gate is the exception rather
# than the rule: running heads, page numbers and apparatus are exactly what
# the plan is for skipping, and they are rarely under a tenth of a book.
COVERAGE_WARN_ABOVE = 0.9


def classify_min_confidence(value):
    """argparse type for --classify-min-confidence: the Jev gate, 0 to 1.

    The same rule as BBM_JEV_MIN_CONFIDENCE (`parse_min_confidence`), said
    at parse time, so a typo stops the run before anything is paid for.
    """
    from book_maker.classifier import parse_min_confidence

    try:
        return parse_min_confidence(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"--classify-min-confidence {err}")


def coverage_fraction(value):
    """argparse type for --plan-min-coverage: a fraction of the book, 0-1.

    A percentage typed as `50` used to be accepted and then abort every run
    after classification had been paid for; so did `1.5`, which no plan can
    ever satisfy. Both ends warn where the value is legal but self-defeating.
    """
    try:
        fraction = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number, got {value!r}")
    if not 0 <= fraction <= 1:
        raise argparse.ArgumentTypeError(
            f"--plan-min-coverage is a fraction of the book between 0 and 1, "
            f"got {fraction} (50% is 0.5, not 50)"
        )
    if fraction == 0:
        print(
            "[yellow]--plan-min-coverage 0: coverage guard disabled; a plan "
            "that covers almost nothing will be translated without a "
            "word.[/yellow]"
        )
    elif fraction > COVERAGE_WARN_ABOVE:
        print(
            f"[yellow]--plan-min-coverage {fraction}: plans rarely cover more "
            f"than ~90% of a book (running heads, page numbers and apparatus "
            f"are what a plan skips); this will usually abort after "
            f"classification is paid for.[/yellow]"
        )
    return fraction


# Probe verdicts a plan may be built on, and the line each one prints.
# "strict" is the endpoint applying our schema; "shape" and "json" are
# weaker, but the classifier ladders down to a described schema and the
# batch contract checks its own alignment, so both are still enough to plan
# on (260905 eval). Everything else — `unsupported`, a rejected request, no
# verdict at all — stays in tag mode: the classifier would be asking a
# prose-only channel, and entering the plan on a prompt rung is its own
# decision, not this one.
PLAN_VERDICT_REASONS = {
    "strict": "endpoint verified strict JSON schema",
    "shape": "endpoint applies JSON schema shape, values unverified",
    "json": "endpoint verified JSON object mode, no schema applied",
}

# What is printed when a route with no usable JSON verdict plans anyway,
# because it can be asked for verdicts in a conversation instead. See
# `loader/classify/session.py` for what that costs and how it is checked.
PLAN_SESSION_REASON = "no structured output here; classifying over a plain session"


def resolve_plan_mode(
    book_type, api_format, translate_tags_given, probe, session=False
):
    """What `--plan-classify auto` means for this run: `(mode, reason)`.

    `mode` is "model" (plan the book on JSON verdicts), "session" (plan it
    on verdicts read out of a plain conversation) or "none" (translate the
    `--translate-tags` selection); `reason` is the one line the run prints
    about it. `probe` is called — at most once, and only when its answer can
    still change the outcome — for the endpoint's graded schema support; None
    means this translator has no probe. `session` says whether the route can
    hold a classifier conversation, which is what makes the difference
    between "no verdict, so no plan" and "no verdict, so ask another way".
    """
    if book_type != "epub":
        return "none", f"plan mode needs an epub; this is a {book_type} book"
    if translate_tags_given:
        return "none", "--translate-tags names what to translate"
    if api_format != PLAN_AUTO_FORMAT:
        # Only the openai wire format is *entered* on a verdict. A route
        # without one used to end here; one that can hold a conversation now
        # gets asked in the way it can answer.
        if probe is not None and session:
            # An OpenAI-shaped route at another vendor's address (groq, xai,
            # litellm, a gateway): it carries the same probe, and
            # `classify_plan` asks it at run time. Saying "no JSON-schema
            # verdict" here described the wrong run — the JSON path is used
            # on these whenever the probe holds. Message only: which mode
            # this run enters is unchanged.
            return "session", (
                f"the {api_format} route's JSON-schema support is probed at "
                f"run time: the JSON path where the probe holds, a plain "
                f"session otherwise"
            )
        if session:
            return "session", (
                f"the {api_format} route has no JSON-schema verdict, so "
                f"{PLAN_SESSION_REASON}"
            )
        return "none", f"the {api_format} route has no JSON-schema verdict"
    if probe is None:
        if session:
            return "session", PLAN_SESSION_REASON
        return "none", "this endpoint offers no JSON-schema verdict"
    try:
        verdict = probe()
    except ModelUnavailable:
        raise  # no model to fall back to; the message names it
    except Exception as e:
        # A probe that *failed* is not an endpoint found bare: the trouble is
        # as likely to be the transport, which a conversation would hit too.
        # Tag mode still works; the failure surfaces at the first translation
        # request.
        return "none", f"the JSON-schema probe failed: {redact(e)}"
    reason = PLAN_VERDICT_REASONS.get(verdict)
    if reason is None:
        if session:
            return "session", PLAN_SESSION_REASON
        return "none", (
            f"the endpoint produces no JSON the schema ladder can use "
            f"({verdict or 'no schema support'})"
        )
    return "model", reason


def preview_classify_choice(options, model_names, api_format):
    """The classify choice `main` will make, without a key (or SystemExit)."""
    from book_maker.endpoints import resolve_classify_endpoint, run_choice

    return resolve_classify_endpoint(
        options,
        run_choice(
            model_names[0] if model_names else "", options.api_base, None, api_format
        ),
        getattr(options, "provider_route", None),
        with_key=False,
    )


def preview_endpoint(options):
    """`(api format, translator class)` the real run would resolve.

    `--plan-dry-run` returns before `resolve_endpoint` is reached, so the
    preview has to ask for the derivation rather than wait for it. It is
    `resolve_endpoint` itself that is asked — the same host-then-model
    inference, the same `--provider` fill-in — run against a copy of the
    options so the preview neither rewrites the run's flags nor is credited
    with the model name a provider entry supplies.

    Reading `--api_format` alone, as this used to, called every command that
    left the flag out an OpenAI one: `--model claude-sonnet-4-6` previewed
    the schema route, which is the one route that run never takes.

    A command whose route cannot be resolved at all keeps the preview's
    default. The refusal belongs to the run that resolves an endpoint, and a
    dry run resolves none — it spends nothing and is not the place to learn
    that two model flags were named.
    """
    try:
        choice = resolve_run_endpoint(argparse.Namespace(**vars(options)))
    except SystemExit:
        return PLAN_AUTO_FORMAT, FORMAT_DICT.get(PLAN_AUTO_FORMAT)
    return choice.api_format, choice.translator_class


class _AsksNothing(Exception):
    pass


def endpoint_preview_lines(options):
    """`Classifier: ...` and `Image model: ...`, as the run would resolve them.

    The same resolvers the run calls (`book_maker.endpoints`), on a copy of
    the options and without a key, so a preview needs no credentials and
    rewrites nothing. A choice the run would refuse is printed with the
    refusal instead of stopping the preview.
    """
    from book_maker.endpoints import (
        is_jev_wire,
        resolve_classify_endpoint,
        resolve_image_endpoint,
        run_choice,
    )

    copy = argparse.Namespace(**vars(options))
    try:
        run = resolve_run_endpoint(copy)
    except SystemExit:
        run = run_choice("", copy.api_base, None, PLAN_AUTO_FORMAT)
    provider = getattr(copy, "provider_route", None)
    lines = []
    mode = getattr(copy, "plan_classify", None)
    try:
        if mode in NEVER_CLASSIFIES:
            raise _AsksNothing(mode)
        choice = resolve_classify_endpoint(copy, run, provider, with_key=False)
        model = choice.model or "the run's model"
        line = f"Classifier: {model} at {choice.where()} ({choice.source})"
        if is_jev_wire(choice.model, choice.api_base):
            # the gate the run's JevBackend will use (flag, variable, constant)
            from book_maker.classifier import jev_min_confidence

            gate = jev_min_confidence(getattr(copy, "classify_min_confidence", None))
            line += f" gate {gate:g}"
        lines.append(line)
    except _AsksNothing:
        lines.append(f"Classifier: none (--plan-classify {mode} asks nothing)")
    except SystemExit as err:
        lines.append(f"Classifier: refused: {err}")
    try:
        choice = resolve_image_endpoint(copy, run, provider, with_key=False)
        lines.append(
            "Image model: off"
            if choice is None
            else f"Image model: {choice.model} at {choice.where()} ({choice.source})"
        )
    except SystemExit as err:
        lines.append(f"Image model: refused: {err}")
    return lines


def deprecation_notices(options, given):
    """One line for every deprecated flag the command actually typed.

    A list rather than prints, so a test can ask what a command line earns
    without running one, and so the wording sits next to the flags it names.
    """
    notices = []
    typed = getattr(options, "batch_units_deprecated_flag", None)
    if typed:
        notices.append(
            f"{typed} is now --max-batch-units. The old spelling still works "
            f"and means exactly the same thing."
        )
    if given.poetry_group_size:
        notices.append(
            "--poetry-group-size: general grouping and the session handoff "
            "cover poetry now, and the units cap is --max-batch-units. It "
            "still shapes verse windows, but it is on its way out."
        )
    return notices


def build_parser():
    translate_format_list = list(FORMAT_DICT.keys())
    # No prefix abbreviation: `--model` must not resolve to `--model_list`.
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "--book_name",
        dest="book_name",
        type=str,
        help="path of the book/source file to be translated",
    )
    ########## ENDPOINT ##########
    parser.add_argument(
        "--key",
        "--api_key",
        dest="key",
        type=str,
        default="",
        help="API key for the endpoint (--api_key is the same flag). Several "
        "comma-separated keys are rotated to go beyond per-key rate limits. "
        "Falls back to $BBM_API_KEY, then to the format's conventional "
        "variable ($OPENAI_API_KEY, $ANTHROPIC_API_KEY)",
    ).credential_env = "BBM_API_KEY"
    parser.add_argument(
        "--test",
        dest="test",
        action="store_true",
        help="only the first 10 paragraphs will be translated, for testing",
    )
    parser.add_argument(
        "--test_num",
        dest="test_num",
        type=int,
        default=10,
        help="how many paragraphs will be translated for testing",
    )
    parser.add_argument(
        "-m",
        "--model",
        dest="model",
        type=str,
        default=None,
        metavar="MODEL",
        help="model id, exactly as the endpoint names it (e.g. gpt-5-mini, "
        "claude-sonnet-4-6, or a namespaced openai/gpt-5-mini). One value "
        "names a route instead of a model: 'orcarouter' sends the run to the "
        "OrcaRouter gateway. Old alias values, 'codex' among them, are "
        "translated to their format or model with a note; prefer "
        "'--api_format codex'. Defaults to gpt-6-luna on the openai format; "
        "the anthropic format needs an id",
    )
    parser.add_argument(
        "--api_format",
        dest="api_format",
        type=str,
        default=None,
        choices=translate_format_list,
        metavar="FORMAT",
        help="wire format the endpoint speaks, available: {%(choices)s}. "
        "Inferred from --api_base when omitted (anthropic hosts -> anthropic, "
        "everything else -> openai)",
    )
    parser.add_argument(
        "--language",
        type=language_arg,
        choices=LanguageChoices(
            sorted(LANGUAGES.keys()) + sorted([k.title() for k in TO_LANGUAGE_CODE])
        ),
        default="zh-hans",
        metavar="LANGUAGE",
        help="target language: a tag (zh-hant), a name (Traditional "
        "Chinese), or TAG:NAME to state both when the tables miss the "
        'language (--language "zh-hant:Traditional Chinese"). The tag is '
        "stamped on the output and names the structured field; the name is "
        "what the model is asked for. Available: {%(choices)s}",
    )
    parser.add_argument(
        "--resume",
        dest="resume",
        action="store_true",
        help="if program stop unexpected you can use this to resume",
    )
    parser.add_argument(
        "-p",
        "--proxy",
        dest="proxy",
        type=str,
        default="",
        help="use proxy like http://127.0.0.1:7890",
    )
    # The endpoint. Everything else about the route is inferred from it.
    parser.add_argument(
        "--api_base",
        metavar="API_BASE_URL",
        dest="api_base",
        type=str,
        help="endpoint to translate against, e.g. https://api.openai.com/v1, "
        "https://api.anthropic.com, a gateway, or http://localhost:11434/v1 "
        "for ollama. Defaults to the format's official host",
    )
    parser.add_argument(
        "--provider",
        dest="provider",
        type=str,
        default="",
        help="named endpoint from bbm_providers.json (this directory) or "
        "~/.bbm/providers.json: its base_url, api_style, default_models and "
        "env_key stand in for --api_base, --api_format, --model and the key. "
        "Anything you pass explicitly wins",
    )
    parser.add_argument(
        "--exclude_filelist",
        dest="exclude_filelist",
        type=str,
        default="",
        help="if you have more than one file to exclude, please use comma to split them, example: --exclude_filelist 'nav.xhtml,cover.xhtml'",
    )
    parser.add_argument(
        "--only_filelist",
        dest="only_filelist",
        type=str,
        default="",
        help="if you only have a few files with translations, please use comma to split them, example: --only_filelist 'nav.xhtml,cover.xhtml'",
    )
    parser.add_argument(
        "--translate-tags",
        dest="translate_tags",
        type=str,
        # None, not "p": a typed selection opts out of the automatic plan,
        # even `--translate-tags p`. Normalized to "p" after parsing.
        default=None,
        help="which tags to translate, example --translate-tags p,blockquote "
        "(default: p). Ignored in plan mode — see --plan-classify",
    )
    parser.add_argument(
        "--plan-dry-run",
        dest="plan_dry_run",
        action="store_true",
        default=False,
        help="build and print the translation plan (per-signature coverage "
        "table), write <book>_plan.json, and exit without translating "
        "(epub only)",
    )
    parser.add_argument(
        "--plan-min-coverage",
        dest="plan_min_coverage",
        type=coverage_fraction,
        # None is "not typed"; PLAN_MIN_COVERAGE_DEFAULT is filled in after
        # parsing, so the no-op warning can tell silence from the default
        default=None,
        help="in plan mode, abort if the plan covers less than this fraction "
        "of the book's text, between 0 and 1 (default 0.5)",
    )
    parser.add_argument(
        "--poetry-group-size",
        dest="poetry_group_size",
        type=poetry_group,
        default=None,
        help="deprecated: general grouping and the session handoff cover "
        "poetry now, and the units cap is --max-batch-units. Still honoured "
        "-- plan mode gives consecutive short lines one translation request, "
        "at most this many per request (default 8; ~500 characters per "
        "request either way) -- but it warns, and it is on its way out",
    )
    parser.add_argument(
        "--plan-classify",
        dest="plan_classify",
        # "most" is the old name of "all", still parsed and mapped in main()
        # with a notice; the metavar keeps it out of --help.
        choices=["auto", "none", "all", "model", "agent", "most"],
        metavar="{auto,none,all,model,agent}",
        default="auto",
        help="coverage-complete plan mode (epub only): partition the whole "
        "book, then decide which tag signatures are worth translating. "
        "'auto' (default): plan the book as 'model' when it is an epub — "
        "over structured output where the endpoint is verified to apply a "
        "strict JSON schema, and otherwise over a plain conversation "
        "(exact skip/translate/unsure replies; unsure and anything "
        "unparsable translate) on any route that can hold one, the codex "
        "route included. Only a route with no conversation at all falls "
        "back to the --translate-tags selection; a plan that cannot be "
        "completed falls back to that selection too. "
        "'none': no plan — translate the --translate-tags "
        "selection as usual. "
        "'all': translate the whole partition, no classification, no plan "
        "file. "
        "'model': an LLM rules on every undecided signature, then the run "
        "continues and translates the book; unresolved rows stop it instead. "
        "'agent': write the plan JSON with samples, print instructions to "
        "paste into a coding-agent session, and stop before translating — "
        "rerun the same command afterwards to translate",
    )
    parser.add_argument(
        "--classify-model",
        dest="classify_model",
        type=str,
        default="",
        metavar="MODEL",
        help=HELP_CLASSIFY_MODEL,
    )
    parser.add_argument(
        "--classify-base-url",
        dest="classify_base_url",
        type=str,
        default="",
        metavar="URL",
        help=HELP_CLASSIFY_BASE_URL,
    )
    parser.add_argument(
        "--classify-key",
        dest="classify_key",
        type=str,
        default="",
        metavar="KEY",
        help=HELP_CLASSIFY_KEY,
    ).credential_env = "BBM_CLASSIFY_KEY"
    parser.add_argument(
        "--classify-min-confidence",
        dest="classify_min_confidence",
        type=classify_min_confidence,
        default=None,
        metavar="P",
        help=HELP_CLASSIFY_MIN_CONFIDENCE,
    )
    # The old name of --classify-model (owner 260923): still accepted,
    # hidden from the help, merged by `normalize_options`, where the new
    # name wins when both are typed (4f82d36).
    parser.add_argument(
        "--plan-classify-model",
        dest="plan_classify_model",
        type=str,
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--exclude-translate-tags",
        dest="exclude_translate_tags",
        type=str,
        default=DEFAULT_EXCLUDE_TRANSLATE_TAGS,
        help="Exclude content within specified HTML tags from translation. Use comma to separate multiple tags. Default: sup,code. Example: --exclude-translate-tags code,pre",
    )
    parser.add_argument(
        "--allow_navigable_strings",
        dest="allow_navigable_strings",
        action="store_true",
        default=False,
        help="allow NavigableStrings to be translated",
    )
    parser.add_argument(
        "--prompt",
        dest="prompt_arg",
        type=str,
        metavar="PROMPT_ARG",
        help="customize the prompt: a template string, a JSON string, or a "
        "path to a .json, .txt or .md file (.md is read as the PromptDown "
        "block form). The sections are `user` (the template, required, and "
        "it must contain `{text}`; `{language}` and `{crlf}` are substituted "
        "too, and any other placeholder is refused here rather than mid-run), "
        "`system`, and `style` (a note on register and voice, said once with "
        "the run's standing instructions and handed on verbatim to every "
        "window in session mode). A bare string or a .txt file is the `user` "
        "template.",
    )
    parser.add_argument(
        "--accumulated_num",
        dest="accumulated_num",
        type=accumulated_tokens,
        default=None,
        help=f"""Wait for how many tokens have been accumulated before starting the translation.
gpt3.5 limits the total_token to 4090.
For example, if you use --accumulated_num 1600, maybe openai will output 2200 tokens
and maybe 200 tokens for other messages in the system messages user messages, 1600+2200+200=4000,
So you are close to reaching the limit. You have to choose your own value, there is no way to know if the limit is reached before sending.
In EPUB plan mode this is a per-request token budget: consecutive units of any
length share one request up to this many tokens (at most --max-batch-units units
per request; half that when the endpoint verifies JSON mode but not a strict
schema).
Untyped, every plan run derives a default from the run's own prompt overhead:
{SESSION_BUDGET_FLOOR} with the stock prompts, up to {SESSION_BUDGET_CEILING} under a fat custom --prompt, and half
that (floor {SUBSTRICT_BUDGET_FLOOR}) per request on an endpoint without a strict-schema verdict —
the same margin that halves the unit cap there. Session runs (codex included)
keep the un-halved value: {SESSION_BUDGET_FLOOR}-{SESSION_BUDGET_CEILING} is their chosen default (an owner's margin, not a measurement). The run
narrates the number and the route class it chose; pass 1 to turn grouping
off. Minimum 1.
""",
    )
    parser.add_argument(
        "--max-batch-units",
        dest="batch_units",
        type=batch_unit_cap,
        default=None,
        help="EPUB plan mode only: the most units --accumulated_num's token "
        f"budget may put in one request. Default {GENERAL_GROUP_MAX_UNITS}, "
        "a quarter of the level a fault-emergence eval measured content "
        "faults at; "
        "lower it for a weaker model. An endpoint that verifies JSON mode "
        "but not a strict schema carries half this many.",
    )
    # The old spelling, kept working and kept out of --help; see DeprecatedAlias.
    parser.add_argument(
        "--batch_units",
        dest="batch_units",
        type=batch_unit_cap,
        action=DeprecatedAlias,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--translation_style",
        dest="translation_style",
        type=str,
        help="""ex: --translation_style "color: #808080; font-style: italic;" """,
    )
    parser.add_argument(
        "--translation_color",
        dest="translation_color",
        type=str,
        help="color for translated text, e.g. --translation_color '#1e90ff' or --translation_color 'red'",
    )
    parser.add_argument(
        "--batch_size",
        dest="batch_size",
        type=int,
        help="how many text units will be translated by aggregated translation for supported loaders",
    )
    parser.add_argument(
        "--pdf_layout",
        dest="pdf_layout",
        choices=["none", "top-bottom", "side-by-side", "all"],
        default="none",
        help="PDF output layout for PDF inputs: top-bottom, side-by-side, all, or none",
    )
    parser.add_argument(
        "--to-epub",
        dest="to_epub",
        action="store_true",
        help="PDF or Markdown: extract the PDF to Markdown (--pdf-parser "
        "picks the engine; a .md file, Datalab's included, is taken as it "
        "is), translate it, and write an EPUB with navigation next to the "
        "input (<name>_bilingual.epub); figures stay pictures; the working "
        "bundle stays in <name>_book/ for editing and resume.",
    )
    parser.add_argument(
        "--pdf-parser",
        dest="pdf_parser",
        default="docling",
        choices=("docling", "datalab"),
        help="PDF only, with --to-epub: the engine that reads the PDF. "
        "docling (default) runs local models; datalab sends the PDF to the "
        "hosted Datalab Convert API (needs DATALAB_API_KEY, billed per "
        "page), which reads scanned pages, equations (as LaTeX, shown as "
        "MathML in the EPUB) and figures itself, so the docling options "
        "(--pdf-ocr, --ocr-*, --device, --img-model, --no-formula-images) "
        "do not apply. A Markdown file Datalab already wrote can be passed "
        "to --to-epub directly.",
    )
    parser.add_argument(
        "--pdf-ocr",
        dest="pdf_ocr",
        action="store_true",
        help="PDF only, with --to-epub: read pages that carry no text layer "
        "with the OCR models; such pages are refused without it. Off by "
        "default -- a born-digital PDF is already readable, and OCR costs "
        "several times the time without changing what is read. Layout and "
        "table detection run either way.",
    )
    parser.add_argument(
        "--ocr-replace-layer",
        dest="ocr_replace_layer",
        action="store_true",
        help=HELP_OCR_REPLACE_LAYER,
    )
    parser.add_argument(
        "--no-formula-images",
        dest="formula_images",
        action="store_false",
        default=True,
        help="PDF only, with --to-epub: leave display formulas as "
        "placeholders instead of cropping each one from the page as an "
        "image. The parser never reads equations, so without the images "
        "the mathematics is missing from the book entirely; the images "
        "cost no model and no time, so turn this off only if you want the "
        "text alone.",
    )
    parser.add_argument(
        "--pdf-image-dpi",
        dest="pdf_image_dpi",
        type=parse_pdf_image_dpi,
        default=FIGURE_POLICY_DEFAULT.value,
        metavar="N",
        help=HELP_PDF_IMAGE_DPI_CLI.format(default=FIGURE_POLICY_DEFAULT.value),
    )
    parser.add_argument(
        "--no-zh-punctuation",
        dest="zh_punctuation",
        action="store_false",
        default=True,
        help=HELP_ZH_PUNCTUATION_CLI,
    )
    parser.add_argument(
        "--device",
        dest="device",
        default=None,
        choices=("auto", "cpu", "cuda", "mps", "xpu"),
        help="PDF only, with --to-epub: which processor the extraction models "
        "run on. The default detects one and falls back to the CPU. CPU is "
        "fully supported and produces the same output; it is slower.",
    )
    parser.add_argument(
        "--with-ocr",
        dest="with_ocr",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--no-gpu",
        dest="no_gpu",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--ocr-lang",
        dest="ocr_lang",
        default=None,
        metavar="LANGS",
        help="PDF only, with --to-epub --pdf-ocr: the languages the OCR engine "
        "reads on pages with no text layer (every page with "
        "--ocr-replace-layer), comma-separated, in the engine's "
        "own codes (rapidocr: ch, en, latin; easyocr: ch_sim, ja, ko; ocrmac: "
        "zh-Hans, ja-JP) or as iso: tags (iso:zh); rapidocr, the default "
        "engine on macOS and CPU, reads only the first language and takes "
        "iso:zh, not ch_sim; the run names the engine and languages it used. "
        "Without it the engine reads its own default languages and a scanned "
        "page in another script comes out wrong.",
    )
    parser.add_argument(
        "--ocr-engine",
        dest="ocr_engine",
        default="auto",
        choices=OCR_ENGINES,
        help=HELP_OCR_ENGINE_CLI,
    )
    parser.add_argument(
        "--pages",
        dest="pages",
        default=None,
        metavar="PAGES",
        help="PDF only, with --to-epub: the pages to read, numbered from 1 "
        "(1-20, or 1,3,5-7); the rest of the PDF is left out. The book and "
        "its bundle get the selection in their names (<name>_pages-1-20_...), "
        "so a chapter never overwrites the whole book.",
    )
    parser.add_argument(
        "--img-model",
        dest="img_model",
        default=None,
        metavar="MODEL",
        help=HELP_IMG_MODEL,
    )
    parser.add_argument(
        "--img-base-url",
        dest="img_base_url",
        default=None,
        metavar="URL",
        help=HELP_IMG_BASE_URL,
    )
    parser.add_argument(
        "--img-key",
        dest="img_key",
        default=None,
        metavar="KEY",
        help=HELP_IMG_KEY,
    ).credential_env = "BBM_IMG_KEY"
    parser.add_argument(
        "--retranslate",
        dest="retranslate",
        nargs=4,
        type=str,
        help="""--retranslate "$translated_filepath" "file_name_in_epub" "start_str" "end_str"
        Retranslate from start_str through end_str. All four arguments are required;
        pass an empty end_str ('') to retranslate only the start_str tag, and an empty
        file_name_in_epub ('') to find the internal filename automatically.
""",
    )
    parser.add_argument(
        "--single_translate",
        action="store_true",
        help="output translated book, no bilingual",
    )
    parser.add_argument(
        "--sentence_mode",
        action="store_true",
        help="translate sentence by sentence within each paragraph instead of the whole paragraph at once",
    )
    parser.add_argument(
        "--no_disclosure",
        dest="disclosure",
        action="store_false",
        help='do not mark the epub as a machine translation: leaves out the one-line credit ("Translated by <model>, <year>.") below the book intro, and turns off --translation-metadata too',
    )
    parser.add_argument(
        "--translation-metadata",
        dest="translation_metadata",
        action="store_true",
        help="write a small bbm_translation_metadata.json into the book: the model, the date, and the checksum of a --glossary file (whose text is embedded alongside). Nothing else — no command line, endpoint or paths, and no package metas. Plan-mode and session runs write it by themselves; this flag adds it to a plain tag-mode run. --no_disclosure turns it off too",
    )
    parser.add_argument(
        "--use_context",
        dest="context_mode",
        nargs="?",
        const="window",
        default=None,
        choices=("window", "session"),
        help="carry earlier paragraphs into each request for narrative "
        "consistency. Bare (or 'window'): re-send the last few "
        "source/translation pairs, costing ~200 extra tokens per request. "
        "'session': keep one append-only history instead, so an endpoint "
        "with prompt caching re-reads it at its cache rate and the context "
        "can grow to chapter length for less money -- compacted into a "
        "handoff report at --context-compact-at",
    )
    parser.add_argument(
        "--context-compact-at",
        dest="context_compact_at",
        type=compact_budget,
        default=None,
        help=f"estimated-token budget for a rolling history. In session mode "
        f"the history is compacted into a translator handoff report at this "
        f"size; when unset every session run — grouped or not, the codex "
        f"route included, --use_context or not — uses "
        f"{DEFAULT_COMPACT_BUDGET}, printed at start. It also bounds the "
        f"plan classifier's own conversation on endpoints that classify over "
        f"a plain session (which restarts there, no handoff). It bounds the "
        f"whole window, the handoff seed that opens it included, so it can "
        f"be set to a model's input limit. An explicit value always wins; "
        f"minimum {MIN_COMPACT_BUDGET} — below that, use plain --use_context "
        f"rather than a session",
    )
    parser.add_argument(
        "--no-context-compact",
        dest="no_context_compact",
        action="store_true",
        help="session mode only: never ask for a handoff report. The window "
        "still rolls over when it reaches the budget, but the next one starts "
        "empty instead of inheriting a summary",
    )
    parser.add_argument(
        "--glossary",
        "--terminology",
        dest="glossary_path",
        action=GlossaryPath,
        type=glossary_file,
        default=None,
        help="a file of 'term -> translation' lines (one per line, '#' starts "
        "a note or a comment) that this run must render that way. "
        "--terminology is the same flag. Only the terms that occur in a "
        "request are sent with it, so a long file costs nothing on the "
        "paragraphs it does not touch. A term pinned here says what the "
        "translation says, so pin only renderings you can stand behind. Read "
        "by the openai- and codex-shaped routes for epub, markdown, and pdf books",
    )
    parser.add_argument(
        "--glossary-auto",
        dest="glossary_auto",
        choices=("on", "off"),
        default=None,
        help="whether a session run also keeps the renderings its own handoff "
        "reports establish, so recurring names stay unified across a context "
        "window seam. Off unless you ask for it, and it needs a session to "
        "learn from (--use_context session, or the codex route's one thread) "
        "as well as a model that can be trusted to answer with names rather "
        "than prose — most runs need neither. Learned terms live in this run "
        "and in <book>_handoff.md, and nowhere else",
    )
    parser.add_argument(
        "--context_paragraph_limit",
        dest="context_paragraph_limit",
        type=int,
        default=0,
        help="window mode only: how many paragraph pairs to re-send",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=1.0,
        help="sampling temperature, on the formats that take one. The "
        "anthropic format always sends it; the openai format leaves it out "
        "when it equals the API default and when the model rejects an "
        "explicit one (gpt-5.x, the o-series); the codex format has no "
        "such setting and ignores it",
    )
    parser.add_argument(
        "--source_lang",
        type=str,
        default="auto",
        help="source language, stated rather than detected. Named in the "
        "prompt on every LLM route, sent as a request field on the "
        f"{' and '.join(SOURCE_LANG_FORMATS)} routes "
        "(default: auto-detect)",
    )
    parser.add_argument(
        "--block_size",
        type=int,
        default=-1,
        help="merge multiple paragraphs into one block, may increase accuracy "
        "and speed up the process, but disturb the original format. Ignored "
        "while --accumulated_num is above 1",
    )
    parser.add_argument(
        "--model_list",
        type=str,
        dest="model_list",
        help="several model IDs to rotate across, comma-separated, to spread "
        "rate limits. Kept for compatibility with older commands; a single "
        "model belongs in --model",
    )
    parser.add_argument(
        "--batch",
        dest="batch_flag",
        action="store_true",
        help="Enable batch translation using ChatGPT's batch API for improved efficiency",
    )
    parser.add_argument(
        "--batch-use",
        dest="batch_use_flag",
        action="store_true",
        help="Use pre-generated batch translations to create files. Run with --batch first before using this option",
    )
    parser.add_argument(
        "--batch-api",
        dest="batch_api",
        action="store_true",
        help="anthropic format, EPUB and Markdown books and --to-epub: send the "
        "translation through Anthropic's Message Batches API at half the "
        "price. One run collects every request, submits them as a batch, "
        "waits for it (usually minutes, at most 24 hours) and writes the "
        "book; an interrupted run resumes the same batch. Requests the "
        "batch did not answer usably, and the repair of a misaligned reply, "
        "are sent live. Not with --use_context; --parallel-workers is set "
        "aside.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.01,
        help="seconds to wait between requests, e.g. 0.1 for 100ms. Only the "
        "gemini format paces itself with it; every other route ignores it. "
        "Default: 0.01",
    )
    parser.add_argument(
        "--parallel-workers",
        dest="parallel_workers",
        type=int,
        default=1,
        help="translate several EPUB chapters (or Markdown batches and "
        "sections) at once; 2-4 is the useful range. Default: 1. Refused "
        "with --use_context session, whose one history cannot be shared, "
        "and on the codex format, whose one thread cannot. Note that a "
        "parallel run cannot be stopped promptly: every chapter is "
        "dispatched before the first one finishes",
    )
    parser.add_argument(
        "--extra_body",
        dest="extra_body",
        type=str,
        default="",
        help="JSON object of extra fields to add to every request body, on "
        "the openai and anthropic routes. It reaches the capability probe "
        "and the JSON rungs as well as the translate calls, so the endpoint "
        "is graded on the request the run actually makes. Merged over the "
        "named parameters, so a field here beats the flag for it (a "
        "temperature in --extra_body beats --temperature). Examples: "
        '\'{"chat_template_kwargs": {"enable_thinking": false}}\' on the '
        'openai route, \'{"thinking": {"type": "disabled"}}\' on anthropic',
    )
    parser.add_argument(
        "--no-thinking",
        dest="no_thinking",
        action="store_true",
        help="Ask the model not to reason before answering (thinking buys "
        "nothing on a paragraph and costs tokens and time). On "
        "OpenAI-format endpoints the request field is negotiated from the "
        "endpoint's own rejections; on the anthropic format it is thinking: "
        "disabled; the codex route does not take it.",
    )
    parser.add_argument(
        "--extra_headers",
        dest="extra_headers",
        type=str,
        default="",
        help="JSON object of extra HTTP headers to send with every request, "
        "on the openai and anthropic routes. Set on the client, so the "
        "capability probe, the model check and the model listing carry them "
        "too. Example: --extra_headers "
        '\'{"HTTP-Referer": "https://example.com", "X-Title": "bbm"}\'',
    )
    parser.add_argument(
        "--quiet",
        dest="quiet",
        action="store_true",
        help="suppress progress bars and per-paragraph translation echoes "
        "(for log files and non-interactive runs; reports and errors still "
        "print). EPUB and Markdown books, and --to-epub.",
    )
    # Which spelling of the glossary flag was typed, so a warning can name it.
    # Set by `GlossaryPath`; this is the value when neither was.
    parser.set_defaults(glossary_flag="--glossary")
    # Set only by `DeprecatedAlias`; this is the value when the current
    # spelling (or nothing) was typed.
    parser.set_defaults(batch_units_deprecated_flag=None)
    return parser


def credential_options(parser):
    """The placeholder for each spelling, from the action that owns it."""
    return {
        flag: action.credential_env
        for action in parser._actions
        if hasattr(action, "credential_env")
        for flag in action.option_strings
    }


def parse_args(argv):
    return build_parser().parse_args(argv)


# The PDF route's retired spellings. `--with-ocr` named a thing that no
# longer exists -- it used to start a second engine beside the Java one --
# and `--no-gpu` was a size knob in disguise. Both keep working for a
# release, because a person with them in a script deserves a sentence
# rather than an argparse error.
PDF_ALIASES = (
    (
        "with_ocr",
        "--with-ocr is now --pdf-ocr; it reads pages with no text layer. "
        "Layout and table detection no longer need it -- they always run.",
    ),
    (
        "no_gpu",
        "--no-gpu is now --device cpu.",
    ),
)


def retire_pdf_aliases(options):
    """Map the retired PDF spellings onto the current ones.

    Returns the notices to print. An explicit `--device` wins over
    `--no-gpu`: the operator who wrote the current flag meant it.
    """
    notices = []
    for attribute, notice in PDF_ALIASES:
        if not getattr(options, attribute, False):
            continue
        notices.append(notice)
        if attribute == "with_ocr":
            options.pdf_ocr = True
        elif attribute == "no_gpu" and not options.device:
            options.device = "cpu"
    return notices


def message_batch_state_path(loader):
    """The loader's Message Batch file (`claude_batch.state_path_beside`)."""
    from book_maker.translator.claude_batch import state_path_beside

    return state_path_beside(loader.bin_path)


def attach_message_batches(loader):
    """`--batch-api`: route the loader's translator through a batch queue."""
    from book_maker.translator.claude_batch import BatchFailed, ClaudeBatchQueue

    translator = loader.translate_model
    path = message_batch_state_path(loader)
    try:
        queue = ClaudeBatchQueue(
            path, endpoint=translator.api_url, model=translator.model
        )
    except BatchFailed as err:
        print(f"[bold red]Error: {escape(str(err))}[/bold red]")
        raise SystemExit(1)
    translator.attach_batch_queue(queue)
    print(f"--batch-api: Message Batches for {translator.model}, state in {path}")


def run_to_epub(options, argv):
    """`--to-epub` on a PDF or Markdown: the bundle pipeline instead of a loader.

    Imported here, not at the top of the module: the pipeline pulls in
    Pandoc handling and, one stage further, the PDF parser, and a run that
    never asked for the route must not pay for either. Every failure on this
    path is a `PipelineError` carrying the sentence the operator needs, so
    it is printed as one line rather than raised as a traceback.
    """
    from book_maker.pipeline.errors import PipelineError
    from book_maker.pipeline.messages import STAGE_FAILED
    from book_maker.pipeline.pdf_figures import FigurePolicy
    from book_maker.pipeline.to_epub import pdf_to_epub

    # The route's own stop rows, which the inner run cannot see (A16).
    stops = pdf_route_stops(options)
    if stops:
        for sentence in stops:
            print(f"[bold red]Error: {escape(sentence)}[/bold red]")
        raise SystemExit(1)
    try:
        pdf_to_epub(
            options.book_name,
            argv,
            device=options.device,
            pdf_ocr=options.pdf_ocr,
            ocr_lang=options.ocr_lang,
            pages=options.pages,
            formula_images=options.formula_images,
            ocr_replace_layer=options.ocr_replace_layer,
            ocr_engine=options.ocr_engine,
            img_model=options.img_model,
            img_base_url=options.img_base_url,
            img_key=options.img_key,
            quiet=options.quiet,
            figure_policy=FigurePolicy("dpi", options.pdf_image_dpi),
            pdf_parser=options.pdf_parser,
            zh_punctuation=options.zh_punctuation,
        )
    except PipelineError as err:
        detail = (
            STAGE_FAILED.format(stage=err.stage, detail=err.detail)
            if err.stage
            else err.detail
        )
        print(f"[bold red]Error: {escape(detail)}[/bold red]")
        raise SystemExit(1)
    except KeyboardInterrupt:
        # The stages save what they finished; the next run resumes from the
        # bundle rather than extracting or translating it again.
        print(
            "[bold yellow]Interrupted. Rerun the same command to "
            "resume.[/bold yellow]"
        )
        raise SystemExit(130)


def main(argv=None, *, markdown_loader_class=None):
    """The command line, and the one seam an in-process caller may use.

    `argv` defaults to the real command line, so nothing about a normal run
    changes. A caller that already holds the arguments (the Markdown/EPUB
    bundle harness in tools/) passes them here instead of rewriting
    `sys.argv`, and `markdown_loader_class` lets it substitute its own
    `MarkdownBookLoader` subclass for md books only — a reading-edition
    formatter and a completion record — so it gets this module's validation,
    endpoint resolution and compatibility checks rather than a second copy
    of them. Both default to None and the run is byte-for-byte the old one.
    """
    # Old command lines are rewritten into the endpoint surface before the
    # parser sees them; see book_maker/legacy_cli.py.
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    legacy = translate_legacy_argv(raw_argv)
    options = parse_args(legacy.argv)
    # None is "not typed": --accumulated_num keeps its explicitness (plan
    # mode defaults the budget by context mode, and an explicit 1 must still
    # mean grouping off), and --max-batch-units falls back to the measured cap.
    given = normalize_options(options)
    accumulated_num_given = given.accumulated_num
    translate_tags_given = given.translate_tags
    batch_units = (
        GENERAL_GROUP_MAX_UNITS if options.batch_units is None else options.batch_units
    )
    if options.plan_classify == "most":
        print("[yellow]--plan-classify most is now --plan-classify all[/yellow]")
        options.plan_classify = "all"
    for notice in deprecation_notices(options, given):
        print(f"[yellow]deprecated:[/yellow] {escape(notice)}")

    # Said once, here rather than beside the loader, so a --plan-dry-run and
    # a paid run both get it before anything else happens.
    guidance = language_guidance(parse_language_spec(options.language))
    if guidance:
        print(guidance)

    if not options.book_name:
        print("Error: please provide the path of your book using --book_name <path>")
        exit(1)
    if not os.path.isfile(options.book_name):
        print(f"Error: the book {options.book_name!r} does not exist.")
        exit(1)

    for notice in retire_pdf_aliases(options):
        print(f"[yellow]deprecated:[/yellow] {escape(notice)}")

    if options.to_epub and get_book_type(options.book_name) in TO_EPUB_BOOK_TYPES:
        # The PDF reading edition, which is a different route rather than a
        # different setting: the PDF is extracted to Markdown and it is that
        # Markdown this same CLI then translates, with the route's own flags
        # stripped. So the divert is here, before an endpoint is resolved --
        # everything below belongs to that inner run, which resolves it for
        # a md book with the whole compatibility table applied to the book
        # it is really translating. A PDF without the flag falls through to
        # the legacy loader, unchanged.
        # The inner run gets the command line as typed, not the rewritten
        # one: the legacy rewrite also names the env variable an old alias
        # implied its key lives in, and that is read by the run that
        # resolves the endpoint, which is the inner one. It prints the
        # deprecation notices too, which is why they wait until here.
        return run_to_epub(options, raw_argv)

    for notice in legacy.notices:
        print(f"[yellow]deprecated:[/yellow] {escape(notice)}")

    if options.plan_dry_run:
        # No translation happens, so no credentials are needed: build the
        # plan straight from the file, honoring the file filters.
        if get_book_type(options.book_name) != "epub":
            print("[bold red]--plan-dry-run only works with epub books[/bold red]")
            exit(1)
        from ebooklib import epub as _epub

        from book_maker.loader.plan import build_plan, is_fixed_layout

        from book_maker.loader.epub_loader import check_file_filters_against

        book = _epub.read_epub(options.book_name)
        # a typo in a filter is answerable here too, before a plan that
        # would silently not honor it is written
        check_file_filters_against(
            book, options.only_filelist, options.exclude_filelist
        )
        if is_fixed_layout(book):
            print(
                "[bold yellow]warning: this is a fixed-layout (pre-paginated) "
                "EPUB — its text boxes are sized for the original words, so "
                "translated text may overflow or misplace.[/bold yellow]"
            )
        # The preview must group the way the run will: an explicit
        # --accumulated_num wins (1 turning grouping off), and an untyped one
        # takes the derived default exactly as _plan_token_budget does. Since
        # 260906 that default applies to every plan run, not only a session
        # one. `--use_context session` is knowable here and settles the route
        # on its own; anything else splits on a probe verdict there is no
        # endpoint to ask for, so the preview groups at the schema-verified
        # derivation — the larger of the two, so its request count is the
        # optimistic one — and the notice names both numbers.
        from book_maker.loader.plan import derived_token_budget, plan_budget_notice

        dry_route = "session" if options.context_mode == "session" else None
        if accumulated_num_given:
            # 0, not None: an explicit 1 turns every grouping rule off, and
            # None would preview the short-run grouping the run won't do
            dry_budget = options.accumulated_num if options.accumulated_num > 1 else 0
        else:
            # No translator exists on a dry run, so nothing can measure the
            # prompt overhead: None, and the floor stands.
            dry_budget = derived_token_budget(None, dry_route or "schema")
            print(plan_budget_notice(None, dry_route))
            if options.prompt_arg or any(map(env.get, PROMPT_ENV_VARS)):
                # The real run measures its own prompt; a fat custom one —
                # flag or environment — can raise the budget past the floor
                # and group differently.
                print(
                    f"note: the preview assumes the stock prompt overhead "
                    f"(budget {dry_budget}); a large custom prompt can "
                    f"raise the real run's budget, up to {SESSION_BUDGET_CEILING}"
                )
        plan = build_plan(
            book,
            exclude_tags=tuple(
                t for t in options.exclude_translate_tags.split(",") if t
            ),
            poetry_group_size=options.poetry_group_size,
            only_files=set(f for f in options.only_filelist.split(",") if f) or None,
            exclude_files=set(f for f in options.exclude_filelist.split(",") if f)
            or None,
            token_budget=dry_budget,
            batch_units=batch_units,
        )
        # samples are book text: rich would eat "[Seven] warriors [they were]"
        print(escape(plan.report()))
        # Parity with the run: same sentence, same source, so the preview
        # cannot promise a window the run does not use.
        if options.context_mode == "session" and not options.no_context_compact:
            print(compact_budget_notice(options.context_compact_at))
        # Which endpoints the run would ask, resolved as the run resolves
        # them, without a key (a dry run needs no credentials).
        for line in endpoint_preview_lines(options):
            print(escape(line))
        # What this preview cannot know: whether the real run will be in plan
        # mode at all, and how far the endpoint will be trusted with one
        # request. Both change the numbers just printed.
        dry_format, dry_model = preview_endpoint(options)
        check_compatibility(
            run_facts(
                options,
                given,
                book_type="epub",
                api_format=dry_format,
                translate_model=dry_model,
                batch_units=batch_units,
                # C32 asks it; the preview is an epub by construction
                classify_mode=resolve_classify_mode(options, "epub")[0],
            ),
            rules=DRY_RUN_RULES,
        )
        plan_path = f"{os.path.splitext(options.book_name)[0]}_plan.json"
        if os.path.exists(plan_path):
            print(
                f"existing plan {plan_path} kept (may carry your edits); "
                f"delete it to regenerate"
            )
        else:
            plan.save_json(plan_path, book_path=options.book_name)
            print(
                f"plan written to {plan_path} — every row is a question: decide "
                f'it by setting "action", "decided_by" and "content_type"'
            )
            # classification needs credentials, which a dry run must not
            print(
                "note: nothing here is decided yet. A later --plan-classify "
                "model run rules on every row still null, an agent run hands "
                "them to a coding agent, and rows you decide yourself are "
                "left alone by both"
            )
        return

    PROXY = options.proxy
    if PROXY != "":
        os.environ["http_proxy"] = PROXY
        os.environ["https_proxy"] = PROXY

    run = resolve_run_endpoint(options)
    model_names, api_format = list(run.models), run.api_format
    route, translate_model = run.named_route, run.translator_class
    assert translate_model is not None, f"unsupported api format: {api_format}"

    # Refusals the endpoint alone decides, before a key is read, a book is
    # parsed or the codex sidecar is started.

    # Batch translation is OpenAI's Batch API. The codex format has no such
    # thing, and reached it anyway: `AttributeError: batch_init` partway into
    # a run that had already spent plan quota.
    if (options.batch_flag or options.batch_use_flag) and not getattr(
        translate_model, "SUPPORTS_BATCH_API", False
    ):
        print(
            f"[bold red]Error: --batch / --batch-use are the OpenAI Batch "
            f"API, which the {api_format} format does not have. Drop the "
            f"flag, or translate through an OpenAI-shaped endpoint.[/bold red]"
        )
        exit(1)

    # A format that does not implement session mode used to accept the flag
    # and translate as though it had never been passed — the run cost more
    # attention than a window run and bought nothing.
    if options.context_mode == "session" and not getattr(
        translate_model, "SUPPORTS_SESSION_CONTEXT", False
    ):
        print(
            f"[bold red]Error: --use_context session is not implemented for "
            f"the {api_format} format; it would be accepted and ignored. Use "
            f"bare --use_context for a re-sent window of paragraph "
            f"pairs.[/bold red]"
        )
        exit(1)

    # One codex thread is the route's whole context; workers would interleave
    # chapters into it.
    if options.parallel_workers > 1 and api_format == "codex":
        print(
            "[bold red]Error: --parallel-workers is not supported on the codex "
            "format: one thread is the context, and workers would interleave "
            "chapters into it. Drop --parallel-workers.[/bold red]"
        )
        exit(1)

    # Session mode is one growing history. Workers cannot share it, and one
    # each is window mode at session prices.
    if parallel_session_conflict(options):
        print(f"[bold red]Error: {PARALLEL_SESSION_REFUSAL}[/bold red]")
        exit(1)

    # Parallel workers each get a clone carrying their own chapter context.
    # A format that keeps no re-sendable window has nothing to clone, and the
    # run died reading a context attribute it never set — after the chapters
    # were already dispatched.
    if (
        options.parallel_workers > 1
        and options.context_mode is not None
        and not getattr(translate_model, "SUPPORTS_PARALLEL_CONTEXT", False)
    ):
        print(
            f"[bold red]Error: --parallel-workers is not supported with "
            f"--use_context on the {api_format} format, which keeps no "
            f"per-chapter context for a worker to carry. Drop "
            f"--parallel-workers, or drop --use_context for this "
            f"run.[/bold red]"
        )
        exit(1)

    book_type = get_book_type(options.book_name)
    support_type_list = list(BOOK_LOADER_DICT.keys())
    if book_type not in support_type_list:
        raise Exception(
            f"now only support files of these formats: {','.join(support_type_list)}",
        )

    # Which mode --plan-classify and --classify-model asked for. Resolved
    # here because the compatibility table asks about it.
    classify_mode, plan_auto = resolve_classify_mode(options, book_type)
    # Who will classify (`--classify-model`, the provider's classify_model,
    # else the run's own translator), resolved here without a key because
    # rows depend on it (A10, A11, C35, and whether `auto` plans on a route
    # that could not classify by itself). A choice that cannot be made is
    # refused now, in its own words.
    previewed_classify_choice = None
    if book_type == "epub" and classify_mode not in NEVER_CLASSIFIES:
        try:
            previewed_classify_choice = preview_classify_choice(
                options, model_names, api_format
            )
        except SystemExit as err:
            print(f"[bold red]Error: {escape(redact(str(err)))}[/bold red]")
            exit(1)

    # The compatibility table: every combination that would be paid for and
    # then wasted, degraded or ignored. After the endpoint is resolved (the
    # answers depend on the route) and before any translator is built.
    facts = run_facts(
        options,
        given,
        book_type=book_type,
        api_format=api_format,
        translate_model=translate_model,
        model_names=model_names,
        classify_mode=classify_mode,
        plan_auto=plan_auto,
        batch_units=batch_units,
        classify_choice=previewed_classify_choice,
    )
    check_compatibility(facts)

    # A codex run's context is the thread, and a thread does not survive the
    # process. The handoff report on disk is written, never read back.
    if api_format == "codex" and options.resume:
        print(
            "[bold yellow]Note:[/bold yellow] a resumed codex run starts a "
            "new thread. Nothing already translated is paid for again, but "
            "the earlier thread's terminology and register are not carried "
            "into it."
        )
    run = run.bind_run_key(options.key, legacy.env_keys)
    API_KEY = run.key
    # The classify endpoint (`--classify-model`, else the provider entry's
    # classify_model, else the run's own), resolved with its key before the
    # book is opened: an endpoint of another format, or one with no key, is
    # refused while nothing has been spent. Plan mode is its only user.
    # `--plan-classify all` and `agent` ask nothing, so nothing is resolved
    # for them and no key is demanded (row C32 says the flags are ignored
    # with `all`; agent mode never pre-fills, see NEVER_CLASSIFIES).
    classify_choice = None
    if book_type == "epub" and classify_mode not in NEVER_CLASSIFIES:
        from book_maker.endpoints import resolve_classify_endpoint

        try:
            classify_choice = resolve_classify_endpoint(
                options,
                run,
                getattr(options, "provider_route", None),
            )
        except SystemExit as err:
            print(f"[bold red]Error: {escape(redact(str(err)))}[/bold red]")
            exit(1)

    # Read before the book is opened: a glossary that will not parse is the
    # operator's typo, and finding it after the first paid request would mean
    # translating with pins they did not get.
    glossary = Glossary()
    if options.glossary_path:
        try:
            glossary = Glossary.from_file(options.glossary_path)
        except (OSError, ValueError) as err:
            raise SystemExit(f"Could not read {options.glossary_flag}: {err}")
        print(f"[green]Glossary: {len(glossary)} pinned terms loaded[/green]")

    # Compaction flags act on a session history, or on the codex thread,
    # which is always one. Anywhere else they do nothing, and say so.
    if options.context_mode != "session" and api_format != "codex":
        for flag, value in (
            ("--context-compact-at", options.context_compact_at),
            ("--no-context-compact", options.no_context_compact),
        ):
            if value:
                print(
                    f"[bold yellow]Warning:[/bold yellow] {flag} only applies "
                    f"to --use_context session; ignoring it."
                )

    book_loader = BOOK_LOADER_DICT.get(book_type)
    assert book_loader is not None, "unsupported loader"
    if markdown_loader_class is not None and book_type == "md":
        # md only: the substitute is a MarkdownBookLoader subclass, and
        # every other format keeps the registered loader.
        book_loader = markdown_loader_class
    # `--language zh-hant:Traditional Chinese`: the tag is stamped on the
    # output and names the structured field, the name is what the model is
    # asked for. A bare value resolves the way it always has.
    target = parse_language_spec(options.language)
    language = target.name
    # The source is evidence for the model and nothing else; `--source_lang`
    # is where it is stated, and "auto" states nothing.
    source_language = source_evidence(options.source_lang)

    # None lets each SDK use its own official host.
    model_api_base = options.api_base

    loader_kwargs = {}
    if book_type in CONTEXT_AWARE_BOOK_TYPES:
        loader_kwargs.update(
            context_mode=options.context_mode,
            context_compact_at=options.context_compact_at,
            no_context_compact=options.no_context_compact,
            glossary=glossary,
            glossary_auto=glossary_auto_flag(options.glossary_auto),
        )
    elif options.context_mode == "session":
        # txt and srt never hand context to the model, so a session
        # budget would quietly do nothing at all.
        print(
            f"[bold yellow]Warning:[/bold yellow] --use_context session is "
            f"not supported for {book_type} books; it will be ignored."
        )
    if book_type == "pdf":
        loader_kwargs["pdf_layout"] = options.pdf_layout
    # `--translation-metadata` has no warning of its own here: the two ways it can be
    # asked for and do nothing — a non-epub book, and `--no_disclosure`
    # beside it — are rows C22 and C23 of COMPAT_RULES, said before the
    # endpoint is resolved with everything else that does not fit together.
    if book_type == "epub":
        # The tag, not the prose: epub is the only route that stamps one, on
        # the markup it inserts and on the first dc:language of the output.
        loader_kwargs["language_tag"] = target.tag
        loader_kwargs["disclose"] = options.disclosure
        loader_kwargs["translation_metadata"] = options.translation_metadata
    elif not options.disclosure:
        print(
            "[bold yellow]Warning:[/bold yellow] --no_disclosure is ignored for "
            f"{book_type} books; only epub output carries the translation credit."
        )

    # Parsed once, up with the compatibility facts, so the table could ask
    # about it; announced here, so the run says what it adopted before it
    # spends anything and after the table has had its say. A file that could
    # not be read is refused here too, by the sentence written for it.
    if facts.prompt_error is not None:
        raise facts.prompt_error
    prompt_config = facts.prompt_config
    if prompt_config:
        print("prompt config:", prompt_config)
    adoption = prompt_adoption_line(prompt_config, translate_model, api_format)
    if adoption:
        print(adoption)

    e = book_loader(
        options.book_name,
        translate_model,
        API_KEY,
        options.resume,
        language=language,
        model_api_base=model_api_base,
        is_test=options.test,
        test_num=options.test_num,
        prompt_config=prompt_config,
        single_translate=options.single_translate,
        context_flag=options.context_flag,
        context_paragraph_limit=options.context_paragraph_limit,
        temperature=options.temperature,
        source_lang=options.source_lang,
        parallel_workers=options.parallel_workers,
        **loader_kwargs,
    )
    if options.glossary_path:
        # The translation metadata record embeds the operator's file (never a derived
        # glossary), and the loader only knows about it through this
        # attribute — without it `--glossary … --translation-metadata` recorded a run
        # with no glossary at all.
        e.glossary_path = options.glossary_path
    if getattr(e, "translate_model", None) is not None:
        if source_language:
            # Reaches the prompt/system message and the schema field
            # descriptions. Never a gate: a book whose source is not what
            # the flag says still translates, it just says so in one
            # sentence.
            e.translate_model.source_language = source_language
        if target.pinned:
            # Only a tag the operator wrote themselves overrides the field
            # name; a bare --language keeps the name derived from the prose,
            # which is what every result file already on disk was written
            # under.
            e.translate_model.language_field_tag = target.tag
    # The price table (the bar shows what was spent instead of token
    # counts), --no-thinking and the request extras, each on the routes that
    # carry it: --no-thinking is a field in the request body, and the table
    # above has already stopped the codex route and warned every route that
    # builds no body of ours. Setting an arbitrary attribute on the others
    # used to print success and then silently drop the fields.
    try:
        extras = apply_run_extras(e.translate_model, options)
    except SystemExit as err:
        print(f"[bold red]Error:[/bold red] {err}")
        exit(1)
    if (
        options.extra_body or options.extra_headers
    ) and not translate_model.SUPPORTS_REQUEST_EXTRAS:
        extras_given = [
            flag
            for flag, value in (
                ("--extra_body", options.extra_body),
                ("--extra_headers", options.extra_headers),
            )
            if value
        ]
        # Named by capability, not by format: `groq`, `xai`, `litellm`
        # and `orcarouter` are the openai request path and do take them,
        # and naming the format would have told those runs otherwise.
        print(
            f"[bold yellow]Warning:[/bold yellow] "
            f"{' and '.join(extras_given)} "
            f"{'is' if len(extras_given) == 1 else 'are'} ignored by the "
            f"{api_format} route, which builds no request they could "
            f"join; the run continues without them."
        )
    if "extra_body" in extras:
        # Through redact(): a body field is not where a credential belongs,
        # but a gateway that wants the key in the body gets it repeated
        # here, and the echo must not print it either.
        print(
            f"[bold blue]--extra_body:[/bold blue] "
            f"{escape(redact(str(extras['extra_body'])))}"
        )
    if "extra_headers" in extras:
        # Names only. A header is where a credential goes — Authorization,
        # X-API-Key — and echoing the value would put it in every log and CI
        # artifact the run touches.
        names = ", ".join(sorted(extras["extra_headers"]))
        print(
            f"[bold blue]--extra_headers:[/bold blue] {escape(names)} "
            f"(values not shown)"
        )
    # other options
    if options.sentence_mode:
        e.sentence_mode = True
    if options.allow_navigable_strings:
        e.allow_navigable_strings = True
    # Plan mode is epub-only, and 'agent' in particular promises to stop
    # before spending anything; silently translating a txt/md book instead
    # would be the exact opposite of what was asked.
    if classify_mode != "none" and book_type != "epub":
        print(
            f"[bold red]Error:[/bold red] --plan-classify {classify_mode} "
            f"requires an epub book (plan mode is epub-only); got a "
            f"{book_type} book"
        )
        exit(1)

    if options.translate_tags:
        e.translate_tags = options.translate_tags
    # Any classification choice is a choice to have a plan, and the plan
    # partitions the whole book — a tag selection has nothing left to select.
    if classify_mode != "none":
        if options.translate_tags != "p":
            # "p" is argparse's default, so an untouched flag stays quiet;
            # a real selection being discarded deserves a line
            print(
                f"note: --plan-classify {classify_mode} plans the whole book; "
                f"ignoring --translate-tags {options.translate_tags}"
            )
        e.plan_mode = True
        e.translate_tags = "auto"
    # `--exclude-translate-tags ""` is the documented way to exclude nothing
    # (README). Testing for truthiness swallowed it and left the sup,code
    # default standing, with nothing printed to say so.
    if options.exclude_translate_tags is not None:
        e.exclude_translate_tags = options.exclude_translate_tags
    if hasattr(e, "plan_min_coverage"):
        e.plan_min_coverage = options.plan_min_coverage
        e.poetry_group_size = options.poetry_group_size
        # plan mode is triggered by translate_tags == "auto"; the classify
        # entry reaches the loader as chosen. "all" in particular must stay
        # distinguishable from "no plan": it is the deliberate
        # translate-everything decision, and the loader has to know it was
        # made rather than infer it from the absence of one.
        e.plan_classify = classify_mode
    if options.quiet and hasattr(e, "quiet"):
        e.quiet = True
        # The translator prints echoes of its own — handoff reports, window
        # rollovers — and cannot see the loader's flag.
        if hasattr(getattr(e, "translate_model", None), "quiet"):
            e.translate_model.quiet = True
    if options.exclude_filelist:
        e.exclude_filelist = options.exclude_filelist
    if options.only_filelist:
        e.only_filelist = options.only_filelist
    # Both lists name documents inside the book, which is already open. A
    # typo is answerable here and nowhere cheaper — before any model setup,
    # so a sidecar boot or a context-window lookup cannot precede it.
    if hasattr(e, "check_file_filters"):
        e.check_file_filters()
    if accumulated_num_given:
        # 1 keeps the loader's own default and turns grouping off; the flag
        # having been typed is recorded either way, because plan mode's
        # session default has to know the difference between "1" and silence.
        if hasattr(e, "accumulated_num_given"):
            e.accumulated_num_given = True
        if options.accumulated_num > 1:
            e.accumulated_num = options.accumulated_num
    if hasattr(e, "batch_units"):
        e.batch_units = batch_units
    if options.batch_units is not None and hasattr(
        e.translate_model, "substrict_batch_cap"
    ):
        # the translator enforces the same cap per request when the endpoint
        # is below strict decoding, and it is halved there too
        e.translate_model.substrict_batch_cap = max(1, batch_units // 2)
    if options.translation_color:
        e.translation_style = f"color: {options.translation_color};"
    if options.translation_style:
        # --translation_style is the whole declaration block, so it replaces
        # the colour rather than merging with it. Losing a flag the user
        # typed is worth a line.
        if options.translation_color:
            print(
                f"[bold yellow]Warning:[/bold yellow] --translation_style "
                f"replaces --translation_color; the colour "
                f"{options.translation_color!r} is ignored. Put it in the "
                f"style instead."
            )
        e.translation_style = options.translation_style
    if options.batch_size:
        e.batch_size = options.batch_size
    if options.block_size > 0:
        e.block_size = options.block_size
    # Note: Default block_size is now 1 (delimiter-based translation) for better quality
    if options.retranslate:
        e.retranslate = options.retranslate
    if api_format in LLM_FORMATS:
        if not model_names and api_format not in MODEL_OPTIONAL_FORMATS:
            raise SystemExit(
                f"--model is required for the {api_format} format. Pass the "
                f"model id the endpoint uses, e.g. --model "
                f"{MODEL_EXAMPLES.get(api_format, 'gpt-5-mini')}"
            )
        # Only the gemini route paces itself between requests; --interval
        # is described as ignored everywhere else, so it is not offered
        # to a translator that would silently drop it.
        if api_format == "gemini":
            e.translate_model.set_interval(options.interval)
        if route is None:  # a route's class names its own model
            try:
                e.translate_model.set_model_list(model_names)
            except Exception as ex:
                print(f"[red]Error: {ex}[/red]")
                exit(1)
        # Settled before the first paid request: the codex sidecar is up and
        # signed in.
        if hasattr(e.translate_model, "preflight"):
            try:
                e.translate_model.preflight()
            except Exception as err:
                if not getattr(err, "user_facing", False):
                    raise
                print(f"[bold red]{escape(redact(err))}[/bold red]")
                exit(1)
    elif model_names:
        # These formats translate through a fixed engine and take no model, so
        # honoring the flag is impossible; saying so beats ignoring it.
        print(
            f"[bold red]Error: the {api_format} format has no model to "
            f"choose, so --model is not supported by it.[/bold red]"
        )
        exit(1)
    if options.batch_flag:
        e.batch_flag = options.batch_flag
    if options.batch_use_flag:
        e.batch_use_flag = options.batch_use_flag
    if options.batch_api:
        attach_message_batches(e)

    # A fixed engine (google, deepl ...) has no model to ask; a run on one
    # classifies only through a classifier at an address of its own, and
    # row A10 has stopped the rest.
    if (
        classify_choice is not None
        and hasattr(e, "classify_translator")
        and (
            classify_choice.api_format in LLM_FORMATS
            or classify_choice.api_format == "jev"
        )
    ):
        from book_maker.endpoints import build_classifier

        e.classify_translator = build_classifier(
            classify_choice, e.translate_model, options, language, prompt_config
        )
        if e.classify_translator.separate:
            print(f"classifier: {escape(e.classify_translator.describe())}")

    classifier = getattr(e, "classify_translator", None)
    separate = getattr(classifier, "separate", False)
    enter_plan = False
    if plan_auto and book_type == "epub" and not translate_tags_given and separate:
        # A classifier of its own plans the book whatever the run's route can
        # answer (lead ruling 260923, Codex finding 4); grouping still reads
        # the run translator's own verdict.
        plan_auto = False
        enter_plan = True
    if plan_auto:
        # the verdict is cached, so the first translation does not pay again
        try:
            mode, reason = resolve_plan_mode(
                book_type,
                api_format,
                translate_tags_given,
                getattr(e.translate_model, "_probe_verdict", None),
                session=can_session_classify(e.translate_model),
            )
        except Exception as err:
            # a model the endpoint will not serve is refused here; the
            # message is the whole explanation
            if not getattr(err, "user_facing", False):
                raise
            print(f"[bold red]{escape(redact(err))}[/bold red]")
            exit(1)
        if mode in ("model", "session"):
            # Both are the `model` classify mode as the loader knows it: an
            # LLM rules on the rows. Which channel carries the question is
            # the endpoint's business, settled again in classify_plan.
            print(f"plan mode: on ({reason})")
            enter_plan = True
        else:
            print(f"plan mode: off ({reason})")
    if enter_plan:
        e.plan_mode = True
        e.plan_auto = True
        e.plan_fallback_tags = options.translate_tags
        e.translate_tags = "auto"
        e.plan_classify = "model"
    if (
        separate
        and book_type == "epub"
        and getattr(e, "plan_mode", False)
        and getattr(e, "plan_classify", None) == "model"
    ):
        # Model mode with a classifier of its own, whether `auto` chose it
        # above or a flag asked for it (`--classify-model`, `--plan-classify
        # model`), says who plans the book (lead 260925, skill field test;
        # docs/en/features/plan-mode.md promises it). `auto` on a route that
        # plans by itself has said its own line above, and never has a
        # separate classifier there.
        print(f"plan mode: on (classified by {escape(classifier.describe())})")

    try:
        e.make_bilingual_book()
    except PlanLedgerError as err:
        # The plan JSON is the one file this workflow asks a person (or an
        # agent) to hand-edit, so its lint errors are the failure a user is
        # most likely to see — print them like every other plan failure,
        # not as a traceback.
        print(f"[bold red]{escape(redact(err))}[/bold red]")
        raise SystemExit(1)
    except BatchFailed as err:
        # The Message Batch could not be submitted or read; the state file
        # keeps whatever was sent, and the message says what to do.
        print(f"[bold red]Error: {escape(redact(err))}[/bold red]")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
