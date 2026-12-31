"""Run one BBM Markdown translation over a bundle, through the real CLI.

Nothing about endpoints, keys, compatibility rules or provider construction
is reimplemented here: `book_maker.cli.main` is called with the arguments the
operator wrote after `--`, plus the book this bundle holds, plus a loader
subclass that writes the reading edition and a completion record.

Two things are decided here rather than there:

* **Identity.** What was translated is the source text, the assets beside
  it, and every setting that changes what the model is asked -- including
  the contents of a prompt or glossary file, not its path. Resuming with a
  different identity would pair new source blocks with old translations, so
  it is refused instead.
* **Completion.** The Markdown loader saves progress and exits zero when it
  is interrupted, so an exit status cannot be the proof a book was
  finished. The loader writes a record after the file is on disk, and that
  record is what this module believes.
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
from book_maker.provider_loader import provider_notices
from dataclasses import dataclass
from pathlib import Path

from book_maker.loader.md_loader import MarkdownCheckpointRefused, guard_live_requests
from book_maker.redaction import public_address, redact
from book_maker.request_retry import refusal_message, refused_by_provider
from book_maker.translator.claude_batch import state_path_beside

from .bundle import TRANSLATE_RESULT, TRANSLATE_STATE, sha256_file, sha256_text
from .errors import PipelineError
from .messages import (
    BILINGUAL_EDITED,
    BILINGUAL_EDITED_EXPORT,
    BILINGUAL_MARKDOWN_SAVED,
    MESSAGE_BATCHES_PENDING,
    ENDPOINT_CREDENTIAL_CHANGED,
    ENDPOINT_DEFAULT,
    ENDPOINT_VALUE_CHANGED,
    SETTINGS_CHANGED,
    MISSING_SAVED_ASSETS,
    STAGE_COMPLETE,
    TRANSLATION_ENDPOINT_CHANGED,
    TRANSLATION_REUSED,
    UNSPECIFIED_MODEL,
    FINISHED_EARLIER_PROMPT_REUSED,
    EARLIER_PROMPT_UNFINISHED,
)
from .preflight import inspect
from .reading_edition import reading_edition_loader_class, saved_credit

STAGE = "translate"

# Bumped when the rendered layout changes, so a bundle translated by an
# older formatter is not resumed into a newer one.
FORMATTER_VERSION = 2

# Bumped when a default the run translates under changes -- what the model
# is asked, not how the book is laid out. `option_identity` writes down only
# what was typed. Mark the default so an interrupted book cannot mix two
# versions. A verified, finished translation need not be bought again.
#   1 (261125): the LLM routes' built-in prompt became `prompt_template.json`'s
#               system + user pair (`book_maker.translator.base_translator.
#               BUILTIN_PROMPT`); before it, the identities had no entry.
#               The prompt variables' entries (`prompt_variable_identity`)
#               came in with the same unreleased change, under this number.
#   2 (261202): dropped “accurate” from the built-in system prompt.
IDENTITY_VERSION = 2
# Current version -> earlier versions whose only default difference is the built-in system text.
COMPATIBLE_PROMPT_VERSIONS = {2: frozenset({1})}

# Owned by the harness: the book is the bundle's, the resume decision is
# made from the bundle's state, and the deliverable is bilingual.
FORBIDDEN_OPTIONS = {
    "to_epub": ("--to-epub", "the bundle already owns the EPUB route"),
    "book_name": ("--book_name", "the bundle names its own source file"),
    "resume": ("--resume", "the bundle decides whether its saved state can be resumed"),
    "single_translate": (
        "--single_translate",
        "the bundle's deliverable is bilingual Markdown",
    ),
    "retranslate": ("--retranslate", "it edits an existing translated epub"),
    "plan_dry_run": ("--plan-dry-run", "it writes a plan instead of a book"),
}

# Namespace fields whose value may carry a credential. Their contents are
# hashed into the identity and never written down: a key by any of its
# spellings (the legacy flags all arrive here as `key`), a header block that
# is where an Authorization line goes, a body block a gateway may want the
# key in, and a proxy whose URL can carry user:password.
SECRET_FIELDS = ("key", "extra_headers", "extra_body", "proxy")

# Any other value that turns out to be a URL with credentials in it --
# `--api_base https://user:secret@gateway/v1` is a real way to configure a
# private endpoint, and it must not end up in a file.
CREDENTIALED_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://[^/@\s]*:[^/@\s]*@")

# Namespace fields naming a file whose *contents* decide what the model is
# asked. Editing the file changes nothing on the command line.
FILE_FIELDS = ("prompt_arg", "glossary_path")

# Namespace fields that say nothing about what the model is asked: the two
# the harness sets for itself, and the record of which spelling of the
# glossary flag was typed. `--glossary` and `--terminology` are one flag
# under two names, so a bundle finished under one word must be reused under
# the other rather than translated -- and paid for -- a second time.
# The sidecar endpoints say nothing about the translation either, typed or
# not: the image model shapes the extraction (whose settings have their own
# identity, and whose output is hashed above as `source`), and the Markdown
# run has no classification step.
SIDECAR_FIELDS = (
    "img_model",
    "img_base_url",
    "img_key",
    "classify_model",
    "classify_base_url",
    "classify_key",
    "classify_min_confidence",
    "plan_classify_model",
)
# How sharp the PDF route draws its figures (`pdf_figures.FigurePolicy`):
# the pixels only, never a word the model is asked, and a change redraws
# the figures without translating again (packet Q, owner 260925).
ROUTE_FIELDS = ("figure_policy", "pdf_image_dpi")
# How the requests are sent, never what they ask: `--batch-api` answers
# each from a Message Batch with the reply the same request gets live, so a
# bundle translated one way resumes the other (261026).
EXECUTION_FIELDS = ("batch_api",)
IGNORED_FIELDS = (
    ("book_name", "resume", "glossary_flag", "quiet", "_legacy_env_keys")
    + SIDECAR_FIELDS
    + ROUTE_FIELDS
    + EXECUTION_FIELDS
)
# Who answers, not what is asked: the wire format, the models, the address,
# the key, a proxy, the headers (where a key may go; hashed as a secret), a
# named provider and the endpoint it resolves to (`provider_endpoint_digest`
# holds exactly that). They stay in the identity -- a finished bundle is not
# repaid on another model, and an interrupted one
# resumes when only these changed (lead 261130: a quota spent on one
# endpoint, the rest of the book on another). Its saved batches are cut from
# the source alone (the Markdown loader's batch size and character budget)
# and the session window starts fresh on every resume, so nothing saved
# depends on the endpoint. What the model is asked -- language, prompt,
# glossary, context mode, batching, `--extra_body`, sampling and reasoning
# flags -- still has to match.
ENDPOINT_FIELDS = (
    "api_format",
    "model",
    "model_list",
    "api_base",
    "key",
    "proxy",
    "extra_headers",
    "provider",
    "provider_config",
)
# The endpoint fields a switch shows by value. The others -- an address, a
# key, a proxy, headers, a provider's resolved digest -- are named as changed
# and kept in the history as a digest: an address can carry a key in its
# query string, which `CREDENTIALED_URL` does not see (Astra review 261130).
ENDPOINT_SHOWN = ("api_format", "model", "model_list", "provider")


_DEFAULTS = None


def _parser_defaults():
    """`{field: value}` of a namespace parsed from no options at all."""
    global _DEFAULTS
    if _DEFAULTS is None:
        _DEFAULTS = dict(vars(parse_bbm_options([])))
    return _DEFAULTS


def parse_bbm_options(
    bbm_options, *, require_key=False, paid_extraction=False, require_language=False
):
    """The trailing options as the real CLI parses them.

    Everything this module needs to know -- which language, which endpoint,
    whether another workflow was asked for, what the identity of the run is
    -- comes from here rather than from a grammar of our own. It is also
    where a typo is caught: `run` must not pay for a PDF extraction and then
    find out that the translation command line never parsed.
    """
    from book_maker.cli import parse_args
    from book_maker.legacy_cli import translate_legacy_argv

    buffer = io.StringIO()
    try:
        with contextlib.redirect_stderr(buffer):
            legacy = translate_legacy_argv(list(bbm_options))
            options = parse_args(legacy.argv)
    except SystemExit:
        detail = buffer.getvalue().strip().splitlines()
        raise PipelineError(
            detail[-1] if detail else "the translation options did not parse",
            stage=STAGE,
        )

    options._legacy_env_keys = legacy.env_keys
    if require_language:
        require_export_language(options)
    if require_key:
        from book_maker.endpoints import resolve_run_endpoint

        try:
            run = resolve_run_endpoint(options).bind_run_key(
                options.key, legacy.env_keys
            )
        except SystemExit as err:
            raise PipelineError(str(err), stage=STAGE) from err
        if paid_extraction and run.api_format == "codex":
            from book_maker.translator import Codex

            client = Codex("", options.language)
            try:
                client.preflight()
            except Exception as err:
                raise PipelineError(redact(err), stage=STAGE) from None
            finally:
                client.close()
    return options


@contextlib.contextmanager
def translation_proxy(options):
    """Set the proxy before constructing clients, then undo even CLI writes."""
    if not options.proxy:
        yield
        return
    names = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")
    saved = {key: os.environ.get(key) for key in names}
    try:
        os.environ.update(dict.fromkeys(names, options.proxy))
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_options(bbm_options):
    """Refuse trailing options the harness owns or cannot deliver.

    Checked against the parsed result, not against the tokens: `--batch`
    reaches the namespace as `batch_flag` however it was spelled, and a
    legacy alias that sets the book name is the same refusal as
    `--book_name`.

    The pairs the inner run would refuse are refused here too, in the CLI's
    own words. The inner run only reaches its own check after the PDF has
    been extracted, and it leaves behind an exit status the harness can only
    report as "stopped before finishing" -- so the operator would pay a
    minute of Java and OCR to be told something that was true of the command
    line they typed.
    """
    from book_maker.compat import compat_stops

    options = parse_bbm_options(bbm_options)
    if not options.zh_punctuation:
        raise PipelineError(
            "Pass --no-zh-punctuation before the -- separator.", stage=STAGE
        )
    for field, (flag, why) in FORBIDDEN_OPTIONS.items():
        if getattr(options, field, None):
            raise PipelineError(f"{flag} cannot be passed through: {why}", stage=STAGE)
    # The compatibility table's stop rows, for the Markdown book the inner
    # run translates (packet F, after the port's Codex review: the route
    # diverts before `check_compatibility`, so a stop there came after the
    # extraction was paid for).
    stops = compat_stops(options, "md")
    if stops:
        raise PipelineError(" ".join(stops), stage=STAGE)
    return list(bbm_options)


def option_identity(options):
    """The parsed settings, as a list safe to hash and to write down.

    Built from the namespace so that last-value wins exactly as it does in
    the run itself: `--language zh-hans --language ja` is a Japanese book,
    and must not share an identity with the reverse order. A credential
    becomes a hash of itself; a prompt or glossary file becomes a hash of
    what is in it.
    """
    identity = []
    defaults = _parser_defaults()
    for name, value in sorted(vars(options).items()):
        if name in IGNORED_FIELDS:
            continue
        # A value the parser would have supplied anyway says nothing about
        # the run, so it is not written down: a flag added later, at its
        # default, then leaves every finished bundle's identity alone. Before
        # 260924 the whole namespace went in, and each new flag (packets F,
        # G, H that day) re-fingerprinted every bundle -- a completed one
        # translated and paid for again, an interrupted one refused with
        # SETTINGS_CHANGED (Codex, packet H). The branch was unreleased; the
        # bundles written before this change are the owner's own and match
        # no longer, once. A field the parser does not know is kept.
        if name in defaults and value == defaults[name]:
            continue
        if (
            name in SECRET_FIELDS
            or (name == "api_base" and public_address(value) != value)
            or (isinstance(value, str) and CREDENTIALED_URL.match(value))
        ):
            identity.append(
                (name, f"secret:{sha256_text(str(value))}" if value else "unset")
            )
            continue
        if name in FILE_FIELDS and value:
            path = Path(str(value))
            if path.is_file():
                identity.append((name, f"file:{sha256_file(path)}"))
            else:
                identity.append((name, f"literal:{sha256_text(str(value))}"))
            continue
        identity.append(
            (
                name,
                (
                    value
                    if isinstance(value, (bool, int, float))
                    else str(value) if value is not None else None
                ),
            )
        )
    if getattr(options, "provider", None):
        # A named endpoint is shorthand for flags the command left out; what
        # it fills in belongs to the identity, as a digest (an address or a
        # key variable does not belong in the manifest).
        identity.append(("provider_config", provider_endpoint_digest(options)))
    identity.extend(prompt_variable_identity())
    # Not a parsed field, so the default filter above never sees it.
    identity.append(("identity_version", IDENTITY_VERSION))
    return identity


def prompt_variable_identity(environ=None):
    """`(env:NAME, sha256:...)` for each prompt variable that is set.

    A prompt reaches the run from the environment as well as from
    `--prompt`, and the namespace the identity is built from never sees
    the environment. Since the built-in prompt gained a system message, an
    empty variable is not an unset one either: an exported empty
    `$BBM_CHATGPTAPI_SYS_MSG` sends no system message, an unset one leaves
    the built-in one in place (`base_translator.resolve_prompt`). Without
    these entries a bundle translated under one would be reused, or resumed,
    under the other.

    Sparse like the rest of the identity: an unset variable writes nothing,
    so a run with none set keeps the identity it had. A set one writes its
    name and a hash of its value -- the empty string hashes too -- and never
    the value: a prompt is the operator's text, not the manifest's.

    The variables are the shared list (`book_maker.prompt_options.PROMPT_ENV_VARS`), not a
    second one. They are read only by the openai family and Gemini, and are
    written down whatever the route: on another route a set variable costs a
    translation the run did not need, never reuses one it should not.
    """
    from book_maker.prompt_options import PROMPT_ENV_VARS

    environ = os.environ if environ is None else environ
    return [
        (f"env:{name}", f"sha256:{sha256_text(environ[name])}")
        for name in sorted(set(PROMPT_ENV_VARS))
        if name in environ
    ]


def provider_endpoint_digest(options):
    """A digest of the endpoint `--provider` makes this run call.

    The identity is what reaches the request from the entry, resolved by the
    `book_maker.endpoints.resolve_run_endpoint` (typed flags outrank the entry, the entry's
    key variable stays with the entry's address, the format's default
    address and model are filled in): the wire format, the address where
    the route uses one, the models the run will rotate in their order, and
    -- unless `--key` was typed, which is hashed by itself -- the names of
    the variables the key would be read from, never their values. Prices,
    currency and the entry's image and classify endpoints are not what the
    translation is asked, and nothing else in the files is: an unrelated
    entry, a formatting edit, which file the entry came from or the
    directory the run started in cannot invalidate a translation.

    Until 260928 this hashed the three provider files by path and contents,
    the current directory included, so any of those re-fingerprinted a
    finished bundle (translated and paid for again) or refused to resume an
    interrupted one with SETTINGS_CHANGED. The branch is unreleased: a
    bundle translated with `--provider` before this change matches no
    longer, once -- a finished one is translated again, an interrupted one
    is refused with SETTINGS_CHANGED -- the same ruling as the sparse
    identity (8cb667c). FORMATTER_VERSION is deliberately left alone:
    bumping it would re-translate every bundle without a provider too.

    Resolved on a copy: resolution fills in `api_base` and `model` and
    attaches `provider_route` and `price_table`, none of which may reach the
    sparse identity. What the resolution prints (the shipped-example notice,
    the moved-endpoint warning) was said by `check_options` and is said
    again by the run, so it is not repeated here. A provider the CLI would
    refuse is refused in the CLI's words, as `compat_stops` does. Nothing is
    constructed and nothing authenticates: no translator, no key read.
    """
    from book_maker.endpoints import resolve_run_endpoint

    copy = argparse.Namespace(**vars(options))
    try:
        with provider_notices(isolated=True), contextlib.redirect_stdout(io.StringIO()):
            choice = resolve_run_endpoint(copy)
    except SystemExit as err:
        raise PipelineError(str(err), stage=STAGE)
    endpoint = choice.identity_fields(copy.key)
    return hashlib.sha256(
        json.dumps(endpoint, sort_keys=True).encode("utf-8")
    ).hexdigest()


def translation_fingerprint(bundle, bbm_options, options=None):
    """One hash over everything that decides what the translations are."""
    options = options if options is not None else parse_bbm_options(bbm_options)
    return _fingerprint(bundle, option_identity(options))


def _fingerprint(bundle, identity, assets=None):
    """`translation_fingerprint` for an identity already built (or recorded)."""
    payload = {
        "formatter": FORMATTER_VERSION,
        "source": sha256_text(bundle.source.read_text(encoding="utf-8")),
        "assets": _translated_assets(bundle) if assets is None else assets,
        "options": identity,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def _translated_assets(bundle, files=None):
    """The asset fingerprints the translation identity holds.

    Every asset, except the figures a PDF extraction drew
    (`assets/figures/p0003-01.png`): their names are in `source.md`, which
    is hashed, and their pixels change with the figure policy alone -- a
    redraw must not translate the book again, or refuse to resume it. A
    Markdown import's own images, whatever their directory, stay hashed.
    """
    from .pdf_figures import is_drawn_figure

    kind = None
    if bundle.manifest_path.is_file():
        kind = (bundle.read_manifest().get("source") or {}).get("kind")
    return {
        path: digest
        for path, digest in (
            bundle.asset_fingerprints() if files is None else files
        ).items()
        if not (kind == "pdf" and is_drawn_figure(path))
    }


def require_export_language(options):
    if not language_tag(options):
        raise PipelineError(
            "The target language tag is unknown. Use a language code for --language "
            "or provide an EPUB --language before -- on the staged run command."
        )


def language_tag(options):
    """The normalized target tag, resolved by the CLI's own parser."""
    from book_maker.utils import parse_language_spec

    try:
        return parse_language_spec(options.language).tag
    except ValueError as err:
        raise PipelineError(f"--language is not usable: {err}", stage=STAGE)


@provider_notices()
def translate_bundle(
    bundle,
    bbm_options,
    *,
    pandoc,
    main=None,
    zh_punctuation=True,
    require_language=False,
):
    """Translate `source.md` into `book_bilingual.md`. Returns its path.

    `zh_punctuation` False keeps a Chinese translation's punctuation as the
    model wrote it (`--no-zh-punctuation`). It shapes the written book, not
    what the model is asked, so it is not part of the identity.
    """
    bbm_options = check_options(bbm_options)
    options = parse_bbm_options(bbm_options)
    manifest = bundle.read_manifest()
    stages = manifest.get("stages") or {}
    if not any(
        (stages.get(name) or {}).get("status") == "completed"
        for name in ("import", "extract")
    ):
        raise PipelineError(
            "this bundle has no completed source; import or extract first",
            stage=STAGE,
        )
    if not bundle.source.is_file():
        raise PipelineError(f"no {bundle.source.name} in the bundle", stage=STAGE)

    guard_bilingual(bundle, manifest)

    identity = option_identity(options)
    assets = _translated_assets(bundle)
    fingerprint = _fingerprint(bundle, identity, assets)
    recorded = (manifest.get("translation") or {}).get("fingerprint")
    finished = (stages.get(STAGE) or {}).get("status") == "completed"
    change = None
    if recorded and fingerprint != recorded:
        if finished or bundle.work_file(TRANSLATE_STATE).is_file():
            previous_assets = manifest["translation"].get("assets")
            if previous_assets is None:
                previous_assets = _translated_assets(
                    bundle, (manifest.get("source") or {}).get("assets", {})
                )
            missing = {
                name: previous_assets[name]
                for name in previous_assets.keys() - assets.keys()
            }
            restored = assets | missing
            restored_change = missing and _matching_change(
                bundle, manifest["translation"], identity, restored
            )
            if missing and (
                _fingerprint(bundle, identity, restored) == recorded
                or (
                    restored_change and (finished or not restored_change.earlier_prompt)
                )
            ):
                raise PipelineError(
                    MISSING_SAVED_ASSETS.format(files=", ".join(sorted(missing))),
                    stage=STAGE,
                )
        change = _matching_change(bundle, manifest["translation"], identity)
    resume = _resume_decision(bundle, manifest, stages, fingerprint, change)
    if not finished and not options.batch_api:
        try:
            guard_live_requests(state_path_beside(bundle.work_file(TRANSLATE_STATE)))
        except MarkdownCheckpointRefused as err:
            raise PipelineError(str(err), stage=STAGE) from err

    report = inspect(
        bundle.source.read_text(encoding="utf-8"),
        root=bundle.root,
        pandoc=pandoc,
        for_translation=True,
    )
    report.raise_if_problems(STAGE)
    for line in report.preserved_lines():
        print(line)
    bundle.add_limitations(report.preserved_lines())

    if (
        finished
        and bundle.bilingual_markdown.is_file()
        and (fingerprint == recorded or change)
    ):
        # Upgrade a verified legacy address in place without attributing
        # the work to a different endpoint (or prompt) on reuse.
        if change:
            previous = manifest["translation"]["options"]
            safe = _protected_options(previous)
            if safe != previous:
                bundle.update_manifest(
                    translation={
                        "options": safe,
                        "fingerprint": _fingerprint(bundle, safe, assets),
                    }
                )
        # The edit guard verified the producer's output hash.
        try:
            completion = json.loads(bundle.work_file(TRANSLATE_RESULT).read_bytes())
            models = completion.get("translator")
        except (OSError, ValueError):
            models = None
        models = models or saved_credit(bundle.bilingual_markdown) or UNSPECIFIED_MODEL
        message = (
            FINISHED_EARLIER_PROMPT_REUSED
            if change and change.earlier_prompt
            else TRANSLATION_REUSED
        )
        print(message.format(models=redact(models)))
        return bundle.bilingual_markdown

    if require_language:
        require_export_language(options)
    tag = language_tag(options)
    sample = bool(options.test)
    translation = {
        "fingerprint": fingerprint,
        "assets": assets,
        "language_tag": tag,
        "formatter": FORMATTER_VERSION,
        "options": identity,
        "sample": sample,
    }
    if resume and change and change.endpoint_changes:
        print(
            TRANSLATION_ENDPOINT_CHANGED.format(
                changes="; ".join(change.endpoint_changes)
            )
        )
    if not resume:
        if finished:
            print(
                "The finished book is missing or its inputs changed; starting a new translation."
            )
        translation["endpoint_history"] = []
        # Retire a clean finish's terminal checkpoint *before* attributing
        # any state to the new attempt. A kill before its first request
        # must not make the old translations look like progress on this run.
        state = bundle.work_file(TRANSLATE_STATE)
        state.unlink(missing_ok=True)
        batches = state_path_beside(state)
        if finished and batches.is_file():
            # A deliberate redo buys fresh requests; keep the old batch receipts.
            batches.replace(
                batches.with_suffix(f".finished-{sha256_file(batches)}.json")
            )
    bundle.set_stage(
        STAGE, "running", sections={"translation": translation}, resumed=resume
    )

    completion = bundle.work_file(TRANSLATE_RESULT)
    completion.unlink(missing_ok=True)

    argv = ["--book_name", str(bundle.source)]
    if resume:
        argv.append("--resume")
    argv += bbm_options

    # Pandoc's own identifiers for the source headings, in document order:
    # the reading edition stamps them back onto the same headings, so an
    # internal link written against the source still resolves in the
    # bilingual file and in the EPUB.
    loader = reading_edition_loader_class(
        bundle,
        language_tag=tag,
        heading_ids=report.top_level_heading_ids,
        endpoint=_endpoint_record(_endpoint(identity)),
        legacy_history=(
            (manifest.get("translation") or {}).get("endpoint_history", [])
            if resume
            else []
        ),
        pandoc=pandoc,
        zh_punctuation=zh_punctuation,
    )
    runner = main
    if runner is None:
        from book_maker.cli import main as runner

    try:
        with translation_proxy(options):
            runner(argv, markdown_loader_class=loader, propagate_refusal=True)
    except MarkdownCheckpointRefused as err:
        bundle.set_stage(STAGE, "failed")
        raise PipelineError(str(err), stage=STAGE) from err
    except SystemExit as err:
        # A successful exit is not proof the finished book was saved.
        if not completion.is_file():
            bundle.set_stage(STAGE, "failed", exit_code=err.code)
            raise PipelineError(
                f"the translation run stopped before finishing (exit {err.code}); "
                f"rerun translate to resume",
                stage=STAGE,
                exit_code=130 if err.code == 130 else 1,
            )
    except PipelineError:
        bundle.set_stage(STAGE, "failed")
        raise
    except Exception as err:
        bundle.set_stage(STAGE, "failed")
        detail = (
            refusal_message(err)
            if refused_by_provider(err)
            else f"{type(err).__name__}: {redact(err)}"
        )
        raise PipelineError(detail, stage=STAGE) from None

    record = _completion_record(bundle, completion)
    bundle.update_manifest(
        outputs={
            "bilingual_markdown": {
                "path": bundle.bilingual_markdown.name,
                "sha256": record["output_sha256"],
                "pairs": record.get("pairs"),
            }
        },
        translation={"sample": bool(record.get("sample")) or sample},
    )
    bundle.set_stage(
        STAGE, "completed", pairs=record.get("pairs"), batches=record.get("batches")
    )
    print(BILINGUAL_MARKDOWN_SAVED.format(path=bundle.bilingual_markdown))
    print(STAGE_COMPLETE.format(stage=STAGE))
    return bundle.bilingual_markdown


class BilingualEdited(PipelineError):
    """The refusal of a hand-edited `book_bilingual.md`.

    Its own type so the `--to-epub` route, which knows the copy beside the
    PDF it writes, can name that copy too (`naming_copy`): the harness
    export writes only inside the bundle (lead 260925, Codex review
    01a0dc74, docs/260925-docs-SKILL_FIELD_TEST_FRICTIONS.md). Raised as it
    is, from the staged harness, it names the export alone.
    """

    def __init__(self, bundle):
        super().__init__(
            BILINGUAL_EDITED_EXPORT.format(bundle=shlex.quote(str(bundle.root))),
            stage=STAGE,
        )
        self.bundle = bundle

    def naming_copy(self, copy):
        """The same refusal, naming the export and then the copy."""
        return PipelineError(
            BILINGUAL_EDITED.format(
                bundle=shlex.quote(str(self.bundle.root)),
                bundle_epub=shlex.quote(str(self.bundle.epub)),
                copy=shlex.quote(str(copy)),
            ),
            stage=self.stage,
        )


def guard_bilingual(bundle, manifest=None):
    """A hand-edited bilingual file is the deliverable, not scratch space."""
    if not bundle.bilingual_markdown.is_file():
        return
    if manifest is None:
        manifest = bundle.read_manifest()
    recorded = ((manifest.get("outputs") or {}).get("bilingual_markdown") or {}).get(
        "sha256"
    )
    actual = sha256_file(bundle.bilingual_markdown)
    if recorded and recorded == actual:
        return
    raise BilingualEdited(bundle)


def _resume_decision(bundle, manifest, stages, fingerprint, change):
    """An unfinished checkpoint may change endpoint, but never other settings."""
    state = bundle.work_file(TRANSLATE_STATE)
    translation = manifest.get("translation") or {}
    recorded = translation.get("fingerprint")
    stage = stages.get(STAGE) or {}
    finished = stage.get("status") == "completed"
    if finished:
        # No interrupted run's progress: if this book was reusable the
        # caller already returned it, otherwise begin a fresh translation.
        return False
    if recorded == fingerprint or (
        change and not change.earlier_prompt and not change.endpoint_changes
    ):
        return state.is_file()

    batches = state_path_beside(state)
    if batches.is_file():
        raise PipelineError(
            MESSAGE_BATCHES_PENDING.format(path=shlex.quote(str(batches))),
            stage=STAGE,
        )
    if not state.is_file():
        return False
    if change and change.earlier_prompt:
        raise PipelineError(
            EARLIER_PROMPT_UNFINISHED.format(path=shlex.quote(str(state))), stage=STAGE
        )
    if not change:
        raise PipelineError(SETTINGS_CHANGED, stage=STAGE)
    return True


@dataclass(frozen=True)
class _TranslationChange:
    endpoint_changes: list
    earlier_prompt: bool


def _protected_options(entries):
    """Hash private addresses left in a verified pre-upgrade identity."""
    protected = []
    for key, value in entries:
        if (
            key == "api_base"
            and isinstance(value, str)
            and public_address(value) != value
        ):
            value = f"secret:{sha256_text(value)}"
        protected.append([key, value])
    return protected


def _matching_change(bundle, translation, identity, assets=None):
    """Recognize only a verified change of endpoint or the earlier prompt version."""
    options = translation.get("options")
    if not isinstance(options, list) or not all(
        isinstance(entry, list) and len(entry) == 2 for entry in options
    ):
        return None
    settings = _without_endpoint(identity)
    prior = _canonical(_without_endpoint(options))
    # option_identity appends the version last; do not treat a missing or
    # unknown version, or any other difference, as this prompt change.
    version = dict(options).get("identity_version")
    earlier_prompt = version in COMPATIBLE_PROMPT_VERSIONS.get(
        IDENTITY_VERSION, ()
    ) and prior == _canonical([*settings[:-1], ("identity_version", version)])
    if not earlier_prompt and prior != _canonical(settings):
        return None
    if _fingerprint(bundle, options, assets) != translation.get("fingerprint"):
        return None
    safe = _protected_options(options)
    endpoint = _endpoint(safe)
    changes = _endpoint_changes(endpoint, _endpoint(identity))
    if not (changes or earlier_prompt or safe != options):
        return None
    return _TranslationChange(
        changes, earlier_prompt and _used_builtin_system(dict(options))
    )


def _used_builtin_system(options):
    """Only exempt an older recording that proves the changed default was unused."""
    from book_maker.endpoints import infer_api_format
    from book_maker.prompt_options import CHATGPT_PROMPT_ENV_MAP, GEMINI_PROMPT_ENV_MAP
    from book_maker.translator import ChatGPTAPI, Codex, FORMAT_DICT, Gemini, ROUTE_DICT
    from book_maker.translator.base_translator import NO_PROMPT_SECTIONS

    if options.get("prompt_arg"):
        # A valid explicit prompt always supplies a user section. Even when
        # it supplies no system section, resolve_prompt does not send stock system text.
        return False
    model = options.get("model_list") or options.get("model") or ""
    route = ROUTE_DICT.get(model.lower())
    if route is None:
        if options.get("provider"):
            return True  # The old entry's settings are a digest, not a route.
        base = options.get("api_base") or ""
        if base.startswith("secret:") and not options.get("api_format"):
            return True
        fmt = options.get("api_format") or infer_api_format(base, model.split(",")[0])
        route = FORMAT_DICT.get(fmt)
    if route is None:
        return True
    if getattr(route, "PROMPT_SECTION_SLOTS", None) == NO_PROMPT_SECTIONS or issubclass(
        route, Codex
    ):
        return False
    if issubclass(route, ChatGPTAPI):
        variables = CHATGPT_PROMPT_ENV_MAP
        if "env:OPENAI_API_SYS_MSG" in options:
            return False
    elif issubclass(route, Gemini):
        variables = GEMINI_PROMPT_ENV_MAP
    else:
        return True
    user = options.get("env:" + variables["user"])
    return "env:" + variables["system"] not in options and user in (
        None,
        "sha256:" + sha256_text(""),
    )


def _canonical(value):
    """`value` serialized as `_fingerprint` serializes the options."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _without_endpoint(identity):
    return [
        entry
        for entry in identity
        if entry[0] not in ENDPOINT_FIELDS and entry[0] != "quiet"
    ]


def _endpoint(identity):
    return [list(entry) for entry in identity if entry[0] in ENDPOINT_FIELDS]


def _endpoint_changes(before, after):
    """`name: old -> new` per endpoint entry that differs, in field order.

    A field the identity left out was at its parser default. Only the
    `ENDPOINT_SHOWN` fields show their values; the others are named as
    changed.
    """
    old, new = dict(before), dict(after)
    changes = []
    for name in ENDPOINT_FIELDS:
        values = (old.get(name), new.get(name))
        if _canonical(values[0]) == _canonical(values[1]):
            continue
        if name not in ENDPOINT_SHOWN:
            changes.append(ENDPOINT_CREDENTIAL_CHANGED.format(name=name))
            continue
        before_text, after_text = (ENDPOINT_DEFAULT if v is None else v for v in values)
        changes.append(
            ENDPOINT_VALUE_CHANGED.format(
                name=name, before=before_text, after=after_text
            )
        )
    return changes


def _endpoint_record(entries):
    """The replaced endpoint as the history keeps it.

    The `ENDPOINT_SHOWN` values as they are; any other value -- already a
    `secret:` digest or not -- as a digest of itself, so the history keeps no
    address, key or header after the options that held it are replaced.
    """
    return [
        [
            name,
            (
                value
                if name in ENDPOINT_SHOWN or value is None
                else f"sha256:{sha256_text(_canonical(value))}"
            ),
        ]
        for name, value in entries
    ]


def _completion_record(bundle, completion):
    if not completion.is_file():
        bundle.set_stage(STAGE, "failed", reason="no completion record")
        raise PipelineError(
            "the translation run wrote no completion record; the book was not "
            "finished",
            stage=STAGE,
        )
    record = json.loads(completion.read_text(encoding="utf-8"))
    if not record.get("completed") or record.get("untranslated_batches"):
        bundle.set_stage(STAGE, "failed", reason="incomplete translation")
        raise PipelineError(
            f"{record.get('untranslated_batches')} batches were not translated; "
            f"rerun translate to resume",
            stage=STAGE,
        )
    if not bundle.bilingual_markdown.is_file():
        bundle.set_stage(STAGE, "failed", reason="no output")
        raise PipelineError(
            "the translation run wrote no bilingual Markdown", stage=STAGE
        )
    if sha256_file(bundle.bilingual_markdown) != record["output_sha256"]:
        raise PipelineError(
            "the bilingual Markdown changed after it was written", stage=STAGE
        )
    return record
